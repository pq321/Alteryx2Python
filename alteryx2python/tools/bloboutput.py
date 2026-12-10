from __future__ import annotations

from pathlib import Path, PureWindowsPath
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.blobinput import blob_filename_options, blob_modified_path, resolve_blob_path
from alteryx2python.tools.table_files import record_completed_file


def blob_output_options(config):
    blob_field = config.get("blob_field")
    file_name = config.get("file_name")
    method, field = blob_filename_options(config)
    if not blob_field or (not file_name and method != "path"):
        raise ValueError("Blob Output requires a blob field and a destination")
    if method != "none" and not field:
        raise ValueError("Blob Output filename mode requires a configured field")
    return blob_field, file_name or "", method, field or ""


def blob_output_destination(output_dir, use_workflow_output_paths=False, *, capture_root=None, capture_dir=None):
    root = capture_root or (None if use_workflow_output_paths else output_dir)
    return root, not (capture_root or capture_dir)


def write_blob_rows(input_frame, base_dir, blob_field, file_name, method, field, *, output_root=None,
                    preserve_subdirs=False, runtime=None, logical_filename=None, logical_base=None):
    modify_filename = method not in {"", "none"}
    ensure_fields_exist(input_frame, [blob_field] + ([field] if modify_filename else []))

    output_root = Path(output_root).resolve() if output_root is not None else None
    writes = []
    redirected_sources = {}
    for row in input_frame.to_dict("records"):
        value = row[blob_field]
        if not isinstance(value, (bytes, bytearray, memoryview)):
            raise TypeError(f"Blob Output field {blob_field!r} must contain binary data")
        name = ""
        if modify_filename:
            name = row[field]
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Blob Output requires a nonempty filename value")
        path_text = blob_modified_path(file_name, name, method)
        if output_root is not None:
            windows_path = PureWindowsPath(path_text)
            basename = windows_path.name
            if not basename or PureWindowsPath(basename).is_reserved() or basename.endswith((".", " ")) or any(
                char in '<>:"/\\|?*' or ord(char) < 32 for char in basename
            ):
                raise ValueError("Blob Output requires a valid filename")
            relative = windows_path.as_posix() if preserve_subdirs and not windows_path.anchor else basename
            target = (output_root / relative).resolve()
            if not target.is_relative_to(output_root):
                raise ValueError("Blob Output path leaves the output directory")
            original = PureWindowsPath(resolve_blob_path(path_text, base_dir))
            if redirected_sources.setdefault(PureWindowsPath(target), original) != original:
                raise ValueError(f"Distinct Blob Output paths resolve to the same isolated name: {basename}")
        else:
            target = resolve_blob_path(path_text, base_dir)
        logical_path = blob_modified_path(logical_filename, name, method) if logical_filename is not None else None
        writes.append((target, value, logical_path))
    for target, value, _ in writes:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(value)
    for target, _, logical_path in writes:
        record_completed_file(runtime, logical_path, logical_base, target)
    return [target for target, _, _ in writes]


def bloboutput_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("BlobOutput tool requires an Input anchor")
    input_frame = inputs["Input"]
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")

    runtime = context.runtime_config or {}
    blob_field, file_name, method, field = blob_output_options(config)
    # The graph capture binds legacy static sinks directly. Dynamic sinks need
    # a per-tool directory, including configs using the boolean filename flags.
    capture_root = config.get("capture_output_root")
    if method != "none" and runtime.get("capture_output_dir"):
        capture_root = Path(runtime["capture_output_dir"]) / f"blob-{config['node_id']}"
    output_root, preserve_subdirs = blob_output_destination(
        runtime.get("output_dir"), runtime.get("use_workflow_output_paths"),
        capture_root=capture_root, capture_dir=runtime.get("capture_output_dir"),
    )
    base_dir = config.get("base_dir") or "."
    writes = write_blob_rows(
        input_frame, base_dir, blob_field, file_name, method, field,
        output_root=output_root, preserve_subdirs=preserve_subdirs,
        runtime=runtime, logical_filename=config.get("_logical_file", file_name), logical_base=base_dir,
    )
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="BlobOutput",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs={},
        status="success",
        config={
            "file_name": config.get("file_name", ""),
            "modify_method": config.get("modify_method", ""),
            "modify_filename_field": config.get("modify_filename_field", ""),
            "blob_field": config.get("blob_field", ""),
            "external_write_performed": bool(writes),
            "input_schema": snapshot_schema(input_frame),
        },
    )
    return {}


class BlobOutputTool(BaseTool):
    tool_type = "BlobOutput"
    input_anchors = ("Input",)
    output_anchors = ()

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return bloboutput_tool(inputs, config, context)
