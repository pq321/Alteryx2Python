"""Bounded IO templates with configuration resolved during compilation."""
from __future__ import annotations

import math
from pathlib import PurePosixPath, PureWindowsPath

import pandas as pd

from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.tool_parsers.textinput_parser import normalize_cell_text
from alteryx2python.tools.blobinput import blob_input_options, read_blob_rows
from alteryx2python.tools.csv_input import read_delimited_file
from alteryx2python.tools.dbfileinput import (
    _delimiter,
    _encoding,
    _file_attribute,
    _header_row,
    _import_line,
    _option,
    _record_limit,
    _split_alteryx_file_reference,
    excel_selection_options,
    read_excel_data,
)
from alteryx2python.tools.dbfileoutput import write_delimited_table, delimited_output_options, _format_option, _line_ending, _max_records, delivery_output_path, ensure_output_directory, write_xlsx, xlsx_output_options
from alteryx2python.tools.dbfileoutput import excel_output_mode, excel_output_selection, excel_preserve_format, suppress_blank_output
from alteryx2python.tools.jsonparse import _flatten_json
from alteryx2python.tools.table_files import EXCEL_SUFFIXES, SUFFIX_FORMATS
from alteryx2python.tools.textinput import _infer_types, _normalize_row
from alteryx2python.yxdb_file import read_yxdb_frame


def target_table_format(code: str, suffix: str) -> str | None:
    """Resolve supported FileFormat identifiers from the 2025.1 registry."""
    families = {
        "0": "csv", "csv": "csv",
        "7": "excel", "xls95": "excel", "8": "excel", "xls97": "excel",
        "25": "excel", "xlsx": "excel", "56": "excel", "xlsm": "excel",
        "19": "yxdb", "yxdb": "yxdb",
        "37": "xml", "xml": "xml", "54": "json", "json": "json",
        "79": "parquet", "parquet": "parquet",
    }
    code = code.strip().casefold()
    if code:
        return families.get(code)
    return "xml" if suffix == ".xml" else SUFFIX_FORMATS.get(suffix)


def csv_field_length(config: dict) -> int:
    value = int(_option(config, "FieldLen", "254") or "254")
    if value <= 0:
        raise UnsupportedLowering("CSV FieldLen must be positive")
    return value


def csv_text_fields(frame, field_length):
    output = frame.apply(lambda column: column.str.slice(stop=field_length))
    output.attrs["alteryx_schema"] = [
        {"name": name, "type": "V_WString", "size": field_length} for name in output.columns
    ]
    return output


def target_blob_input_options(config):
    method = str(config.get("modify_method") or "").strip().lower()
    config = {**config, "modify_method": {"prefix": "prepend", "suffix": "append"}.get(method, method)}
    if config.get("native_output") and config.get("split_blobs"):
        chunk_size = int(config.get("blob_chunk_size") or 0)
        if not 1 <= chunk_size <= 1_048_576:
            raise ValueError("Blob Input chunk size must be between 1 and 1,048,576 KiB")
    return blob_input_options(config)


def target_read_blob_rows(frame, base_dir, file_name, field, method, stop_on_error, split, chunk_size, native_output):
    output = read_blob_rows(frame, base_dir, file_name, field, method, stop_on_error, split, chunk_size, native_output)
    if native_output:
        for declaration in output.attrs["alteryx_schema"]:
            if declaration["name"] == "Blob":
                declaration["size"] = 2_147_483_647
            elif split and declaration["name"] == "BlobNumber":
                declaration["size"] = None
    return output


def read_json_table(path, limit, *, encoding, structured, single_field):
    import json

    with path.open(encoding=encoding) as stream:
        data = json.load(stream)
    if structured:
        if not isinstance(data, list) or any(not isinstance(record, dict) for record in data):
            raise ValueError("Structured JSON input requires an array of objects")
        return pd.DataFrame(data[:limit], dtype=object)

    columns = ["JSON_Name", "JSON_ValueString"]
    if not single_field:
        columns.extend(["JSON_ValueInt", "JSON_ValueFloat", "JSON_ValueBool"])
    rows = []
    for name, scalar in _flatten_json(data)[:limit]:
        if single_field:
            text = str(int(scalar)) if isinstance(scalar, bool) else str(scalar) if scalar is not None else None
            rows.append((name, text))
            continue
        cells = {str: 1, int: 2, float: 3, bool: 4}
        row = [name, None, None, None, None]
        if scalar is not None:
            row[cells[type(scalar)]] = scalar
        rows.append(row)
    return pd.DataFrame(rows, columns=columns, dtype=object)


