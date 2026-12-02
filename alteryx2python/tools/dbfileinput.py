from __future__ import annotations

import math
from pathlib import Path
import re
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.csv_input import input_field_names, read_delimited_file
from alteryx2python.tools.table_files import excel_calendar_format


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


def _split_alteryx_file_reference(file_value: str) -> tuple[str, str | None]:
    if "|||" not in file_value:
        return file_value, None
    path, selector = file_value.split("|||", 1)
    return path, selector.strip()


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
    raw = _option(config, "ImportLine", "1")
    return int(raw or "1")


def _header_row(config: dict[str, Any]) -> bool:
    options = config.get("format_specific_options")
    if isinstance(options, dict) and "HeaderRow" in options:
        return str(_node_text(options.get("HeaderRow"), "True")).lower() == "true"
    raw = _option(config, "FirstRowData", "False")
    return str(raw).lower() == "false"


def _delimiter(config: dict[str, Any]) -> str:
    delimiter = _option(config, "Delimeter", ",") or ","
    return "\t" if delimiter == r"\t" else delimiter


def _encoding(config: dict[str, Any]) -> str | None:
    code_page = _option(config, "CodePage", "").strip().lower()
    if code_page in {"", "0", "auto", "automatic"}:
        return None
    return {"28591": "iso-8859-1", "65001": "utf-8-sig", "1200": "utf-16",
            "1201": "utf-16-be", "950": "big5", "54936": "gb18030",
            "shift-jis": "cp932", "shift_jis": "cp932"}.get(
                code_page, f"cp{code_page}" if code_page.isdecimal() else code_page)


def _read_csv(path: Path, config: dict[str, Any], *, text_fields=False) -> pd.DataFrame:
    options = {"dtype": str} if text_fields else {}
    if not _header_row(config):
        frame = read_delimited_file(
            path,
            delimiter=_delimiter(config),
            skiprows=max(_import_line(config) - 1, 0),
            nrows=_record_limit(config),
            encoding=_encoding(config),
            header=None,
            **options,
        )
        frame.columns = [f"F{index}" for index in range(1, len(frame.columns) + 1)]
        return frame
    return read_delimited_file(
        path,
        delimiter=_delimiter(config),
        skiprows=max(_import_line(config) - 1, 0),
        nrows=_record_limit(config),
        encoding=_encoding(config),
        **options,
    )


def excel_selection_options(selector, options, *, allow_bare=False):
    selector = _clean_selector(selector) or ""
    if selector == "<List of Sheet Names>":
        return {**options, "sheet_list": True}
    bounds = re.fullmatch(r"(.+?)\$\$?([A-Za-z]+)\$?([1-9]\d*):\$?([A-Za-z]+)\$?([1-9]\d*)", selector)
    if bounds is None:
        if selector and not selector.endswith("$") and not allow_bare:
            return {**options, "defined_name": selector}
        name = selector.removesuffix("$")
        if not name and selector:
            raise ValueError(f"Excel selector requires a worksheet name: {selector!r}")
        return {**options, "sheet_name": name or 0}

    sheet, start_col, start, end_col, end = bounds.groups()
    from openpyxl.utils.cell import column_index_from_string

    if int(start) > int(end) or column_index_from_string(start_col) > column_index_from_string(end_col):
        raise ValueError(f"Excel selector has a reversed cell range: {selector!r}")
    offset = options.get("skiprows", 0)
    rows = max(0, int(end) - int(start) + 1 - offset - int(options.get("header") is not None))
    limit = options.get("nrows")
    return {**options, "sheet_name": _clean_selector(sheet), "usecols": f"{start_col.upper()}:{end_col.upper()}",
            "skiprows": int(start) - 1 + offset, "nrows": rows if limit is None else min(rows, limit)}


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


def _iter_ooxml_rows(sheet, skiprows, start, stop):
    from openpyxl.worksheet._reader import VALUE_TAG, WorkSheetParser

    class ValueParser(WorkSheetParser):
        def parse_cell(self, element):
            cell = super().parse_cell(element)
            if cell["data_type"] == "n" and cell["value"] == 0 and element.findtext(VALUE_TAG) == "-0":
                cell["value"] = -0.0
            return cell

    book = sheet.parent
    next_row = skiprows + 1
    with sheet._get_source() as source:
        parser = ValueParser(source, sheet._shared_strings, data_only=True, epoch=book.epoch,
                             date_formats=book._date_formats, timedelta_formats=book._timedelta_formats)
        for index, row in parser.parse():
            if index >= next_row:
                yield from (() for _ in range(next_row, index))
                yield sheet._get_row(row, start + 1, stop)
                next_row = index + 1


