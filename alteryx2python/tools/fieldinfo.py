from __future__ import annotations

from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.field_contracts import DEFAULT_SIZES


def _size(series: pd.Series) -> int:
    if pd.api.types.is_string_dtype(series) or pd.api.types.is_object_dtype(series):
        return max(map(len, series.dropna().astype(str)), default=0)
    return 0


def describe_fields(frame: pd.DataFrame) -> pd.DataFrame:
    declared = {item["name"]: item for item in frame.attrs.get("alteryx_schema", [])}
    fields = []
    for name in frame.columns:
        series = frame[name]
        contract = declared.get(name, {})
        dtype = contract.get("type")
        if not dtype:
            inferred = pd.api.types.infer_dtype(series, skipna=True)
            dtype = {"integer": "Int64", "floating": "Double", "boolean": "Bool",
                     "decimal": "FixedDecimal", "datetime64": "DateTime",
                     "empty": "Bool", "string": "V_WString"}.get(inferred, str(series.dtype))
        width = contract.get("size")
        if width is None:
            width = DEFAULT_SIZES.get(dtype, 0) if dtype not in {"String", "WString", "V_String", "V_WString"} else _size(series)
        size, _, scale = str(width).partition(".")
        fields.append(dict(Name=name, Type=dtype, Size=int(size), Scale=int(scale or 0),
                           Source=contract.get("source", ""), Description=contract.get("description", "")))
    return pd.DataFrame(fields, columns=["Name", "Type", "Size", "Scale", "Source", "Description"])


def fieldinfo_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("FieldInfo tool requires an Input anchor")
    input_frame = inputs["Input"]
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")

    output = describe_fields(input_frame)
    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="FieldInfo",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={"input_schema": snapshot_schema(input_frame), "output_schema": snapshot_schema(output)},
    )
    return outputs


class FieldInfoTool(BaseTool):
    tool_type = "FieldInfo"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return fieldinfo_tool(inputs, config, context)
