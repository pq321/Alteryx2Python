"""Bind data-tool Question references in the receiving tool's scope."""
from __future__ import annotations

from alteryx2python.app_bindings import analyze_app_interface, expression_references
from alteryx2python.expressions.ast import LiteralExpression
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.generator.action_bindings import (
    BindingExpression, ParameterExpression, bind_expression_references,
    binding_data_expression, question_text_binding,
)
from alteryx2python.generator.source_linker import UnsupportedLowering


EXPRESSION_KEYS = {
    "expression", "expression_init", "expression_cond", "expression_loop",
    "message_expression", "filter_expression", "condition_expression",
}


def expression_slots(node):
    """Yield normalized expression paths without inspecting another tool's scope."""
    def walk(config, path=()):
        if isinstance(config, dict):
            if config.get("enabled") is False:
                return
            for key, value in config.items():
                if isinstance(value, str) and key in EXPRESSION_KEYS and value:
                    yield (*path, key), value
                elif isinstance(value, (dict, list)):
                    yield from walk(value, (*path, key))
        elif isinstance(config, list):
            for index, item in enumerate(config):
                yield from walk(item, (*path, index))

    yield from walk(node.config.get("normalized", node.config))


def bind_formula_questions(workflow, expressions, parameters, *, analysis=None):
    """Compatibility entry point used by the optimizer; binds every expression slot."""
    if not workflow.source_xml:
        return
    analysis = analysis or analyze_app_interface(workflow)
    for message in analysis.blockers:
        if message.startswith("Wireless Question"):
            raise UnsupportedLowering(message)
    answers = workflow.metadata.get("answers", {})
    names = {parameter["name"] for parameter in parameters}
    questions = {question.name: question for question in analysis.questions}
    for node in workflow.nodes:
        aliases = analysis.scoped_references.get(node.node_id, {})
        direct = analysis.token_references.get(node.node_id, ())
        refs = {**{f"Question.{name}": name for name in direct}, **aliases}
        if not refs:
            continue
        for path, text in expression_slots(node):
            key = node.node_id, path
            available = expression_references(text)
            aliases_in_slot = {alias: name for alias, name in refs.items()
                               if alias in available or f"%{alias}%" in available}
            token_values = {}
            for alias, name in refs.items():
                if alias.startswith("Question.") and (name in names or name in answers):
                    token_values[alias[9:]] = (
                        BindingExpression("parameter", value=name) if name in names
                        else BindingExpression("literal", value=answers[name])
                    )
            template = question_text_binding(text, token_values)
            has_text_tokens = template != BindingExpression("literal", value=text)
            if not aliases_in_slot and key not in expressions and not has_text_tokens:
                continue
            replacements = {}
            for alias, name in refs.items():
                if name in names:
                    bound = ParameterExpression(name)
                elif name in answers:
                    bound = LiteralExpression(answers[name])
                elif alias in aliases_in_slot:
                    raise UnsupportedLowering(f"Wireless Question is unbound on tool #{node.node_id}: {alias}")
                else:
                    continue
                replacements[alias] = bound
                replacements[f"%{alias}%"] = bound
            ast = expressions.get(key)
            if ast is None:
                ast = binding_data_expression(template, questions) if has_text_tokens else parse_expression(text)
            bound = bind_expression_references(ast, replacements)
            if bound != ast or has_text_tokens:
                expressions[key] = bound
