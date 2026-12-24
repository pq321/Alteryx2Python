from __future__ import annotations

from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import resolve_required_fields, snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool


def unique_groups(frame, fields):
    keys = resolve_required_fields(frame, fields) if fields else list(frame.columns)
    ordered = frame.sort_values(keys, kind="stable", na_position="first")
    return ordered, ordered.duplicated(subset=keys, keep="first")


def unique_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("Unique tool requires an Input anchor")
    input_frame = inputs["Input"]
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")
    unique_fields = [str(field) for field in config.get("unique_fields", [])]
    ordered, duplicate_mask = unique_groups(input_frame, unique_fields)
    if (context.runtime_config or {}).get("_workflow_audit") and unique_fields and duplicate_mask.any():
        from alteryx2python.branch_diagnostics import retention_risks

        try:
            for risk in retention_risks(ordered, resolve_required_fields(input_frame, unique_fields)):
                context.record_diagnostic({"kind": "branch_risk", "node_id": str(config["node_id"]), **risk})
        except Exception as error:
            context.record_diagnostic({"kind": "audit_gap", "code": "retention_check_deferred",
                                       "node_id": config.get("node_id"), "message": type(error).__name__})
    unique_output = ordered.loc[~duplicate_mask].copy()
    duplicate_output = ordered.loc[duplicate_mask].copy()
    outputs = {"Unique": unique_output, "Duplicates": duplicate_output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="Unique",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={
            "unique_fields": unique_fields or list(input_frame.columns),
            "input_schema": snapshot_schema(input_frame),
            "unique_schema": snapshot_schema(unique_output),
            "duplicate_schema": snapshot_schema(duplicate_output),
        },
    )
    return outputs


class UniqueTool(BaseTool):
    tool_type = "Unique"
    input_anchors = ("Input",)
    output_anchors = ("Unique", "Duplicates")

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return unique_tool(inputs, config, context)
