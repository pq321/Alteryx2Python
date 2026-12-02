from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool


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


def _split_alteryx_file_reference(file_value: str) -> tuple[str, str | None]:
    if "|||" not in file_value:
        return file_value, None
    path, selector = file_value.split("|||", 1)
    return path, selector.strip()


def _resolve_path(path_value: str, base_dir: str | None) -> Path:
    path_value = _expand_alteryx_path_tokens(path_value)
    path = Path(path_value)
    if not path.is_absolute() and base_dir:
        path = Path(base_dir) / path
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
    if isinstance(value, float) and value == int(value) and abs(value) < 1e15:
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
        if header:
            stream.write(delimiter.join(csv_field(str(column)) for column in frame.columns) + line_ending)
        if not header and len(frame.columns) == 1 and quote_mode not in {"true", "never"}:
            values = (format_value(value, frame.columns[0]) or "" for value in frame.iloc[:, 0])
            stream.write(line_ending.join(values) + line_ending)
            return
        for row in frame.itertuples(index=False, name=None):
            fields = (csv_field(format_value(value, column)) for column, value in zip(frame.columns, row))
            stream.write(delimiter.join(fields) + line_ending)


def write_delimited_frame(path, output_frame, header, delimiter, line_ending, encoding, quote_mode="false"):
    write_delimited_table(path, output_frame, header=header, delimiter=delimiter,
                          line_ending=line_ending, encoding=encoding, quote_mode=quote_mode)


def _write_delimited_text(path: Path, output_frame: pd.DataFrame, config: dict[str, Any]) -> None:
    write_delimited_frame(path, output_frame, *delimited_output_options(config))