def read_xml_table(path, limit, *, element, parse_root, child_values, outer):
    from xml.etree import ElementTree as ET

    root = ET.parse(path).getroot()
    if not element and not parse_root:
        raise ValueError("XML input requires an element name or ParseRoot")
    nodes = [root] if parse_root else root.iter(element)
    rows = []
    for node in nodes:
        values = {node.tag: ET.tostring(node, encoding="unicode") if outer else (node.text or "").strip()}
        if child_values:
            for child in node:
                if child.tag in values or len(child) or child.attrib:
                    raise NotImplementedError("XML input requires distinct scalar child elements")
                values[child.tag] = child.text or ""
        rows.append(values)
    return pd.DataFrame(rows[:limit], dtype=object)


def _path(value: str) -> PurePosixPath | PureWindowsPath:
    windows = PureWindowsPath(value)
    return windows if windows.drive or "\\" in value else PurePosixPath(value)


def _portable_input(raw: str, base_dir: str | None) -> str:
    path = _path(raw)
    if path.is_absolute():
        try:
            if not base_dir:
                raise ValueError("missing base_dir")
            path = path.relative_to(_path(str(base_dir)))
        except ValueError as exc:
            raise UnsupportedLowering("External absolute input requires an explicit portable binding") from exc
    elif path.anchor:
        raise UnsupportedLowering("Drive-relative input requires an explicit portable binding")
    return path.as_posix()


def _cell_literal(value: object) -> str:
    if value is pd.NA:
        return "pd.NA"
    if value is pd.NaT:
        return "pd.NaT"
    if isinstance(value, pd.Timestamp):
        return f"pd.Timestamp({value.isoformat()!r})"
    if isinstance(value, float) and not math.isfinite(value):
        return f"float({str(value)!r})"
    return repr(value)


def _text_input(config: dict, compiler=None) -> list[str]:
    fields = [str(field) for field in config.get("fields", [])]
    rows = config.get("rows", [])
    if not fields or len(set(fields)) != len(fields):
        raise UnsupportedLowering("TextInput requires nonempty, unique fields")
    if not isinstance(rows, list):
        raise UnsupportedLowering("TextInput config requires rows to be a list")
    normalized = [_normalize_row(row, fields) for row in rows]
    if config.get('_cell_parameters'):
        infer = compiler.linker.function(_infer_types)
        cell_text = compiler.linker.function(normalize_cell_text)
        cells = config['_cell_parameters']
        columns = []
        for index, field in enumerate(fields):
            values = []
            for row_index, row in enumerate(normalized):
                param = cells.get(f"{row_index}:{index}")
                values.append(f"{cell_text}({param})" if param is not None else repr(row[index]))
            columns.append(f'{field!r}: [{", ".join(values)}]')
        return [f'return {infer}(pd.DataFrame({{{", ".join(columns)}}}, dtype=object))']
    frame = _infer_types(pd.DataFrame(normalized, columns=fields, dtype=object))
    lines = ["output = pd.DataFrame({"]
    for name in fields:
        values = ", ".join(_cell_literal(value) for value in frame[name].tolist())
        lines.append(f"    {name!r}: pd.Series([{values}], dtype={str(frame[name].dtype)!r}),")
    lines.append("})")
    if schema := frame.attrs.get("alteryx_schema"):
        lines.append(f'output.attrs["alteryx_schema"] = {schema!r}')
    return lines + ["return output"]


