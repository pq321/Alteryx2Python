"""Bounded IO templates with configuration resolved during compilation."""
from __future__ import annotations

import keyword
import math
from pathlib import PurePosixPath, PureWindowsPath

import pandas as pd

from alteryx2python.file_capabilities import resolve_file_capability, split_table_reference, table_format
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.tool_parsers.textinput_parser import normalize_cell_text
from alteryx2python.tools.blobinput import blob_input_options as target_blob_input_options, read_blob_rows
from alteryx2python.tools.dbfileinput import (
    _delimiter,
    _encoding,
    _header_row,
    _import_line,
    _option,
    _record_limit,
    _split_alteryx_file_reference,
    csv_input_options,
    excel_selection_options,
    input_file_options,
    flat_input_options,
    read_csv_text_table,
    read_excel_table,
    read_input_files,
)
from alteryx2python.tools.dbfileoutput import (
    _max_records,
    delivery_output_path,
    delimited_output_options,
    excel_output_mode,
    excel_append_map,
    excel_output_selection,
    excel_preserve_format,
    prepare_output_frame,
    suppress_blank_output,
    write_delimited_table,
    write_xlsx,
    xlsx_output_options,
)
from alteryx2python.tools.jsonparse import _flatten_json
from alteryx2python.tools.flat_ascii import read_flat_ascii
from alteryx2python.tools.textinput import _infer_types, _normalize_row
from alteryx2python.yxdb_file import read_yxdb_frame


def target_table_format(code: str, suffix: str) -> str | None:
    """Resolve supported FileFormat identifiers from the 2025.1 registry."""
    return table_format(code, suffix)


def effective_table_binding(entry, file_reference, file_format, binding, *, input_side):
    """Resolve the supported Action-driven table formats using the effective reference."""
    formats = {"0": "csv", "25": "excel", "56": "excel"}
    code = str(file_format).strip()
    family = formats.get(code)
    if family is None:
        raise ValueError(f"Unsupported Action FileFormat: {code}")
    filename, marker, selector = split_table_reference(file_reference, code)
    if not marker and family == entry.get("format") == "excel":
        selector = entry.get("action_selector", "")
    suffix = PureWindowsPath(filename).suffix.casefold()
    allowed = {"0": {".csv", ".tsv", ".txt", ".data", ".eml"},
               "25": {".xlsx", ".xlsm"}, "56": {".xlsm"}}
    if suffix not in allowed[code] and not (code == "25" and input_side and suffix not in {".csv", ".tsv", ".txt", ".data", ".eml"}):
        raise ValueError(f"Action FileFormat {code} does not match the file extension: {suffix}")
    if selector and family != "excel":
        raise ValueError("A worksheet or range selector requires Excel FileFormat")

    original_family = entry["format"]
    entry = dict(entry)
    alternate = entry.pop("action_alternate_options", {})
    alternate_error = entry.pop("action_alternate_error", None)
    if original_family != family:
        if alternate_error:
            raise ValueError(f"Unsupported settings for Action FileFormat {code}: {alternate_error}")
        for key in ("encoding", "delimiter", "quote_mode", "line_terminator", "quoting", "quotechar",
                    "on_bad_lines", "quote_record_break", "replace_sheet", "preserve_format", "excel_mode",
                    "append_map", "append_fields", "saved_append_map", "initial_workbook", "sheet_index", "allow_legacy_xls"):
            entry.pop(key, None)
        entry.update(alternate)
    entry.update(binding, format=family, expected_suffix=suffix)
    delimiter = entry.pop("_action_delimiter", None)
    quote_mode = entry.pop("_action_quote_mode", None)
    output_mode = entry.pop("_action_output_option", None)
    preserve_format = entry.pop("_action_preserve_format", None)
    if family == "csv":
        if delimiter is not None:
            entry["delimiter"] = delimiter
        if quote_mode is not None:
            entry["quote_mode"] = quote_mode
    elif not input_side:
        if output_mode is not None:
            entry["_action_output_option"] = output_mode
        if preserve_format is not None:
            entry["preserve_format"] = preserve_format
    if input_side:
        limit = entry.pop("action_max_rows", None)
        skip = entry.pop("action_skip_rows", 0)
        entry.update(skip_rows=skip, max_rows=limit if limit != -1 else None,
                     selector_skip_rows=skip, selector_max_rows=-1 if limit is None else limit)
        for key in ("sheet_name", "defined_name", "usecols", "sheet_list"):
            entry.pop(key, None)
        if family == "excel":
            selected = excel_selection_options(selector, {
                "skiprows": entry.get("skip_rows", 0), "nrows": entry.get("max_rows"),
                "header": 0 if entry.get("has_header", True) else None,
            })
            for key in ("sheet_name", "defined_name", "usecols", "sheet_list"):
                if key in selected:
                    entry[key] = selected[key]
            entry.update(skip_rows=selected["skiprows"], max_rows=selected["nrows"])
    elif family == "excel":
        sheet, bounds = excel_output_selection(selector)
        if not sheet or any(character in sheet for character in ":\\/?*[]") or len(sheet) > 31:
            raise ValueError("Excel output requires a single worksheet name")
        entry.update(sheet_name=sheet, cell_range=bounds)
    return entry


