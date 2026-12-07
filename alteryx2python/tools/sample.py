from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from alteryx2python.comparison.schema_diff import snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool


SAMPLE_MODES = ("First", "Last", "Skip", "Sample", "Random", "NPercent")


def sample_mode(config: dict[str, Any]) -> str:
    mode = config.get("mode", "First")
    if mode not in SAMPLE_MODES:
        raise ValueError(f"Unsupported Sample Mode {mode!r}; expected {', '.join(SAMPLE_MODES)}")
    return mode


def _apply_grouped(frame: pd.DataFrame, group_fields: list[str], sampler) -> pd.DataFrame:
    if not group_fields:
        return sampler(frame)
    missing = [field for field in group_fields if field not in frame.columns]
    if missing:
        raise KeyError(f"Missing Sample group fields: {', '.join(missing)}")
    ordered = frame.sort_values(group_fields, kind="stable", na_position="first")
    pieces = [sampler(group) for _, group in ordered.groupby(group_fields, sort=False, dropna=False)]
    if not pieces:
        return frame.iloc[0:0].copy()
    return pd.concat(pieces, ignore_index=True)


def sample_by_chance(frame, n, rng):
    if n == 0:
        return frame.iloc[:0].copy()
    return frame.iloc[rng.random(len(frame)) < 1 / n].copy()


def _sample_frame(frame: pd.DataFrame, mode: str, n: int) -> pd.DataFrame:
    if mode == "First":
        return frame.head(n).copy()
    if mode == "Last":
        return frame.tail(n).copy()
    if mode == "Skip":
        return frame.iloc[n:].copy()
    if mode == "Sample":
        if n == 0:
            return frame.iloc[0:0].copy()
        return frame.iloc[::n].copy()
    if mode == "NPercent":
        count = (len(frame.index) * n + 50) // 100
        return frame.head(count).copy()
    raise NotImplementedError(f"Sample mode is not supported: {mode}")


def sample_rows(frame, mode, n, group_fields):
    mode = sample_mode({"mode": mode})
    n = int(n or 0)
    if n < 0:
        raise ValueError("Sample N must be non-negative")
    if mode == "Random":
        rng = np.random.default_rng(0)
        return _apply_grouped(frame, group_fields, lambda group: sample_by_chance(group, n, rng))
    return _apply_grouped(frame, group_fields, lambda group: _sample_frame(group, mode, n))


def sample_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("Sample tool requires an Input anchor")
    input_frame = inputs["Input"]
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")
    mode = sample_mode(config)
    n = int(config.get("n", 0))
    group_fields = [str(field) for field in config.get("group_fields", [])]

    output = sample_rows(input_frame, mode, n, group_fields)
    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="Sample",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={
            "mode": mode,
            "n": n,
            "group_fields": group_fields,
            "input_schema": snapshot_schema(input_frame),
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class SampleTool(BaseTool):
    tool_type = "Sample"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return sample_tool(inputs, config, context)
