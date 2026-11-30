"""Evaluate private, workflow-defined rule tables without runtime inputs."""
from __future__ import annotations

from dataclasses import fields, is_dataclass

from alteryx2python.expressions.ast import FieldReference, FunctionExpression, LiteralExpression
from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.expressions.parser import parse_expression


_RULE_TABLE_TOOLS = {"TextInput", "TextToColumns", "RegEx", "Formula", "Summarize"}
_EXTERNAL_FUNCTIONS = {
    "DATETIMENOW", "DATETIMETODAY", "DATETIMESTART", "FILEEXISTS",
    "RAND", "RANDINT", "UUIDCREATE", "GETENVIRONMENTVARIABLE",
}


def _static_expression(expression):
    if isinstance(expression, FunctionExpression) and expression.name.upper() in _EXTERNAL_FUNCTIONS:
        return False
    if isinstance(expression, FieldReference) and "." in expression.name:
        qualifier, _, _ = expression.name.lstrip("%").partition(".")
        return qualifier.casefold() not in {"engine", "global", "question", "user"}
    if isinstance(expression, list):
        return all(map(_static_expression, expression))
    if is_dataclass(expression):
        return all(_static_expression(getattr(expression, field.name)) for field in fields(expression))
    return True


def private_rule_table(edge, nodes, incoming, outgoing, dynamic, scope_of):
    """Return one table and its producers when a pure private slice proves it."""
    from alteryx2python.runtime.context import WorkflowContext
    from alteryx2python.runtime.executor import _execution_config
    from alteryx2python.tools.registry import TOOL_REGISTRY

    # The supported block is linear, has embedded data, and contains no
    # editable cells or shared stages with independently observable outputs.
    chain = []
    scope = scope_of(nodes[edge.target_node_id])
    while True:
        node = nodes[edge.source_node_id]
        if (
            node.tool_type not in _RULE_TABLE_TOOLS
            or node.node_id in dynamic
            or scope_of(node) != scope
            or outgoing[node.node_id] != [edge]
            or edge.source_anchor != "Output"
        ):
            return None
        chain.append(node)
        parents = incoming.get(node.node_id, [])
        if node.tool_type == "TextInput":
            if parents:
                return None
            break
        if len(parents) != 1 or parents[0].target_anchor != "Input":
            return None
        edge = parents[0]

    context = WorkflowContext()
    table = None
    try:
        for node in reversed(chain):
            config = _execution_config(node)
            if node.tool_type == "Formula" and not all(
                _static_expression(parse_expression(item["expression"]))
                for item in config["formula_fields"]
            ):
                return None
            entry = TOOL_REGISTRY.get(node.tool_type)
            table = entry.function({"Input": table} if table is not None else {}, config, context)["Output"]
            if len(table.index) > 1000 or context.errors or context.warnings:
                return None
    except (ArithmeticError, KeyError, TypeError, ValueError, NotImplementedError, UnsupportedExpressionError):
        return None
    return table, [node.node_id for node in chain]


def single_replacement_expression(table, config):
    """Bind a single unconditional rule to a normal Formula assignment."""
    if (
        len(table.index) != 1
        or not config.get("value_is_expression")
        or str(config.get("field_type_mode", "")).casefold() not in {"", "autofield"}
    ):
        return None
    record = table.iloc[0]
    target = record.get(config.get("field_field_name", ""))
    value = record.get(config.get("field_output_value", ""))
    if not isinstance(target, str) or not target or not isinstance(value, str) or not value.strip():
        return None
    condition = record.get(config.get("field_expression", ""), "")
    try:
        if str(condition).strip() not in {"", "1", "-1"}:
            parsed = parse_expression(str(condition))
            if not isinstance(parsed, LiteralExpression) or not parsed.value:
                return None
        expression = parse_expression(value)
        if not _static_expression(expression):
            return None
    except UnsupportedExpressionError:
        return None
    return expression, {"field": target, "expression": value, "enabled": True, "type": None, "size": None}
