from __future__ import annotations

from typing import Any
from pathlib import Path, PureWindowsPath
import warnings
from zipfile import BadZipFile

import pandas as pd

from alteryx2python.comparison.schema_diff import snapshot_schema
from alteryx2python.file_capabilities import resolve_file_capability, restore_biff97_input, split_table_reference, xlsx_replacement_reference
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.csv_input import read_csv_input
from alteryx2python.tools.dbfileinput import (
    _delimiter, _encoding, _header_row, _import_line, _option, _record_limit,
    csv_input_options, flat_input_options, input_file_options, read_excel_selection,
)
from alteryx2python.tools.flat_ascii import read_flat_ascii
from alteryx2python.tools.table_files import (
    EXCEL_SUFFIXES, add_input_filename, completed_file, mark_consumed_destination, mounted_input_path,
)
from alteryx2python.yxdb_file import read_yxdb_frame


READ_LIST_ACTIONS = {"Path", "Prefix", "Suffix", "FileName"}


def read_list_options(config, *, allow_legacy_xls=None):
    mode, action = config.get("mode"), config.get("read_list_type")
    if mode != "ReadList" or action not in READ_LIST_ACTIONS:
        raise NotImplementedError(f"Dynamic Input requires a supported ReadList action, got {mode!r} / {action!r}")
    template = config.get("input_configuration", {})
    if allow_legacy_xls:
        template = restore_biff97_input(template)
        config = {**config, "input_configuration": template}
    reference = template.get("file", "")
    spec = resolve_file_capability("DynamicInput", config, allow_legacy_xls=allow_legacy_xls)
    if not spec.supported:
        raise NotImplementedError(f"Dynamic Input template format is unsupported: {spec.suffix or 'unspecified'}. {spec.reason_detail}")
    if spec.format_name == "excel" and action != "Path" and not spec.selector:
        raise NotImplementedError("Dynamic Input workbook name actions require a saved worksheet selector")
    filename_mode, _ = input_file_options(template)
    field = config.get("read_list_field")
    if not field:
        raise ValueError("Dynamic Input requires a ReadList_Field")
    behaviour = (config.get("error_behaviour") or "Error").strip().lower()
    if behaviour not in {"error", "warning"}:
        raise NotImplementedError(f"Unsupported Dynamic Input ErrorBehaviour: {behaviour!r}")
    options = {
        "header": 0 if _header_row(template) else None,
        "skiprows": max(_import_line(template) - 1, 0),
        "nrows": _record_limit(template),
        "filename_mode": filename_mode,
    }
    if spec.format_name == "csv":
        delimiter = "\t" if spec.suffix == ".tsv" and not _option(template, "Delimeter") else _delimiter(template)
        options.update(delimiter=delimiter, encoding=_encoding(template), **csv_input_options(template))
    elif spec.format_name == "flat":
        options.update(flat_input_options(template, spec), file_family="flat")
    elif spec.format_name == "yxdb":
        options = {"nrows": options["nrows"], "filename_mode": filename_mode}
    elif spec.subtype == "xls97":
        options["allow_legacy_xls"] = True
    if spec.format_name == "excel":
        options["excel_driver"] = spec.format_id
    if "_saved_biff97_file" in template:
        options["migrate_biff97"] = True
    return field, reference, behaviour, options


def dynamic_source_reference(value, template, action, *, fallback_to_input_dir: bool = False):
    if action == "Path":
        return value
    filename, separator, sheet = split_table_reference(template)
    path = PureWindowsPath(filename) if fallback_to_input_dir and "\\" in filename else Path(filename)
    workbook = path.suffix.lower() in (*EXCEL_SUFFIXES, ".xls")
    name = sheet.strip("'\x60") if workbook else path.stem
    if action == "Prefix":
        name = value + name
    elif action == "Suffix":
        name += value
    elif action == "FileName":
        name = value
    else:
        raise NotImplementedError(f"Dynamic Input action is unsupported: {action!r}")
    return filename + separator + name if workbook else str(path.with_name(name + path.suffix))


