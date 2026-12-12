"""Shared scalar operators for standalone scripts and modular packages."""

from __future__ import annotations

import re
from dataclasses import fields, is_dataclass

from alteryx2python.expressions.ast import (
    BinaryExpression,
    ConditionalExpression,
    FieldReference,
    FunctionExpression,
    LiteralExpression,
    UnaryExpression,
    is_predicate,
)
from alteryx2python.expressions.functions import FUNCTION_REGISTRY
from alteryx2python.expressions.numeric import (
    add_nullable,
    arithmetic_operand,
    compare_values,
    divide,
    formula_truth,
    modulo,
)
from alteryx2python.generator.parameters import ParameterExpression
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.generator.vectorized_lowering import expression_literal

_GUARANTEED_BOOL_FUNCTIONS = frozenset({"ISNULL", "ISEMPTY", "CONTAINS", "STARTSWITH", "REGEX_MATCH"})


def _is_guaranteed_bool_expr(node) -> bool:
    from alteryx2python.expressions.ast import (
        BinaryExpression,
        FunctionExpression,
        LiteralExpression,
        UnaryExpression,
    )

    if isinstance(node, LiteralExpression):
        return isinstance(node.value, bool)
    if isinstance(node, UnaryExpression):
        return node.operator == "!"
    if isinstance(node, BinaryExpression):
        return node.operator in {"=", "==", "!=", ">", ">=", "<", "<=", "AND", "OR"}
    if isinstance(node, FunctionExpression):
        return node.name.upper() in _GUARANTEED_BOOL_FUNCTIONS
    return False


def _flatten_logical_chain(node, operator: str) -> list:
    from alteryx2python.expressions.ast import BinaryExpression

    if isinstance(node, BinaryExpression) and node.operator == operator:
        return [*_flatten_logical_chain(node.left, operator), *_flatten_logical_chain(node.right, operator)]
    return [node]


def render_scalar(compiler, expr, parameters, field, *, literal_names=None, legacy=False):
    """Keep field/parameter binding at the call site and share operator lowering."""
    linker = compiler.linker

    def truth_expr(node) -> str:
        rendered = render(node)
        if legacy:
            return f"bool({rendered})"
        if _is_guaranteed_bool_expr(node):
            return rendered
        return f"{linker.function(formula_truth)}({rendered})"

    def render(node) -> str:
        if isinstance(node, ParameterExpression):
            return parameters[node.name] if legacy else parameters.get(node.name, node.name)
        if isinstance(node, LiteralExpression):
            return (literal_names or {}).get(id(node), expression_literal(node.value))
        if isinstance(node, FieldReference):
            return field(node.name)
        if isinstance(node, ConditionalExpression):
            return (
                f"({render(node.true_value)} if {truth_expr(node.condition)} else {render(node.false_value)})"
            )
        if isinstance(node, UnaryExpression) and node.operator == "!":
            return f"(not {truth_expr(node.operand)})"
        if isinstance(node, UnaryExpression) and node.operator in {"-", "+"}:
            return f"({node.operator}{linker.function(arithmetic_operand)}({render(node.operand)}))"
        if isinstance(node, FunctionExpression):
            fn_up = node.name.upper()
            if not legacy and fn_up == "FILEEXISTS" and len(node.args) == 1:
                compiler.expression_needs_file_exists = True
                return f"operations['file_exists']({render(node.args[0])})"
            fn = FUNCTION_REGISTRY.get(fn_up)
            if fn is None:
                raise UnsupportedLowering(f"Unknown expression function: {node.name}")
            h_name = linker.function(fn)
            if fn_up in {"DATETIMENOW", "DATETIMETODAY", "DATETIMESTART"}:
                if legacy:
                    if node.args:
                        raise UnsupportedLowering(f"{node.name} takes no arguments")
                    if compiler.reusable:
                        compiler.reusable.needs_clock = True
                    return f"{h_name}(as_of)"
                as_of_var = parameters.get("__as_of__", "None")
                return f"{h_name}({as_of_var} or None)"
            arguments = [render(arg) for arg in node.args]
            if not legacy and fn_up == "TOSTRING" and node.args and is_predicate(node.args[0]):
                arguments.append("boolean_sign=-1")
            return f"{h_name}(" + ", ".join(arguments) + ")"
        if isinstance(node, BinaryExpression):
            op = node.operator
            if op in {"AND", "OR"}:
                clauses = [truth_expr(part) for part in _flatten_logical_chain(node, op)]
                return "(" + f" {op.lower()} ".join(clauses) + ")"
            left, right = render(node.left), render(node.right)
            if op == "+":
                return f"{linker.function(add_nullable)}({left}, {right})"
            if op == "%":
                return f"{linker.function(modulo)}({left}, {right})"
            if op == "/":
                return f"{linker.function(divide)}({left}, {right})"
            if op in {"-", "*", "^"}:
                h_op = linker.function(arithmetic_operand)
                l_code = (
                    left
                    if isinstance(node.left, LiteralExpression) and node.left.value is not None
                    else f"{h_op}({left})"
                )
                r_code = (
                    right
                    if isinstance(node.right, LiteralExpression) and node.right.value is not None
                    else f"{h_op}({right})"
                )
                operator = "**" if op == "^" else op
                return f"({l_code} {operator} {r_code})"
            if op in {"=", "==", "!=", ">", ">=", "<", "<="}:
                return f"{linker.function(compare_values)}({left}, {right}, {op!r})"
        raise UnsupportedLowering(f"Unsupported expression AST: {type(node).__name__}")

    return render(expr)


def referenced_fields(expr):
    """Collect field references in source order, including those in lazy branches."""
    names = {}

    def visit(node):
        if isinstance(node, FieldReference):
            names[node.name] = None
        elif is_dataclass(node):
            for field in fields(node):
                visit(getattr(node, field.name))
        elif isinstance(node, (list, tuple)):
            for item in node:
                visit(item)

    visit(expr)
    return list(names)


def row_references(expr, limit):
    """Collect relative row dependencies in source order for both backends."""
    refs = {}
    for name in referenced_fields(expr):
        match = re.fullmatch(r"Row([+-]?\d+):(.+)", name)
        if match and 0 < abs(int(match[1])) <= limit:
            refs[name] = (int(match[1]), match[2])
    return refs