def csv_field_length(config: dict) -> int:
    value = int(_option(config, "FieldLen", "254") or "254")
    if value <= 0:
        raise UnsupportedLowering("CSV FieldLen must be positive")
    return value


def target_read_blob_rows(
    frame, base_dir, file_name, field, method, stop_on_error, split, chunk_size, native_output,
    *, fallback_to_input_dir: bool = False, input_map=None, path_aliases=None,
    runtime=None, logical_base=None, logical_file_name=None,
):
    output = read_blob_rows(
        frame, base_dir, file_name, field, method, stop_on_error, split, chunk_size, native_output,
        fallback_to_input_dir=fallback_to_input_dir, input_map=input_map, path_aliases=path_aliases,
        runtime=runtime, logical_base=logical_base, logical_file_name=logical_file_name,
    )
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


def _portable_input(raw: str, base_dir: str | None, *, explicit_binding: bool = False) -> str:
    path = _path(raw)
    if explicit_binding:
        return path.as_posix()
    if path.is_absolute() and base_dir:
        try:
            return path.relative_to(_path(str(base_dir))).as_posix()
        except ValueError:
            pass
    return raw if path.anchor else path.as_posix()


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
    spec = resolve_file_capability("DbFileInput", config)
    if not spec.supported:
        raise UnsupportedLowering(spec.reason_detail)
    suffix, kind = spec.suffix, spec.format_name
    yxdb, csv = kind == "yxdb", kind == "csv"
    if kind not in {"csv", "yxdb", "excel", "flat", "json", "xml", "parquet"}:
        raise UnsupportedLowering(f"Unsupported DbFileInput FileFormat: {spec.format_id}")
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
        explicit_binding = bool(config.get("explicit_input_binding"))
        path = _portable_input(raw, config.get("base_dir"), explicit_binding=explicit_binding)
        lines = [f"path = Path({path!r})" if not explicit_binding and _path(path).anchor else f"path = input_dir / {path!r}"]
    name_mode, recursive = input_file_options(config)
    # A fixed literal CSV needs no wildcard expansion, filename enrichment or union.
    direct_csv = csv and compiler is not None and not parameter and name_mode == "none" and not any(
        char in raw for char in "*?"
    )
    if not direct_csv:
        read_files = compiler.linker.function(read_input_files) if compiler is not None else "read_input_files"
    arguments = f"name_mode={name_mode!r}, recursive={recursive!r}"
    limit = _record_limit(config)
    if yxdb:
        reader = compiler.linker.function(read_yxdb_frame) if compiler is not None else "read_yxdb_frame"
        return lines + [f"return {read_files}(path, {reader}, {arguments}, limit={limit!r})"]
    if kind == "flat":
        reader = compiler.linker.function(read_flat_ascii)
        options = flat_input_options(config, spec)
        return lines + [f"return {read_files}(path, {reader}, {arguments}, layout_base_dir=input_dir, **{options!r})"]
    if kind in {"json", "parquet"}:
        from alteryx2python.tools.table_files import read_structured_file

        reader = compiler.linker.function(read_structured_file)
        return lines + [f"return {read_files}(path, {reader}, {arguments}, kind={kind!r}, limit={limit!r})"]
    if kind == "xml":
        reader = compiler.linker.function(read_xml_table)
        options = {
            "element": _option(config, "XmlElement"),
            "parse_root": _option(config, "ParseRoot").casefold() == "true",
            "child_values": _option(config, "ChildValues", "True").casefold() == "true",
            "outer": _option(config, "OuterXML").casefold() == "true",
        }
        return lines + [f"return {read_files}(path, {reader}, {arguments}, limit={limit!r}, **{options!r})"]
    header = _header_row(config)
    options = dict(skiprows=max(_import_line(config) - 1, 0), nrows=limit, header=0 if header else None)
    if csv:
        reader = compiler.linker.function(read_csv_text_table) if compiler is not None else "read_csv_text_table"
        options.update(delimiter=_delimiter(config), encoding=_encoding(config), field_length=csv_field_length(config))
        options.update(csv_input_options(config))
    else:
        reader = compiler.linker.function(read_excel_table) if compiler is not None else "read_excel_table"
        options = excel_selection_options(selector, options)
        if spec.subtype == "xls97":
            options["allow_legacy_xls"] = True
    reader_options = ", ".join(f"{key}={value!r}" for key, value in options.items())
    if direct_csv:
        return lines + [f"return {reader}(path, {reader_options})"]
    return lines + [f"return {read_files}(path, {reader}, {arguments}, {reader_options})"]