def read_file_list(
    frame, field, template, read_options, input_dir, behaviour="error", on_warning=None, *,
    action="Path", path_aliases=None, schema_reference=None, filename_mode="none",
    fallback_to_input_dir: bool = False, input_map=None, amp_yxdb_reader=None,
    runtime=None, logical_base=None, logical_template=None,
):
    read_options = dict(read_options)
    excel_driver = read_options.pop("excel_driver", None)
    template_path, _, template_sheet = split_table_reference(template, excel_driver)
    suffix = Path(template_path).suffix.lower()
    workbook = excel_driver is not None or suffix in (*EXCEL_SUFFIXES, ".xls")
    yxdb = suffix == ".yxdb"
    migrate_biff97 = read_options.pop("migrate_biff97", False)
    flat = read_options.pop("file_family", None) == "flat" or suffix == ".flat"
    filename_mode = read_options.pop("filename_mode", filename_mode)
    if flat:
        read_options.pop("header", None)
    if field not in frame:
        raise KeyError(f"Dynamic Input path field is missing: {field!r}")
    frames = []
    def read_one(reference, options, *, frozen_schema=False, logical_reference=None):
        if not isinstance(reference, str) or not reference.strip():
            raise ValueError(f"Dynamic Input path in {field!r} must be nonempty text")
        original = reference
        if migrate_biff97:
            reference = xlsx_replacement_reference(reference)
        filename, marker, sheet = split_table_reference(reference, excel_driver)
        source = Path(input_dir) / filename.replace("\\", "/")
        logical_filename = split_table_reference(logical_reference, excel_driver)[0] if logical_reference else filename
        written = None if frozen_schema else completed_file(logical_filename, runtime, logical_base)
        if fallback_to_input_dir and not written and not frozen_schema:
            source = mounted_input_path(filename, source, input_dir, input_map)
        path = Path(written) if written else source
        if not written and not frozen_schema and path_aliases:
            path = Path(path_aliases.get(str(path.resolve()), path))
        if migrate_biff97 and reference != original and not path.exists():
            raise FileNotFoundError(f"Excel conversion replacement is missing: {path} (saved source: {original})")
        if path.suffix.lower() != suffix and not (workbook and action == "Path" and excel_driver in {"25", "56"}):
            raise ValueError(f"Dynamic Input expected {suffix} files, got {path.name!r}")
        if flat:
            if sheet or template_sheet:
                raise NotImplementedError("Flat ASCII Dynamic Input does not support sheet selectors")
            data = read_flat_ascii(path, layout_base_dir=input_dir, **options)
        elif yxdb:
            if sheet or template_sheet:
                raise NotImplementedError("YXDB Dynamic Input does not support sheet selectors")
            data = read_yxdb_frame(path, limit=options.get("nrows"), amp_reader=amp_yxdb_reader)
        elif not workbook:
            if sheet or template_sheet:
                raise NotImplementedError("Delimited Dynamic Input does not support sheet selectors")
            data = read_csv_input(path, **options)
        else:
            data = read_excel_selection(path, sheet if marker else template_sheet, allow_bare=True, **options)
            if options["header"] is None:
                data.columns = [f"F{index}" for index in range(1, len(data.columns) + 1)]
        return add_input_filename(data, source, filename_mode), path

    def shape(data):
        if yxdb:
            return [
                tuple(column.get(key) for key in ("name", "type", "size", "scale"))
                for column in data.attrs["alteryx_schema"]
            ]
        return list(data.columns)

    paths = frame[field].tolist()
    valid_paths = {value for value in paths if isinstance(value, str) and value.strip()}
    has_invalid_path = any(not isinstance(value, str) or not value.strip() for value in paths)
    if has_invalid_path and behaviour != "warning":
        raise ValueError(f"Dynamic Input path in {field!r} must be nonempty text")
    references = sorted(valid_paths, key=lambda path: (path.casefold(), path))
    if has_invalid_path:
        references.append(None)
    try:
        # A header-only Excel parse can drop trailing blank headers whose columns contain data.
        schema_options = read_options if workbook else {**read_options, "nrows": 0}
        schema_frame, _ = read_one(
            schema_reference or template, schema_options,
            frozen_schema=bool(schema_reference), logical_reference=logical_template,
        ) if references else (None, None)
    except (OSError, ValueError, BadZipFile, NotImplementedError):
        # A portable workflow can still use a complete source path when its saved template is unavailable.
        schema_frame = None
    expected_shape = shape(schema_frame) if schema_frame is not None else None
    first_failure = None
    for reference in references:
        try:
            actual_reference = None
            logical_reference = None
            if reference is not None:
                actual_reference = dynamic_source_reference(
                    reference, template, action, fallback_to_input_dir=fallback_to_input_dir,
                )
                if logical_template is not None:
                    logical_reference = dynamic_source_reference(
                        reference, logical_template, action, fallback_to_input_dir=True,
                    )
            data, path = read_one(actual_reference, read_options, logical_reference=logical_reference)
            if expected_shape is not None and shape(data) != expected_shape:
                subject = "YXDB field definitions" if yxdb else "column names"
                raise ValueError(f"{subject} differ from the Dynamic Input schema")
        except (OSError, ValueError, BadZipFile, NotImplementedError) as error:
            if behaviour != "warning":
                raise
            message = f"Dynamic Input skipped {reference!r}: {error}"
            if first_failure is None:
                first_failure = (message, error)
            if on_warning is None:
                warnings.warn(message, RuntimeWarning, stacklevel=2)
            else:
                on_warning(message)
        else:
            if expected_shape is None:
                schema_frame = data
                expected_shape = shape(data)
            mark_consumed_destination(runtime, path)
            frames.append(data)
    if frames:
        output = pd.concat(frames, ignore_index=True)
        if yxdb:
            output.attrs["alteryx_schema"] = schema_frame.attrs["alteryx_schema"]
        return output
    try:
        schema_frame, _ = read_one(schema_reference or template, schema_options if yxdb else read_options,
                                   frozen_schema=bool(schema_reference), logical_reference=logical_template)
        return schema_frame.iloc[:0]
    except (OSError, ValueError, BadZipFile, NotImplementedError):
        if first_failure is not None:
            message, error = first_failure
            raise ValueError(f"No Dynamic Input source could be read and the template schema is unavailable. {message}") from error
        raise


