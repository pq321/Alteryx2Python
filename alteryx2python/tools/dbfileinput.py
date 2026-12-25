from __future__ import annotations

import csv
import math
from pathlib import Path
import re
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import snapshot_schema
from alteryx2python.file_capabilities import option_has_content, resolve_file_capability
from alteryx2python.file_capabilities import split_file_selection as _split_alteryx_file_reference
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.csv_input import input_field_names, read_csv_input, read_csv_text_table
from alteryx2python.tools.flat_ascii import flat_layout_xml, read_flat_ascii
from alteryx2python.tools.table_files import add_input_filename, excel_calendar_format, wildcard_files
from alteryx2python.tools.union import stack_union_rows


def _node_text(node: Any, default: str = "") -> str:
    if isinstance(node, dict):
        if "text" in node:
            return str(node["text"])
        attrs = node.get("attributes")
        if isinstance(attrs, dict) and "value" in attrs:
            return str(attrs["value"])
    if node is None:
        return default
    return str(node)


def _option(config: dict[str, Any], name: str, default: str = "") -> str:
    options = config.get("format_specific_options")
    if not isinstance(options, dict):
        return default
    return _node_text(options.get(name), default)


def _file_attribute(config: dict[str, Any], name: str, default: str = "") -> str:
    attrs = config.get("file_attributes")
    if not isinstance(attrs, dict):
        return default
    value = attrs.get(name, default)
    return str(value) if value is not None else default


def _clean_selector(selector: str | None) -> str | None:
    if selector is None:
        return None
    stripped = selector.strip()
    if len(stripped) >= 2 and (stripped[0], stripped[-1]) in {('`', '`'), ("'", "'"), ('"', '"'), ('[', ']')}:
        return stripped[1:-1]
    return stripped


def _resolve_path(path_value: str, base_dir: str | None) -> Path:
    path = Path(path_value)
    if not path.is_absolute() and path.exists():
        return path.resolve()
    if not path.is_absolute() and base_dir:
        path = Path(base_dir) / path
    return path.resolve()


def _record_limit(config: dict[str, Any]) -> int | None:
    raw = _file_attribute(config, "RecordLimit")
    if not raw:
        return None
    return int(raw)


def _import_line(config: dict[str, Any]) -> int:
    options = config.get("format_specific_options")
    if isinstance(options, dict) and options.get("ImportLine") == {}:
        return 1
    return int(_option(config, "ImportLine", "1") or "1")


def _header_row(config: dict[str, Any]) -> bool:
    options = config.get("format_specific_options")
    if isinstance(options, dict) and "HeaderRow" in options:
        return _node_text(options.get("HeaderRow"), "True").strip().lower() == "true"
    raw = _option(config, "FirstRowData", "False")
    return raw.strip().lower() == "false"


def _delimiter(config: dict[str, Any]) -> str:
    delimiter = _option(config, "Delimeter", ",") or ","
    return "\t" if delimiter == r"\t" else delimiter


def _encoding(config: dict[str, Any]) -> str | None:
    code_page = _option(config, "CodePage", "").strip().lower()
    if code_page in {"", "0", "auto", "automatic"}:
        return None
    iso_page = code_page.removeprefix("cp")
    if len(iso_page) == 5 and iso_page.startswith("2859") and iso_page[-1] in "123456789":
        return f"iso-8859-{iso_page[-1]}"
    if iso_page == "28605":
        return "iso-8859-15"
    return {"65001": "utf-8-sig", "1200": "utf-16",
            "1201": "utf-16-be", "950": "big5", "54936": "gb18030",
            "shift-jis": "cp932", "shift_jis": "cp932"}.get(
                code_page, f"cp{code_page}" if code_page.isdecimal() else code_page)


def csv_input_options(config):
    options = {}
    quotes = _option(config, "IgnoreQuotes", "False").strip().casefold()
    if quotes in {"true", "1"}:
        options["quoting"] = csv.QUOTE_NONE
    elif quotes == "singlequotes":
        options["quotechar"] = "'"
    if _option(config, "IgnoreErrors", "False").strip().casefold() in {"true", "1"}:
        options["on_bad_lines"] = "warn"
    record_break = _option(config, "QuoteRecordBreak").strip().casefold()
    if record_break:
        options["quote_record_break"] = record_break in {"true", "1"}
    return options