def _input(config: dict, raw: str, selector: str | None, compiler) -> list[str]:
    suffix = _path(raw).suffix.lower()
    file_format = _file_attribute(config, "FileFormat")
    kind = target_table_format(file_format, suffix)
    yxdb = kind == "yxdb"
    if yxdb != (suffix == ".yxdb"):
        raise UnsupportedLowering("YXDB input requires the matching file extension and format")
    if yxdb and selector:
        raise UnsupportedLowering("YXDB input does not support a sheet or range selector")
    csv = kind == "csv"
    if kind not in {"csv", "yxdb", "excel"}:
        raise UnsupportedLowering(f"Unsupported DbFileInput FileFormat: {file_format or suffix}")
    reusable_parameter = config.get('_input_path_parameter')
    parameter = reusable_parameter or config.get('_file_parameter')
    if parameter:
        if selector and config.get('_file_parameter'):
            raise UnsupportedLowering('File parameters with worksheet/range selectors require a binding template')
        lines = [f'path = Path({parameter})', f'if path.suffix.lower() != {suffix!r}:',
                 '    raise ValueError("File input parameter changes configured format")']
        if not reusable_parameter:
            lines.append('path = input_dir / path')
    else:
        path = _path(raw).as_posix() if config.get("explicit_input_binding") else _portable_input(raw, config.get("base_dir"))
        lines = [f"path = input_dir / {path!r}"]
    limit = _record_limit(config)
    if yxdb:
        reader = compiler.linker.function(read_yxdb_frame) if compiler is not None else "read_yxdb_frame"
        return lines + [f"return {reader}(path, limit={limit!r})"]
    header = _header_row(config)
    skiprows = max(_import_line(config) - 1, 0)
    options = f"skiprows={skiprows!r}, nrows={limit!r}, header={0 if header else None!r}"
    if csv:
        read_csv = compiler.linker.function(read_delimited_file) if compiler is not None else 'read_delimited_file'
        lines.append(
            f"output = {read_csv}(path, delimiter={_delimiter(config)!r}, "
            f"{options}, encoding={_encoding(config)!r}, dtype=str)"
        )
    else:
        selection = excel_selection_options(selector, dict(skiprows=skiprows, nrows=limit, header=0 if header else None))
        excel_options = ', '.join(f'{key}={value!r}' for key, value in selection.items())
        read_excel = compiler.linker.function(read_excel_data) if compiler is not None else 'read_excel_data'
        lines.append(f"output = {read_excel}(path, {excel_options})")
    if not header:
        lines.append('output.columns = [f"F{index}" for index in range(1, len(output.columns) + 1)]')
    if csv:
        format_fields = compiler.linker.function(csv_text_fields) if compiler else "csv_text_fields"
        lines.append(f"output = {format_fields}(output, {csv_field_length(config)!r})")
    return lines + ["return output"]


def _output(config: dict, raw: str, selector: str | None, frame: str, compiler) -> list[str]:
    path = _path(raw)
    output_parameter = config.get('_output_path_parameter')
    if output_parameter:
        destination = f'Path({output_parameter})'
    else:
        resolve_output = compiler.linker.function(delivery_output_path) if compiler is not None else 'delivery_output_path'
        destination = f"{resolve_output}({raw!r}, output_dir, input_dir, use_workflow_output_paths)"
    file_format = _file_attribute(config, "FileFormat")
    kind = target_table_format(file_format, path.suffix.lower())
    if path.suffix.lower() in EXCEL_SUFFIXES and kind == "excel":
        if config.get('_file_parameter'):
            raise UnsupportedLowering("Parameterized Excel output needs a verified binding")
        sheet, header = xlsx_output_options(config, selector)
        function = compiler.linker.function(write_xlsx)
        limit = _max_records(config)
        output = f"{frame}.head({limit!r})" if limit is not None else frame
        mode = excel_output_mode(config)
        bounds = excel_output_selection(selector)[1]
        lines = [f"output = {output}"]
        if suppress_blank_output(config):
            lines += ["if output.empty:", "    return None"]
        return lines + [
            f"{function}({destination}, output, {sheet!r}, header={header!r}, mode={mode!r}, "
            f"cell_range={bounds!r}, preserve_format={excel_preserve_format(config)!r})",
            "return None",
        ]
    if kind != "csv":
        if file_format == "25" or path.suffix.lower() in {".xlsx", ".xls"}:
            raise UnsupportedLowering("Excel output is not supported by DbFileOutput yet")
        raise UnsupportedLowering(f"Unsupported DbFileOutput FileFormat: {file_format or path.suffix}")
    if not path.name:
        raise UnsupportedLowering("DbFileOutput requires a filename")
    header, delimiter, ending, encoding, quote_mode = delimited_output_options(config)
    limit = _max_records(config)
    writer = compiler.linker.function(write_delimited_table)
    lines = [
        f"output = {frame}.head({limit!r})" if limit is not None else f"output = {frame}",
        f"path = {destination}",
    ]
    if config.get("_file_parameter"):
        parameter = config["_file_parameter"]
        lines[1:2] = [
            f'if Path({parameter}).suffix.lower() != {path.suffix.lower()!r}:',
            '    raise ValueError("File output parameter changes configured format")',
            f'path = {resolve_output}({parameter}, output_dir, input_dir, use_workflow_output_paths)',
        ]
    return lines + [
        f"{writer}(path, output, header={header!r}, delimiter={delimiter!r}, line_ending={ending!r}, "
        f"encoding={encoding!r}, quote_mode={quote_mode!r})",
        "return None",
    ]