def dynamicinput_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
    *, allow_legacy_xls: bool = False,
) -> dict[str, pd.DataFrame]:
    from alteryx2python.yxdb_amp import read_amp_yxdb_if_present

    runtime = context.runtime_config or {}
    field, template, behaviour, options = read_list_options(
        config, allow_legacy_xls=True if allow_legacy_xls or runtime.get("allow_legacy_xls") else None,
    )
    input_frame = inputs.get("Input")
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")
    base = runtime.get("input_dir") or config.get("base_dir") or "."
    schema_reference = runtime.get("dynamic_input_templates", {}).get(str(config.get("node_id")))
    output = read_file_list(input_frame, field, template, options, base, behaviour, context.record_warning,
                            action=config["read_list_type"], path_aliases=runtime.get("input_path_aliases"),
                            schema_reference=schema_reference, amp_yxdb_reader=read_amp_yxdb_if_present,
                            runtime=runtime, logical_base=config.get("base_dir"))
    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="DynamicInput",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame} if isinstance(input_frame, pd.DataFrame) else {},
        outputs=outputs,
        status="success",
        config={
            "mode": config.get("mode", ""),
            "input_configuration": config.get("input_configuration", {}),
            "modifications": config.get("modifications", {}),
            "external_input_read_performed": True,
            "input_schema": snapshot_schema(input_frame) if isinstance(input_frame, pd.DataFrame) else {},
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class DynamicInputTool(BaseTool):
    tool_type = "DynamicInput"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return dynamicinput_tool(inputs, config, context)