def _read_csv(path: Path, config: dict[str, Any], *, text_fields=False) -> pd.DataFrame:
    field_length = _option(config, "FieldLen").strip()
    reader = read_csv_text_table if text_fields or field_length else read_csv_input
    options = {"field_length": int(field_length or 254)} if reader is read_csv_text_table else {}
    return reader(
        path,
        delimiter=_delimiter(config),
        skiprows=max(_import_line(config) - 1, 0),
        nrows=_record_limit(config),
        encoding=_encoding(config),
        header=0 if _header_row(config) else None,
        **csv_input_options(config),
        **options,
    )


def excel_selection_options(selector, options, *, allow_bare=False):
    selector = _clean_selector(selector) or ""
    if selector == "<List of Sheet Names>":
        return {**options, "sheet_list": True}
    bounds = re.fullmatch(r"(.+?)\$\$?([A-Za-z]+)\$?([1-9]\d*):\$?([A-Za-z]+)(?:\$?([1-9]\d*))?", selector)
    if bounds is None:
        if selector and not selector.endswith("$") and not allow_bare:
            return {**options, "defined_name": selector}
        name = selector.removesuffix("$")
        if not name and selector:
            raise ValueError(f"Excel selector requires a worksheet name: {selector!r}")
        return {**options, "sheet_name": name or 0}

    sheet, start_col, start, end_col, end = bounds.groups()
    from openpyxl.utils.cell import column_index_from_string

    if (end is not None and int(start) > int(end)) or column_index_from_string(start_col) > column_index_from_string(end_col):
        raise ValueError(f"Excel selector has a reversed cell range: {selector!r}")
    offset = options.get("skiprows", 0)
    limit = options.get("nrows")
    if end:
        rows = max(0, int(end) - int(start) + 1 - offset - int(options.get("header") is not None))
        limit = rows if limit is None else min(rows, limit)
    return {**options, "sheet_name": _clean_selector(sheet), "usecols": f"{start_col.upper()}:{end_col.upper()}",
            "skiprows": int(start) - 1 + offset, "nrows": limit}


class _ExcelError(str):
    """An Excel error cell, retaining its text value and cell type."""


def _format_excel_mixed_value(value: Any) -> Any:
    from datetime import date, datetime, time

    if value is None or pd.isna(value):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (pd.Timestamp, datetime)):
        if value.hour == 0 and value.minute == 0 and value.second == 0 and value.microsecond == 0:
            return value.date().isoformat()
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.isoformat()
    if (isinstance(value, float) and value.is_integer()
            and (value != 0 or math.copysign(1, value) > 0)):
        return str(int(value))
    return str(value)


def _normalize_excel_mixed_columns(frame: pd.DataFrame) -> pd.DataFrame:
    """Promote heterogeneous text or temporal columns using readable scalar values."""
    from datetime import date, time

    temporal_types = (date, time)
    for col_idx in range(frame.shape[1]):
        series = frame.iloc[:, col_idx]
        if series.dtype != object:
            continue
        if pd.api.types.infer_dtype(series, skipna=True) in {
            "integer", "floating", "mixed-integer-float", "decimal", "complex", "boolean",
            "string", "bytes", "datetime", "datetime64", "date", "time", "timedelta", "timedelta64", "empty",
        }:
            continue
        families = set()
        for item in series:
            if item is None or isinstance(item, _ExcelError) or pd.isna(item):
                continue
            if isinstance(item, temporal_types):
                families.add("temporal")
            elif isinstance(item, str):
                families.add("text")
            else:
                families.add("scalar")
            if len(families) > 1:
                frame.isetitem(col_idx, pd.Series(
                    [_format_excel_mixed_value(value) for value in series], index=frame.index, dtype=object,
                ))
                break
    return frame


