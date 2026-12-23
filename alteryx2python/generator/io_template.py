"""Specialize generated I/O to the configured sources and destinations."""

from __future__ import annotations

import ast
import textwrap

from alteryx2python.generator.config_extractor import ConfigSpec
from alteryx2python.generator.source_linker import SourceLinker
from alteryx2python.parser.tool_parsers.textinput_parser import normalize_cell_text
from alteryx2python.tools.textinput import _infer_types


def render_io_utils_py(
    spec: ConfigSpec,
    *,
    needs_excel_in: bool = False,
    needs_excel_out: bool = False,
    excel_actions: bool = False,
    needs_render_html: bool = False,
    needs_render_xlsx: bool = False,
    needs_render_pdf: bool = False,
    needs_email: bool = False,
    needs_commands: bool = False,
    needs_events: bool = False,
    mounted: bool = False,
    shared_helpers: SourceLinker | None = None,
) -> str:
    """Emit a concise, native Python io_utils.py tailored to the features actually used."""
    imports = [
        "from __future__ import annotations",
        "import codecs",
        "from copy import deepcopy",
        "import json",
        "import os",
        "from pathlib import Path, PureWindowsPath",
        "import time",
        "import tomllib",
        "import pandas as pd",
    ]
    if needs_events:
        imports.append("from contextlib import contextmanager")
        imports.extend(["import logging", "import warnings"])
    if needs_commands or any(e.get("kind") == "command" for e in spec.events):
        imports.extend(["import shlex", "import subprocess"])
    if any(e.get("kind") == "logging" for e in spec.events):
        imports.extend(
            [
                "import csv",
                "from datetime import datetime, timezone",
                "import io",
                "import socket",
                "from uuid import uuid4",
            ]
        )

    io_linker = SourceLinker()
    restore_reference_types = "out_df = _restore_reference_types(df, entry)"
    if any(entry.get("cell_parameters") for entry in spec.references.values()):
        infer_types = io_linker.function(_infer_types)
        cell_text = io_linker.function(normalize_cell_text)
        restore_reference_types = textwrap.dedent(f"""
            cell_params = entry.get("cell_parameters")
            if cell_params:
                params = config.get("parameters", {{}})
                for coord, param_name in cell_params.items():
                    row, col = map(int, coord.split(":", 1))
                    if param_name in params:
                        df.iat[row, col] = {cell_text}(params[param_name])
                out_df = {infer_types}(df)
            else:
                out_df = _restore_reference_types(df, entry)
        """).strip()

    sections: list[str] = ['"""Configuration loading and native table I/O utilities."""']

    sections.append(
        textwrap.dedent(
            """
            PACKAGE_DIR = Path(__file__).resolve().parent


            def _deep_merge(base: dict, override: dict) -> dict:
                merged = deepcopy(base)
                for key, value in override.items():
                    if isinstance(value, dict) and isinstance(merged.get(key), dict):
                        merged[key] = _deep_merge(merged[key], value)
                    else:
                        merged[key] = deepcopy(value)
                return merged


            def _parse_config_file(path: Path) -> dict:
                from .settings import parse_settings
                return parse_settings(path.read_bytes(), path.name)


            def load_config(
                config_path: str | Path | None = None,
                *,
                overrides: dict | None = None,
                input_dir: str | Path | None = None,
                output_dir: str | Path | None = None,
                use_workflow_output_paths: bool = False,
            ) -> dict:
                if use_workflow_output_paths and output_dir is not None:
                    raise ValueError("Choose workflow output paths or an isolated output directory")
                defaults = PACKAGE_DIR / "config.toml"
                config = _parse_config_file(defaults) if defaults.is_file() else {
                    "inputs": {}, "outputs": {}, "parameters": {},
                }
                config_dir = PACKAGE_DIR
                if config_path is not None:
                    cfg_file = Path(config_path).resolve()
                    config = _deep_merge(config, _parse_config_file(cfg_file))
                    config_dir = cfg_file.parent
                if overrides:
                    config = _deep_merge(config, overrides)
                for key, variable in config.get("parameter_env", {}).items():
                    if variable and not config["parameters"].get(key):
                        config["parameters"][key] = os.environ.get(variable, "")
                runtime = config.setdefault("runtime", {})
                runtime["override_external_inputs"] = bool(input_dir or runtime.get("input_dir"))
                resolved_in = Path(input_dir or runtime.get("input_dir") or config_dir).resolve()
                resolved_out = Path(output_dir or runtime.get("output_dir") or (config_dir / "output")).resolve()
                use_wf_paths = bool(use_workflow_output_paths or runtime.get("use_workflow_output_paths", False))
                runtime["input_dir"] = str(resolved_in)
                runtime["output_dir"] = str(resolved_out)
                runtime["use_workflow_output_paths"] = use_wf_paths
                if not use_wf_paths:
                    resolved_out.mkdir(parents=True, exist_ok=True)
                return config
            """
        ).strip()
    )

    dynamic_in = any("action_file_format" in entry for entry in spec.inputs.values())
    dynamic_out = any("action_file_format" in entry for entry in spec.outputs.values())
    multi_file_out = any("multi_file_field" in entry for entry in spec.outputs.values())
    has_yxdb_in = any(entry.get("format") == "yxdb" for entry in spec.inputs.values())
    has_excel_in = (
        dynamic_in or needs_excel_in or any(entry.get("format") == "excel" for entry in spec.inputs.values())
    )
    has_csv_in = dynamic_in or any(entry.get("format", "csv") == "csv" for entry in spec.inputs.values())
    has_parquet_in = any(entry.get("format") == "parquet" for entry in spec.inputs.values())
    has_json_in = any(entry.get("format") == "json" for entry in spec.inputs.values())
    has_xml_in = any(entry.get("format") == "xml" for entry in spec.inputs.values())
    has_flat_in = any(entry.get("format") == "flat" for entry in spec.inputs.values())
    has_structured_out = any(entry.get("format") in {"json", "parquet"} for entry in spec.outputs.values())
    has_excel_out = (
        dynamic_out
        or needs_excel_out
        or any(entry.get("format") == "excel" for entry in spec.outputs.values())
    )
    has_csv_out = dynamic_out or any(entry.get("format", "csv") == "csv" for entry in spec.outputs.values())

    from alteryx2python.generator.native_io import effective_table_binding, read_json_table, read_xml_table
    from alteryx2python.tools.dbfileinput import read_csv_text_table, read_excel_table, read_input_files
    from alteryx2python.tools.dbfileoutput import excel_output_selection, prepare_output_frame
    from alteryx2python.tools.table_files import (
        casefold_path,
        mark_consumed_destination,
        mounted_input_path,
        mounted_path_bounds,
        output_file_reference,
        read_structured_file,
        record_completed_file,
        record_output_write,
        resolve_input_pattern,
        validate_wildcard_pattern,
        write_structured_file,
    )

    record_write = io_linker.function(record_output_write) if spec.outputs or mounted else None
    if spec.inputs or spec.outputs:
        sections.append(
            textwrap.dedent(f"""
            def _expand_path_tokens(raw_path: str) -> str:
                if raw_path.lower().startswith("%temp%"):
                    suffix = raw_path[len("%temp%") :].lstrip("\\\\/")
                    return str(Path(os.environ.get("TEMP", ".")) / suffix)
                return raw_path


        """).strip()
        )
    split_sheet = '    if entry.get("format") == "excel":\n        raw = _split_table_reference(raw, "25")[0]'
    if spec.inputs or has_excel_out:
        resolve_pattern = io_linker.function(resolve_input_pattern)
        validate_pattern = io_linker.function(validate_wildcard_pattern)
        mounted_read = ""
        pattern_root = ""
        if mounted:
            mounted_path = io_linker.function(mounted_input_path)
            mount_bounds = io_linker.function(mounted_path_bounds)
            folded_path = io_linker.function(casefold_path)
            sections.append(textwrap.dedent(f"""
                def _input_mount_path(runtime: dict, path: Path) -> tuple[Path, Path | None]:
                    roots = (Path(runtime[key]) for key in ("input_dir", "output_dir") if runtime.get(key))
                    return {mount_bounds}(path, roots)
            """).strip())
            mounted_read = textwrap.dedent(f"""
                runtime = config.get("runtime", {{}})
                if runtime.get("fallback_to_input_dir") and not entry.get("_produced_output"):
                    candidate = input_dir / raw.replace(chr(92), "/")
                    if Path(raw).is_absolute():
                        path, base = _input_mount_path(runtime, candidate)
                        if base is not None:
                            return {folded_path}(path, base=base)
                    return {mounted_path}(raw, candidate, input_dir, runtime.get("input_map"), preserve_live=False)
            """).strip()
            pattern_root = textwrap.dedent("""
                if runtime.get("fallback_to_input_dir") and any(char in path.name for char in "*?"):
                    path, mount_root = _input_mount_path(runtime, path)
            """).strip()

        producer_read = (
            'if producer := entry.get("generated_from_output"):\n'
            '    return resolve_output_path(config, config["outputs"][producer])'
            if spec.outputs else ""
        )
        sections.append(
            textwrap.dedent(f"""
            def resolve_input_path(config: dict, entry: dict) -> Path:
            __PRODUCER_READ__
                input_dir = Path(config.get("runtime", {{}}).get("input_dir") or PACKAGE_DIR)
                param_key = entry.get("parameter")
                answer = config.get("parameters", {{}}).get(param_key) if param_key else None
                if entry.get("parameter_required") and not answer:
                    raise ValueError(f"Required input: {{param_key}}")
                raw = str(answer or entry["path"])
            __SPLIT_SHEET__
                expected_suffix = entry.get("expected_suffix")
                allowed_renamed_excel = entry.get("excel_driver") == "25" and Path(raw).suffix.lower() in {{".xls", ".xlsx", ".xlsm"}}
                if param_key and expected_suffix and not allowed_renamed_excel and Path(raw).suffix.lower() != str(expected_suffix).lower():
                    raise ValueError(f"Input file parameter {{param_key!r}} must have {{expected_suffix}} extension")
                raw = _expand_path_tokens(raw)
                windows_path = PureWindowsPath(raw)
                {validate_pattern}(windows_path)
            __MOUNTED_READ__
                if entry.get("external_path") and not answer and (windows_path.anchor or Path(raw).is_absolute()):
                    if config.get("runtime", {{}}).get("override_external_inputs"):
                        return {resolve_pattern}(input_dir / windows_path.name)
                    return Path(raw)
                candidate = Path(raw)
                if candidate.is_absolute():
                    return {resolve_pattern}(candidate)
                rooted = input_dir / candidate
                if param_key and not any(char in candidate.name for char in "*?") and not rooted.exists() and candidate.is_file():
                    return candidate.resolve()
                return {resolve_pattern}(rooted)


        """).strip()
            .replace("__SPLIT_SHEET__", split_sheet if has_excel_in else "")
            .replace("__PRODUCER_READ__", textwrap.indent(producer_read, "    "))
            .replace("__MOUNTED_READ__", textwrap.indent(mounted_read, "    "))
        )
    if spec.outputs:
        output_reference = io_linker.function(output_file_reference)
        sections.append(
            textwrap.dedent(f"""
            def resolve_output_path(config: dict, entry: dict) -> Path:
                runtime = config.get("runtime", {{}})
                input_dir = Path(runtime.get("input_dir") or PACKAGE_DIR)
                output_dir = Path(runtime.get("output_dir") or (PACKAGE_DIR / "output"))
                use_wf_paths = bool(runtime.get("use_workflow_output_paths", False))
                param_key = entry.get("parameter")
                answer = config.get("parameters", {{}}).get(param_key) if param_key else None
                if entry.get("parameter_required") and not answer:
                    raise ValueError(f"Required input: {{param_key}}")
                raw = {output_reference}(entry, config.get("parameters", {{}}))
            __SPLIT_SHEET__
                expected_suffix = entry.get("expected_suffix")
                if expected_suffix and (param_key or entry.get("format") == "excel") and Path(raw).suffix.lower() != str(expected_suffix).lower():
                    raise ValueError(f"Output destination must have {{expected_suffix}} extension")
                raw = _expand_path_tokens(raw)
                if use_wf_paths:
                    candidate = Path(raw)
                    return candidate.resolve() if candidate.is_absolute() else (input_dir / candidate).resolve()
                filename = PureWindowsPath(raw).name or entry.get("filename") or Path(raw).name
                return (output_dir / filename).resolve()
        """).strip().replace("__SPLIT_SHEET__", split_sheet if has_excel_out else "")
        )

    from alteryx2python.tools.bloboutput import blob_output_destination, write_blob_rows
    from alteryx2python.yxdb_writer import _amp_record, write_yxdb_table

    write_blob = (
        io_linker.function(write_blob_rows)
        if any(entry.get("format") == "blob" for entry in spec.outputs.values())
        else None
    )
    if write_blob:
        from alteryx2python.tools.bloboutput import blob_output_options

        blob_destination = io_linker.function(blob_output_destination)
        blob_options = io_linker.function(blob_output_options)
    yxdb_writer = (
        io_linker.function(write_yxdb_table)
        if any(entry.get("format") == "yxdb" for entry in spec.outputs.values())
        else None
    )
    if yxdb_writer and any(
        entry.get("amp") and not entry.get("compatible") for entry in spec.outputs.values()
    ):
        amp_record = io_linker.function(_amp_record)
        scalar_record = f"{amp_record}_scalar"
        io_linker.definitions[scalar_record] = io_linker.definitions[amp_record].replace(
            f"def {amp_record}(", f"def {scalar_record}(", 1
        )
        io_linker.definitions[amp_record] = textwrap.dedent(f"""
            def {amp_record}(values, fields):
                if all(field["type"] != "FixedDecimal" for field in fields):
                    return {scalar_record}(values, fields)
                body = bytearray()
                for value, field in zip(values, fields, strict=True):
                    if field["type"] != "FixedDecimal":
                        body.extend({scalar_record}((value,), (field,)))
                    elif pd.isna(value):
                        body.append(0x44)
                    else:
                        sign, digits, exponent = value.as_tuple()
                        # The AMP FixedDecimal record stores packed BCD and a separate sign/scale byte.
                        if not 1 <= len(digits) <= 256 or not 0 <= -exponent <= 127:
                            raise ValueError(f"FixedDecimal is outside AMP YXDB bounds: {{value}}")
                        body.extend((0x04, len(digits) - 1, (sign << 7) | -exponent))
                        padded = (*digits, 0) if len(digits) % 2 else digits
                        body.extend((high << 4) | low for high, low in zip(padded[::2], padded[1::2], strict=True))
                return body
        """).strip()
    from alteryx2python.tools.delivery import (
        deliver_event_email,
        deliver_native_email,
        flush_email_deliveries,
        queue_email_delivery,
        render_options,
        render_report,
    )
    from alteryx2python.tools.flat_ascii import read_flat_ascii

    flat_reader = io_linker.function(read_flat_ascii) if has_flat_in else None
    email_event = (
        io_linker.function(deliver_event_email)
        if any(str(event.get("kind", "")).startswith("email") for event in spec.events)
        else None
    )
    native_delivery = io_linker.function(deliver_native_email) if needs_email else None
    render_formats = [fmt for fmt, enabled in (
        ("render_html", needs_render_html), ("render_xlsx", needs_render_xlsx), ("render_pdf", needs_render_pdf)
    ) if enabled]
    dynamic_render = any("render_settings" in entry for entry in spec.outputs.values())
    render = None
    if render_formats:
        fixed = len(render_formats) == 1 and not dynamic_render
        render = io_linker.function(render_report, {"output_format": render_formats[0]} if fixed else None)
    bound_render = (
        io_linker.function(render_options)
        if render and dynamic_render
        else None
    )
    if needs_email:
        queue_email = io_linker.function(queue_email_delivery)
        flush_email = io_linker.function(flush_email_deliveries)
    if spec.inputs:
        read_files = io_linker.function(read_input_files)
        mark_consumed = io_linker.function(mark_consumed_destination)
    if spec.outputs:
        prepare_output = io_linker.function(prepare_output_frame)
        record_completed = io_linker.function(record_completed_file)
    structured_reader = io_linker.function(read_structured_file) if has_parquet_in else None
    json_reader = io_linker.function(read_json_table) if has_json_in else None
    xml_reader = io_linker.function(read_xml_table) if has_xml_in else None
    structured_writer = io_linker.function(write_structured_file) if has_structured_out else None
    yxdb_reader = csv_writer = excel_writer = None
    csv_reader = io_linker.function(read_csv_text_table) if has_csv_in else None
    excel_reader = io_linker.function(read_excel_table) if has_excel_in else None
    if has_excel_in:
        from alteryx2python.tools.dbfileinput import excel_selection_options

        select_excel_runtime = io_linker.function(excel_selection_options)
    if has_yxdb_in:
        from alteryx2python.yxdb_file import read_yxdb_frame

        yxdb_reader = io_linker.function(read_yxdb_frame)
    if has_csv_out:
        from alteryx2python.tools.dbfileoutput import write_delimited_table

        csv_writer = io_linker.function(write_delimited_table)
    from alteryx2python.file_capabilities import split_table_reference

    if has_excel_in or has_excel_out:
        split_reference = io_linker.function(split_table_reference)
    if has_excel_out:
        from alteryx2python.tools.dbfileoutput import excel_append_map, excel_output_mode, publish_workbook

        mode_action = ""
        if excel_actions:
            output_mode = io_linker.function(excel_output_mode)
            mode_action = (
                'if "_action_output_option" in entry:\n'
                f'    mode = {output_mode}({{"format_specific_options": {{"OutputOption": entry["_action_output_option"]}}}})'
            )
        restore_map = ""
        if any("saved_append_map" in entry for entry in spec.outputs.values()):
            append_settings = io_linker.function(excel_append_map)
            restore_map = (
                'elif "saved_append_map" in entry:\n'
                '    import json\n'
                '    saved_map = json.loads(entry["saved_append_map"])\n'
                f'    mapping, fields = {append_settings}({{"format_specific_options": {{"AppendMap": saved_map}}}}, mode=mode)'
            )
        excel_writer = io_linker.function(publish_workbook)
        output_selection = io_linker.function(excel_output_selection)
    if dynamic_in or dynamic_out:
        table_binding = io_linker.function(effective_table_binding)
    if multi_file_out:
        from alteryx2python.tools.dbfileoutput import (
            multi_file_partitions,
            validate_multi_file_paths,
            write_excel_partitions,
        )

        excel_partitions = io_linker.function(write_excel_partitions) if has_excel_out else None

        output_selection = io_linker.function(excel_output_selection)
        partitions = io_linker.function(multi_file_partitions)
        validate_paths = io_linker.function(validate_multi_file_paths)
    helper_position = len(sections)
    if has_excel_in or has_excel_out:
        sections.append(f"_split_table_reference = {split_reference}")
    if record_write and record_write != "record_output_write":
        sections.append(f"record_output_write = {record_write}")
    if dynamic_in or dynamic_out:
        sections.append(f"apply_table_binding = {table_binding}")

    if email_event or native_delivery:
        sections.append(textwrap.dedent("""
            def _email_is_draft(entry):
                mode = entry.get("mode", "draft")
                if mode not in ("draft", "smtp"):
                    raise ValueError("Email mode in config.toml must be draft or smtp")
                return mode == "draft"
        """).strip())
    if email_event:
        sections.append(f"_deliver_email_message = {email_event}")
    if native_delivery:
        sections.append(f"queue_email_delivery = {queue_email}\nflush_email_deliveries = {flush_email}")
        sections.append(
            textwrap.dedent(f"""
            def _deliver_output_email(frame, config, entry, output_paths):
                runtime = config.get("runtime", {{}})
                input_dir = Path(runtime.get("input_dir") or PACKAGE_DIR)
                output_dir = Path(runtime.get("output_dir") or (PACKAGE_DIR / "output"))
                draft = _email_is_draft(entry)
                destination = (resolve_output_path(config, entry) if entry.get("path") else
                               output_dir / entry["filename"]) if draft else None
                aliases = {{}}
                recorded = dict(output_paths or {{}})
                for key, path in (output_paths or {{}}).items():
                    if path is None:
                        continue
                    source = config["outputs"].get(key, {{}})
                    recorded.setdefault(Path(path).name, path)
                    for name in (source.get("path"), source.get("filename")):
                        if name:
                            aliases[os.path.normcase(os.path.normpath(name))] = path
                            recorded.setdefault(name, path)
                paths = {native_delivery}(
                    frame, entry, "html-draft-v1" if draft else "html-smtp-v1", input_dir, output_dir,
                    destination=destination, output_paths=recorded, attachment_aliases=aliases, runtime=runtime,
                )
                return paths[0] if paths else None
        """).strip()
        )

    # Emit only the input reader branches required by this workflow's configured inputs.
    if spec.inputs:
        read_branches: list[str] = []
        if has_yxdb_in:
            read_branches.append(
                'if fmt == "yxdb":\n'
                "    from ._yxdb_amp import is_amp_yxdb, read_amp_yxdb\n"
                "    if is_amp_yxdb(path):\n"
                "        schema, rows = read_amp_yxdb(path)\n"
                '        df = pd.DataFrame(rows[:nrows], columns=[field["name"] for field in schema], dtype=object)\n'
                '        df.attrs["alteryx_schema"] = schema\n'
                "    else:\n"
                f"        df = {yxdb_reader}(path, limit=nrows)"
            )
        if json_reader:
            keyword = "elif" if read_branches else "if"
            read_branches.append(
                f'{keyword} fmt == "json":\n'
                f'    df = {json_reader}(path, nrows, encoding=entry["encoding"],\n'
                '        structured=entry["json_structured"], single_field=entry["json_single_field"])'
            )
        if xml_reader:
            keyword = "elif" if read_branches else "if"
            read_branches.append(
                f'{keyword} fmt == "xml":\n'
                f'    df = {xml_reader}(path, nrows, element=entry["xml_element"], parse_root=entry["xml_parse_root"],\n'
                '        child_values=entry["xml_child_values"], outer=entry["xml_outer"])'
            )
        if has_parquet_in:
            keyword = "elif" if read_branches else "if"
            read_branches.append(
                f'{keyword} fmt == "parquet":\n    df = {structured_reader}(path, fmt, nrows)'
            )
        if flat_reader:
            keyword = "elif" if read_branches else "if"
            read_branches.append(
                f'{keyword} fmt == "flat":\n'
                f'    df = {flat_reader}(path, layout_xml=entry.get("flat_layout_xml", ""),\n'
                '        layout_base_dir=input_dir, encoding=entry.get("encoding"), nrows=nrows, skiprows=skiprows)'
            )
        if has_excel_in:
            keyword = "elif" if read_branches else "if"
            read_branches.append(
                f'{keyword} fmt == "excel":\n'
                f"    df = {excel_reader}(\n"
                "        path, header=header, skiprows=skiprows, nrows=nrows,\n"
                '        sheet_name=entry.get("sheet_name", 0), usecols=entry.get("usecols"),\n'
                '        defined_name=entry.get("defined_name"), sheet_list=entry.get("sheet_list", False),\n'
                '        allow_legacy_xls=entry.get("allow_legacy_xls", False),\n'
                '        allow_single_sheet_fallback=entry.get("allow_single_sheet_fallback", False),\n'
                "    )"
            )
        if has_csv_in:
            csv_call = (
                f"df = {csv_reader}(\n"
                '    path, encoding=entry.get("encoding") or None, delimiter=entry.get("delimiter", ","),\n'
                "    header=header, skiprows=skiprows, nrows=nrows,\n"
                '    field_length=entry.get("field_length", 254) if fmt == "csv" else None,\n'
                '    **{key: entry[key] for key in ("quoting", "quotechar", "on_bad_lines", "quote_record_break") if key in entry},\n'
                ")"
            )
            if read_branches:
                read_branches.append("else:\n" + textwrap.indent(csv_call, "    "))
            else:
                read_branches.append(csv_call)
        else:
            if read_branches:
                read_branches.append('else:\n    raise ValueError(f"Unsupported input format: {fmt}")')
            else:
                read_branches.append('raise ValueError(f"Unsupported input format: {fmt}")')

        read_dispatch = textwrap.indent("\n".join(read_branches), "    ")
        sections.append(
            textwrap.dedent(
                """
                def _read_input_file(path, entry, input_dir):
                    fmt = entry.get("format", "csv")
                    has_header = bool(entry.get("has_header", True))
                    header = 0 if has_header else None
                    skiprows = int(entry.get("skip_rows", 0))
                    nrows = entry.get("max_rows")
                __READ_DISPATCH__
                    return df


                def _apply_column_aliases(df: pd.DataFrame, aliases: dict, key: str) -> pd.DataFrame:
                    if not aliases:
                        return df
                    if not isinstance(aliases, dict):
                        raise ValueError(f"Input {key!r} column_aliases must be a mapping")
                    columns = list(df.columns)
                    col_set = set(columns)
                    active_renames: dict[str, str] = {}
                    for raw_src, raw_dst in aliases.items():
                        src, dst = str(raw_src), str(raw_dst)
                        if src == dst:
                            continue
                        if src in col_set:
                            active_renames[src] = dst
                        elif dst not in col_set:
                            raise ValueError(f"Input {key!r} column alias source {src!r} not found (target {dst!r} also absent)")
                    if not active_renames:
                        return df
                    for src, dst in active_renames.items():
                        if dst in col_set and dst not in active_renames:
                            raise ValueError(f"Input {key!r} column alias collision: both {src!r} and {dst!r} exist")
                    renamed_columns = [active_renames.get(col, col) for col in columns]
                    if len(set(renamed_columns)) != len(renamed_columns):
                        seen: set[str] = set()
                        dups = [col for col in renamed_columns if col in seen or seen.add(col)]
                        raise ValueError(f"Input {key!r} column alias collision: duplicate target {dups[0]!r}")
                    out = df.rename(columns=active_renames)
                    if "alteryx_schema" in df.attrs:
                        out.attrs["alteryx_schema"] = [
                            {**field, "name": active_renames.get(field["name"], field["name"])}
                            for field in df.attrs["alteryx_schema"]
                        ]
                    return out


                def read_input_table(config: dict, key: str, *, audit=None, tool_label: str = "") -> pd.DataFrame:
                    t0 = time.perf_counter()
                    entry = config["inputs"][key]
                    if not entry.get("path") and not entry.get("generated_from_output") and not entry.get("parameter"):
                        raise ValueError(f"Set inputs.{key}.path in config.toml before running")
                __SELECT_EXCEL_RUNTIME__
                    path = resolve_input_path(config, entry)
                    if entry.get("saved_biff97_file") and not any(char in path.name for char in "*?") and not path.exists():
                        raise FileNotFoundError(f"Excel conversion replacement is missing: {path} (saved source: {entry['saved_biff97_file']})")
                    runtime = config.get("runtime", {})
                    input_dir = Path(runtime.get("input_dir") or PACKAGE_DIR)
                    mount_root = None
                __PATTERN_ROOT__
                    matched_files = []
                    try:
                        df = __READ_FILES__(
                            path, _read_input_file, entry=entry, input_dir=input_dir,
                            name_mode=entry.get("filename_mode", "none"),
                            recursive=entry.get("search_subdirs", False),
                            directory_order=entry.get("directory_order", False),
                            matched_files=matched_files,
                            mount_root=mount_root,
                        )
                    except FileNotFoundError as exc:
                        relative = Path(entry["path"])
                        if (not relative.anchor and len(relative.parts) > 1
                                and Path(relative.parts[0]) == Path(input_dir.name)
                                and path == __RESOLVE_INPUT_PATTERN__(input_dir / relative)):
                            raise FileNotFoundError(
                                f"{exc}. Pass {str(input_dir.parent)!r} as --input-dir "
                                f"or update the path for {key!r} in config.toml."
                            ) from exc
                        raise
                    except (ValueError, OSError) as exc:
                        if entry.get("format") != "excel":
                            raise
                        raise ValueError(f"{tool_label or 'Input Data'} [inputs.{key}] {path}: {exc}") from exc
                    if aliases := entry.get("column_aliases"):
                        df = _apply_column_aliases(df, aliases, key)
                    for file in matched_files:
                        __MARK_CONSUMED__(runtime, file)
                    if audit is not None:
                        audit.record_io("input", key, tool_label, df, path, (time.perf_counter() - t0) * 1000.0,
                                        matched=len(matched_files))
                    return df
                """
            )
            .strip()
            .replace("__READ_DISPATCH__", read_dispatch)
            .replace("__READ_FILES__", read_files)
            .replace("__PATTERN_ROOT__", textwrap.indent(pattern_root, "    "))
            .replace("__MARK_CONSUMED__", mark_consumed)
            .replace("__RESOLVE_INPUT_PATTERN__", resolve_pattern)
            .replace(
                "__SELECT_EXCEL_RUNTIME__",
                textwrap.indent(
                    textwrap.dedent(f"""
                    if entry.get("format") == "excel":
                        answer = config.get("parameters", {{}}).get(entry.get("parameter"))
                        _, marker, selector = _split_table_reference(answer, "25")
                        if marker:
                            entry = dict(entry)
                            limit = entry.get("selector_max_rows", -1)
                            selected = {select_excel_runtime if has_excel_in else None}(selector, {{
                                "skiprows": entry.get("selector_skip_rows", 0),
                                "nrows": None if limit == -1 else limit,
                                "header": 0 if entry.get("has_header", True) else None,
                            }})
                            for name in ("sheet_name", "defined_name", "usecols", "sheet_list"):
                                entry.pop(name, None)
                                if name in selected:
                                    entry[name] = selected[name]
                            entry.update(skip_rows=selected["skiprows"], max_rows=selected["nrows"])
                """).strip(),
                    "    ",
                )
                if has_excel_in
                else "",
            )
        )

    if spec.references:
        sections.append(
            textwrap.dedent(
                """
                def read_reference_table(config: dict, key: str, *, audit=None, tool_label: str = "") -> pd.DataFrame:
                    t0 = time.perf_counter()
                    entry = config["references"][key]
                    rel_path = Path(entry["path"])
                    path = rel_path if rel_path.is_absolute() else (PACKAGE_DIR / rel_path)
                    df = pd.read_csv(path, dtype=object, keep_default_na=False)
                    for col, indices in (entry.get("null_rows") or {}).items():
                        if col in df.columns:
                            df.loc[indices, col] = None
                    __RESTORE_REFERENCE_TYPES__
                    if audit is not None:
                        audit.record_io("reference", key, tool_label, out_df, path, (time.perf_counter() - t0) * 1000.0)
                    return out_df


                def _restore_reference_types(df: pd.DataFrame, entry: dict) -> pd.DataFrame:
                    dtypes = entry.get("dtypes") or {}
                    result: dict[str, pd.Series] = {}
                    for col in entry.get("columns", list(df.columns)):
                        target_dtype = dtypes.get(col, "object")
                        series = df[col]
                        if target_dtype in {"int64", "Int64", "Int32", "Int16", "UInt8"}:
                            parsed = []
                            has_null = False
                            for v in series:
                                if v is None or v == "" or pd.isna(v):
                                    parsed.append(pd.NA)
                                    has_null = True
                                else:
                                    s = str(v).strip()
                                    try:
                                        parsed.append(int(s))
                                    except ValueError:
                                        try:
                                            f = float(s)
                                            parsed.append(int(f) if f.is_integer() else pd.NA)
                                            if not f.is_integer():
                                                has_null = True
                                        except ValueError:
                                            parsed.append(pd.NA)
                                            has_null = True
                            use_dtype = "int64" if target_dtype == "int64" and not has_null else (
                                "Int64" if target_dtype == "int64" else target_dtype
                            )
                            result[col] = pd.Series(parsed, index=series.index, dtype=use_dtype)
                        elif target_dtype in {"float64", "Float64"}:
                            result[col] = pd.to_numeric(series.replace("", pd.NA), errors="coerce").astype("float64")
                        elif target_dtype in {"bool", "boolean"}:
                            mapped = series.map(
                                lambda v: pd.NA if v is None or v == "" else str(v).strip().lower() in {"true", "1"}
                            )
                            result[col] = mapped.astype("boolean" if mapped.isna().any() or target_dtype == "boolean" else "bool")
                        elif target_dtype.startswith("datetime64"):
                            result[col] = pd.to_datetime(series.replace("", pd.NA), errors="coerce").astype(target_dtype)
                        else:
                            result[col] = series.astype(target_dtype)
                    out_df = pd.DataFrame(result)
                    if schema := entry.get("schema"):
                        out_df.attrs["alteryx_schema"] = schema
                    return out_df
                """
            )
            .strip()
            .replace("    __RESTORE_REFERENCE_TYPES__", textwrap.indent(restore_reference_types, "    "))
        )

    # Output writer
    if spec.outputs:
        output_type = "Path | dict[Path, str | None] | None" if render else "Path | None"
        writer_code = textwrap.dedent(
            f"""
            def _write_output_impl(out_df: pd.DataFrame, config: dict, entry: dict, *, logical_reference=None, label="") -> {output_type}:
                fmt = entry.get("format", "csv")
                runtime = config.get("runtime", {{}})
                logical_base = entry.get("logical_base")
                if logical_reference is None:
                    logical_reference = {output_reference}(entry, config.get("parameters", {{}}), logical=True)

                def record(path, *, sheet_name=None):
                    {record_completed}(runtime, logical_reference, logical_base, path)
                    {record_write}(runtime, path, fmt, frame=out_df, sheet_name=sheet_name)
                    return path
            """
        ).strip()

        if write_blob:
            writer_code += "\n\n" + textwrap.indent(
                textwrap.dedent(f"""
                if fmt == "blob":
                    input_dir = Path(runtime.get("input_dir") or PACKAGE_DIR)
                    output_dir = Path(runtime.get("output_dir") or (PACKAGE_DIR / "output"))
                    root, preserve_subdirs = {blob_destination}(
                        output_dir, runtime.get("use_workflow_output_paths"),
                        capture_root=entry.get("capture_output_root"), capture_dir=runtime.get("capture_output_dir"),
                    )
                    options = {blob_options}({{
                        "file_name": entry["path"],
                        "blob_field": entry["blob_field"],
                        "modify_method": entry["modify_method"],
                        "modify_filename_field": entry["filename_field"],
                    }})
                    paths = {write_blob}(out_df, input_dir, *options, output_root=root,
                                         preserve_subdirs=preserve_subdirs, runtime=runtime,
                                         logical_filename=logical_reference, logical_base=logical_base)
                    for path in paths:
                        {record_write}(runtime, path, fmt, kind="blob")
                    return paths[-1] if paths else output_dir
            """).strip(),
                "    ",
            )

        if has_excel_out:
            writer_code += "\n\n" + textwrap.indent(
                textwrap.dedent(
                    f"""
                    if fmt == "excel":
                        path = resolve_output_path(config, entry)
                        sheet_name = str(entry.get("sheet_name") or "Sheet1")
                        cell_range = entry.get("cell_range")
                        answer = config.get("parameters", {{}}).get(entry.get("parameter"))
                        _, marker, selector = _split_table_reference(answer, "25")
                        if marker:
                            sheet_name, cell_range = {output_selection}(selector)
                        has_header = bool(entry.get("has_header", True))
                        seed = _excel_seed(config, entry)
                        touched = config.get("runtime", {{}}).get("_touched_excel_outputs")
                        mode = entry.get("excel_mode")
                        mapping, fields = entry.get("append_map"), entry.get("append_fields", ())
                        __MODE_ACTION__
                        if mode not in ("append", "delete_and_append"):
                            mapping, fields = None, ()
                        __RESTORE_MAP__
                        path, sheet_name = {excel_writer}(
                            path, out_df, sheet_name, header=has_header,
                            recover=entry.get("recover_excel_conflicts", False), label=label,
                            replace_sheet=bool(entry.get("replace_sheet")), sheet_index=entry.get("sheet_index"),
                            mode=mode, cell_range=cell_range, initial_workbook=seed,
                            preserve_format=bool(entry.get("preserve_format", True)),
                            native_integer_style=entry.get("native_integer_style", False),
                            append_map=mapping, append_fields=fields,
                            expected_suffix=entry.get("expected_suffix"),
                            start_from_seed=bool(seed and (touched is None or path not in touched)),
                        )
                        if touched is not None:
                            touched.add(path)
                        return record(path, sheet_name=sheet_name)
                    """
                ).strip().replace("    __MODE_ACTION__\n", textwrap.indent(mode_action + "\n", "    ") if mode_action else "")
                .replace("    __RESTORE_MAP__\n", textwrap.indent(restore_map + "\n", "    ") if restore_map else ""),
                "    ",
            )

        if render:
            render_binding = (
                (
                    'if "render_settings" in entry:\n'
                    '        settings = {**entry["render_settings"], "output_file": entry["path"]}\n'
                    f'        entry = {{**entry, **{bound_render}(settings, entry["render_default"])}}'
                )
                if bound_render
                else ""
            )
            writer_code += "\n\n" + textwrap.indent(
                textwrap.dedent(
                    f"""
                    if fmt in {tuple(render_formats)!r}:
                        __RENDER_BINDING__
                        workflow_base = Path(runtime.get("input_dir") or PACKAGE_DIR) if runtime.get("use_workflow_output_paths") else None
                        paths = {render}(out_df, resolve_output_path(config, entry), entry, workflow_base=workflow_base)
                        for path in paths:
                            {record_write}(runtime, path, fmt, kind="render")
                        return paths
                    """
                )
                .strip()
                .replace("__RENDER_BINDING__", render_binding),
                "    ",
            )

        if has_structured_out:
            writer_code += (
                '\n\n    if fmt in {"json", "parquet"}:\n'
                "        path = resolve_output_path(config, entry)\n"
                f"        {structured_writer}(path, out_df, fmt)\n"
                "        return record(path)"
            )
        if yxdb_writer:
            writer_code += "\n\n" + textwrap.indent(
                textwrap.dedent(f"""
                if fmt == "yxdb":
                    path = resolve_output_path(config, entry)
                    fields = []
                    for field in out_df.attrs.get("alteryx_schema", []):
                        if field["type"] == "FixedDecimal" and "." in str(field.get("size", "")):
                            width, scale = str(field["size"]).split(".")
                            field = dict(field, size=int(width), scale=int(scale))
                        fields.append(field)
                    if fields:
                        out_df = out_df.copy(deep=False)
                        out_df.attrs["alteryx_schema"] = fields
                    {yxdb_writer}(path, out_df, amp=entry["amp"], compatible=entry["compatible"],
                        save_source=entry["save_source"], text_input=entry["text_input"])
                    return record(path)
            """).strip(),
                "    ",
            )
        if has_csv_out:
            writer_code += "\n\n" + textwrap.indent(
                textwrap.dedent(
                    f"""
                    path = resolve_output_path(config, entry)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    delimiter = str(entry.get("delimiter", ","))
                    encoding = str(entry.get("encoding", "utf-8"))
                    has_header = bool(entry.get("has_header", True))
                    line_terminator = str(entry.get("line_terminator", "\\n"))
                    {csv_writer}(path, out_df, header=has_header, delimiter=delimiter,
                               line_ending=line_terminator, encoding=encoding,
                               quote_mode=entry.get("quote_mode", "false"), midnight_as_date=True,
                               native_rendering=True)
                    return record(path)
                    """
                ).strip(),
                "    ",
            )
        else:
            writer_code += '\n\n    raise ValueError(f"Unsupported output format: {fmt}")'
        if multi_file_out:
            writer_code += (
                "\n\n\n"
                + textwrap.dedent(f"""
                def _write_multi_file(frame, config, entry, key, audit, tool_label, started):
                    fmt = entry["format"]
                    excel = fmt == "excel"
                    runtime = config.get("runtime", {{}})
                    groups = list({partitions}(
                        frame, entry["multi_file_template"], entry["multi_file_field"],
                        entry["multi_file_mode"], entry["keep_file_field"], entry.get("expected_suffix", ".csv"),
                        excel=excel, migrate_biff97=entry.get("migrate_biff97", False),
                    ))
                    paths = [resolve_output_path(config, {{**entry, "path": name}}) for name, _, _ in groups]
                    if excel:
                        sheets = {excel_partitions}(
                            paths, groups, mode=entry["excel_mode"], header=bool(entry.get("has_header", True)),
                            recover=entry.get("recover_excel_conflicts", False), label=tool_label or key,
                            preserve_format=bool(entry.get("preserve_format", True)),
                            native_integer_style=entry.get("native_integer_style", False),
                            append_map=entry.get("append_map"), append_fields=entry.get("append_fields", ()),
                            expected_suffix=entry.get("expected_suffix"),
                            initial_workbook=_excel_seed(config, entry),
                            touched=runtime.get("_touched_excel_outputs"),
                        )
                    else:
                        {validate_paths}(paths)
                        sheets = [None] * len(paths)
                    for path, (name, _, rows), sheet in zip(paths, groups, sheets, strict=True):
                        if not excel:
                            _write_output_impl(rows, config, {{**entry, "path": name}}, logical_reference=name)
                        else:
                            {record_completed}(runtime, name, entry.get("logical_base"), path)
                            {record_write}(runtime, path, fmt, frame=rows, sheet_name=sheet)
                        if audit is not None:
                            audit.record_io("output", key, tool_label, rows, path, (time.perf_counter() - started) * 1000.0)
                    if not paths and audit is not None:
                        audit.record_io("output", key, tool_label, frame, None,
                                        (time.perf_counter() - started) * 1000.0, matched=0, skipped=1)
                    return paths[-1] if paths else None
            """).strip()
            )
        if has_excel_out:
            writer_code = (
                textwrap.dedent("""
                def _excel_seed(config, entry):
                    if seed := entry.get("initial_workbook"):
                        path, _, _ = _split_table_reference(seed, "25")
                        return resolve_input_path(config, {"path": path})

            """).lstrip()
                + "\n"
                + writer_code
            )
        writer_code += "\n\n\n" + textwrap.dedent(
            """
            def write_output_table(
                df: pd.DataFrame,
                config: dict,
                key: str,
                *,
                audit=None,
                tool_label: str = "",
                output_paths=None,
            ) -> Path:
                t0 = time.perf_counter()
                entry = config["outputs"][key]
            __EMAIL_DISPATCH__
                out_df = __PREPARE_OUTPUT__(df, entry.get("max_rows"), entry.get("suppress_blank_file"))
                if out_df is None:
                    if audit is not None:
                        audit.record_io("output", key, tool_label, df.iloc[:0], None,
                                        (time.perf_counter() - t0) * 1000.0, matched=0, skipped=1)
                    return None
            __MULTI_FILE_DISPATCH__
                written_path = _write_output_impl(out_df, config, entry, label=tool_label or key)
                if audit is not None:
                    audit.record_io("output", key, tool_label, out_df, written_path, (time.perf_counter() - t0) * 1000.0)
            __RENDER_RESULT__
                return written_path
            """
        ).strip().replace(
            "__RENDER_RESULT__",
            "    if isinstance(written_path, dict):\n"
            "        return next(iter(written_path)) if len(written_path) == 1 else None"
            if render else "",
        ).replace("__PREPARE_OUTPUT__", prepare_output).replace(
            "__EMAIL_DISPATCH__",
            '    if entry["format"].startswith("email_"):\n'
            "        path = _deliver_output_email(df, config, entry, output_paths)\n"
            "        if audit is not None and path is not None:\n"
            '            audit.record_io("output", key, tool_label, df, path, (time.perf_counter() - t0) * 1000.0)\n'
            "        return path"
            if needs_email
            else "",
        ).replace(
            "__MULTI_FILE_DISPATCH__",
            '    if "multi_file_field" in entry:\n'
            "        return _write_multi_file(out_df, config, entry, key, audit, tool_label, t0)"
            if multi_file_out
            else "",
        )
        sections.append(writer_code)

    if needs_commands or any(e.get("kind") == "command" for e in spec.events):
        sections.append(
            textwrap.dedent(
                """
                def run_allowlisted_command(
                    program: str,
                    arguments: str,
                    working_dir: Path,
                    allowed_commands: list[str] | tuple[str, ...],
                    timeout: int = 30,
                ) -> None:
                    prog_path = Path(program)
                    allowed_resolved = {Path(item).resolve() for item in allowed_commands}
                    allowed_names = {str(item).lower() for item in allowed_commands}
                    resolved_prog = prog_path.resolve() if prog_path.exists() else None
                    if (resolved_prog not in allowed_resolved) and (program.lower() not in allowed_names):
                        raise PermissionError(f"Command is not in allowed_commands: {program}")
                    working_dir.mkdir(parents=True, exist_ok=True)
                    argv = [str(resolved_prog or program), *shlex.split(arguments, posix=(os.name != "nt"))]
                    argv = [part.strip(\'"\') if os.name == "nt" and len(part) >= 2 and part[0] == part[-1] == \'"\' else part for part in argv]
                    subprocess.run(argv, cwd=str(working_dir), check=True, timeout=timeout)
                """
            ).strip()
        )

    if any(e.get("kind") == "logging" for e in spec.events):
        sections.append(
            textwrap.dedent(
                """
                def configure_workflow_logging(path: Path | None, columns_path: Path | None = None) -> None:
                    if columns_path is not None and path is None:
                        raise ValueError("--workflow-log-columns requires --workflow-log")
                    columns = json.loads(columns_path.read_text(encoding="utf-8-sig")) if columns_path else None

                    class _CsvFormatter(logging.Formatter):
                        def format(self, record: logging.LogRecord) -> str:
                            payload = json.loads(record.getMessage())
                            stream = io.StringIO(newline="")
                            csv.writer(stream).writerow(payload[k] for k in (columns or []))
                            return stream.getvalue().removesuffix("\\r\\n")

                    logger = logging.getLogger("workflow.audit")
                    logger.handlers.clear()
                    handler = logging.FileHandler(path, encoding="utf-8") if path else logging.StreamHandler()
                    handler.setFormatter(_CsvFormatter() if columns is not None else logging.Formatter("%(message)s"))
                    logger.addHandler(handler)
                    logger.setLevel(logging.INFO)
                    logger.propagate = False


                def _emit_workflow_log(
                    run_meta: tuple[str, str],
                    workflow_name: str,
                    event_id: str,
                    working_dir: Path,
                    warning_count: int,
                    error_count: int,
                    error: BaseException | None = None,
                ) -> None:
                    run_id, started_at = run_meta
                    payload = {
                        "run_id": run_id,
                        "workflow": workflow_name,
                        "event_id": event_id,
                        "started_at": started_at,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                        "status": "failed" if error is not None else "success",
                        "server": os.environ.get("ALTERYX_LOG_SERVER"),
                        "user": os.environ.get("USERNAME") or os.environ.get("USER"),
                        "computer_name": socket.gethostname(),
                        "working_dir": str(working_dir),
                        "warning_count": warning_count,
                        "error_count": error_count,
                        "conversion_error_count": None,
                        "error_type": type(error).__name__ if error is not None else None,
                        "error": str(error) if error is not None else None,
                    }
                    logger = logging.getLogger("workflow.audit")
                    logger.log(logging.ERROR if error is not None else logging.INFO, json.dumps(payload, ensure_ascii=False))
                """
            ).strip()
        )

    if needs_events:
        has_log_ev = any(e.get("kind") == "logging" for e in spec.events)
        sections.append(
            textwrap.dedent(
                f"""
                NON_BLOCKING_WORKFLOW_EVENTS = True


                def _run_event_hooks(config: dict, phase: str, captured_warnings, error: BaseException | None = None, run_meta=None) -> None:
                    hooks = config.get("events", {{}}).get("hooks", [])
                    if not hooks:
                        return
                    runtime = config.get("runtime", {{}})
                    input_dir = Path(runtime.get("input_dir") or PACKAGE_DIR)
                    output_dir = Path(runtime.get("output_dir") or (PACKAGE_DIR / "output"))
                    params = {{k: str(v) for k, v in config.get("parameters", {{}}).items()}}
                    warning_count = len(captured_warnings)
                    warned = warning_count > 0
                    active_timings = {{"before"}} if phase == "before" else (
                        {{"after", "failure", "failure_or_warnings"}} if phase == "failure" else
                        {{"after", "success", "warnings" if warned else "clean_success", *({{"failure_or_warnings"}} if warned else set())}}
                    )

                    def fmt_str(template: str) -> str:
                        try:
                            return template.format(**params)
                        except KeyError:
                            return template

                    for hook in hooks:
                        if hook.get("when") not in active_timings:
                            continue
                        try:
                            kind = hook.get("kind", "command")
                            if kind == "logging":
                                {"_emit_workflow_log(run_meta, hook.get('workflow_name', 'workflow'), str(hook['id']), input_dir, warning_count, int(error is not None), error)" if has_log_ev else "pass"}
                            elif kind in {{"email_draft", "email_smtp"}}:
                                atts = []
                                for spec_att in hook.get("attachments", []):
                                    if str(spec_att).startswith("output:"):
                                        atts.append(output_dir / str(spec_att)[7:])
                                    else:
                                        atts.append(input_dir / fmt_str(str(spec_att)))
                                dest = (output_dir / (hook.get("draft_filename") or f"event-{{hook['id']}}.eml")) if _email_is_draft(hook) else None
                                _deliver_email_message(
                                    fmt_str(hook.get("sender", "")),
                                    fmt_str(hook.get("recipient", "")),
                                    fmt_str(hook.get("subject", "")),
                                    fmt_str(hook.get("body", "")),
                                    atts,
                                    dest,
                                    is_html=False,
                                    host=fmt_str(hook.get("host", "")),
                                    port=fmt_str(str(hook.get("port", ""))),
                                    security=fmt_str(hook.get("security", "")),
                                    authentication=bool(hook.get("authentication", False)),
                                    username=fmt_str(hook.get("username", "")),
                                    workflow_name=hook.get("workflow_name", "workflow"),
                                    working_dir=runtime.get("event_working_dir") or input_dir,
                                    warnings=[item.message for item in captured_warnings],
                                    error=error,
                                )
                            else:
                                prog = fmt_str(str(hook.get("program", "")))
                                if not Path(prog).is_absolute() and (input_dir / prog).is_file():
                                    prog = str((input_dir / prog).resolve())
                                work_dir_raw = fmt_str(str(hook.get("working_dir", "")))
                                ev_dir = Path(runtime["event_working_dir"]) if runtime.get("event_working_dir") else (
                                    (input_dir / work_dir_raw) if work_dir_raw else input_dir
                                )
                                run_allowlisted_command(
                                    prog,
                                    fmt_str(str(hook.get("arguments", ""))),
                                    ev_dir,
                                    runtime.get("allowed_commands", ()),
                                    int(hook.get("timeout", 30)),
                                )
                        except Exception as hook_error:
                            if not runtime.get("non_blocking_events", False):
                                raise
                            message = f"Workflow event {{hook.get('id')}} ({{hook.get('when')}}) failed: {{hook_error}}"
                            logging.getLogger(__name__ + ".events").warning(message)
                            warnings.warn(message, RuntimeWarning)


                @contextmanager
                def workflow_lifecycle(config: dict):
                    run_meta = {"(str(uuid4()), datetime.now(timezone.utc).isoformat())" if has_log_ev else "None"}
                    with warnings.catch_warnings(record=True) as captured_warnings:
                        warnings.simplefilter("always", RuntimeWarning)
                        try:
                            _run_event_hooks(config, "before", captured_warnings, None, run_meta)
                            yield captured_warnings
                        except Exception as exc:
                            try:
                                _run_event_hooks(config, "failure", captured_warnings, exc, run_meta)
                            except BaseException as hook_error:
                                logging.getLogger(__name__ + ".events").warning(
                                    "Failure workflow event dispatch failed: %s", hook_error
                                )
                            raise
                        else:
                            _run_event_hooks(config, "success", captured_warnings, None, run_meta)
                """
            ).strip()
        )

    roots = {n.id for n in ast.walk(ast.parse("\n\n".join(sections))) if isinstance(n, ast.Name)}
    io_linker.retain_dependencies(roots, shared=shared_helpers)
    imports.extend(io_linker.imports)
    if io_linker.definitions:
        sections.insert(helper_position, "\n\n".join(io_linker.definitions.values()))
    ordered_imports = sorted(
        set(imports), key=lambda line: (not line.startswith("from __future__ import "), line)
    )
    sections[0] += "\n\n" + "\n".join(ordered_imports)
    return "\n\n\n".join(sections) + "\n"