def write_xlsx(path, frame, sheet="Sheet1", *, header=True, replace_sheet=False, sheet_index=None,
               mode=None, cell_range=None, initial_workbook=None, preserve_format=True,
               native_integer_style=False):
    from tempfile import TemporaryDirectory
    from zipfile import ZipFile

    from openpyxl import Workbook, load_workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.utils.cell import range_boundaries
    from openpyxl.utils.dataframe import dataframe_to_rows

    from datetime import date, datetime, time

    ensure_output_directory(path.parent)
    temporal_types = (pd.Timestamp, datetime, date, time)
    cleaned_cols = []
    for idx in range(frame.shape[1]):
        series = frame.iloc[:, idx]
        if series.dtype == object:
            has_temporal = False
            has_other = False
            for item in series:
                if item is None or (isinstance(item, float) and pd.isna(item)) or item is pd.NA or item is pd.NaT:
                    continue
                if isinstance(item, temporal_types):
                    has_temporal = True
                else:
                    has_other = True
                if has_temporal and has_other:
                    break
            if has_temporal and has_other:
                def _mixed_text(v):
                    if v is None or (isinstance(v, float) and pd.isna(v)) or v is pd.NA or v is pd.NaT:
                        return None
                    if isinstance(v, (pd.Timestamp, datetime)):
                        if v.hour == 0 and v.minute == 0 and v.second == 0 and v.microsecond == 0:
                            return v.date().isoformat()
                        return v.isoformat(sep=" ", timespec="seconds")
                    if isinstance(v, date):
                        return v.isoformat()
                    if isinstance(v, time):
                        return v.isoformat(timespec="seconds")
                    if isinstance(v, float) and v.is_integer():
                        return str(int(v))
                    return v.replace("\r\n", "\n") if isinstance(v, str) else str(v)

                cleaned_cols.append(series.map(_mixed_text))
            else:
                cleaned_cols.append(series.map(lambda value: value.replace("\r\n", "\n") if isinstance(value, str) else value))
        elif pd.api.types.is_string_dtype(series.dtype):
            cleaned_cols.append(series.map(lambda value: value.replace("\r\n", "\n") if isinstance(value, str) else value))
        else:
            cleaned_cols.append(series)
    frame = pd.concat(cleaned_cols, axis=1) if cleaned_cols else frame.copy()
    frame.columns = list(frame.columns)
    mode = mode or ("overwrite_sheet" if replace_sheet else "replace_file")
    template = (path if path.is_file() else initial_workbook) if mode != "replace_file" else None
    macro_enabled = path.suffix.lower() == ".xlsm"
    keep_vba = False
    if template is not None and macro_enabled:
        with ZipFile(template) as archive:
            keep_vba = "xl/vbaProject.bin" in archive.namelist()
    use_write_only = template is None and not cell_range and len(frame) >= 5000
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
                page.append(list(frame.columns))
            col_lists = [
                frame.iloc[:, idx].astype(object).where(frame.iloc[:, idx].notna(), None).tolist()
                for idx in range(frame.shape[1])
            ]
            if col_lists:
                if native_integer_style:
                    for row in zip(*col_lists):
                        styled = []
                        for value in row:
                            if type(value) is int:
                                cell = WriteOnlyCell(page, value=value)
                                cell.number_format = "0"
                                styled.append(cell)
                            else:
                                styled.append(value)
                        page.append(styled)
                else:
                    for row in zip(*col_lists):
                        page.append(row)
        else:
            existing = sheet in book.sheetnames
            if mode == "create" and existing:
                raise ValueError(f"Worksheet already exists: {sheet}")
            if existing and mode == "overwrite_sheet" and not cell_range:
                position = book.sheetnames.index(sheet)
                code_name = book[sheet].sheet_properties.codeName
                book.remove(book[sheet])
                page = book.create_sheet(sheet, position)
                page.sheet_properties.codeName = code_name
            else:
                page = book[sheet] if existing else book.create_sheet(sheet)
            start_col, start_row = 1, 1
            if cell_range:
                start_col, start_row, end_col, end_row = range_boundaries(cell_range)
                if frame.shape[1] > end_col - start_col + 1 or len(frame) + int(header) > end_row - start_row + 1:
                    raise ValueError(f"Output does not fit Excel range {cell_range}")
                for cells in page.iter_rows(min_row=start_row, max_row=end_row, min_col=start_col, max_col=end_col):
                    for cell in cells:
                        cell.value = None
                        if not preserve_format:
                            cell._style = None
            elif mode == "append" and existing:
                last_row = max((row for row, cells in enumerate(page.values, 1)
                                if any(value is not None for value in cells)), default=0)
                if last_row:
                    start_row = last_row + 1
                    header = False
            if sheet_index is not None and mode == "overwrite_sheet":
                current = book.sheetnames.index(sheet)
                book.move_sheet(sheet, offset=min(sheet_index, len(book.sheetnames) - 1) - current)
            values = frame.astype(object).where(frame.notna(), None)
            for row_index, row in enumerate(dataframe_to_rows(values, index=False, header=header), start_row):
                for col_index, value in enumerate(row, start_col):
                    cell = page.cell(row_index, col_index, value)
                    if native_integer_style and type(value) is int and cell.number_format == "General":
                        cell.number_format = "0"
        with TemporaryDirectory(dir=path.parent) as temporary:
            scratch = path.__class__(temporary) / path.name
            book.save(scratch)
            if macro_enabled and not keep_vba:
                converted = scratch.with_name("enabled.xlsm")
                with ZipFile(scratch) as original, ZipFile(converted, "w") as archive:
                    for member in original.infolist():
                        content = original.read(member)
                        if member.filename == "[Content_Types].xml":
                            content = content.replace(
                                b"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
                                b"application/vnd.ms-excel.sheet.macroEnabled.main+xml",
                            )
                        archive.writestr(member, content)
                scratch = converted
            scratch.replace(path)
    finally:
        book.close()
        if keep_vba:
            book.vba_archive.close()


