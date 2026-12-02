from __future__ import annotations

from decimal import InvalidOperation
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.field_contracts import (
    STRING_TYPES, _decimal_input, coerce_field, coerce_temporal, field_contract,
    integer_bounds, source_field_type,
)


def _selected_fields(frame: pd.DataFrame, config: dict[str, Any]) -> list[str]:
    configured = [str(field) for field in config.get("fields", [])]
    explicit = [field for field in configured if field != "*Unknown" and field in frame.columns]
    if "*Unknown" in configured:
        explicit.extend(column for column in frame.columns if column not in explicit)
    return explicit or list(frame.columns)


def _auto_convert(series: pd.Series) -> pd.Series:
    source_type = source_field_type(series)
    if source_type and source_type not in STRING_TYPES:
        return series
    if not (pd.api.types.is_object_dtype(series) or isinstance(series.dtype, pd.StringDtype)):
        return series
    present = series.dropna().astype("string")
    non_empty = present[present.ne("")].str.strip()
    if non_empty.empty:
        return series
    if non_empty.str.fullmatch(r"[+-]?0[0-9]+").any():
        return series
    kind = _infer_autofield_type(non_empty)
    if kind is None:
        return series
    # Preserve the legacy untyped, blank-bearing numeric column contract.
    if source_type is None and present.eq("").any() and kind in {"Byte", "Int16", "Int32"}:
        kind = "Int64"
    normalized = series.map(lambda value: value.strip() if isinstance(value, str) else value)
    normalized = normalized.replace("", pd.NA)
    if kind in {"Byte", "Int16", "Int32", "Int64"}:
        normalized = normalized.map(lambda value: value if pd.isna(value) else _decimal_input(value))
    result = coerce_field(normalized, kind)
    result.attrs["autofield_contract"] = field_contract(kind)
    return result


def _infer_autofield_type(values):
    if values.str.lower().isin({"true", "false"}).all():
        return "Bool"
    formats = {
        "Date": r"\d{4}-\d{2}-\d{2}",
        "Time": r"\d{2}:\d{2}:\d{2}",
        "DateTime": r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}",
    }
    for kind, pattern in formats.items():
        if values.str.fullmatch(pattern).all() and all(coerce_temporal(value, kind) is not None for value in values):
            return kind
    try:
        numbers = [_decimal_input(value) for value in values]
    except InvalidOperation:
        return None
    if any(number != number.to_integral_value() for number in numbers):
        return "Double"
    lo, hi = min(numbers), max(numbers)
    for kind in ("Byte", "Int16", "Int32", "Int64"):
        minimum, maximum = integer_bounds(kind)
        if minimum <= lo <= hi <= maximum:
            return kind
    return None


def autofield_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("AutoField tool requires an Input anchor")
    input_frame = inputs["Input"]
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")
    output = input_frame.copy()
    schema = {field["name"]: field for field in output.attrs.get("alteryx_schema", [])}
    converted_fields = []
    for field in _selected_fields(output, config):
        before = str(output[field].dtype)
        converted = _auto_convert(output[field])
        output[field] = converted
        after = str(converted.dtype)
        if contract := converted.attrs.get("autofield_contract"):
            schema[field] = {**schema.get(field, {}), "name": field, **contract}
            schema[field].pop("scale", None)
            converted_fields.append({"field": field, "from": before, "to": after})
    if schema:
        output.attrs["alteryx_schema"] = [schema[field] for field in output if field in schema]

    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="AutoField",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={
            "converted_fields": converted_fields,
            "input_schema": snapshot_schema(input_frame),
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class AutoFieldTool(BaseTool):
    tool_type = "AutoField"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return autofield_tool(inputs, config, context)
