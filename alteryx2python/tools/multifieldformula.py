from __future__ import annotations

from typing import Any
from xml.etree import ElementTree as ET

import pandas as pd

from alteryx2python.comparison.schema_diff import snapshot_schema
from alteryx2python.expressions.evaluator import evaluate_expression
from alteryx2python.expressions.standard_functions import frame_field_types
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.field_contracts import STRING_TYPES
from alteryx2python.tools.formula import convert_formula_field


def _matching_fields(columns, configured):
    explicit = [field for field in configured if field != "*Unknown" and field in columns]
    if "*Unknown" in configured:
        explicit.extend(column for column in columns if column not in explicit)
    return explicit


def selected_batch_fields(payload, bypass, columns):
    if payload == bypass:
        return []
    root = ET.fromstring("<Fields>" + payload + "</Fields>")
    fields = [field.get("name") for field in root.findall("Field")
              if field.get("selected", "True").lower() != "false"]
    return _matching_fields(columns, fields)


def _selected_fields(frame: pd.DataFrame, config: dict[str, Any]) -> list[str]:
    explicit = _matching_fields(frame.columns, [str(field) for field in config.get("fields", [])])
    return explicit if config.get("fields_configured") else explicit or list(frame.columns)


def _output_field_name(field: str, config: dict[str, Any]) -> str:
    if not config.get("copy_output"):
        return field
    addon = str(config.get("new_field_add_on", ""))
    if str(config.get("new_field_add_on_pos", "Suffix")).lower() == "prefix":
        return f"{addon}{field}"
    return f"{field}{addon}"


def multifield_output_contract(config):
    output_type = config.get("output_field_type", {})
    dtype = output_type.get("type") if config.get("change_field_type") else None
    size = output_type.get("size") if dtype in STRING_TYPES | {"FixedDecimal"} else None
    if dtype == "FixedDecimal" and size and output_type.get("scale") is not None:
        size = f'{size}.{output_type["scale"]}'
    return dtype, size


def multifieldformula_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("MultiFieldFormula tool requires an Input anchor")
    input_frame = inputs["Input"]
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")
    expression = str(config.get("expression", ""))
    if not expression:
        raise ValueError("MultiFieldFormula config requires expression")

    parsed = parse_expression(expression)
    output = input_frame.copy()
    semantics = (context.runtime_config or {}).get("semantics", "strict")
    dtype, size = multifield_output_contract(config)
    applied: list[dict[str, str]] = []
    for field in _selected_fields(input_frame, config):
        output_field = _output_field_name(field, config)
        field_types = frame_field_types(output)
        field_types["_CurrentField_"] = field_types[field]
        field_types["_CurrentFieldName_"] = "V_WString"
        values = []
        for row in output.to_dict("records"):
            scoped_row = {**row, "_CurrentField_": row[field], "_CurrentFieldName_": field}
            values.append(evaluate_expression(parsed, scoped_row, field_types=field_types))
        if dtype:
            output[output_field] = pd.Series(values, index=output.index, dtype=object)
            convert_formula_field(output, output_field, dtype, size, semantics=semantics)
        else:
            output[output_field] = values
        applied.append({"field": field, "output_field": output_field})

    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="MultiFieldFormula",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={
            "expression": expression,
            "applied_fields": applied,
            "input_schema": snapshot_schema(input_frame),
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class MultiFieldFormulaTool(BaseTool):
    tool_type = "MultiFieldFormula"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return multifieldformula_tool(inputs, config, context)