def _read_ooxml_rows(path, sheet_name, header, skiprows, start, stop, limit):
    from datetime import datetime, time
    from itertools import islice
    from openpyxl import load_workbook
    from openpyxl.utils.datetime import MAC_EPOCH

    with Path(path).open("rb") as stream:
        workbook = load_workbook(stream, read_only=True, data_only=True)
        try:
            try:
                sheet = workbook.worksheets[sheet_name] if isinstance(sheet_name, int) else workbook[sheet_name]
            except (KeyError, IndexError) as exc:
                raise ValueError(f"Worksheet named {sheet_name!r} not found") from exc
            uses_mac_epoch = workbook.epoch == MAC_EPOCH
            rows = []
            error_columns = set()
            width = (stop - start) if stop is not None else 0
            pending = 0
            row_limit = None if limit is None else limit + int(header == 0)
            cells = _iter_ooxml_rows(sheet, skiprows, start, stop)
            for row in islice(cells, row_limit):
                values = []
                for index, cell in enumerate(row):
                    value = cell.value
                    if cell.data_type == "e" and value is not None:
                        value = _ExcelError(value)
                        error_columns.add(index)
                    elif uses_mac_epoch and isinstance(value, time) and excel_calendar_format(cell.number_format):
                        # A calendar-formatted serial zero belongs to the first day of the 1904 epoch.
                        value = datetime.combine(MAC_EPOCH.date(), value)
                    values.append(value)
                while values and values[-1] is None:
                    values.pop()
                width = max(width, len(values))
                if values or (header == 0 and not rows and not pending):
                    rows.extend([] for _ in range(pending))
                    rows.append(values)
                    pending = 0
                else:
                    pending += 1
        finally:
            workbook.close()
    labels = rows.pop(0) if header == 0 and rows else []
    if stop is not None and limit is not None:
        rows.extend([] for _ in range(limit - len(rows)))
    columns = fill_excel_blank_headers(range(width), labels) if header == 0 else range(width)
    frame = pd.DataFrame([row + [None] * (width - len(row)) for row in rows], columns=columns, dtype=object)
    return frame, error_columns


def read_excel_data(path, *, sheet_name=0, header=0, skiprows=0, usecols=None, defined_name=None, sheet_list=False, **options):
    if defined_name is not None or sheet_list:
        with pd.ExcelFile(path) as workbook:
            if sheet_list:
                return pd.DataFrame({"Sheet Names": workbook.sheet_names})
            definition = workbook.book.defined_names.get(defined_name)
            if definition is None:
                raise ValueError(f"Excel named range does not exist: {defined_name}")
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
        if (Path(path).is_file() and Path(path).suffix.lower() in {".xlsx", ".xlsm"} and header in {0, None}
                and isinstance(sheet_name, (int, str)) and isinstance(skiprows, int)
                and options.keys() <= {"nrows", "dtype"} and options.get("dtype", object) is object):
            frame, error_columns = _read_ooxml_rows(path, sheet_name, header, skiprows, start, stop, options.get("nrows"))
            frame = _normalize_excel_mixed_columns(frame)
            if "dtype" in options:
                return frame
            inferred = frame.infer_objects()
            for index in error_columns:
                # A pandas string column would turn an Excel error into ordinary text.
                inferred.isetitem(index, frame.iloc[:, index])
            return inferred
        excel_engine = None
        if Path(path).suffix.lower() in {".xlsx", ".xlsm", ".xlsb"}:
            try:
                import python_calamine  # noqa: F401
                excel_engine = "calamine"
            except ImportError:
                excel_engine = None
        with pd.ExcelFile(path, engine=excel_engine) as workbook:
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


def _read_excel(path: Path, selector: str | None, config: dict[str, Any]) -> pd.DataFrame:
    header = _header_row(config)
    frame = read_excel_selection(path, selector, skiprows=max(_import_line(config) - 1, 0),
                                 nrows=_record_limit(config), header=0 if header else None)
    if not header:
        frame.columns = [f"F{index}" for index in range(1, len(frame.columns) + 1)]
    return frame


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


def _read_input_file(path, selector, config, file_format, *, text_fields=False):
    from alteryx2python.tools.table_files import read_structured_file, table_format

    kind = table_format(file_format, path.suffix)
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
        return _read_excel(path, selector, config)
    if kind in {"json", "parquet"}:
        return read_structured_file(path, kind, _record_limit(config))
    raise NotImplementedError(f"Unsupported DbFileInput FileFormat: {file_format or path.suffix}")


def dbfileinput_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if inputs:
        raise ValueError("DbFileInput does not accept input anchors")
    file_value = str(config.get("file", ""))
    if not file_value:
        raise ValueError("DbFileInput config requires file")

    raw_path, selector = _split_alteryx_file_reference(file_value)
    runtime = context.runtime_config or {}
    input_dir = runtime.get("input_dir")
    path = (Path(input_dir) / raw_path).resolve() if input_dir else _resolve_path(raw_path, config.get("base_dir"))
    if binding := runtime.get("input_node_paths", {}).get(config.get("node_id")):
        path = Path(binding)
    elif aliases := runtime.get("input_path_aliases"):
        path = Path(aliases.get(str(path), path))
    file_format = _file_attribute(config, "FileFormat")

    from alteryx2python.tools.table_files import add_input_filename, wildcard_files
    from alteryx2python.tools.union import stack_union_rows

    name_mode, recursive = input_file_options(config)
    text_fields = any(char in path.name for char in "*?")
    frames = [
        add_input_filename(_read_input_file(file, selector, config, file_format, text_fields=text_fields), file, name_mode)
        for file in wildcard_files(path, recursive)
    ]
    columns = list(dict.fromkeys(column for frame in frames for column in frame.columns))
    output = frames[0] if len(frames) == 1 else stack_union_rows(frames, columns)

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
            "file_format": file_format,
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
