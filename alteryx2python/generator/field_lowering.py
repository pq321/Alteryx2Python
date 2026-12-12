"""Expression bindings, parameter discovery and field conversions."""

from __future__ import annotations

from typing import Any

from alteryx2python.expressions.fields import field_value as resolve_record_field
from alteryx2python.generator.action_bindings import BindingExpression
from alteryx2python.generator.parameters import ParameterExpression
from alteryx2python.generator.scalar import render_scalar
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.tools.field_contracts import INTEGER_BYTES, STRING_TYPES, field_contract


def _declared_field_kind(dtype: str) -> str:
    if dtype == "FixedDecimal":
        return "decimal"
    if dtype in INTEGER_BYTES or dtype in {"int64", "Float", "Double", "float64"}:
        return "numeric"
    if dtype in {"Bool", "bool"}:
        return "bool"
    if dtype in STRING_TYPES or dtype in {"Date", "DateTime", "Time"}:
        return "string"
    return "any"


def _scalar_expression(emitter, expr, param_names: dict[str, str], static_consts: dict[str, Any]) -> str:
    def field(name):
        clean = name.strip("%")
        if clean.startswith(("Question.", "User.", "Engine.")):
            if clean in param_names:
                return f"row.get({name!r}, {param_names[clean]})"
            if clean.startswith("Question.") and clean[9:] in param_names:
                return f"row.get({name!r}, {param_names[clean[9:]]})"
            if clean in static_consts:
                return f"row.get({name!r}, {static_consts[clean]!r})"
        return f"{emitter.linker.function(resolve_record_field)}(row, {name!r})"

    return render_scalar(emitter, expr, param_names, field)


def _collect_expr_params(expr, param_names: dict[str, str]) -> set[str]:
    from dataclasses import fields as dc_fields
    from dataclasses import is_dataclass

    from alteryx2python.expressions.ast import FieldReference, FunctionExpression

    found: set[str] = set()

    def visit(node) -> None:
        if isinstance(node, ParameterExpression):
            if node.name in param_names:
                found.add(param_names[node.name])
            return
        if isinstance(node, FieldReference):
            clean = node.name.strip("%")
            if clean.startswith(("Question.", "User.", "Engine.")):
                if clean in param_names:
                    found.add(param_names[clean])
                elif clean.startswith("Question.") and clean[9:] in param_names:
                    found.add(param_names[clean[9:]])
            return
        if isinstance(node, FunctionExpression) and node.name.upper() in {
            "DATETIMENOW",
            "DATETIMETODAY",
            "DATETIMESTART",
        }:
            if "__as_of__" in param_names:
                found.add(param_names["__as_of__"])
        if is_dataclass(node):
            for f in dc_fields(node):
                val = getattr(node, f.name)
                if is_dataclass(val):
                    visit(val)
                elif isinstance(val, list):
                    for item in val:
                        if is_dataclass(item):
                            visit(item)

    visit(expr)
    return found


def _native_cast_expr(emitter, series_code: str, dtype: str | None, size: Any = None) -> tuple[str, str]:
    """Return (cast_code, kind_tag) using clean native Pandas by default."""
    if not dtype:
        return series_code, "any"

    if dtype in STRING_TYPES:
        from alteryx2python.generator.native_fields import coerce

        if emitter.semantics == "modern":
            return coerce(emitter, series_code, dtype, size), "string"
        contract = field_contract(dtype, size)
        code = coerce(emitter, series_code, dtype, size)
        if contract and contract.get("size"):
            code = f"{code}.str.slice(0, {contract['size']!r})"
        return code, "string"

    if dtype in INTEGER_BYTES or dtype == "int64":
        if dtype in INTEGER_BYTES:
            if emitter.semantics == "modern":
                from alteryx2python.generator.native_fields import coerce

                return coerce(emitter, series_code, dtype, size), "numeric"
            from alteryx2python.tools.field_contracts import coerce_field

            h_coerce = emitter.linker.function(coerce_field)
            return f"{h_coerce}({series_code}, {dtype!r}, {size!r})", "numeric"
        target = "UInt8" if dtype == "Byte" else ("Int64" if dtype == "int64" else dtype)
        return f'pd.to_numeric({series_code}, errors="coerce").astype({target!r})', "numeric"

    if dtype in {"Float", "Double", "float64"}:
        from alteryx2python.generator.native_fields import coerce

        return coerce(emitter, series_code, dtype, size), "numeric"

    if dtype == "FixedDecimal":
        contract = field_contract(dtype, size)
        width = str((contract or {}).get("size") or size or "19.2")
        _, _, scale_str = width.partition(".")
        scale = int(scale_str or "2")
        from alteryx2python.tools.field_contracts import _fixed_decimal

        prec = int(width.partition(".")[0] or "19")
        h_dec = emitter.linker.function(_fixed_decimal)
        return (
            f"pd.Series([{h_dec}(v, {prec}, {scale}) for v in {series_code}], index={series_code}.index, dtype=object)",
            "decimal",
        )

    if dtype in {"Bool", "bool"}:
        from alteryx2python.tools.field_contracts import coerce_bool

        helper = emitter.linker.function(coerce_bool)
        return f"{series_code}.map({helper}).astype('boolean')", "bool"

    if dtype in {"Date", "DateTime", "Time"}:
        from alteryx2python.tools.field_contracts import coerce_temporal

        helper = emitter.linker.function(coerce_temporal)
        return f'{series_code}.map(lambda value: {helper}(value, {dtype!r})).astype("string")', "string"

    raise UnsupportedLowering(f"Unsupported declared field type: {dtype}")


def _binding_params(bindings, names):
    return {
        names[key]
        for binding in bindings
        for key in BindingExpression.from_dict(binding["expression"]).parameters
    }