def _ooxml_batches(parser, stream, items):
    from xml.parsers.expat import ExpatError

    try:
        while chunk := stream.read(128 * 1024):
            parser.Parse(chunk, False)
            yield from items
            items.clear()
        parser.Parse(b"", True)
        yield from items
    except ExpatError as exc:
        raise ValueError(f"Invalid XML in {stream.name}: {exc}") from exc


def _ooxml_shared_strings(archive, member, *, unescape=False):
    from xml.parsers.expat import ParserCreate

    parser = ParserCreate(namespace_separator="}")
    parser.buffer_text = True
    entries = []
    parts = []
    text_tag = phonetic_tag = string_tag = ""
    in_phonetic = False

    def start(tag, attrs):
        nonlocal in_phonetic
        if tag == text_tag and not in_phonetic:
            parser.CharacterDataHandler = parts.append
        elif tag == phonetic_tag:
            in_phonetic = True

    def end(tag):
        nonlocal in_phonetic
        if tag == text_tag:
            parser.CharacterDataHandler = None
        elif tag == phonetic_tag:
            in_phonetic = False
        elif tag == string_tag:
            value = "".join(parts)
            entries.append(value.replace("x005F_", "") if unescape else value)
            parts.clear()

    def root(tag, attrs):
        nonlocal text_tag, phonetic_tag, string_tag
        prefix = tag[:tag.rfind("}") + 1]
        text_tag, phonetic_tag, string_tag = prefix + "t", prefix + "rPh", prefix + "si"
        parser.StartElementHandler = start

    parser.StartElementHandler = root
    parser.EndElementHandler = end
    with archive.open(member) as stream:
        return list(_ooxml_batches(parser, stream, entries))


def _iter_ooxml_cells(archive, member, *, first_row=1, last_row=None, start=0, stop=None,
                      formulas=False):
    """Yield physical rows and populated cells without relying on worksheet dimensions."""
    from xml.parsers.expat import ParserCreate

    from openpyxl.utils.cell import column_index_from_string

    parser = ParserCreate(namespace_separator="}")
    parser.buffer_text = True
    rows = []
    columns = {}
    row_index = 0
    col_index = -1
    last_value_col = -1
    row = None
    cell_type = style = value = formula = None
    selected = in_inline = in_phonetic = False
    text = []
    append_text = text.append
    row_tag = cell_tag = value_tag = formula_tag = inline_tag = text_tag = phonetic_tag = ""

    def start_tag(tag, attrs):
        nonlocal row_index, col_index, last_value_col, row, cell_type, style, value, formula
        nonlocal selected, in_inline, in_phonetic
        if tag == cell_tag:
            if row is None:
                return
            ref = attrs.get("r")
            if ref:
                letters = ref.rstrip("0123456789")
                col_index = columns.get(letters)
                if col_index is None:
                    col_index = column_index_from_string(letters) - 1
                    columns[letters] = col_index
            else:
                col_index = (last_value_col if formulas else col_index) + 1
            selected = col_index >= start and (stop is None or col_index < stop)
            if selected:
                cell_type = attrs.get("t", "n")
                style = attrs.get("s")
                value = formula = None
        elif tag == row_tag:
            number = attrs.get("r")
            if number is None or (formulas and not number.isdigit()):
                row_index += 1
            else:
                try:
                    row_index = int(number)
                except ValueError:
                    # The input reader accepts integral row numbers from older producers.
                    parsed = float(number)
                    if not parsed.is_integer():
                        raise ValueError(f"{number} is not a valid row number") from None
                    row_index = int(parsed)
            col_index = -1
            last_value_col = -1
            if row_index >= first_row and (last_row is None or row_index <= last_row):
                row = []
            elif last_row is not None and row_index > last_row and not rows:
                rows.append((row_index, []))
        elif selected:
            if (tag == value_tag and cell_type != "inlineStr") or (tag == formula_tag and formulas):
                text.clear()
                parser.CharacterDataHandler = append_text
            elif tag == inline_tag:
                in_inline = True
                text.clear()
            elif in_inline:
                if tag == text_tag and not in_phonetic:
                    parser.CharacterDataHandler = append_text
                elif tag == phonetic_tag:
                    in_phonetic = True

    def end_tag(tag):
        nonlocal row, last_value_col, selected, in_inline, in_phonetic, value, formula
        if tag == cell_tag:
            if selected:
                if value is not None or formula is not None:
                    row.append((col_index, cell_type, style, value, formula))
                    if formulas and col_index > last_value_col:
                        last_value_col = col_index
                selected = False
        elif tag == row_tag:
            if row is not None:
                rows.append((row_index, row))
                row = None
        elif selected:
            if tag == value_tag and cell_type != "inlineStr":
                parser.CharacterDataHandler = None
                if text:
                    value = "".join(text)
            elif tag == formula_tag and formulas:
                parser.CharacterDataHandler = None
                formula = "".join(text)
            elif tag == inline_tag:
                in_inline = False
                if cell_type == "inlineStr":
                    value = "".join(text)
            elif in_inline:
                if tag == text_tag:
                    parser.CharacterDataHandler = None
                elif tag == phonetic_tag:
                    in_phonetic = False

    def root(tag, attrs):
        nonlocal row_tag, cell_tag, value_tag, formula_tag, inline_tag, text_tag, phonetic_tag
        prefix = tag[:tag.rfind("}") + 1]
        row_tag, cell_tag, value_tag, formula_tag, inline_tag, text_tag, phonetic_tag = (
            prefix + name for name in ("row", "c", "v", "f", "is", "t", "rPh")
        )
        parser.StartElementHandler = start_tag

    parser.StartElementHandler = root
    parser.EndElementHandler = end_tag
    with archive.open(member) as stream:
        for number, cells in _ooxml_batches(parser, stream, rows):
            yield number, cells
            if last_row is not None and number >= last_row:
                break


