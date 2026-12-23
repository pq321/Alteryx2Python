from __future__ import annotations

import math
import os
from pathlib import Path, PureWindowsPath
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import snapshot_schema
from alteryx2python.file_capabilities import option_has_content, resolve_file_capability, xlsx_replacement_reference
from alteryx2python.file_capabilities import split_file_selection as _split_alteryx_file_reference
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.flat_ascii import _xml_element
from alteryx2python.tools.dbfileinput import _ExcelError, _normalize_excel_mixed_columns


def _file_attribute(config: dict[str, Any], name: str, default: str = "") -> str:
    attrs = config.get("file_attributes")
    if not isinstance(attrs, dict):
        return default
    value = attrs.get(name, default)
    return str(value) if value is not None else default


def _format_option(config: dict[str, Any], name: str, default: str = "") -> str:
    options = config.get("format_specific_options")
    if not isinstance(options, dict):
        return default
    value = options.get(name)
    if isinstance(value, dict):
        return str(value.get("text", (value.get("attributes") or {}).get("value", default)))
    return default if value is None else str(value)


def _resolve_path(path_value: str, root: str | None) -> Path:
    path_value = _expand_alteryx_path_tokens(path_value)
    path = Path(path_value)
    if not path.is_absolute() and root:
        path = Path(root) / path
    return path.resolve()


def _expand_alteryx_path_tokens(path_value: str) -> str:
    lower = path_value.lower()
    if lower.startswith("%temp%"):
        suffix = path_value[len("%temp%") :].lstrip("\\/")
        return str(Path(os.environ.get("TEMP", ".")) / suffix)
    return path_value


def delivery_output_path(workflow_path, output_dir, input_dir, use_workflow_output_paths=False):
    if use_workflow_output_paths:
        return _resolve_path(str(workflow_path), input_dir)
    return Path(output_dir) / PureWindowsPath(workflow_path).name


def ensure_output_directory(directory):
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except PermissionError as error:
        raise PermissionError(f"Current account cannot create output directory: {directory}") from error


def _max_records(config: dict[str, Any]) -> int | None:
    raw = _file_attribute(config, "MaxRecords")
    if not raw:
        return None
    return int(raw)


def prepare_output_frame(frame, max_records, suppress_blank):
    output = frame.head(int(max_records)) if max_records is not None else frame
    return None if suppress_blank and output.empty else output


def multi_file_partitions(frame, template, field, mode, keep_field, expected_suffix, *, excel, migrate_biff97=False):
    """Build row groups and validate their references before writing."""
    if field not in frame.columns:
        raise ValueError(f"MultiFile destination field {field!r} is missing")
    paths = {}
    base, saved_sheet = _split_alteryx_file_reference(template, "25" if excel else None)
    for index, value in enumerate(frame[field]):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"MultiFile destination field {field!r} contains a blank or non-text value")
        if mode == "filename":
            name, selector = base, value.strip()
            validate_excel_output_sheet(selector)
        elif mode == "suffix":
            if any(char in value for char in '/\\:*?"<>|'):
                raise ValueError(f"MultiFile suffix in {field!r} is not a filename component")
            path = PureWindowsPath(base)
            name, selector = str(path.with_name(path.stem + value + path.suffix)), saved_sheet
        else:
            reference = xlsx_replacement_reference(value.strip()) if migrate_biff97 else value.strip()
            name, selector = _split_alteryx_file_reference(reference, "25" if excel else None)
            if selector is None:
                selector = saved_sheet
        suffix = PureWindowsPath(name).suffix.casefold()
        if (excel and suffix != expected_suffix) or (not excel and suffix not in {".csv", ".txt", ".tsv", ".data", ".eml", ".xml"}):
            raise ValueError(f"MultiFile destination extension {suffix!r} does not match {expected_suffix}")
        if selector and not excel:
            raise ValueError("MultiFile worksheet or range selector requires Excel")
        if excel:
            validate_excel_output_sheet(excel_output_selection(selector)[0])
        paths.setdefault((name, selector), []).append(index)
    if mode == "filename":
        names = {}
        grouped = {}
        # Designer processes exact-name groups in ordinal order, then writes
        # case variants to the same worksheet in that order.
        for (name, selector), indexes in sorted(paths.items()):
            identity = selector.casefold()
            key = names.setdefault(identity, (name, selector))
            grouped.setdefault(key, []).extend(indexes)
        paths = grouped
    for (name, selector), indexes in paths.items():
        rows = frame.iloc[indexes].copy()
        if not keep_field:
            rows = rows.drop(columns=[field])
            if "alteryx_schema" in rows.attrs:
                rows.attrs["alteryx_schema"] = [item for item in rows.attrs["alteryx_schema"] if item["name"] != field]
        yield name, selector, rows


def _alternate_workbook(path, save, reserved=()):
    """Reserve a new name without clobbering another run's fallback."""
    for number in range(2, 10002):
        other = path.with_name(f"{path.stem} ({number}){path.suffix}")
        if str(other.resolve()).casefold() in reserved:
            continue
        try:
            other.touch(exist_ok=False)
        except FileExistsError:
            continue
        try:
            return other, save(other)
        except Exception:
            other.unlink(missing_ok=True)
            raise
    raise FileExistsError(f"No unused output name beside {path}")


def _excel_notice(label, path, sheet, actual, title, reason=None):
    import warnings

    if path != actual or sheet.casefold() != title.casefold():
        reason = reason or ("destination locked" if path != actual else "sheet already exists")
        warnings.warn(f"{label} Excel {reason}: {path}|||{sheet}. Saved as {actual}|||{title}",
                      RuntimeWarning, stacklevel=2)


def publish_workbook(path, frame, sheet, *, recover=False, label="", **settings):
    from zipfile import BadZipFile

    reason = None
    try:
        title = write_xlsx(path, frame, sheet, recover=recover, **settings)
        actual = path
    except (PermissionError, BadZipFile, ValueError, KeyError, FileNotFoundError) as error:
        if not recover:
            raise
        # First try to retain the entire workbook if only publication was denied.
        if isinstance(error, PermissionError):
            if not settings.get("start_from_seed") and path.is_file():
                settings["initial_workbook"] = path
            settings["start_from_seed"] = True
            try:
                actual, title = _alternate_workbook(
                    path, lambda other: write_xlsx(other, frame, sheet, recover=True, **settings)
                )
            except PermissionError:
                pass
            else:
                _excel_notice(label, path, sheet, actual, title)
                return actual, title
        reason = f"data only ({error}). Original workbook unchanged"
        actual, title = _alternate_workbook(path, lambda other: write_xlsx(
            other, frame, sheet, header=settings.get("header", True), mode="replace_file"
        ))
    _excel_notice(label, path, sheet, actual, title, reason)
    return actual, title