def excel_output_mode(config):
    value = _format_option(config, "OutputOption", "").strip().lower()
    modes = {"": "replace_file", "removefile": "replace_file", "overwritefile": "replace_file",
             "overwrite": "overwrite_sheet", "overwritesheet": "overwrite_sheet", "append": "append",
             "create": "create", "createsheet": "create"}
    if value not in modes:
        raise NotImplementedError(f"Unsupported Excel output mode: {value}")
    return modes[value]


def excel_output_selection(selector):
    import re

    text = (selector or "Sheet1").strip("'\x60")
    match = re.fullmatch(r"(.+?)\$\$?([A-Za-z]+\$?[1-9]\d*:\$?[A-Za-z]+\$?[1-9]\d*)", text)
    return (match[1], match[2]) if match else (text.removesuffix("$"), None)


def suppress_blank_output(config):
    return _format_option(config, "SuppressBlankFile", "False").strip().lower() in {"true", "1"}


def excel_preserve_format(config):
    return _format_option(config, "PreserveFormat", "False").strip().lower() in {"true", "1"}


def xlsx_output_options(config, selector):
    sheet, _ = excel_output_selection(selector)
    if not sheet or any(character in sheet for character in ":\\/?*[]") or len(sheet) > 31:
        raise NotImplementedError("Excel output requires a single worksheet name")
    options = config.get("format_specific_options") or {}
    excel_output_mode(config)
    defaults = {
        "PreserveFormat": {"", "false", "0", "true", "1"},
        "UNCLocal": {"", "false", "0"},
        "SuppressBlankFile": {"", "false", "0"},
    }
    ignored_metadata = {"OutputOption", "HeaderRow", "SkipFieldNames", "SuppressBlankFile", "MipSensitivity", "MipTenantId"}
    unsupported = [
        option for option in options.keys() - ignored_metadata
        if _format_option(config, option).strip().lower() not in defaults.get(option, ())
    ]
    if unsupported:
        raise NotImplementedError("Unsupported Excel output options: " + ", ".join(sorted(unsupported)))
    header = _format_option(config, "HeaderRow", "True").lower() == "true"
    skip = _format_option(config, "SkipFieldNames", "False").strip().lower()
    if skip not in {"", "false", "0", "true", "1"}:
        raise ValueError(f"Invalid Excel SkipFieldNames setting: {skip!r}")
    return sheet, header and skip not in {"true", "1"}


def dbfileoutput_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("DbFileOutput tool requires an Input anchor")
    input_frame = inputs["Input"]
    file_value = str(config.get("file", ""))
    if not file_value:
        raise ValueError("DbFileOutput config requires file")
    raw_path, selector = _split_alteryx_file_reference(file_value)
    runtime = context.runtime_config or {}
    base = runtime.get('input_dir') if runtime.get('use_workflow_output_paths') else None
    path = _resolve_path(raw_path, base or config.get("base_dir"))
    file_format = _file_attribute(config, "FileFormat")
    max_records = _max_records(config)
    output_frame = input_frame.head(max_records) if max_records is not None else input_frame
    from alteryx2python.tools.table_files import EXCEL_SUFFIXES, table_format, write_structured_file

    kind = table_format(file_format, path.suffix)
    if output_frame.empty and suppress_blank_output(config):
        return {}
    if kind == "csv":
        _write_delimited_text(path, output_frame, config)
    elif kind == "excel" and path.suffix.lower() in EXCEL_SUFFIXES:
        sheet, header = xlsx_output_options(config, selector)
        mode = excel_output_mode(config)
        _, bounds = excel_output_selection(selector)
        write_xlsx(path, output_frame, sheet, header=header, mode=mode, cell_range=bounds,
                   preserve_format=excel_preserve_format(config))
    elif kind in {"json", "parquet"}:
        write_structured_file(path, output_frame, kind)
    else:
        raise NotImplementedError(f"Unsupported DbFileOutput FileFormat: {file_format or path.suffix}")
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
            "file_format": file_format,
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