def lower_io(kind: str, config: dict, frame: str | None, compiler=None) -> list[str] | None:
    """Return standalone function-body statements, or None for another tool."""
    if kind not in {"TextInput", "DbFileInput", "DbFileOutput", "DynamicInput", "DateTimeNow", "BlobInput", "BlobOutput"}:
        return None
    try:
        if kind == "BlobOutput":
            from alteryx2python.tools.bloboutput import blob_output_options, write_blob_rows

            function = compiler.linker.function(write_blob_rows)
            config_args = ", ".join(repr(value) for value in blob_output_options(config))
            return [
                f"{function}({frame}, input_dir, {config_args}, "
                "output_root=None if use_workflow_output_paths else output_dir)",
                "return None",
            ]
        if kind == "BlobInput":
            function = compiler.linker.function(target_read_blob_rows)
            parameters = ", ".join(repr(value) for value in target_blob_input_options(config))
            return [f"return {function}({frame}, input_dir, {parameters})"]
        if kind == "DateTimeNow":
            from alteryx2python.tools.datetimenow import FORMAT_MAP, date_time_frame

            output_format = config.get("output_format", "yyyy-MM-dd")
            if output_format not in FORMAT_MAP:
                raise UnsupportedLowering(f"DateTimeNow output format is not supported: {output_format}")
            function = compiler.linker.function(date_time_frame)
            clock = 'as_of' if compiler.reusable else f"as_of or {config.get('now')!r}"
            return [f"return {function}({clock}, {output_format!r})"]
        if kind == "DynamicInput":
            from alteryx2python.tools.dynamicinput import read_file_list, read_list_options

            if frame is None:
                raise UnsupportedLowering("Dynamic Input requires an Input frame")
            field, template, behaviour, options = read_list_options(config)
            function = compiler.linker.function(read_file_list)
            action = config["read_list_type"]
            return [f"return {function}({frame}, {field!r}, {template!r}, {options!r}, input_dir, {behaviour!r}, action={action!r})"]
        if kind == "DbFileOutput" and frame is None:
            raise UnsupportedLowering("DbFileOutput requires an Input frame")
        if kind != "DbFileOutput" and frame is not None:
            raise UnsupportedLowering(f"{kind} does not accept data input anchors")
        if kind == "TextInput":
            return _text_input(config, compiler)
        file_value = str(config.get("file", ""))
        if not file_value:
            raise UnsupportedLowering(f"{kind} config requires file")
        raw, selector = _split_alteryx_file_reference(file_value)
        return _input(config, raw, selector, compiler) if kind == "DbFileInput" else _output(config, raw, selector, frame, compiler)
    except (ValueError, TypeError, OverflowError, NotImplementedError) as exc:
        if isinstance(exc, UnsupportedLowering):
            raise
        raise UnsupportedLowering(f"Unsupported {kind} configuration: {exc}") from exc
