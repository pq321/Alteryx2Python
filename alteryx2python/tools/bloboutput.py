from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool


def blob_output_options(config):
    blob_field = config.get("blob_field")
    file_name = config.get("file_name")
    method = str(config.get("modify_method") or "").strip().casefold()
    field = config.get("modify_filename_field")
    if not blob_field or (not file_name and method != "path"):
        raise ValueError("Blob Output requires a blob field and a destination")
    if method not in {"", "none", "suffix", "prefix", "filename", "path"}:
        raise NotImplementedError(f"Unsupported Blob Output filename mode: {method}")
    if method not in {"", "none"} and not field:
        raise ValueError("Blob Output filename mode requires a configured field")
    return blob_field, file_name or "", method, field or ""


def write_blob_rows(input_frame, base_dir, blob_field, file_name, method, field, *, output_root=None):
    modify_filename = method not in {"", "none"}
    ensure_fields_exist(input_frame, [blob_field] + ([field] if modify_filename else []))

    base_dir = Path(base_dir)
    destination = Path(file_name or "")
    output_root = Path(output_root).resolve() if output_root is not None else None
    writes = []
    for row in input_frame.to_dict("records"):
        value = row[blob_field]
        if not isinstance(value, (bytes, bytearray, memoryview)):
            raise TypeError(f"Blob Output field {blob_field!r} must contain binary data")
        target = destination
        if modify_filename:
            name = row[field]
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Blob Output requires a nonempty filename value")
            if method == "path":
                target = Path(name)
            elif method == "prefix":
                target = destination.with_name(name + destination.name)
            elif method == "suffix":
                target = destination.with_name(destination.stem + name + destination.suffix)
            else:
                target = destination.with_name(name + destination.suffix)
        if output_root is not None:
            relative = target if method == "path" else Path(target.name)
            redirected = (output_root / relative).resolve()
            if not redirected.is_relative_to(output_root):
                raise ValueError("Blob Output path leaves the output directory")
            target = redirected
        writes.append((base_dir / target, value))
    for target, value in writes:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(value)

    return [target for target, _ in writes]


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
    writes = write_blob_rows(
        input_frame, config.get("base_dir", "."), *blob_output_options(config),
        output_root=config.get("capture_output_root") or (None if runtime.get("use_workflow_output_paths") else runtime.get("output_dir")),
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