def _output(config: dict, raw: str, selector: str | None, frame: str, compiler) -> list[str]:
    path = _path(raw)
    register = [f"email_outputs[os.path.normcase(os.path.normpath({raw!r}))] = path"] if config.get("_track_email_outputs") else []
    output_parameter = config.get('_output_path_parameter')
    if output_parameter:
        destination = f'Path({output_parameter})'
    else:
        resolve_output = compiler.linker.function(delivery_output_path) if compiler is not None else 'delivery_output_path'
        destination = f"{resolve_output}({raw!r}, output_dir, input_dir, use_workflow_output_paths)"
    spec = resolve_file_capability("DbFileOutput", config)
    if not spec.supported:
        raise UnsupportedLowering(spec.reason_detail)
    kind = spec.format_name
    if config.get("multi_file"):
        from alteryx2python.tools.dbfileoutput import multi_file_partitions, validate_multi_file_paths, write_excel_partitions

        if config.get("_file_parameter") or output_parameter:
            raise UnsupportedLowering("MultiFile output owns its destinations through a data field")
        split = compiler.linker.function(multi_file_partitions)
        validate = compiler.linker.function(validate_multi_file_paths)
        prepare = compiler.linker.function(prepare_output_frame)
        field, mode = config["multi_file_field"], config["multi_file_type"].casefold()
        keys = (config["file"], field, mode, config["keep_file_field"], spec.suffix)
        args = ", ".join(map(repr, keys))
        lines = [
            f"output = {prepare}({frame}, {_max_records(config)!r}, {suppress_blank_output(config)!r})",
            "if output is None:",
            "    return None",
            f"groups = list({split}(output, {args}, excel={kind == 'excel'}, "
            f"migrate_biff97={'_saved_biff97_file' in config}))",
            f"paths = [{resolve_output}(name, output_dir, input_dir, use_workflow_output_paths) for name, _, _ in groups]",
        ]
        if kind == "excel":
            writer = compiler.linker.function(write_excel_partitions)
            _, header = xlsx_output_options(config, selector if mode == "suffix" else None)
            append_map, append_fields = excel_append_map(config)
            lines.append(
                f"{writer}(paths, groups, header={header!r}, mode={excel_output_mode(config)!r}, "
                f"expected_suffix={spec.suffix!r}, preserve_format={excel_preserve_format(config)!r}, "
                f"append_map={append_map!r}, append_fields={append_fields!r})"
            )
            if register:
                lines += ["for path, (name, _, _) in zip(paths, groups, strict=True):",
                          "    email_outputs[os.path.normcase(os.path.normpath(name))] = path"]
        else:
            writer = compiler.linker.function(write_delimited_table)
            header, delimiter, ending, encoding, quote_mode = delimited_output_options(config)
            lines += [
                f"{validate}(paths)",
                "for path, (name, selector, rows) in zip(paths, groups, strict=True):",
                f"    {writer}(path, rows, header={header!r}, delimiter={delimiter!r}, line_ending={ending!r}, "
                f"encoding={encoding!r}, quote_mode={quote_mode!r})",
            ]
            if register:
                lines.append("    email_outputs[os.path.normcase(os.path.normpath(name))] = path")
        return [*lines, "return None"]
    if kind == "excel":
        expected_suffix = f".{spec.subtype}"
        append_map, append_fields = excel_append_map(config)
        sheet, header = xlsx_output_options(config, selector)
        function = compiler.linker.function(write_xlsx)
        limit = _max_records(config)
        output = f"{frame}.head({limit!r})" if limit is not None else frame
        mode = excel_output_mode(config)
        bounds = excel_output_selection(selector)[1]
        lines = []
        sheet_expr = repr(sheet)
        bounds_expr = repr(bounds)
        if not output_parameter and (parameter := config.get("_file_parameter")):
            selection = compiler.linker.function(excel_output_selection)
            split_reference = compiler.linker.function(split_table_reference)
            lines += [
                f"filename, marker, selector = {split_reference}({parameter} or {raw!r}, '25')",
                f'if Path(filename).suffix.lower() != {expected_suffix!r}:',
                f'    raise ValueError("Excel output requires a {expected_suffix} destination")',
                f"sheet, bounds = {selection}(selector) if marker else {(sheet, bounds)!r}",
            ]
            destination = f"{resolve_output}(filename, output_dir, input_dir, use_workflow_output_paths)"
            sheet_expr = "sheet"
            bounds_expr = "bounds"
        lines.append(f"output = {output}")
        if suppress_blank_output(config):
            lines += ["if output.empty:", "    return None"]
        return lines + [
            f"path = {destination}",
            f"{function}(path, output, {sheet_expr}, header={header!r}, mode={mode!r}, "
            f"cell_range={bounds_expr}, preserve_format={excel_preserve_format(config)!r}, "
            f"expected_suffix={expected_suffix!r}, append_map={append_map!r}, append_fields={append_fields!r})",
            *register, "return None",
        ]
    if kind in {"json", "parquet", "yxdb"}:
        if kind == "yxdb":
            from alteryx2python.yxdb_writer import write_yxdb_table

            writer = compiler.linker.function(write_yxdb_table)
            extra = ""
        else:
            from alteryx2python.tools.table_files import write_structured_file

            writer = compiler.linker.function(write_structured_file)
            extra = f", {kind!r}"
        prepare = compiler.linker.function(prepare_output_frame)
        return [
            f"output = {prepare}({frame}, {_max_records(config)!r}, {suppress_blank_output(config)!r})",
            "if output is not None:",
            f"    path = {destination}",
            f"    {writer}(path, output{extra})",
            *(f"    {line}" for line in register),
            "return None",
        ]
    if not path.name:
        raise UnsupportedLowering("DbFileOutput requires a filename")
    header, delimiter, ending, encoding, quote_mode = delimited_output_options(config)
    limit = _max_records(config)
    writer = compiler.linker.function(write_delimited_table)
    prepare = compiler.linker.function(prepare_output_frame)
    lines = [
        f"output = {prepare}({frame}, {limit!r}, {suppress_blank_output(config)!r})",
        "if output is not None:",
    ]
    if config.get("_file_parameter") and not output_parameter:
        parameter = config["_file_parameter"]
        lines += [
            f'    if Path({parameter}).suffix.lower() != {path.suffix.lower()!r}:',
            '        raise ValueError("File output parameter changes configured format")',
        ]
        destination = f"{resolve_output}({parameter}, output_dir, input_dir, use_workflow_output_paths)"
    return lines + [
        f"    path = {destination}",
        f"    {writer}(path, output, header={header!r}, delimiter={delimiter!r}, line_ending={ending!r}, "
        f"encoding={encoding!r}, quote_mode={quote_mode!r})",
        *(f"    {line}" for line in register),
        "return None",
    ]


