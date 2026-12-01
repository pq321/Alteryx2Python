from __future__ import annotations

from typing import Any

from alteryx2python.expressions.ast import (
    BinaryExpression,
    ConditionalExpression,
    FieldReference,
    FunctionExpression,
    LiteralExpression,
    UnaryExpression,
)
from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.expressions.fields import field_value
from alteryx2python.expressions.functions import call_function
from alteryx2python.expressions.standard_functions import predicate_for_field_type
from alteryx2python.expressions.numeric import add_nullable, arithmetic_operand, compare_values, divide, modulo


def evaluate_expression(node, row: dict[str, Any], constants: dict[str, Any] | None = None, *, field_types=None) -> Any:
    if isinstance(node, LiteralExpression):
        return node.value
    if isinstance(node, FieldReference):
        if constants is None:
            from alteryx2python.runtime.variables import ACTIVE_VARIABLES
            constants = ACTIVE_VARIABLES.get()
        try:
            return field_value(row, node.name)
        except KeyError:
            # Engine constants ([Engine.WorkflowDirectory] and friends) are
            # valid field references outside the record context.
            if constants:
                name = node.name.strip('%')
                if name in constants:
                    return constants[name]
                bare = node.name.removeprefix("Engine.")
                if bare in constants:
                    return constants[bare]
            raise
    if isinstance(node, ConditionalExpression):
        branch = node.true_value if bool(evaluate_expression(node.condition, row, constants, field_types=field_types)) else node.false_value
        return evaluate_expression(branch, row, constants, field_types=field_types)
    if isinstance(node, UnaryExpression):
        value = evaluate_expression(node.operand, row, constants, field_types=field_types)
        if node.operator == "!":
            return not bool(value)
        if node.operator == "-":
            return -arithmetic_operand(value)
        raise UnsupportedExpressionError(f"Unsupported unary operator: {node.operator}")
    if isinstance(node, BinaryExpression):
        return _evaluate_binary(node, row, constants, field_types=field_types)
    if isinstance(node, FunctionExpression):
        predicate = node.name.upper()
        if field_types and predicate in {"ISNUMBER", "ISSTRING"} and len(node.args) == 1 and isinstance(node.args[0], FieldReference):
            name = node.args[0].name
            if name.startswith(("Row-", "Row+")) and ":" in name:
                name = name.partition(":")[2]
            try:
                known = predicate_for_field_type(field_value(field_types, name))
            except KeyError:
                known = None
            if known is not None:
                return known == predicate
        if node.name.upper() in {"DATETIMENOW", "DATETIMETODAY", "DATETIMESTART"}:
            from alteryx2python.runtime.variables import ACTIVE_VARIABLES

            if node.args:
                raise UnsupportedExpressionError(f"{node.name} takes no arguments")
            return call_function(node.name, [ACTIVE_VARIABLES.get().get("__as_of__")])
        return call_function(node.name, [evaluate_expression(arg, row, constants, field_types=field_types) for arg in node.args])
    raise UnsupportedExpressionError("Expression evaluator does not support this node yet")


def _evaluate_binary(node: BinaryExpression, row: dict[str, Any], constants: dict[str, Any] | None = None, *, field_types=None) -> Any:
    if node.operator == "AND":
        return bool(evaluate_expression(node.left, row, constants, field_types=field_types)) and bool(evaluate_expression(node.right, row, constants, field_types=field_types))
    if node.operator == "OR":
        return bool(evaluate_expression(node.left, row, constants, field_types=field_types)) or bool(evaluate_expression(node.right, row, constants, field_types=field_types))

    left = evaluate_expression(node.left, row, constants, field_types=field_types)
    right = evaluate_expression(node.right, row, constants, field_types=field_types)
    if node.operator == "+":
        return add_nullable(left, right)
    if node.operator == "%":
        return modulo(left, right)
    if node.operator == "/":
        return divide(left, right)
    if node.operator in {"-", "*", "^"}:
        left, right = arithmetic_operand(left), arithmetic_operand(right)
    if node.operator == "-":
        return left - right
    if node.operator == "*":
        return left * right
    if node.operator == "^":
        return left ** right
    if node.operator in {"=", "==", "!=", ">", ">=", "<", "<="}:
        return compare_values(left, right, node.operator)
    raise UnsupportedExpressionError(f"Unsupported binary operator: {node.operator}")