def resolve_worksheet(path, requested, names, allow_single=False):
    """Resolve Excel's case-insensitive names without guessing between worksheets."""
    import warnings

    if isinstance(requested, int):
        if 0 <= requested < len(names):
            return names[requested]
    elif requested in names:
        return requested
    else:
        matches = [name for name in names if name.casefold() == requested.casefold()]
        if len(matches) == 1 or (allow_single and len(names) == 1):
            actual = (matches or names)[0]
            reason = "case difference" if matches else "only worksheet, allow_single_sheet_fallback enabled"
            warnings.warn(f"Excel input {path}: requested {requested!r}, using {actual!r} ({reason})",
                          RuntimeWarning, stacklevel=2)
            return actual
    raise ValueError(f"Worksheet named {requested!r} not found in {path}. Available sheets: {list(names)!r}")


def _read_ooxml_rows(path, sheet_name, header, skiprows, start, stop, limit, allow_single=False):
    from datetime import datetime, time
    from warnings import warn

    from openpyxl.reader.excel import ExcelReader, SHARED_STRINGS
    from openpyxl.styles.numbers import BUILTIN_FORMATS, BUILTIN_FORMATS_MAX_SIZE
    from openpyxl.styles.stylesheet import apply_stylesheet
    from openpyxl.utils.datetime import MAC_EPOCH, from_excel, from_ISO8601

    with Path(path).open("rb") as stream:
        reader = ExcelReader(stream, read_only=True, data_only=True, keep_links=False, keep_vba=False)
        with reader.archive as archive:
            reader.read_manifest()
            reader.read_workbook()
            members = set(reader.valid_files)
            worksheets = {
                sheet.name: rel.target for sheet, rel in reader.parser.find_sheets()
                if rel.target in members and "chartsheet" not in rel.Type
            }
            member = worksheets[resolve_worksheet(path, sheet_name, list(worksheets), allow_single)]
            workbook = reader.wb
            apply_stylesheet(archive, workbook)
            epoch = workbook.epoch
            dates = {str(style_id) for style_id in workbook._date_formats}
            elapsed = {str(style_id) for style_id in workbook._timedelta_formats}
            calendar = set()
            if epoch == MAC_EPOCH:
                for style_id, cell_style in enumerate(workbook._cell_styles):
                    fmt_id = cell_style.numFmtId
                    code = (BUILTIN_FORMATS.get(fmt_id, "") if fmt_id < BUILTIN_FORMATS_MAX_SIZE
                            else workbook._number_formats[fmt_id - BUILTIN_FORMATS_MAX_SIZE])
                    if excel_calendar_format(code):
                        calendar.add(str(style_id))
            shared_part = reader.package.find(SHARED_STRINGS)
            shared = _ooxml_shared_strings(archive, shared_part.PartName[1:], unescape=True) if shared_part else []
            rows = []
            error_columns = set()
            width = (stop - start) if stop is not None else 0
            pending = 0
            row_limit = None if limit is None else limit + int(header == 0)
            if row_limit is not None and row_limit < 0:
                raise ValueError("Excel row limit must be nonnegative")
            next_row = skiprows + 1
            last_row = None if row_limit is None else skiprows + row_limit
            physical_rows = _iter_ooxml_cells(
                archive, member, first_row=next_row, last_row=last_row, start=start, stop=stop,
            ) if row_limit != 0 else ()
            for number, cells in physical_rows:
                if number < next_row:
                    continue
                gap = number - next_row
                if last_row is not None:
                    gap = min(gap, last_row - next_row + 1)
                if gap and header == 0 and not rows and not pending:
                    rows.append([])
                    gap -= 1
                pending += gap
                if last_row is not None and number > last_row:
                    break
                next_row = number + 1
                values = []
                for index, kind, style, value, _ in cells:
                    index -= start
                    style = style or "0"
                    if len(style) > 1 and (style[0] == "0" or style != style.strip()):
                        style = str(int(style))
                    if kind == "n":
                        value = (float(value) if value == "-0" or "." in value or "e" in value or "E" in value
                                 else int(value))
                        if style in dates:
                            try:
                                value = from_excel(value, epoch, timedelta=style in elapsed)
                            except (OverflowError, ValueError):
                                warn(f"Cell at row {number}, column {index + start + 1} has an invalid date serial.",
                                     stacklevel=2)
                                value, kind = "#VALUE!", "e"
                    elif kind == "s":
                        value = shared[int(value)]
                    elif kind == "b":
                        value = bool(int(value))
                    elif kind == "d":
                        value = from_ISO8601(value)
                    if kind == "e":
                        value = _ExcelError(value)
                        error_columns.add(index)
                    elif calendar and style in calendar and isinstance(value, time):
                        # A calendar-formatted serial zero belongs to the first day of the 1904 epoch.
                        value = datetime.combine(MAC_EPOCH.date(), value)
                    if value is not None:
                        if index < len(values):
                            values[index] = value
                        else:
                            if index > len(values):
                                values.extend([None] * (index - len(values)))
                            values.append(value)
                width = max(width, len(values))
                if values or (header == 0 and not rows and not pending):
                    rows.extend([] for _ in range(pending))
                    rows.append(values)
                    pending = 0
                else:
                    pending += 1
    labels = rows.pop(0) if header == 0 and rows else []
    if stop is not None and limit is not None:
        rows.extend([] for _ in range(limit - len(rows)))
    columns = fill_excel_blank_headers(range(width), labels) if header == 0 else range(width)
    frame = pd.DataFrame(
        [row if len(row) == width else row + [None] * (width - len(row)) for row in rows],
        columns=columns, dtype=object,
    )
    return frame, error_columns