def write_excel_partitions(paths, partitions, *, mode, initial_workbook=None, touched=None,
                           recover=False, label="", **settings):
    """Build and verify each workbook before publishing this node's destinations."""
    from shutil import copyfile
    from tempfile import TemporaryDirectory
    from zipfile import BadZipFile

    planned = {}
    original_paths = {}
    seen_sheets = set()
    needed_directories = set()
    written_sheets = []
    destinations = {}
    data_only = {}
    locations = []
    with TemporaryDirectory(prefix="alteryx-excel-") as temporary:
        for path, (reference, selector, rows) in zip(paths, partitions, strict=True):
            target_path = path.resolve()
            identity = str(target_path).casefold()
            parents = {str(parent).casefold() for parent in target_path.parents}
            if identity in needed_directories or parents.intersection(planned):
                raise ValueError(f"Excel destination conflicts with a required directory: {path}")
            needed_directories.update(parents)
            sheet, bounds = excel_output_selection(selector)
            validate_excel_output_sheet(sheet)
            sheet_key = (identity, sheet.casefold())
            if not recover and (sheet_key in seen_sheets or (identity in original_paths and original_paths[identity] != reference)):
                raise ValueError(f"MultiFile destinations collide at {path} ({sheet})")
            collision = sheet_key in seen_sheets
            seen_sheets.add(sheet_key)
            locations.append((identity, sheet))
            if identity not in planned:
                if path.exists() and not path.is_file():
                    raise ValueError(f"Excel destination is not a file: {path}")
                for parent in path.parents:
                    if parent.exists() and not parent.is_dir():
                        raise ValueError(f"Excel destination parent is not a directory: {parent}")
                scratch = Path(temporary) / f"{len(planned)}{path.suffix}"
                planned[identity] = (path, scratch)
                original_paths[identity] = reference
                fresh_seed = initial_workbook and (touched is None or target_path not in touched)
                initial = initial_workbook if fresh_seed else (path if path.is_file() else None)
                write_mode = mode
            else:
                _, scratch = planned[identity]
                initial = None
                write_mode = "create" if collision else ("overwrite_sheet" if mode == "replace_file" else mode)
            try:
                written_sheets.append(write_xlsx(scratch, rows, sheet, mode=write_mode, cell_range=bounds,
                                                 initial_workbook=initial, recover=recover, **settings))
            except Exception as exc:
                if not recover or not isinstance(exc, (PermissionError, BadZipFile, ValueError, KeyError, FileNotFoundError)):
                    raise ValueError(f"Excel preflight failed for {path} ({sheet}): {exc}") from exc
                # Keep earlier partitions in scratch, never replace the problematic original.
                data_only[identity] = f"data only ({exc}). Original workbook unchanged"
                written_sheets.append(write_xlsx(scratch, rows, sheet, mode="create", recover=True,
                                                 header=settings.get("header", True)))

        committed = []
        for identity, (path, scratch) in planned.items():
            try:
                ensure_output_directory(path.parent)
                try:
                    if identity in data_only:
                        path, _ = _alternate_workbook(path, lambda other: copyfile(scratch, other), planned)
                    else:
                        _stage_excel_write(path, lambda target: copyfile(scratch, target))
                except PermissionError:
                    if not recover:
                        raise
                    path, _ = _alternate_workbook(path, lambda other: copyfile(scratch, other), planned)
            except OSError as exc:
                completed = ", ".join(map(str, committed)) or "none"
                raise OSError(f"Excel commit failed for {path}; committed destinations: {completed}. {exc}") from exc
            committed.append(path)
            destinations[identity] = path
            if touched is not None:
                touched.add(path.resolve())
        if recover:
            for index, (identity, sheet) in enumerate(locations):
                actual = destinations[identity]
                _excel_notice(label, paths[index], sheet, actual, written_sheets[index], data_only.get(identity))
                paths[index] = actual
    return written_sheets


def validate_multi_file_paths(paths):
    """Detect distinct references that would overwrite a single delivered file."""
    seen = set()
    for path in paths:
        identity = os.path.normcase(str(path.resolve()))
        if identity in seen:
            raise ValueError(f"MultiFile destinations collide at {path.name!r}")
        seen.add(identity)


def _line_ending(config: dict[str, Any]) -> str:
    style = _format_option(config, "LineEndStyle", "CRLF").upper()
    return {"LF": "\n", "CR": "\r"}.get(style, "\r\n")


def _format_cell(value: Any, date_only: bool = False) -> str | None:
    """Format a value the way the native CSV writer renders it.

    Alteryx writes integral doubles without a trailing ".0" (3.0 -> "3") and
    renders nulls as empty cells.
    """
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    if date_only and isinstance(value, pd.Timestamp):
        return value.date().isoformat()
    if (isinstance(value, float) and abs(value) < 1e15 and value.is_integer()
            and (value != 0 or math.copysign(1, value) > 0)):
        return str(int(value))
    return str(value)


def _date_columns(frame: pd.DataFrame) -> set[str]:
    return {
        field["name"] for field in frame.attrs.get("alteryx_schema") or []
        if field.get("type") == "Date"
    }


def delimited_output_options(config):
    header = _format_option(config, "HeaderRow", "True").lower() == "true"
    delimiter = _format_option(config, "Delimeter", ",") or ","
    if delimiter == r"\t":
        delimiter = "\t"
    elif delimiter == r"\0":
        delimiter = ""
    line_ending = _line_ending(config)
    code_page = _format_option(config, "CodePage", "28591")
    encoding = {"65001": "utf-8-sig" if _format_option(config, "WriteBOM", "False").lower() == "true" else "utf-8", "1200": "utf-16", "28591": "latin-1"}.get(code_page, f"cp{code_page}")
    quote_mode = _format_option(config, "ForceQuotes", "False").strip().lower()
    return header, delimiter, line_ending, encoding, quote_mode


def write_delimited_table(path, frame, *, header, delimiter, line_ending, encoding, quote_mode="false",
                          midnight_as_date=False, native_rendering=False):
    date_columns = _date_columns(frame)
    numeric_places = {
        field["name"]: {"Float": 7, "Double": 15}[field["type"]]
        for field in frame.attrs.get("alteryx_schema") or []
        if native_rendering and field.get("type") in {"Float", "Double"}
    }
    if not delimiter and len(frame.columns) != 1:
        raise ValueError("Delimiter-free text output requires exactly one field")
    ensure_output_directory(path.parent)

    def format_value(value, column):
        date_only = column in date_columns
        if native_rendering and date_only and hasattr(value, "date") and not pd.isna(value):
            return value.date().isoformat()
        if isinstance(value, float) and column in numeric_places and not pd.isna(value):
            return format(value, f".{numeric_places[column]}g")
        if midnight_as_date and isinstance(value, pd.Timestamp) and value == value.normalize():
            date_only = True
        return _format_cell(value, date_only)

    def csv_field(value):
        if value is None:
            return ""
        if quote_mode == "never":
            if delimiter in value:
                raise ValueError("When Quote Mode is Never, field cannot contain a delimiter character")
            return value
        if (quote_mode == "true" or value == "" or value != value.strip(" \t")
                or delimiter in value or any(mark in value for mark in '"\r\n')
                or native_rendering and "'" in value):
            return '"' + value.replace('"', '""') + '"'
        return value

    with path.open("w", encoding=encoding, newline="") as stream:
        if not delimiter:
            if header:
                stream.write(str(frame.columns[0]) + line_ending)
            stream.writelines((format_value(value, frame.columns[0]) or "") + line_ending for value in frame.iloc[:, 0])
            return
        if header:
            stream.write(delimiter.join(csv_field(str(column)) for column in frame.columns) + line_ending)
        if (path.suffix.lower() == ".eml" and not header and len(frame.columns) == 1
                and quote_mode not in {"true", "never"}):
            values = (format_value(value, frame.columns[0]) or "" for value in frame.iloc[:, 0])
            stream.writelines(value + line_ending for value in values)
            return
        for row in frame.itertuples(index=False, name=None):
            fields = (csv_field(format_value(value, column)) for column, value in zip(frame.columns, row))
            stream.write(delimiter.join(fields) + line_ending)


