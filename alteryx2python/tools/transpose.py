from __future__ import annotations

from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool


def transpose_frame(frame, key_fields, data_fields):
    input_types = {field["name"]: field["type"] for field in frame.attrs.get("alteryx_schema", [])}
    inferred = {field: pd.api.types.infer_dtype(frame[field], skipna=True) for field in data_fields}
    text_types = {"string", "unicode", "mixed"}
    date_types = {"date", "datetime", "datetime64"}
    present_types = set(inferred.values()) - {"empty"}
    as_text = bool(present_types & text_types) or (
        bool(present_types & date_types) and bool(present_types - date_types)
    ) or any(input_types.get(field) in {"String", "WString", "V_String", "V_WString"} for field in data_fields)
    if not data_fields:
        return frame[key_fields].iloc[:0].assign(Name=pd.Series(dtype=object), Value=pd.Series(dtype=object))

    keys = frame[key_fields].reset_index(drop=True)
    output = keys.iloc[keys.index.repeat(len(data_fields))].reset_index(drop=True)
    output["Name"] = pd.Series(data_fields * len(frame), dtype=object)
    values = []
    for row in frame[data_fields].itertuples(index=False, name=None):
        for field, value in zip(data_fields, row):
            if pd.isna(value):
                values.append(None)
            elif not as_text:
                values.append(value)
            elif input_types.get(field) == "Date":
                values.append(pd.Timestamp(value).date().isoformat())
            else:
                values.append(str(value))
    output["Value"] = pd.Series(values, dtype=object if as_text or frame.empty else None)
    return output


def transpose_fields(columns, keys, configured):
    selected = {field["field"]: field.get("selected", False) for field in configured if isinstance(field, dict)}
    keep_unknown = selected.get("*Unknown", False)
    return [column for column in columns if column not in keys and selected.get(column, keep_unknown)]


def transpose_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("Transpose tool requires an Input anchor")
    input_frame = inputs["Input"]
    key_fields = list(config.get("key_fields", []))
    selected_data_fields = [
        field["field"]
        for field in config.get("data_fields", [])
        if isinstance(field, dict) and field.get("selected", False)
    ]
    data_fields = transpose_fields(input_frame.columns, key_fields, config.get("data_fields", []))
    ensure_fields_exist(input_frame, key_fields)
    missing_data_fields = [
        field for field in selected_data_fields if field != "*Unknown" and field not in input_frame.columns
    ]
    if missing_data_fields and str(config.get("error_warn", "")).lower() not in {"warn", "ignore"}:
        ensure_fields_exist(input_frame, missing_data_fields)

    output = transpose_frame(input_frame, key_fields, data_fields)
    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="Transpose",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={
            "key_fields": key_fields,
            "data_fields": data_fields,
            "input_schema": snapshot_schema(input_frame),
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class TransposeTool(BaseTool):
    tool_type = "Transpose"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return transpose_tool(inputs, config, context)
