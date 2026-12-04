from __future__ import annotations

from typing import Any
import warnings

import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, snapshot_schema
from alteryx2python.expressions.evaluator import evaluate_expression
from alteryx2python.expressions.numeric import formula_truth
from alteryx2python.expressions.standard_functions import frame_field_types
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool


def _frame(inputs: dict[str, pd.DataFrame], anchor: str, tool_type: str) -> pd.DataFrame:
    if anchor not in inputs:
        raise KeyError(f"{tool_type} tool requires a {anchor} anchor")
    frame = inputs[anchor]
    if not isinstance(frame, pd.DataFrame):
        raise TypeError(f"{anchor} anchor must contain a pandas DataFrame")
    return frame


def replacement_rule_rows(expressions, config):
    field = config.get("field_field_name", "")
    value = config.get("field_output_value", "")
    condition = config.get("field_expression") or None
    columns = [field, value, *([condition] if condition else [])]
    ensure_fields_exist(expressions, columns)
    for record in expressions[list(dict.fromkeys(columns))].to_dict("records"):
        target = record[field]
        if pd.isna(target) or not str(target):
            continue
        test = record.get(condition)
        replacement = record[value]
        yield (
            str(target),
            None if pd.isna(replacement) else replacement,
            None if pd.isna(test) or not str(test).strip() else str(test),
        )


def apply_replacement_rules(frame, rules, *, conditional, expression_count, unmatched_behavior="", on_warning=None):
    """Apply lowered rules in order. Each callable receives the input record."""
    output = frame.copy()
    if not conditional:
        # Workflows without a Boolean Expression Field use sequential assignments.
        for field, value, _, replacement in rules:
            output[field] = (
                [replacement(row) for row in output.to_dict("records")]
                if replacement is not None else [value] * len(output)
            )
        return output, pd.DataFrame([{"Expressions": expression_count, "Applied": len(rules)}])

    rules_by_field = {}
    for field, value, condition, replacement in rules:
        rules_by_field.setdefault(field, []).append((value, condition, replacement))
    records = frame.to_dict("records")
    summary = []
    for field, field_rules in rules_by_field.items():
        counts = [0] * len(field_rules)
        unmatched = 0
        values = []
        for record in records:
            row = {**record, "_CurrentField_": record.get(field)}
            for index, (value, condition, replacement) in enumerate(field_rules):
                if condition is None or formula_truth(condition(row)):
                    values.append(value if replacement is None else replacement(row))
                    counts[index] += 1
                    break
            else:
                values.append(None)
                unmatched += 1
        output[field] = values
        summary.extend((field, rule[0], count) for rule, count in zip(field_rules, counts, strict=True))
        if unmatched:
            summary.append((field, None, unmatched))
            message = f"Dynamic Replace found {unmatched} unmatched values for {field!r}"
            if unmatched_behavior == "error":
                raise ValueError(message)
            if unmatched_behavior == "warn":
                if on_warning is None:
                    warnings.warn(message, RuntimeWarning)
                else:
                    on_warning(message)
    return output, pd.DataFrame(summary, columns=["FieldName", "OutputValue", "Count"])


def dynamicreplace_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    input_frame = _frame(inputs, "Input", "DynamicReplace")
    expressions_frame = _frame(inputs, "Expressions", "DynamicReplace")
    field_types = frame_field_types(input_frame)
    value_is_expression = bool(config.get("value_is_expression"))

    def bind(expression, field):
        parsed = parse_expression(str(expression))

        def evaluate(row):
            try:
                return evaluate_expression(parsed, row, field_types=field_types)
            except Exception as exc:
                raise ValueError(f"DynamicReplace expression for {field!r} failed: {expression!r} ({exc})") from exc

        return evaluate

    rules = [
        (field, value, bind(condition, field) if condition is not None else None,
         bind(value, field) if value_is_expression else None)
        for field, value, condition in replacement_rule_rows(expressions_frame, config)
    ]
    output, counts = apply_replacement_rules(
        input_frame, rules, conditional=bool(config.get("field_expression")),
        expression_count=len(expressions_frame),
        unmatched_behavior=str(config.get("unmatched_behavior") or "").lower(),
        on_warning=context.record_warning,
    )
    outputs = {"Output": output, "Counts": counts}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="DynamicReplace",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame, "Expressions": expressions_frame},
        outputs=outputs,
        status="success",
        config={
            "rules": [{"field": field, "value": value} for field, value, _, _ in rules],
            "value_is_expression": value_is_expression,
            "input_schema": snapshot_schema(input_frame),
            "expressions_schema": snapshot_schema(expressions_frame),
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class DynamicReplaceTool(BaseTool):
    tool_type = "DynamicReplace"
    input_anchors = ("Input", "Expressions")
    output_anchors = ("Output", "Counts")

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return dynamicreplace_tool(inputs, config, context)