def excel_input_payload(path):
    """Identify supported workbook bytes independently of the filename."""
    from zipfile import BadZipFile, ZipFile

    path = Path(path)
    try:
        with path.open("rb") as stream:
            signature = stream.read(8)
            if signature == bytes.fromhex("D0CF11E0A1B11AE1") or signature[:4] in {
                bytes.fromhex("09000400"), bytes.fromhex("09020600"), bytes.fromhex("09040600"),
            }:
                return "biff"
            if signature.startswith(b"PK"):
                stream.seek(0)
                with ZipFile(stream) as archive:
                    members = set(archive.namelist())
                    if "xl/workbook.xml" in members:
                        if "[Content_Types].xml" not in members:
                            raise ValueError(f"Damaged Excel workbook: {path}")
                        return "ooxml"
    except BadZipFile as exc:
        raise ValueError(f"Damaged Excel workbook: {path}") from exc
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Excel input file does not exist: {path}") from exc
    except OSError as exc:
        raise OSError(f"Cannot access Excel input file {path}: {exc}") from exc
    raise ValueError(f"Invalid Excel workbook payload: {path}")


def read_excel_data(path, *, sheet_name=0, header=0, skiprows=0, usecols=None, defined_name=None,
                    sheet_list=False, allow_legacy_xls=False, allow_single_sheet_fallback=False, **options):
    payload = excel_input_payload(path)
    excel_engine = "openpyxl"
    if payload == "biff":
        from importlib.util import find_spec

        if not allow_legacy_xls:
            raise NotImplementedError(f"BIFF Excel input requires conversion to .xlsx or explicit allow_legacy_xls opt-in: {path}")
        if find_spec("xlrd") is None:
            raise NotImplementedError("BIFF97 .xls input requires the optional xlrd dependency")
        excel_engine = "xlrd"
    if defined_name is not None or sheet_list:
        try:
            workbook = pd.ExcelFile(path, engine=excel_engine)
        except ImportError as exc:
            raise NotImplementedError("Excel input requires pandas optional Excel engine support") from exc
        with workbook:
            if sheet_list:
                return pd.DataFrame({"Sheet Names": workbook.sheet_names})
            if excel_engine == "xlrd":
                raise NotImplementedError("BIFF97 .xls named range input is not supported")
            definition = workbook.book.defined_names.get(defined_name)
            if definition is None:
                raise ValueError(f"Excel named range does not exist: {defined_name!r} in {path}. "
                                 f"Available names: {list(workbook.book.defined_names)!r}. Sheets: {workbook.sheet_names!r}")
            destinations = list(definition.destinations)
            if len(destinations) != 1:
                raise NotImplementedError("Excel named range must identify one cell range")
            sheet, bounds = destinations[0]
            if ":" not in bounds:
                bounds = f"{bounds}:{bounds}"
            selection = excel_selection_options(
                sheet + "$$" + bounds.lstrip("$"),
                {"header": header, "skiprows": skiprows, **options},
            )
        return read_excel_data(path, **selection)

    start, stop = 0, None
    if usecols is not None:
        from openpyxl.utils.cell import column_index_from_string

        first, last = usecols.split(':', 1)
        start = column_index_from_string(first) - 1
        stop = column_index_from_string(last)
    try:
        if (payload == "ooxml" and header in {0, None}
                and isinstance(sheet_name, (int, str)) and isinstance(skiprows, int)
                and options.keys() <= {"nrows", "dtype"} and options.get("dtype", object) is object):
            frame, error_columns = _read_ooxml_rows(path, sheet_name, header, skiprows, start, stop,
                                                     options.get("nrows"), allow_single_sheet_fallback)
            frame = _normalize_excel_mixed_columns(frame)
            if "dtype" in options:
                return frame
            inferred = frame.infer_objects()
            for index in error_columns:
                # A pandas string column would turn an Excel error into ordinary text.
                inferred.isetitem(index, frame.iloc[:, index])
            return inferred
        if payload == "ooxml":
            try:
                import python_calamine  # noqa: F401
                excel_engine = "calamine"
            except ImportError:
                excel_engine = "openpyxl"
        with pd.ExcelFile(path, engine=excel_engine) as workbook:
            sheet_name = resolve_worksheet(path, sheet_name, workbook.sheet_names, allow_single_sheet_fallback)
            # Keep text cells as text even if their values look numeric or like pandas NA tokens.
            parse_options = {"dtype": object, "keep_default_na": False, "na_values": [""], **options}
            if header == 0:
                raw_options = {**parse_options}
                raw_options.pop("na_values", None)
                if raw_options.get("nrows") is not None:
                    raw_options["nrows"] = int(raw_options["nrows"]) + 1
                raw = workbook.parse(sheet_name, header=None, skiprows=skiprows, **raw_options)
                if raw.empty:
                    labels = []
                    frame = pd.DataFrame()
                else:
                    labels = raw.iloc[0].tolist()
                    frame = raw.iloc[1:].reset_index(drop=True)
                    for col in frame.columns:
                        series = frame[col]
                        blank = series == ""
                        if blank.any():
                            frame.loc[blank, col] = None
            else:
                frame = workbook.parse(sheet_name, header=header, skiprows=skiprows, **parse_options)
    except ImportError as exc:
        raise NotImplementedError("Excel input requires pandas optional Excel engine support") from exc

    if stop is not None:
        # A selected range can include cells beyond the last defined worksheet column.
        frame.columns = range(len(frame.columns))
        frame = frame.reindex(columns=range(start, stop))
        if options.get("nrows") is not None:
            frame = frame.reindex(range(options["nrows"]))
    if header == 0:
        frame.columns = fill_excel_blank_headers(frame.columns, labels, start)
    frame = _normalize_excel_mixed_columns(frame)
    return frame.infer_objects() if "dtype" not in options else frame