def write_delimited_frame(path, output_frame, header, delimiter, line_ending, encoding, quote_mode="false"):
    write_delimited_table(path, output_frame, header=header, delimiter=delimiter,
                          line_ending=line_ending, encoding=encoding, quote_mode=quote_mode)


def _write_delimited_text(path: Path, output_frame: pd.DataFrame, config: dict[str, Any]) -> None:
    write_delimited_frame(path, output_frame, *delimited_output_options(config))


class _BulkExcelUnsupported(Exception):
    """Use the general Excel writer for unsupported values or workbook layouts."""


def _excel_temporal_value(value, parse, date_only):
    if not isinstance(value, str) or isinstance(value, _ExcelError):
        return value
    try:
        temporal = parse(value)
    except ValueError:
        return value
    return temporal.date() if date_only else temporal.replace(tzinfo=None)


def _convert_excel_temporal_columns(frame):
    from datetime import datetime, time

    parsers = {"Date": datetime.fromisoformat, "DateTime": datetime.fromisoformat, "Time": time.fromisoformat}
    declared_types = {field["name"]: field.get("type") for field in frame.attrs.get("alteryx_schema", [])}
    for index, (name, series) in enumerate(frame.items()):
        dtype = declared_types.get(name)
        if dtype in parsers:
            parse = parsers[dtype]
            date_only = dtype == "Date"
            values = [_excel_temporal_value(value, parse, date_only) for value in series]
            frame.isetitem(index, pd.Series(values, index=series.index, dtype=object))
    return frame


def _stage_excel_write(path, writer_fn):
    import shutil
    import tempfile
    from uuid import uuid4

    # A sibling inherits the destination folder's ACLs and permits atomic publication.
    scratch = path.with_name(f".{path.stem}.{uuid4().hex}.tmp{path.suffix}")
    try:
        if os.name != "nt" or str(path).startswith("\\\\"):
            with tempfile.TemporaryDirectory(prefix="a2p-xlsx-") as directory:
                local = Path(directory) / path.name
                writer_fn(local)
                shutil.copyfile(local, scratch)
        else:
            writer_fn(scratch)
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)


def _stream_bulk_worksheet_xml(stream, frame, header, styles, *, sheet_pr_xml="", dimension=None, epoch=None):
    from datetime import date, datetime, time, timedelta

    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE, IllegalCharacterError
    from openpyxl.utils.cell import get_column_letter
    from openpyxl.utils.datetime import WINDOWS_EPOCH, to_excel

    if len(frame.columns) > 16384 or len(frame) + int(header) > 1048576:
        raise _BulkExcelUnsupported()
    epoch = WINDOWS_EPOCH if epoch is None else epoch
    integer_style = styles.get("int")
    int_attribute = f' s="{integer_style}"' if integer_style is not None else ""

    prefixes = [f'<c r="{get_column_letter(i)}' for i in range(1, len(frame.columns) + 1)]
    illegal_character = ILLEGAL_CHARACTERS_RE.search

    def escape_text(value):
        return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\r", "&#13;")

    def inline(value):
        if illegal_character(value):
            raise IllegalCharacterError(f"{value} cannot be used in worksheets.")
        space = ' xml:space="preserve"' if value != value.strip() else ""
        return f'" t="inlineStr"><is><t{space}>{escape_text(value)}</t></is></c>'

    def cell_xml(value):
        if hasattr(value, "item") and not isinstance(value, (bytes, bytearray, str, dict)):
            value = value.item()
        kind = type(value)
        if kind is str:
            return inline(value.replace("\r\n", "\n")[:32767])
        if kind is int:
            number = str(value) if -(2**53) <= value <= 2**53 else "%.16g" % value
            return f'"{int_attribute} t="n"><v>{number}</v></c>'
        if kind is float:
            if math.isnan(value):
                return '" t="n"></c>'
            if math.isinf(value):
                return inline(str(value))
            number = "%.16g" % value
            if number == "-0" or float(number) != value:
                number = repr(value)
            return f'" t="n"><v>{number}</v></c>'
        if kind is bool:
            return '" t="b"><v>1</v></c>' if value else '" t="b"><v>0</v></c>'
        if isinstance(value, _ExcelError):
            return f'" t="e"><v>{escape_text(value[:32767])}</v></c>'
        if isinstance(value, str):
            return inline(value.replace("\r\n", "\n")[:32767])
        if isinstance(value, (date, time, timedelta)):
            if getattr(value, "tzinfo", None) is not None:
                raise TypeError("Excel does not support timezones in datetimes. "
                                "The tzinfo in the datetime/time object must be set to None.")
            if isinstance(value, datetime):
                style = styles["datetime"]
            elif isinstance(value, date):
                style = styles["date"]
            else:
                style = styles["time"] if isinstance(value, time) else styles["timedelta"]
            return f'" s="{style}" t="n"><v>{to_excel(value, epoch):.16g}</v></c>'
        raise _BulkExcelUnsupported()

    def append_row(row, index):
        number = str(index)
        chunk.append(f'<row r="{number}">')
        for prefix, value in zip(prefixes, row):
            if value is not None:
                chunk.extend((prefix, number, cell_xml(value)))
        chunk.append("</row>")

    chunk = ['<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">', sheet_pr_xml]
    if dimension:
        chunk.append(f'<dimension ref="{dimension}"/>')
    chunk.append("<sheetData>")
    if header and prefixes:
        append_row(frame.columns, 1)
    columns = [series.astype(object).where(series.notna(), None).tolist() for _, series in frame.items()]
    for index, row in enumerate(zip(*columns), 1 + int(header)):
        append_row(row, index)
        if len(chunk) >= 24_000:
            stream.write("".join(chunk).encode("utf-8"))
            chunk.clear()
    chunk.append("</sheetData></worksheet>")
    stream.write("".join(chunk).encode("utf-8"))


