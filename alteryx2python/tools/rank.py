from __future__ import annotations

from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.sort import sort_binary_frame


RANK_METHODS = {
    "Ordinal": "first",
    "Dense": "dense",
    "Standard": "min",
    "Competition": "max",
    "ModifiedCompetition": "max",
    "Fractional": "average",
}


def rank_output_column(mode, modes, native_output):
    if native_output:
        name = "ModifiedCompetition" if mode == "Competition" else mode
        return f"{name}Ranking"
    return "Rank" if len(modes) == 1 else f"Rank_{mode}"


def rank_frame(frame, sort_fields, ascending, group_fields, modes, native_output):
    ensure_fields_exist(frame, [*group_fields, *sort_fields])
    output = sort_binary_frame(frame, sort_fields, ascending)
    positions = pd.Series(range(1, len(output) + 1), index=output.index, dtype="Int64")
    if group_fields:
        positions = output.groupby(group_fields, sort=False, dropna=False, observed=True).cumcount().add(1).astype("Int64")
    keys = list(dict.fromkeys([*group_fields, *sort_fields]))
    ties = positions.groupby([output[key] for key in keys], sort=False, dropna=False, observed=True)
    first = ties.transform("min")
    for mode in modes:
        method = RANK_METHODS.get(mode, "first")
        if method == "dense":
            starts = positions.eq(first).astype("Int64")
            ranked = (starts.groupby([output[key] for key in group_fields], sort=False, dropna=False).cumsum()
                      if group_fields else starts.cumsum())
        elif method == "first":
            ranked = positions
        else:
            ranked = ties.transform("mean" if method == "average" else method)
        output[rank_output_column(mode, modes, native_output)] = ranked
    return output


def rank_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("Rank tool requires an Input anchor")
    input_frame = inputs["Input"]
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")
    sort_fields = [field for field in config.get("sort_fields", []) if isinstance(field, dict)]
    if not sort_fields:
        raise ValueError("Rank config requires sort_fields")
    group_fields = [str(field) for field in config.get("group_fields", [])]
    ranking_modes = [str(mode) for mode in config.get("ranking_modes", ["Ordinal"])]
    by = [str(field["field"]) for field in sort_fields]
    ascending = [str(field.get("order", "Ascending")).lower() != "descending" for field in sort_fields]
    output = rank_frame(input_frame, by, ascending, group_fields, ranking_modes, config.get("native_output", False))

    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="Rank",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={
            "ranking_modes": ranking_modes,
            "sort_fields": sort_fields,
            "group_fields": group_fields,
            "input_schema": snapshot_schema(input_frame),
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class RankTool(BaseTool):
    tool_type = "Rank"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return rank_tool(inputs, config, context)