def fill_excel_blank_headers(columns, labels, start=0):
    width = len(columns)
    headers = list(labels[start:start + width])
    headers.extend([None] * (width - len(headers)))
    return input_field_names(headers, "F")


def read_excel_selection(path, selector, *, allow_bare=False, **options):
    return read_excel_data(path, **excel_selection_options(selector, options, allow_bare=allow_bare))


def read_excel_table(path, *, header=0, sheet_list=False, **options):
    frame = read_excel_data(path, header=header, sheet_list=sheet_list, **options)
    if header is None and not sheet_list:
        frame.columns = [f"F{index}" for index in range(1, len(frame.columns) + 1)]
    return frame


def _read_excel(path: Path, selector: str | None, config: dict[str, Any], *, allow_legacy_xls=False,
                allow_single_sheet_fallback=False) -> pd.DataFrame:
    options = excel_selection_options(selector, {
        "skiprows": max(_import_line(config) - 1, 0),
        "nrows": _record_limit(config),
        "header": 0 if _header_row(config) else None,
    })
    return read_excel_table(path, allow_legacy_xls=allow_legacy_xls,
                            allow_single_sheet_fallback=allow_single_sheet_fallback, **options)


def flat_input_options(config, spec):
    layout = spec.options.get("FlatFileXML")
    return {"layout_xml": flat_layout_xml(layout) if option_has_content(layout) else "", "encoding": _encoding(config),
            "skiprows": max(_import_line(config) - 1, 0), "nrows": _record_limit(config)}


