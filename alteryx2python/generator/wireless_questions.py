"""Resolve numbered wireless Formula references in the owning workflow scope."""

import re
from dataclasses import fields, replace
from xml.etree import ElementTree as ET

from alteryx2python.expressions.ast import ExpressionNode, FieldReference, LiteralExpression
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.generator.parameters import ParameterExpression
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.runtime.app_config import question_manifest


def bind_formula_questions(workflow, expressions, parameters):
    answers = workflow.metadata.get("answers", {})
    if not workflow.source_xml or not answers:
        return
    nodes = {node.node_id: node for node in workflow.nodes if node.tool_type == "Formula"}
    root = ET.fromstring(workflow.source_xml)
    question_names = {question.node_id: question.name for question in question_manifest(root)}
    parameter_names = {parameter["name"] for parameter in parameters}
    scoped = {}
    for connection in root.findall("./Connections/Connection"):
        alias = connection.get("name", "")
        if connection.get("Wireless", "").casefold() != "true" or not re.fullmatch(r"#[1-9][0-9]*", alias):
            continue
        origin, target = connection.find("Origin"), connection.find("Destination")
        if origin is None or target is None or origin.get("Connection") != "Question" or target.get("Connection") != "Question":
            continue
        tool_id = target.get("ToolID")
        if tool_id not in nodes:
            continue
        name = question_names.get(origin.get("ToolID"))
        if name not in answers:
            raise UnsupportedLowering(f"Numbered wireless Question is unbound on Formula #{tool_id}: {alias}")
        previous = scoped.setdefault(tool_id, {}).setdefault(alias, name)
        if previous != name:
            raise UnsupportedLowering(f"Numbered wireless Question conflicts on Formula #{tool_id}: {alias}")

    for tool_id, aliases in scoped.items():
        replacements = {
            alias: ParameterExpression(name) if name in parameter_names else LiteralExpression(answers[name])
            for alias, name in aliases.items()
        }
        config = nodes[tool_id].config
        for index, field in enumerate(config.get("normalized", config).get("formula_fields", [])):
            if field.get("enabled") is False:
                continue
            key = (tool_id, ("formula_fields", index, "expression"))
            expression = expressions.get(key) or parse_expression(field["expression"])
            bound = _bind_refs(expression, replacements)
            if expression != bound:
                expressions[key] = bound


def _bind_refs(node, replacements):
    if isinstance(node, FieldReference):
        return replacements.get(node.name, node)
    children = {}
    for field in fields(node):
        value = getattr(node, field.name)
        if isinstance(value, ExpressionNode):
            children[field.name] = _bind_refs(value, replacements)
        elif isinstance(value, list) and all(isinstance(child, ExpressionNode) for child in value):
            children[field.name] = [_bind_refs(child, replacements) for child in value]
    return replace(node, **children) if children else node