def lower_sqlite_input(config, linker):
    """Emit a local SQLite reader; the caller owns any bound query parameter."""
    from alteryx2python.tools.indb import read_sqlite_input, resolve_sqlite_connection, sqlite_input_options

    try:
        database, query, mapped = sqlite_input_options(config)
    except (ValueError, NotImplementedError) as exc:
        raise UnsupportedLowering(
            f"LockInInput requires a supported local SQLite connection and table/query: {exc}"
        ) from exc
    query_parameter = config.get("_query_parameter")
    if query_parameter and (
        not isinstance(query_parameter, str) or not query_parameter.isidentifier() or keyword.iskeyword(query_parameter)
    ):
        raise UnsupportedLowering("LockInInput query binding must be a named Python parameter")
    reader = linker.function(read_sqlite_input)
    source = repr(database)
    if mapped:
        resolve = linker.function(resolve_sqlite_connection)
        source = f"{resolve}({source})"
    return [f"return {reader}({source}, {query_parameter if query_parameter else repr(query)})"]


def lower_io(kind: str, config: dict, frame: str | None, compiler=None) -> list[str] | None:
    """Return standalone function-body statements, or None for another tool."""
    if kind == "LockInInput":
        return lower_sqlite_input(config, compiler.linker)
    if kind not in {"TextInput", "DbFileInput", "DbFileOutput", "DynamicInput", "DateTimeNow", "BlobInput", "BlobOutput"}:
        return None
    try:
        if kind == "BlobOutput":
            from alteryx2python.tools.bloboutput import blob_output_destination, blob_output_options, write_blob_rows

            function = compiler.linker.function(write_blob_rows)
            destination = compiler.linker.function(blob_output_destination)
            config_args = ", ".join(repr(value) for value in blob_output_options(config))
            return [
                f"root, preserve_subdirs = {destination}(output_dir, use_workflow_output_paths)",
                f"{function}({frame}, input_dir, {config_args}, "
                "output_root=root, preserve_subdirs=preserve_subdirs)",
                "return None",
            ]
        if kind == "BlobInput":
            function = compiler.linker.function(target_read_blob_rows)
            parameters = ", ".join(repr(value) for value in target_blob_input_options(config))
            return [f"return {function}({frame}, input_dir, {parameters})"]
        if kind == "DateTimeNow":
            from alteryx2python.tools.datetime import datetime_tool_format
            from alteryx2python.tools.datetimenow import date_time_frame

            output_format = config.get("output_format", "yyyy-MM-dd")
            datetime_tool_format(output_format)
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
        raw, selector = _split_alteryx_file_reference(file_value, (config.get("file_attributes") or {}).get("FileFormat"))
        return _input(config, raw, selector, compiler) if kind == "DbFileInput" else _output(config, raw, selector, frame, compiler)
    except (ValueError, TypeError, OverflowError, NotImplementedError) as exc:
        if isinstance(exc, UnsupportedLowering):
            raise
        raise UnsupportedLowering(f"Unsupported {kind} configuration: {exc}") from exc