def input_file_options(config):
    name = _file_attribute(config, "OutputFileName", "None").strip().casefold()
    modes = {
        "": "none", "none": "none", "filename": "stem", "fullpath": "path",
        "filenamewithextension": "name",
        "path": "path", "filenameonly": "stem", "filenamewithoutextension": "stem",
    }
    if name not in modes:
        raise ValueError(f"Unsupported OutputFileName setting: {name}")
    recursive = _file_attribute(config, "SearchSubDirs", "False").lower() in {"true", "1"}
    return modes[name], recursive


def read_input_files(path, reader, *, name_mode="none", recursive=False, directory_order=False,
                     matched_files=None, mount_root=None, **read_options):
    files = wildcard_files(path, recursive, directory_order=directory_order, base=mount_root)
    frames = [
        add_input_filename(reader(file, **read_options), file, name_mode)
        for file in files
    ]
    if matched_files is not None:
        matched_files.extend(files)
    if len(frames) == 1:
        return frames[0]
    columns = list(dict.fromkeys(column for frame in frames for column in frame.columns))
    return stack_union_rows(frames, columns)


def _read_input_file(path, spec, config, *, text_fields=False, layout_base_dir=None, allow_single_sheet_fallback=False):
    from alteryx2python.tools.table_files import read_structured_file

    kind, selector = spec.format_name, spec.selector
    if kind == "yxdb":
        from alteryx2python.yxdb_amp import is_amp_yxdb, read_amp_yxdb
        from alteryx2python.yxdb_file import read_yxdb_records

        if selector:
            raise NotImplementedError("YXDB input does not support a sheet or range selector")
        limit = _record_limit(config)
        if is_amp_yxdb(path):
            schema, rows = read_amp_yxdb(path)
            rows = rows[:limit]
        else:
            schema, rows = read_yxdb_records(path, limit=limit)
        output = pd.DataFrame(rows, columns=[field["name"] for field in schema], dtype=object)
        output.attrs["alteryx_schema"] = schema
        return output
    if kind == "csv":
        return _read_csv(path, config, text_fields=text_fields)
    if kind == "excel":
        return _read_excel(path, selector, config, allow_legacy_xls=spec.subtype == "xls97",
                           allow_single_sheet_fallback=allow_single_sheet_fallback)
    if kind == "flat":
        return read_flat_ascii(path, layout_base_dir=layout_base_dir, **flat_input_options(config, spec))
    if kind == "xml":
        from alteryx2python.generator.native_io import read_xml_table

        return read_xml_table(path, _record_limit(config), element=_option(config, "XmlElement"),
                              parse_root=_option(config, "ParseRoot").casefold() == "true",
                              child_values=_option(config, "ChildValues", "True").casefold() == "true",
                              outer=_option(config, "OuterXML").casefold() == "true")
    if kind in {"json", "parquet"}:
        return read_structured_file(path, kind, _record_limit(config))
    raise NotImplementedError(f"Unsupported DbFileInput FileFormat: {spec.format_id}")