def _write_bulk_xlsx(path, frame, sheet, header, native_integer_style):
    """Write a new workbook, returning false when it needs the general serializer."""
    from xml.sax.saxutils import quoteattr
    from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

    from openpyxl.workbook.child import INVALID_TITLE_REGEX

    if not sheet or INVALID_TITLE_REGEX.search(sheet) or len(sheet) > 31:
        return False

    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pkg = "http://schemas.openxmlformats.org/package/2006"
    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml"
    parts = {
        "[Content_Types].xml": (
            f'<Types xmlns="{pkg}/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{mime}.sheet.main+xml"/>'
            f'<Override PartName="/xl/styles.xml" ContentType="{mime}.styles+xml"/>'
            f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{mime}.worksheet+xml"/>'
            '</Types>'
        ),
        "_rels/.rels": (
            f'<Relationships xmlns="{pkg}/relationships">'
            f'<Relationship Id="rId1" Type="{rel}/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'
        ),
        "xl/workbook.xml": (
            f'<workbook xmlns="{main}" xmlns:r="{rel}"><sheets>'
            f'<sheet name={quoteattr(sheet)} sheetId="1" r:id="rId1"/>'
            '</sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{pkg}/relationships">'
            f'<Relationship Id="rId1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="rId2" Type="{rel}/styles" Target="styles.xml"/>'
            '</Relationships>'
        ),
        "xl/styles.xml": (
            f'<styleSheet xmlns="{main}">'
            '<numFmts count="2"><numFmt numFmtId="164" formatCode="yyyy-mm-dd"/>'
            '<numFmt numFmtId="165" formatCode="yyyy-mm-dd h:mm:ss"/></numFmts>'
            '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="6">'
            + "".join(f'<xf numFmtId="{num_fmt}" fontId="0" fillId="0" borderId="0" xfId="0"'
                      + (' applyNumberFormat="1"/>' if num_fmt else '/>')
                      for num_fmt in (0, 1, 164, 165, 21, 46))
            + '</cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/>'
              '</cellStyles></styleSheet>'
        ),
    }
    styles = {"int": 1 if native_integer_style else None, "date": 2, "datetime": 3, "time": 4, "timedelta": 5}

    def write(scratch):
        with ZipFile(scratch, "w", compression=ZIP_DEFLATED, compresslevel=1) as archive:
            for name, xml in parts.items():
                # Stable ZIP timestamps let compare share a digest between identical target files.
                archive.writestr(ZipInfo(name), xml, compress_type=ZIP_DEFLATED, compresslevel=1)
            with archive.open("xl/worksheets/sheet1.xml", "w") as stream:
                _stream_bulk_worksheet_xml(stream, frame, header, styles)

    try:
        _stage_excel_write(path, write)
    except _BulkExcelUnsupported:
        return False
    return True


def _read_excel_metadata(archive, name):
    from xml.etree import ElementTree as ET

    # ElementTree normally drops namespace bindings used only in attribute values
    # such as mc:Ignorable. Retain the declarations in their original scopes.
    declarations = {}
    pending = {}
    with archive.open(name) as stream:
        events = ET.iterparse(stream, events=("start-ns", "start"))
        for event, item in events:
            if event == "start-ns":
                prefix, uri = item
                pending[prefix] = uri
            elif pending:
                declarations[item] = pending
                pending = {}
    root = events.root
    original = ET.tostring(root)

    def serialize():
        if ET.tostring(root) == original:
            return None

        def restore_names(element, inherited):
            local = declarations.get(element, {}).copy()
            scope = inherited | local

            def qualify(expanded, attribute=False):
                if not expanded.startswith("{"):
                    return expanded
                uri, name = expanded[1:].split("}", 1)
                if not attribute and scope.get("") == uri:
                    return name
                for prefix, bound in scope.items():
                    if prefix and bound == uri:
                        return f"{prefix}:{name}"
                prefix = next(f"ns{index}" for index in range(len(scope) + 1) if f"ns{index}" not in scope)
                local[prefix] = scope[prefix] = uri
                return f"{prefix}:{name}"

            element.tag = qualify(element.tag)
            attrs = {qualify(key, attribute=True): value for key, value in element.attrib.items()}
            element.attrib.clear()
            element.attrib.update({f"xmlns:{prefix}" if prefix else "xmlns": uri for prefix, uri in local.items()})
            element.attrib.update(attrs)
            for child in element:
                restore_names(child, scope)

        restore_names(root, {"xml": "http://www.w3.org/XML/1998/namespace"})
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    return root, serialize


def _excel_replacement_styles(root, namespace, native_integer_style):
    from xml.etree import ElementTree as ET

    xfs = root.find(namespace + "cellXfs")
    style_bases = root.find(namespace + "cellStyleXfs")
    if xfs is None or not len(xfs) or style_bases is None or not len(style_bases):
        raise _BulkExcelUnsupported()
    formats = root.find(namespace + "numFmts")
    if formats is None:
        formats = ET.Element(namespace + "numFmts")
        root.insert(0, formats)
    format_tag = namespace + "numFmt"
    used_ids = {int(fmt.attrib["numFmtId"]) for fmt in root.iter(format_tag)}
    used_ids.update(int(xf.get("numFmtId", "0")) for xf in root.iter(namespace + "xf"))
    format_ids = {fmt.attrib["formatCode"]: int(fmt.attrib["numFmtId"]) for fmt in formats.findall(format_tag)}

    for code in ("yyyy-mm-dd", "yyyy-mm-dd h:mm:ss"):
        if code in format_ids:
            continue
        number_id = 164
        while number_id in used_ids:
            number_id += 1
        used_ids.add(number_id)
        format_ids[code] = number_id
        ET.SubElement(formats, format_tag, numFmtId=str(number_id), formatCode=code)
        formats.set("count", str(len(formats)))

    styles = {}
    plain = {"fontId": "0", "fillId": "0", "borderId": "0", "xfId": "0"}
    needed = {"int": 1, "date": format_ids["yyyy-mm-dd"], "datetime": format_ids["yyyy-mm-dd h:mm:ss"],
              "time": 21, "timedelta": 46}
    for kind, number_id in needed.items():
        if kind == "int" and not native_integer_style:
            continue
        attributes = {"numFmtId": str(number_id), **plain, "applyNumberFormat": "1"}
        for index, xf in enumerate(xfs):
            if (xf.tag == namespace + "xf" and not len(xf)
                    and xf.attrib.keys() <= attributes.keys()
                    and xf.get("applyNumberFormat", "1") in ("1", "true")
                    and all(xf.get(key, "0") == value for key, value in attributes.items()
                            if key != "applyNumberFormat")):
                styles[kind] = index
                break
        else:
            styles[kind] = len(xfs)
            ET.SubElement(xfs, namespace + "xf", attributes)
            xfs.set("count", str(len(xfs)))
    return styles


def _excel_sheet_properties(archive, name, main):
    from xml.parsers import expat
    from xml.sax.saxutils import quoteattr

    code_name = None

    def start(tag, attrs):
        nonlocal code_name
        if tag == main + "}sheetData":
            raise StopIteration
        if tag in (main + "}tableParts", main + "}drawing", main + "}legacyDrawing"):
            raise _BulkExcelUnsupported()
        if tag == main + "}sheetPr":
            code_name = attrs.get("codeName")

    parser = expat.ParserCreate(namespace_separator="}")
    parser.StartElementHandler = start
    with archive.open(name) as stream:
        try:
            parser.Parse(stream.read(16 * 1024), False)
        except StopIteration:
            return f"<sheetPr codeName={quoteattr(code_name)}/>" if code_name is not None else ""
    raise _BulkExcelUnsupported()


