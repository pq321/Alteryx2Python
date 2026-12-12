from __future__ import annotations

from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, snapshot_schema
from alteryx2python.expressions.evaluator import evaluate_expression
from alteryx2python.expressions.standard_functions import frame_field_types, predicate_for_field_type
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.field_contracts import STRING_TYPES, coerce_field, set_field_contract


OTHER_ROWS_MODES = ("Empty", "NULL", "Nearest")


def other_rows_mode(config: dict[str, Any]) -> str:
    mode = config.get("other_rows", "Empty")
    if mode not in OTHER_ROWS_MODES:
        raise ValueError(f"MultiRowFormula unknown OtherRows {mode!r}. Expected {', '.join(OTHER_ROWS_MODES)}")
    return mode


def _target_field(config: dict[str, Any]) -> str:
    if bool(config.get("update_field", False)):
        return str(config.get("update_field_name", ""))
    return str(config.get("create_field_name", ""))


def _empty_value_for(field_type: str | None) -> Any:
    predicate = predicate_for_field_type(field_type)
    if predicate == "ISNUMBER":
        return 0
    if predicate == "ISSTRING":
        return ""
    if str(field_type).lower() in {"bool", "boolean"}:
        return False
    return None


def _empty_row_values(frame: pd.DataFrame) -> dict[str, Any]:
    return {name: _empty_value_for(field_type) for name, field_type in frame_field_types(frame).items()}


def _coerce_value(value: Any, field_type: str, size: str = "") -> Any:
    if value is None or pd.isna(value):
        return value
    normalized = field_type.lower()
    if normalized == "fixeddecimal" and size:
        return coerce_field(pd.Series([value], dtype=object), "FixedDecimal", size).iloc[0]
    if normalized == "bool":
        return bool(value)
    if normalized in {"byte", "int16", "int32", "int64"}:
        return int(value)
    if normalized in {"fixeddecimal", "double", "float"}:
        return float(value)
    return value


def _group_key(row: dict[str, Any], group_by_fields: list[str]) -> tuple[Any, ...]:
    values = (row.get(field) for field in group_by_fields)
    return tuple(None if pd.isna(value) else value for value in values)


def _resolve_reference_index(group_index: int, offset: int, group_positions: list[int], other_rows: str) -> int | None:
    target_group_index = group_index + offset
    if 0 <= target_group_index < len(group_positions):
        return group_positions[target_group_index]
    if other_rows == "Nearest" and group_positions:
        return group_positions[0] if target_group_index < 0 else group_positions[-1]
    return None


def _add_row_references(
    row_context: dict[str, Any],
    rows: list[dict[str, Any]],
    position: int,
    group_positions: list[int],
    num_rows: int,
    other_rows: str,
    field_types: dict[str, str | None],
    boundary: dict[str, Any],
) -> None:
    for offset in range(-num_rows, num_rows + 1):
        if offset == 0:
            continue
        reference_index = _resolve_reference_index(position, offset, group_positions, other_rows)
        for field_name in field_types:
            source = boundary if reference_index is None else rows[reference_index]
            value = source.get(field_name)
            row_context[f"Row{offset}:{field_name}"] = value
            if offset > 0:
                row_context[f"Row+{offset}:{field_name}"] = value


def multirow_frame(
    input_frame, target_field, evaluate_row, *, group_by_fields, num_rows,
    other_rows, update_field, create_type, create_size, previous=None,
):
    """Evaluate neighbors within each group in stable ascending group order."""
    ensure_fields_exist(input_frame, group_by_fields)
    if group_by_fields:
        output = input_frame.sort_values(
            group_by_fields, kind="stable", na_position="first", ignore_index=True,
        )
    else:
        output = input_frame.copy()
    rows = output.to_dict("records")
    positions_by_group = {}
    for index, row in enumerate(rows):
        positions_by_group.setdefault(_group_key(row, group_by_fields), []).append(index)

    field_types = frame_field_types(input_frame)
    if not update_field:
        field_types[target_field] = create_type
        initial_value = _empty_value_for(create_type)
        for row in rows:
            row[target_field] = initial_value
    boundary = (
        {name: _empty_value_for(dtype) for name, dtype in field_types.items()}
        if other_rows == "Empty"
        else {}
    )

    previous_rows = previous.to_dict("records") if previous is not None else None
    for positions in positions_by_group.values():
        for group_index, index in enumerate(positions):
            row = rows[index]
            row_context = dict(row)
            if previous_rows is None:
                _add_row_references(
                    row_context, rows, group_index, positions, num_rows, other_rows, field_types, boundary,
                )
            else:
                for name, value in previous_rows[index].items():
                    row_context[f"Row-1:{name}"] = value if index else boundary.get(name)
            try:
                computed = evaluate_row(row_context, field_types)
            except TypeError:
                computed = None
            row[target_field] = _coerce_value(computed, create_type, create_size)

    output[target_field] = pd.Series([row[target_field] for row in rows], index=output.index, dtype=object)
    if not update_field and create_type and (create_size or create_type != "FixedDecimal"):
        contract_size = create_size if create_type in STRING_TYPES | {"FixedDecimal"} else None
        set_field_contract(output, target_field, create_type, contract_size)
    return output


def multirowformula_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("MultiRowFormula tool requires an Input anchor")
    input_frame = inputs["Input"]
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")

    target_field = _target_field(config)
    if not target_field:
        raise ValueError("MultiRowFormula config requires a target field")
    expression = str(config.get("expression", ""))
    if not expression:
        raise ValueError("MultiRowFormula config requires expression")
    group_by_fields = [str(field) for field in config.get("group_by_fields", [])]
    other_rows = other_rows_mode(config)
    num_rows = int(config.get("num_rows", 1))
    parsed_expression = parse_expression(expression)
    output = multirow_frame(
        input_frame, target_field,
        lambda row, field_types: evaluate_expression(parsed_expression, row, field_types=field_types),
        group_by_fields=group_by_fields, num_rows=num_rows, other_rows=other_rows,
        update_field=bool(config.get("update_field")), create_type=config.get("create_field_type", ""),
        create_size=config.get("create_field_size", ""),
    )
    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="MultiRowFormula",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={
            "target_field": target_field,
            "expression": expression,
            "group_by_fields": group_by_fields,
            "other_rows": other_rows,
            "num_rows": num_rows,
            "input_schema": snapshot_schema(input_frame),
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class MultiRowFormulaTool(BaseTool):
    tool_type = "MultiRowFormula"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return multirowformula_tool(inputs, config, context)