def dbfileinput_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
    *, allow_legacy_xls: bool = False,
) -> dict[str, pd.DataFrame]:
    if inputs:
        raise ValueError("DbFileInput does not accept input anchors")
    from alteryx2python.file_capabilities import restore_biff97_input

    runtime = context.runtime_config or {}
    legacy = allow_legacy_xls or runtime.get("allow_legacy_xls")
    if legacy:
        config = restore_biff97_input(config)
    file_value = str(config.get("file", ""))
    if not file_value:
        raise ValueError("DbFileInput config requires file")

    raw_path, selector = _split_alteryx_file_reference(file_value, _file_attribute(config, "FileFormat"))
    input_dir = runtime.get("input_dir")
    path = (Path(input_dir) / raw_path).resolve() if input_dir else _resolve_path(raw_path, config.get("base_dir"))
    if binding := runtime.get("input_node_paths", {}).get(config.get("node_id")):
        path = Path(binding)
    elif aliases := runtime.get("input_path_aliases"):
        path = Path(aliases.get(str(path), path))
    reference = str(path) + (f"|||{selector}" if selector else "")
    spec = resolve_file_capability("DbFileInput", config, file=reference,
                                  allow_legacy_xls=True if legacy else None)
    if not spec.supported:
        raise NotImplementedError(spec.reason_detail)

    name_mode, recursive = input_file_options(config)
    if "_saved_biff97_file" in config and not any(char in path.name for char in "*?") and not path.exists():
        raise FileNotFoundError(f"Excel conversion replacement is missing: {path} (saved source: {config['_saved_biff97_file']})")
    output = read_input_files(
        path, _read_input_file, name_mode=name_mode, recursive=recursive,
        spec=spec, config=config,
        allow_single_sheet_fallback=runtime.get("semantics") == "modern" and not config.get("generated_from_output"),
        text_fields=any(char in path.name for char in "*?"),
        layout_base_dir=input_dir or config.get("base_dir") or ".",
    )

    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="DbFileInput",
        source_tool_id=config.get("source_tool_id"),
        inputs={},
        outputs=outputs,
        status="success",
        config={
            "node_id": config.get("node_id"),
            "source_tool_id": config.get("source_tool_id"),
            "file": file_value,
            "resolved_path": str(path),
            "file_format": spec.format_id,
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class DbFileInputTool(BaseTool):
    tool_type = "DbFileInput"
    input_anchors = ()
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return dbfileinput_tool(inputs, config, context)