def _excel_sheet_zip_metadata(source, sheet, sheet_index, macro_enabled, native_integer_style):
    import posixpath
    from itertools import count
    from xml.etree import ElementTree as ET

    from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH

    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    office_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package = "http://schemas.openxmlformats.org/package/2006"
    ns = f"{{{main}}}"
    rel_tag = f"{{{package}/relationships}}Relationship"
    override_tag = f"{{{package}/content-types}}Override"
    relationship_id = f"{{{office_rel}}}id"
    documents = {
        name: _read_excel_metadata(source, name)
        for name in ("xl/workbook.xml", "xl/_rels/workbook.xml.rels", "[Content_Types].xml", "xl/styles.xml")
    }
    workbook, relations, types, styles_xml = (root for root, _ in documents.values())
    sheets = workbook.find(ns + "sheets")
    if sheets is None or styles_xml.tag != ns + "styleSheet":
        raise _BulkExcelUnsupported()
    original_order = list(sheets)
    if any(item.tag != ns + "sheet" for item in original_order):
        raise _BulkExcelUnsupported()
    relationships = {rel.attrib["Id"]: rel for rel in relations.findall(rel_tag)}
    overrides = {part.attrib["PartName"]: part for part in types.findall(override_tag)}
    names = set(source.namelist())
    workbook_type = overrides["/xl/workbook.xml"]
    macro_type = "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
    if not macro_enabled and (workbook_type.get("ContentType") == macro_type or "xl/vbaProject.bin" in names):
        raise _BulkExcelUnsupported()

    def target_path(relationship):
        if relationship.get("TargetMode", "Internal") != "Internal":
            raise _BulkExcelUnsupported()
        target = relationship.attrib["Target"]
        if target.startswith("/"):
            return posixpath.normpath(target).lstrip("/")
        return posixpath.normpath(posixpath.join("xl", target))

    existing = next((item for item in original_order if item.attrib["name"] == sheet), None)
    sheet_pr_xml = ""
    if existing is not None:
        relationship = relationships[existing.attrib[relationship_id]]
        if relationship.get("Type") != office_rel + "/worksheet":
            raise _BulkExcelUnsupported()
        member = target_path(relationship)
        folder, basename = posixpath.split(member)
        if member not in names or posixpath.join(folder, "_rels", basename + ".rels") in names:
            raise _BulkExcelUnsupported()
        sheet_pr_xml = _excel_sheet_properties(source, member, main)
        if sheet_index is not None:
            sheets.remove(existing)
            sheets.insert(min(sheet_index, len(sheets)), existing)
    else:
        if any(item.attrib["name"].lower() == sheet.lower() for item in original_order):
            raise _BulkExcelUnsupported()
        sheet_id = max((int(item.attrib["sheetId"]) for item in original_order), default=0) + 1
        rid = next(f"rId{i}" for i in count(1) if f"rId{i}" not in relationships)
        reserved = names | {part.lstrip("/") for part in overrides}
        reserved.update(target_path(rel) for rel in relationships.values()
                        if rel.get("TargetMode", "Internal") == "Internal")
        filename = next(f"sheet{i}.xml" for i in count(1)
                        if f"xl/worksheets/sheet{i}.xml" not in reserved
                        and f"xl/worksheets/_rels/sheet{i}.xml.rels" not in reserved)
        member = f"xl/worksheets/{filename}"
        created = ET.Element(ns + "sheet", {"name": sheet, "sheetId": str(sheet_id), relationship_id: rid})
        sheets.insert(len(sheets) if sheet_index is None else sheet_index, created)
        ET.SubElement(relations, rel_tag, Id=rid, Type=office_rel + "/worksheet", Target=f"worksheets/{filename}")
        ET.SubElement(types, override_tag, PartName="/" + member,
                      ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml")

    if list(sheets) != original_order:
        new_positions = {element: index for index, element in enumerate(sheets)}
        positions = {index: new_positions[element] for index, element in enumerate(original_order)}
        # These workbook properties refer to positions, whereas sheet relationships use stable IDs.
        for item in workbook.findall(f"{ns}definedNames/{ns}definedName"):
            if "localSheetId" in item.attrib:
                index = int(item.attrib["localSheetId"])
                item.set("localSheetId", str(positions.get(index, index)))
        for view in workbook.findall(f"{ns}bookViews/{ns}workbookView"):
            for key in ("activeTab", "firstSheet"):
                index = int(view.get(key, "0"))
                if index in positions and positions[index] != index:
                    view.set(key, str(positions[index]))

    removed = {"xl/calcChain.xml"}
    for relationship in relationships.values():
        if relationship.get("Type") == office_rel + "/calcChain":
            removed.add(target_path(relationship))
            relations.remove(relationship)
    for name in removed:
        if "/" + name in overrides:
            types.remove(overrides["/" + name])
    if macro_enabled:
        workbook_type.set("ContentType", macro_type)

    calc = workbook.find(ns + "calcPr")
    if calc is None:
        calc = ET.Element(ns + "calcPr")
        following = {"oleSize", "customWorkbookViews", "pivotCaches", "smartTagPr", "smartTagTypes",
                     "webPublishing", "fileRecoveryPr", "webPublishObjects", "extLst"}
        position = next((i for i, child in enumerate(workbook)
                         if child.tag.startswith(ns) and child.tag[len(ns):] in following), len(workbook))
        workbook.insert(position, calc)
    calc.set("fullCalcOnLoad", "1")

    properties = workbook.find(ns + "workbookPr")
    epoch = MAC_EPOCH if properties is not None and properties.get("date1904") in ("1", "true") else WINDOWS_EPOCH
    styles = _excel_replacement_styles(styles_xml, ns, native_integer_style)
    replacements = {}
    for name, (_, serialize) in documents.items():
        data = serialize()
        if data is not None:
            replacements[name] = data
    return member, sheet_pr_xml, epoch, styles, replacements, removed


def _replace_sheet_in_workbook_zip(path, template, frame, sheet, header, sheet_index, native_integer_style):
    from copy import copy
    from shutil import copyfileobj
    from xml.etree.ElementTree import ParseError
    from xml.parsers.expat import ExpatError
    from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile

    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.utils.cell import get_column_letter
    from openpyxl.workbook.child import INVALID_TITLE_REGEX

    rows = len(frame) + int(header)
    cols = len(frame.columns)
    if (not sheet or INVALID_TITLE_REGEX.search(sheet) or ILLEGAL_CHARACTERS_RE.search(sheet) or len(sheet) > 31
            or rows > 1048576 or cols > 16384):
        return False
    dimension = f"A1:{get_column_letter(cols)}{rows}" if rows and cols else None

    def write(scratch):
        with ZipFile(template) as source:
            members = source.infolist()
            if (len({item.filename for item in members}) != len(members)
                    or any(item.flag_bits & 1 for item in members)):
                raise _BulkExcelUnsupported()
            member, sheet_pr, epoch, styles, replacements, removed = _excel_sheet_zip_metadata(
                source, sheet, sheet_index, path.suffix.lower() == ".xlsm", native_integer_style,
            )
            removed.add(member)
            with ZipFile(scratch, "w", compression=ZIP_DEFLATED, compresslevel=1) as archive:
                archive.comment = source.comment
                with archive.open(member, "w") as stream:
                    _stream_bulk_worksheet_xml(stream, frame, header, styles, sheet_pr_xml=sheet_pr,
                                               dimension=dimension, epoch=epoch)
                for item in members:
                    if item.filename in removed:
                        continue
                    destination = copy(item)
                    if destination.compress_type != ZIP_STORED:
                        destination.compress_type = ZIP_DEFLATED
                        # ZipInfo's compression-level setting is private on Python 3.11/3.12.
                        destination._compresslevel = 1
                    if item.filename in replacements:
                        archive.writestr(destination, replacements[item.filename], compresslevel=1)
                    else:
                        with source.open(item) as incoming, archive.open(destination, "w") as outgoing:
                            copyfileobj(incoming, outgoing, length=1024 * 1024)

    try:
        _stage_excel_write(path, write)
    except (_BulkExcelUnsupported, BadZipFile, ParseError, ExpatError, KeyError, ValueError, NotImplementedError):
        return False
    return True


def _excel_append_region(page, frame, header, mode, start_col, start_row, end_col, end_row,
                         append_map, append_fields):
    from openpyxl.cell.cell import MergedCell

    cells = page._cells
    first_row = sorted((col, cell.value) for (row, col), cell in cells.items()
                       if row == start_row and start_col <= col <= end_col and cell.value is not None)
    has_header = header and bool(first_row) and first_row[0][0] == start_col
    labels = []
    if has_header:
        for col, value in first_row:
            if col != start_col + len(labels):
                break
            labels.append(value)
    if append_map and append_map != "bypos" and not has_header:
        raise ValueError("Excel AppendMap by name requires an existing worksheet header")
    if labels and append_map:
        names = [str(label) for label in labels]
        if append_map == "bypos":
            if frame.shape[1] != len(names):
                raise ValueError("Excel AppendMap ByPos requires matching source and destination widths")
        else:
            sources = list(map(str, frame.columns))
            if len(set(names)) != len(names) or len(set(sources)) != len(sources):
                raise ValueError("Excel AppendMap requires unique source and destination names")
            mapping = dict(append_fields) if append_map == "custom" else {name: name for name in sources}
            if set(mapping) != set(sources) or not set(mapping.values()) <= set(names):
                raise ValueError("Excel AppendMap does not match source columns and destination headers")
            frame = frame.set_axis([mapping[name] for name in sources], axis=1).reindex(columns=names)

    first_data = start_row + int(has_header)
    width = max(len(labels), frame.shape[1])
    if has_header and mode == "delete_and_append" and frame.shape[1] > len(labels):
        raise ValueError("Excel Delete output has more columns than the existing worksheet header")
    if start_col + width - 1 > end_col:
        raise ValueError("Output does not fit Excel range")
    region = (cell for (row, col), cell in cells.items() if first_data <= row <= end_row
              and start_col <= col < start_col + width and cell.value is not None)
    if mode == "delete_and_append":
        for cell in region:
            if not isinstance(cell, MergedCell):
                cell.value = None
        return frame, first_data, header and not has_header
    last_row = max((cell.row for cell in region), default=first_data - 1)
    return frame, last_row + 1, header and not has_header and last_row < first_data


def write_xlsx(path, frame, sheet="Sheet1", *, header=True, replace_sheet=False, sheet_index=None,
               mode=None, cell_range=None, initial_workbook=None, preserve_format=True,
               native_integer_style=False, append_map=None, append_fields=(), expected_suffix=None,
               start_from_seed=False, recover=False):
    from copy import copy
    from zipfile import ZipFile

    from openpyxl import Workbook, load_workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ERROR_CODES
    from openpyxl.cell.rich_text import CellRichText
    from openpyxl.utils.cell import range_boundaries
    from openpyxl.utils.dataframe import dataframe_to_rows

    path = Path(path)
    suffix = path.suffix.casefold()
    if suffix not in {".xlsx", ".xlsm"} or (expected_suffix and suffix != expected_suffix):
        raise ValueError(f"Excel output requires a {expected_suffix or '.xlsx or .xlsm'} destination: {path}")
    validate_excel_output_sheet(sheet)
    if frame.shape[1] > 16384 or len(frame) + int(header and bool(frame.shape[1])) > 1048576:
        raise ValueError("Output exceeds Excel worksheet capacity")
    ensure_output_directory(path.parent)
    frame = _normalize_excel_mixed_columns(frame.copy(deep=False))
    frame = _convert_excel_temporal_columns(frame)

    def prepare_cell(value):
        if hasattr(value, "item") and not isinstance(value, (bytes, bytearray, str, dict)):
            value = value.item()
        if isinstance(value, _ExcelError):
            return str(value), "e"
        if isinstance(value, str):
            if value == "":
                return CellRichText([""]), "s"
            text = value.replace("\r\n", "\n")
            return text, "s" if text.startswith("=") or text in ERROR_CODES else None
        if isinstance(value, float):
            if math.isinf(value):
                return str(value), "s"
            if value == 0 and math.copysign(1, value) < 0:
                return "-0.0", "n"
            if float(format(value, ".16g")) != value:
                return repr(value), "n"
        return value, None

    def stream_row(page, row):
        for value in row:
            prepared, cell_type = prepare_cell(value)
            integer_style = native_integer_style and type(prepared) is int
            if cell_type or integer_style:
                cell = WriteOnlyCell(page, value=prepared)
                if cell_type:
                    cell.data_type = cell_type
                if integer_style:
                    cell.number_format = "0"
                yield cell
            else:
                yield prepared

    mode = mode or ("overwrite_sheet" if replace_sheet else "replace_file")
    template = None
    if mode != "replace_file":
        template = initial_workbook if start_from_seed or not path.is_file() else path
    macro_enabled = path.suffix.lower() == ".xlsm"
    if (template is not None and mode == "overwrite_sheet" and not cell_range
            and _replace_sheet_in_workbook_zip(path, template, frame, sheet, header, sheet_index,
                                               native_integer_style)):
        return sheet
    keep_vba = False
    if template is not None and macro_enabled:
        with ZipFile(template) as archive:
            keep_vba = "xl/vbaProject.bin" in archive.namelist()
    use_write_only = template is None and not cell_range and len(frame) >= 5000
    if use_write_only and not macro_enabled and _write_bulk_xlsx(path, frame, sheet, header, native_integer_style):
        return sheet
    if template is not None:
        book = load_workbook(template, keep_vba=keep_vba)
    elif use_write_only:
        book = Workbook(write_only=True)
    else:
        book = Workbook()
        book.remove(book.active)
    try:
        if use_write_only:
            page = book.create_sheet(sheet)
            if header and len(frame.columns):
                page.append(stream_row(page, frame.columns))
            col_lists = [
                frame.iloc[:, idx].astype(object).where(frame.iloc[:, idx].notna(), None).tolist()
                for idx in range(frame.shape[1])
            ]
            if col_lists:
                for row in zip(*col_lists):
                    page.append(stream_row(page, row))
        else:
            existing_title = next((title for title in book.sheetnames if title.casefold() == sheet.casefold()), None)
            existing = existing_title is not None
            if existing:
                sheet = existing_title
            if mode == "create" and existing:
                if not recover:
                    raise ValueError(f"Worksheet already exists: {sheet} in {path}")
                titles = {name.casefold() for name in book.sheetnames}
                for index in range(2, len(titles) + 3):
                    suffix = f" ({index})"
                    candidate = sheet[:31 - len(suffix)] + suffix
                    if candidate.casefold() not in titles:
                        sheet = candidate
                        existing = False
                        break
            if existing and mode == "overwrite_sheet" and not cell_range:
                position = book.sheetnames.index(sheet)
                code_name = book[sheet].sheet_properties.codeName
                book.remove(book[sheet])
                page = book.create_sheet(sheet, position)
                page.sheet_properties.codeName = code_name
            else:
                page = book[sheet] if existing else book.create_sheet(sheet)
            start_col, start_row = 1, 1
            end_col, end_row = 16384, 1048576
            if cell_range:
                bounded_range = cell_range + str(end_row) if cell_range[-1].isalpha() else cell_range
                start_col, start_row, end_col, end_row = range_boundaries(bounded_range)
                if not (1 <= start_col <= end_col <= 16384 and 1 <= start_row <= end_row <= 1048576):
                    raise ValueError(f"Invalid Excel range {cell_range}")
            if mode in {"append", "delete_and_append"} and (append_map or cell_range or mode == "delete_and_append"):
                frame, start_row, header = _excel_append_region(
                    page, frame, header, mode, start_col, start_row, end_col, end_row, append_map, append_fields,
                )
                if len(frame) + int(header) > end_row - start_row + 1:
                    raise ValueError(f"Output does not fit Excel range {cell_range}")
            elif cell_range:
                if frame.shape[1] > end_col - start_col + 1 or len(frame) + int(header) > end_row - start_row + 1:
                    raise ValueError(f"Output does not fit Excel range {cell_range}")
                from openpyxl.cell.cell import MergedCell

                for (row, col), cell in page._cells.items():
                    if start_row <= row <= end_row and start_col <= col <= end_col and not isinstance(cell, MergedCell):
                        cell.value = None
                        if not preserve_format:
                            cell._style = None
            elif mode == "append" and existing:
                last_row = max((row for row, cells in enumerate(page.values, 1)
                                if any(value is not None for value in cells)), default=0)
                if last_row:
                    start_row = last_row + 1
                    header = False
                if start_row + len(frame) + int(header) - 1 > end_row:
                    raise ValueError("Output exceeds Excel worksheet capacity")
            if sheet_index is not None and mode == "overwrite_sheet":
                current = book.sheetnames.index(sheet)
                book.move_sheet(sheet, offset=min(sheet_index, len(book.sheetnames) - 1) - current)
            values = frame.astype(object).where(frame.notna(), None)
            for row_index, row in enumerate(dataframe_to_rows(values, index=False, header=header), start_row):
                for col_index, value in enumerate(row, start_col):
                    prepared, cell_type = prepare_cell(value)
                    keep_style = mode == "delete_and_append" and (row_index, col_index) in page._cells
                    cell = page.cell(row_index, col_index)
                    style = copy(cell._style) if keep_style else None
                    cell.value = prepared
                    if cell_type:
                        cell.data_type = cell_type
                    if keep_style:
                        cell._style = style
                    elif native_integer_style and type(prepared) is int and cell.number_format == "General":
                        cell.number_format = "0"
        def save(scratch):
            book.save(scratch)
            if not macro_enabled or keep_vba:
                return
            converted = scratch.with_suffix(".enabled.xlsm")
            try:
                with ZipFile(scratch) as original, ZipFile(converted, "w") as archive:
                    for member in original.infolist():
                        content = original.read(member)
                        if member.filename == "[Content_Types].xml":
                            content = content.replace(
                                b"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
                                b"application/vnd.ms-excel.sheet.macroEnabled.main+xml",
                            )
                        archive.writestr(member, content)
                converted.replace(scratch)
            finally:
                converted.unlink(missing_ok=True)

        _stage_excel_write(path, save)
        return page.title
    finally:
        book.close()
        if keep_vba:
            book.vba_archive.close()


def excel_output_mode(config):
    value = _format_option(config, "OutputOption", "").strip().lower()
    modes = {"": "replace_file", "removefile": "replace_file", "overwritefile": "replace_file",
             "overwrite": "overwrite_sheet", "overwritesheet": "overwrite_sheet", "append": "append",
             "delete": "delete_and_append", "delete data & append": "delete_and_append",
             "delete data and append": "delete_and_append",
             "create": "create", "createsheet": "create"}
    if value not in modes:
        raise NotImplementedError(f"Unsupported Excel output mode: {value}")
    return modes[value]


def excel_output_selection(selector):
    import re

    text = (selector or "Sheet1").strip("'\x60")
    match = re.fullmatch(r"(.+?)\$\$?([A-Za-z]+\$?[1-9]\d*:\$?[A-Za-z]+(?:\$?[1-9]\d*)?)", text)
    return (match[1], match[2]) if match else (text.removesuffix("$"), None)


def output_policy(config):
    """Settings that determine whether a terminal writer should produce a file."""
    multi = bool(config.get("multi_file"))
    suppress = suppress_blank_output(config)
    return {
        "disabled": bool(config.get("disabled")),
        "multi_file": multi,
        "multi_file_type": config.get("multi_file_type", "") if multi else "",
        "suppress_blank_file": suppress,
        "omit_when_empty": multi or suppress,
        "output_option": _format_option(config, "OutputOption", ""),
    }


def suppress_blank_output(config):
    return _format_option(config, "SuppressBlankFile", "False").strip().lower() in {"true", "1"}


def excel_preserve_format(config):
    return _format_option(config, "PreserveFormat", "False").strip().lower() in {"true", "1"}


def excel_append_map(config, *, mode=None):
    """Return (mode, source/destination pairs) from the whole native option."""
    from xml.etree import ElementTree as ET

    if (mode if mode is not None else excel_output_mode(config)) not in {"append", "delete_and_append"}:
        return None, []
    option = (config.get("format_specific_options") or {}).get("AppendMap")
    if not option_has_content(option):
        return None, []
    root = _xml_element("AppendMap", option)
    text = (root.text or "").strip()
    if text.startswith("<") and not root.attrib and not len(root):
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise ValueError("Invalid Excel AppendMap XML") from exc
        text = (root.text or "").strip()
    if len(root) == 1 and root[0].tag.casefold() == "appendmapping" and not root.attrib and not text:
        root = root[0]
        text = (root.text or "").strip()
    if root.tag.casefold() not in {"appendmap", "appendmapping"}:
        raise ValueError("Unsupported Excel AppendMap XML element")
    attributes = {key.casefold(): value for key, value in root.attrib.items()}
    modes = {value.strip().casefold() for value in (attributes.get("mode", ""), attributes.get("value", ""), text) if value.strip()}
    if attributes.keys() - {"mode", "value"} or len(modes) > 1:
        raise ValueError("Ambiguous Excel AppendMap settings")
    mode = next(iter(modes), "custom" if len(root) else "")
    if not mode:
        return None, []
    if mode in {"byname", "bypos"} and not len(root):
        return mode, []
    if mode != "custom" or not len(root):
        raise ValueError(f"Unsupported Excel AppendMap mode: {mode!r}")
    pairs = []
    for field in root:
        attrs = {key.casefold(): value for key, value in field.attrib.items()}
        source = attrs.get("source")
        destinations = {attrs[key] for key in ("dest", "destination") if key in attrs}
        target = next(iter(destinations)) if len(destinations) == 1 else None
        if (field.tag.casefold() not in {"field", "appendfield"} or len(field) or (field.text or "").strip()
                or not source or not target or attrs.keys() - {"source", "dest", "destination", "keycol"}
                or attrs.get("keycol", "").casefold() not in {"", "0", "false"}):
            raise ValueError("Excel AppendMap requires unambiguous Source and Dest/Destination attributes")
        pairs.append([source, target])
    if any(len(set(names)) != len(pairs) for names in zip(*pairs)):
        raise ValueError("Excel AppendMap contains duplicate source or destination names")
    return mode, pairs


def validate_excel_output_sheet(sheet):
    if not sheet or any(character in sheet for character in ":\\/?*[]") or len(sheet) > 31:
        raise NotImplementedError("Excel output requires a single worksheet name")


def validate_excel_output_options(config):
    options = config.get("format_specific_options") or {}
    defaults = {
        "PreserveFormat": {"", "false", "0", "true", "1"},
        "UNCLocal": {"", "false", "0"},
        "SuppressBlankFile": {"", "false", "0"},
    }
    ignored_metadata = {"OutputOption", "HeaderRow", "SkipFieldNames", "SuppressBlankFile", "MipSensitivity", "MipTenantId",
                        "AppendMap", "PreSQL", "PostSQL", "attributes", "text"}
    unsupported = [
        option for option in options.keys() - ignored_metadata
        if _format_option(config, option).strip().lower() not in defaults.get(option, ())
    ]
    if unsupported:
        raise NotImplementedError("Unsupported Excel output options: " + ", ".join(sorted(unsupported)))


def excel_skip_field_names(config):
    skip = _format_option(config, "SkipFieldNames", "False").strip().lower()
    if skip not in {"", "false", "0", "true", "1"}:
        raise ValueError(f"Invalid Excel SkipFieldNames setting: {skip!r}")
    return skip in {"true", "1"}


def xlsx_output_options(config, selector):
    sheet, _ = excel_output_selection(selector)
    validate_excel_output_sheet(sheet)
    options = config.get("format_specific_options") or {}
    excel_output_mode(config)
    sql = [name for name in ("PreSQL", "PostSQL") if option_has_content(options.get(name))]
    if sql:
        raise NotImplementedError(f"Excel output does not support nonempty {' / '.join(sql)}")
    excel_append_map(config)
    validate_excel_output_options(config)
    header = _format_option(config, "HeaderRow", "True").lower() == "true"
    return sheet, header and not excel_skip_field_names(config)


def dbfileoutput_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if config.get("disabled"):
        return {}
    if "Input" not in inputs:
        raise KeyError("DbFileOutput tool requires an Input anchor")
    input_frame = inputs["Input"]
    file_value = str(config.get("file", ""))
    if not file_value:
        raise ValueError("DbFileOutput config requires file")
    raw_path, selector = _split_alteryx_file_reference(file_value, _file_attribute(config, "FileFormat"))
    runtime = context.runtime_config or {}
    base = runtime.get('input_dir') if runtime.get('use_workflow_output_paths') else None
    path = _resolve_path(raw_path, base or config.get("base_dir"))
    from alteryx2python.tools.table_files import record_completed_file, write_structured_file

    spec = resolve_file_capability("DbFileOutput", config)
    if not spec.supported:
        raise NotImplementedError(spec.reason_detail)
    output_frame = prepare_output_frame(input_frame, _max_records(config), suppress_blank_output(config))
    if output_frame is None:
        return {}
    kind = spec.format_name
    logical_file = config.get("_logical_file", file_value)
    logical_base = config.get("base_dir") or base
    if config.get("multi_file"):
        mode = config["multi_file_type"].casefold()
        template = logical_file if mode not in {"filename", "suffix"} else file_value
        partitions = list(multi_file_partitions(
            output_frame, template, config["multi_file_field"], mode,
            config["keep_file_field"], spec.suffix, excel=kind == "excel", migrate_biff97="_saved_biff97_file" in config,
        ))
        destinations = [_resolve_path(name, base or config.get("base_dir")) for name, _, _ in partitions]
        identities = [name for name, _, _ in partitions]
        if mode in {"filename", "suffix"} and logical_file != file_value:
            identities = [name for name, _, _ in multi_file_partitions(
                output_frame, logical_file, config["multi_file_field"], mode, config["keep_file_field"],
                spec.suffix, excel=kind == "excel", migrate_biff97="_saved_biff97_file" in config,
            )]
        if mode not in {"filename", "suffix"} and (runtime.get("capture_output_dir") or runtime.get("redirect_sinks")):
            folder = path.parent / path.stem if runtime.get("capture_output_dir") else path.parent
            destinations = [folder / PureWindowsPath(name).name for name in identities]
        if kind == "excel":
            _, header = xlsx_output_options(config, selector if config["multi_file_type"].casefold() == "suffix" else None)
            append_map, append_fields = excel_append_map(config)
            write_excel_partitions(
                destinations, partitions, header=header, mode=excel_output_mode(config),
                preserve_format=excel_preserve_format(config), append_map=append_map,
                append_fields=append_fields, expected_suffix=spec.suffix,
            )
        else:
            validate_multi_file_paths(destinations)
            for target, (_, _, rows) in zip(destinations, partitions, strict=True):
                _write_delimited_text(target, rows, config)
        for name, target in zip(identities, destinations, strict=True):
            record_completed_file(runtime, name, logical_base, target)
        return {}
    if kind == "csv":
        _write_delimited_text(path, output_frame, config)
    elif kind == "excel":
        sheet, header = xlsx_output_options(config, selector)
        mode = excel_output_mode(config)
        _, bounds = excel_output_selection(selector)
        append_map, append_fields = excel_append_map(config)
        write_xlsx(path, output_frame, sheet, header=header, mode=mode, cell_range=bounds,
                   preserve_format=excel_preserve_format(config), append_map=append_map,
                   append_fields=append_fields, expected_suffix=f".{spec.subtype}")
    elif kind in {"json", "parquet"}:
        write_structured_file(path, output_frame, kind)
    elif kind == "yxdb":
        from alteryx2python.yxdb_writer import write_yxdb_table

        write_yxdb_table(path, output_frame)
    else:
        raise NotImplementedError(f"Unsupported DbFileOutput FileFormat: {spec.format_id}")
    logical_path, _ = _split_alteryx_file_reference(logical_file, _file_attribute(config, "FileFormat"))
    record_completed_file(runtime, logical_path, logical_base, path)
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="DbFileOutput",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs={},
        status="success",
        config={
            "file": file_value,
            "resolved_path": str(path),
            "selector": selector,
            "file_format": spec.format_id,
            "input_schema": snapshot_schema(output_frame),
        },
    )
    return {}


class DbFileOutputTool(BaseTool):
    tool_type = "DbFileOutput"
    input_anchors = ("Input",)
    output_anchors = ()

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return dbfileoutput_tool(inputs, config, context)
