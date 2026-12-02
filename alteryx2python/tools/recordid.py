from __future__ import annotations

from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool


TYPE_MAP = {
    "Int16": "Int16",
    "Int32": "Int32",
    "Int64": "Int64",
}


def recordid_frame(frame, field, start, dtype, position, groups, width=6, *, strict_integer_range=False):
    if dtype != "String" and dtype not in TYPE_MAP:
        raise ValueError(f"Unsupported RecordID field_type: {dtype}")
    if position not in (0, 1):
        raise ValueError("RecordID position supports 0 (first) or 1 (last)")
    if dtype == "String" and width < 1:
        raise ValueError("RecordID string size must be positive")

    output = frame.copy()
    storage = TYPE_MAP.get(dtype, "Int64")
    if groups:
        missing = [name for name in groups if name not in output.columns]
        if missing:
            raise KeyError(f"Missing RecordID group fields: {', '.join(missing)}")
        output = output.sort_values(groups, kind="stable", na_position="first").reset_index(drop=True)
        ids = (output.groupby(groups, sort=False, dropna=False).cumcount() + start).astype(storage)
    else:
        # Generated packages have always checked the storage range when constructing ungrouped IDs.
        range_dtype = storage if strict_integer_range else "Int64"
        ids = pd.Series(range(start, start + len(output)), index=output.index, dtype=range_dtype).astype(storage)
    if dtype == "String":
        ids = ids.astype("string").str.zfill(width)
    output[field] = ids
    if position == 0:
        output = output[[field, *(name for name in output.columns if name != field)]]
    return output


def recordid_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("RecordID tool requires an Input anchor")
    input_frame = inputs["Input"]
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")

    field_name = str(config.get("field_name", "RecordID"))
    start_value = int(config.get("start_value", 1))
    position = int(config.get("position", 0))
    field_type = str(config.get("field_type", "Int32"))
    group_fields = [str(field) for field in config.get("group_fields", [])]
    width = int(config.get("field_size", 6)) if field_type == "String" else 6
    output = recordid_frame(input_frame, field_name, start_value, field_type, position, group_fields, width)

    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="RecordID",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={
            "node_id": config.get("node_id"),
            "source_tool_id": config.get("source_tool_id"),
            "field_name": field_name,
            "start_value": start_value,
            "field_type": field_type,
            "position": position,
            "group_fields": group_fields,
            "input_schema": snapshot_schema(input_frame),
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class RecordIDTool(BaseTool):
    tool_type = "RecordID"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return recordid_tool(inputs, config, context)
