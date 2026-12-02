from __future__ import annotations

from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.sort import sort_binary_frame


SPATIAL_ACTIONS = {"SpatialObjCombine", "SpatialObjConvexHull"}
SUMMARY_ACTIONS = {
    "GroupBy", "Sum", "Count", "CountNonNull", "CountNull", "CountDistinct", "CountDistinctNonNull",
    "CountNonBlank", "CountBlank", "Min", "Max", "Avg", "Median", "Percentile", "Mode", "StdDev",
    "Variance", "First", "Last", "Longest", "Shortest", "Concat", "ConcatDistinct",
}


def _is_blank(value: Any) -> bool:
    return pd.isna(value) or value == ""


def _longest(series: pd.Series) -> Any:
    return max(series.dropna().astype(str), key=len, default="")


def _shortest(series: pd.Series) -> Any:
    return min(series.dropna().astype(str), key=len, default="")


def _mode(series: pd.Series) -> Any:
    values = series.dropna()
    if values.empty:
        return None
    modes = values.mode()
    return None if modes.empty else modes.iloc[0]


def _concat(series: pd.Series, field_config: dict[str, Any]) -> str:
    values = (str(value) for value in series if not _is_blank(value))
    if field_config.get("action") == "ConcatDistinct":
        values = dict.fromkeys(values)
    return f"{field_config.get('concat_start', '')}{field_config.get('separator', '').join(values)}{field_config.get('concat_end', '')}"


def _count_distinct(series, include_null):
    return int(series.nunique(dropna=True)) + int(include_null and series.isna().any())


def _aggregate(series: pd.Series, field_config: dict[str, Any]) -> Any:
    action = str(field_config.get("action", ""))
    if action in SPATIAL_ACTIONS:
        raise NotImplementedError(f"Summarize action is deferred: {action}")
    if action == "Sum":
        return pd.to_numeric(series, errors="coerce", dtype_backend="numpy_nullable").sum()
    if action == "CountNonNull":
        return int(series.count())
    if action == "CountNull":
        return int(series.isna().sum())
    if action in {"CountDistinct", "CountDistinctNonNull"}:
        return _count_distinct(series, action == "CountDistinct")
    if action == "CountNonBlank":
        return int((~series.map(_is_blank)).sum())
    if action == "CountBlank":
        return int(series.map(_is_blank).sum())
    if action == "Min":
        values = series.dropna()
        return values.min() if not values.empty else None
    if action == "Max":
        values = series.dropna()
        return values.max() if not values.empty else None
    if action == "Avg":
        return pd.to_numeric(series, errors="coerce").mean()
    if action == "Median":
        return pd.to_numeric(series, errors="coerce").median()
    if action == "Percentile":
        percentile = float(field_config.get("percentile", 50))
        return pd.to_numeric(series, errors="coerce").quantile(percentile / 100)
    if action == "Mode":
        return _mode(series)
    if action == "StdDev":
        return pd.to_numeric(series, errors="coerce").std()
    if action == "Variance":
        return pd.to_numeric(series, errors="coerce").var()
    if action == "First":
        if field_config.get("ignore_nulls"):
            series = series.dropna()
        return series.iloc[0] if len(series.index) else None
    if action == "Last":
        if field_config.get("ignore_nulls"):
            series = series.dropna()
        return series.iloc[-1] if len(series.index) else None
    if action == "Longest":
        return _longest(series)
    if action == "Shortest":
        return _shortest(series)
    if action in {"Concat", "ConcatDistinct"}:
        return _concat(series, field_config)
    raise NotImplementedError(f"Summarize action is not supported: {action}")


def _summarize_group(group: pd.DataFrame, fields: list[dict[str, Any]]) -> dict[str, Any]:
    row = {}
    for field in fields:
        source = str(field.get("field", ""))
        action = field["action"]
        if action == "GroupBy":
            result = group[source].iloc[0]
        elif action == "Count":
            result = len(group)
        else:
            result = _aggregate(group[source], field)
        row[field["rename"]] = result
    return row


def summarize_fields(fields):
    """Reserve output names case-insensitively and retain repeated actions."""
    names = set()
    configured = []
    for field in fields:
        stem = str(field.get("rename") or field["field"])
        name = stem
        suffix = 2
        while name.casefold() in names:
            name = f"{stem}{suffix}"
            suffix += 1
        names.add(name.casefold())
        configured.append({**field, "rename": name})
    return configured


def summarize_frame(frame, fields, sort_groups):
    group_fields = [field for field in fields if field["action"] == "GroupBy"]
    groups = list(dict.fromkeys(field["field"] for field in group_fields))
    ensure_fields_exist(frame, [field["field"] for field in fields if field["action"] != "Count"])
    fields = summarize_fields([*group_fields, *(field for field in fields if field["action"] != "GroupBy")])
    if groups:
        ordered = sort_binary_frame(frame, groups, [True] * len(groups)) if sort_groups else frame
        batches = (group for _, group in ordered.groupby(groups, sort=False, dropna=False, observed=True))
    elif frame.empty and all(field["action"] == "Count" for field in fields):
        batches = ()
    else:
        batches = (frame,)
    rows = [_summarize_group(group, fields) for group in batches]
    return pd.DataFrame(rows, columns=[field["rename"] for field in fields])


def summarize_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("Summarize tool requires an Input anchor")
    input_frame = inputs["Input"]
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")
    fields = [field for field in config.get("summarize_fields", []) if isinstance(field, dict)]
    if not fields:
        raise ValueError("Summarize config requires summarize_fields")
    sort_groups = (context.runtime_config or {}).get("_amp_engine") is False
    output = summarize_frame(input_frame, fields, sort_groups)

    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="Summarize",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={
            "summarize_fields": fields,
            "input_schema": snapshot_schema(input_frame),
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class SummarizeTool(BaseTool):
    tool_type = "Summarize"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return summarize_tool(inputs, config, context)
