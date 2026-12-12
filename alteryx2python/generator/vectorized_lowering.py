"""Vectorized Pandas and clean scalar Python lowering for Phase 2 expressions."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import math
from typing import Any, Callable

from alteryx2python.expressions.ast import (
    BinaryExpression,
    ConditionalExpression,
    ExpressionNode,
    FieldReference,
    FunctionExpression,
    LiteralExpression,
    UnaryExpression,
    is_predicate,
)
from alteryx2python.expressions.numeric import (
    add_nullable,
    apply_binary_series,
    compare_values,
    divide,
    formula_truth,
    subtract_or_multiply,
)
from alteryx2python.expressions.standard_functions import pow_number
from alteryx2python.generator.parameters import ParameterExpression


STRING_RETURNING_FUNCS = frozenset({
    "TRIM", "TRIMLEFT", "TRIMRIGHT", "UPPERCASE", "LOWERCASE", "TITLECASE",
    "LEFT", "RIGHT", "SUBSTRING", "REPLACE", "REGEX_REPLACE", "PADLEFT", "PADRIGHT",
    "TOSTRING", "DATETIMEFORMAT", "FILEADDPATHS",
})
BOOL_RETURNING_FUNCS = frozenset({
    "ISNULL", "ISEMPTY", "CONTAINS", "STARTSWITH", "ENDSWITH",
})
NUMERIC_RETURNING_FUNCS = frozenset({
    "TONUMBER", "ABS", "CEIL", "FLOOR", "LENGTH", "ROUND",
})


@dataclass
class LoweredExpr:
    code: str
    is_series: bool
    kind: str  # "string" | "numeric" | "bool" | "any"
    imports: set[str] = field(default_factory=set)
    nullable_bool: bool = False


def expression_literal(value: Any) -> str:
    if isinstance(value, float):
        return ast.unparse(ast.Constant(value))
    return repr(value)


def _resolve_special_ref(
    node: FieldReference,
    param_names: dict[str, str],
    static_constants: dict[str, Any],
) -> tuple[str, str] | None:
    """Resolve explicit Question.* / User.* / Engine.* token references (bare names are record columns)."""
    clean = node.name.strip("%")
    if not clean.startswith(("Question.", "User.", "Engine.")):
        return None
    if clean in param_names:
        return param_names[clean], "any"
    if clean.startswith("Question.") and clean[9:] in param_names:
        return param_names[clean[9:]], "any"
    if clean in static_constants:
        val = static_constants[clean]
        kind = "string" if isinstance(val, str) else ("bool" if isinstance(val, bool) else ("numeric" if isinstance(val, (int, float)) else "any"))
        return expression_literal(val), kind
    return None


def _infer_param_kind(py_name: str, param_meta: dict[str, dict[str, Any]]) -> str:
    meta = param_meta.get(py_name, {})
    q_kind = meta.get("kind", "")
    if q_kind in {"BooleanGroup", "CheckBoxGroup", "RadioGroup", "RadioButtonGroup"}:
        return "bool"
    if q_kind == "NumericUpDown":
        return "numeric"
    if q_kind in {"TextBox", "QuestionTextBox", "Date", "DropDown", "FileBrowse", "QuestionFileBrowse", "FolderBrowse"}:
        return "string"
    return "any"


def _ensure_bool_mask(expr: LoweredExpr, *, na_default: bool = False) -> tuple[str, set[str]]:
    if not expr.is_series:
        if expr.kind == "string":
            return f"(str({expr.code}).casefold() == 'true')", set(expr.imports)
        return f"bool({expr.code})", set(expr.imports)
    if expr.nullable_bool or expr.kind != "bool":
        code = expr.code
        if not (code.startswith("(") and code.endswith(")")) and " " in code:
            code = f"({code})"
        if expr.kind == "string":
            return f'{code}.astype("string").str.casefold().eq("true").fillna({na_default!r})', set(expr.imports)
        if expr.kind == "numeric":
            return f"{code}.fillna({int(na_default)}).ne(0).astype(bool)", set(expr.imports)
        if expr.kind == "bool":
            return f"{code}.astype('boolean').fillna({na_default!r}).astype(bool)", set(expr.imports)
        return (
            f"{code}.astype(object).map(lambda v: {na_default!r} if pd.isna(v) "
            f"else (v.casefold() == 'true' if isinstance(v, str) else bool(v))).astype(bool)"
        ), set(expr.imports)
    return expr.code, set(expr.imports)


def _power_of_ten_decimals(multiple: float) -> int | None:
    if multiple <= 0 or not math.isfinite(multiple):
        return None
    log10 = -math.log10(multiple)
    rounded = round(log10)
    if abs(log10 - rounded) < 1e-9 and rounded >= 0:
        return int(rounded)
    return None


def try_lower_vectorized(
    expression: ExpressionNode,
    frame_var: str,
    *,
    param_names: dict[str, str] | None = None,
    param_meta: dict[str, dict[str, Any]] | None = None,
    static_constants: dict[str, Any] | None = None,
    known_column_kinds: dict[str, str] | None = None,
    resolve_field: Callable[[], str] | None = None,
    casefold_comparisons: bool = True,
    link: Callable | None = None,
    row_references: dict[str, LoweredExpr] | None = None,
    stringify: Callable[[], str] | None = None,
    materialized: dict[int, LoweredExpr] | None = None,
) -> LoweredExpr | None:
    """Lower ExpressionNode to vectorized Pandas / clean scalar Python, or None if unsupported."""
    param_names = param_names or {}
    param_meta = param_meta or {}
    static_constants = static_constants or {}
    known_column_kinds = known_column_kinds or {}
    folded_kinds = {column.casefold(): kind for column, kind in known_column_kinds.items()}

    def linked_binary(left, right, function, *args, kind):
        if link is None:
            return None
        kernel = link(function)
        is_series = left.is_series or right.is_series
        arguments = [left.code, right.code]
        if is_series:
            arguments.append(kernel)
            kernel = link(apply_binary_series)
        arguments.extend(repr(arg) for arg in args)
        if is_series and kind == "bool":
            arguments.append("dtype=bool")
        code = f"{kernel}({', '.join(arguments)})"
        return LoweredExpr(code, is_series, kind, left.imports | right.imports)

    def is_constant(node):
        return isinstance(node, LiteralExpression) or (
            isinstance(node, FunctionExpression) and node.name.upper() == "NULL" and not node.args
        )

    def lower(node: ExpressionNode) -> LoweredExpr | None:
        if materialized and id(node) in materialized:
            return materialized[id(node)]
        if isinstance(node, LiteralExpression):
            val = node.value
            if val is None:
                return LoweredExpr("None", is_series=False, kind="any")
            if isinstance(val, bool):
                return LoweredExpr(repr(val), is_series=False, kind="bool")
            if isinstance(val, (int, float)):
                return LoweredExpr(expression_literal(val), is_series=False, kind="numeric")
            if isinstance(val, str):
                return LoweredExpr(repr(val), is_series=False, kind="string")
            return LoweredExpr(repr(val), is_series=False, kind="any")

        if isinstance(node, ParameterExpression):
            py_name = param_names.get(node.name, node.name)
            return LoweredExpr(py_name, is_series=False, kind=_infer_param_kind(py_name, param_meta))

        if isinstance(node, FieldReference):
            if row_references and node.name in row_references:
                return row_references[node.name]
            special = _resolve_special_ref(node, param_names, static_constants)
            if special is not None:
                code, s_kind = special
                if s_kind == "any" and code in param_meta:
                    s_kind = _infer_param_kind(code, param_meta)
                return LoweredExpr(code, is_series=False, kind=s_kind)
            # Row-offset references (MultiRowFormula) cannot lower as plain column Series
            if node.name.startswith(("Row-", "Row+")) or node.name == "_CurrentField_":
                return None
            c_kind = folded_kinds.get(node.name.casefold(), "any")
            if c_kind == "decimal":
                return None
            code = f"{frame_var}[{node.name!r}]"
            if resolve_field and node.name not in known_column_kinds:
                code = f"{resolve_field()}({frame_var}, {node.name!r})"
            return LoweredExpr(
                code,
                is_series=True,
                kind=c_kind,
                nullable_bool=(c_kind == "bool"),
            )

        if isinstance(node, UnaryExpression):
            inner = lower(node.operand)
            if inner is None:
                return None
            if node.operator == "!":
                if not inner.is_series:
                    mask, _ = _ensure_bool_mask(inner)
                    code = f"(not {mask})"
                    return LoweredExpr(code, is_series=False, kind="bool", imports=set(inner.imports))
                mask, imps = _ensure_bool_mask(inner, na_default=False)
                return LoweredExpr(f"(~{mask})", is_series=True, kind="bool", imports=imps)
            if node.operator in {"-", "+"} and inner.kind == "numeric":
                return LoweredExpr(
                    f"({node.operator}{inner.code})",
                    is_series=inner.is_series,
                    kind="numeric",
                    imports=set(inner.imports),
                )
            return None

        if isinstance(node, BinaryExpression):
            left = lower(node.left)
            right = lower(node.right)
            if left is None or right is None:
                return None
            imps = set(left.imports) | set(right.imports)
            op = node.operator
            either_series = left.is_series or right.is_series

            if op in {"AND", "OR"}:
                if not either_series:
                    py_op = "and" if op == "AND" else "or"
                    if link is None and "any" in {left.kind, right.kind}:
                        return None
                    truth = link(formula_truth) if link is not None else None
                    l_code = f"{truth}({left.code})" if truth else _ensure_bool_mask(left)[0]
                    r_code = f"{truth}({right.code})" if truth else _ensure_bool_mask(right)[0]
                    return LoweredExpr(f"({l_code} {py_op} {r_code})", is_series=False, kind="bool", imports=imps)
                # Series operators evaluate both sides. A constant RHS can safely be eager.
                if not left.is_series or not is_constant(node.right):
                    return None
                bit_op = "&" if op == "AND" else "|"
                lm, li = _ensure_bool_mask(left)
                rm, ri = _ensure_bool_mask(right)
                return LoweredExpr(f"({lm} {bit_op} {rm})", is_series=True, kind="bool", imports=imps | li | ri)

            kinds = {left.kind, right.kind}
            if op in {"+", "-", "*", "/", "^"} and (
                "any" in kinds or ("string" in kinds and (op != "+" or kinds != {"string"}))
            ):
                if op == "+":
                    return linked_binary(left, right, add_nullable, kind="any")
                if op == "/":
                    return linked_binary(left, right, divide, kind="numeric")
                if op == "^":
                    return linked_binary(left, right, pow_number, kind="numeric")
                return linked_binary(left, right, subtract_or_multiply, op, kind="numeric")

            if op == "+":
                if (isinstance(node.left, LiteralExpression) and isinstance(node.right, LiteralExpression)
                        and type(node.left.value) is int and type(node.right.value) is int):
                    value = add_nullable(node.left.value, node.right.value)
                    return LoweredExpr(expression_literal(value), False, "numeric", imps)
                is_str_concat = left.kind == "string" or right.kind == "string"
                if is_str_concat:
                    def as_str_part(part: LoweredExpr) -> str:
                        if part.code == "None":
                            return '""'
                        if part.kind == "string":
                            return part.code
                        if part.is_series:
                            return f'{part.code}.astype("string")'
                        return f"str({part.code})"

                    left_text, right_text = as_str_part(left), as_str_part(right)
                    if left.is_series and right.is_series:
                        code = f'{left_text}.add({right_text}, fill_value="")'
                    elif left.is_series and isinstance(node.right, LiteralExpression) and right.kind == "string":
                        code = f'({left_text}.fillna("") + {right_text})'
                    elif right.is_series and isinstance(node.left, LiteralExpression) and left.kind == "string":
                        code = f'({left_text} + {right_text}.fillna(""))'
                    else:
                        code = f"({left_text} + {right_text})"
                    return LoweredExpr(code, is_series=either_series, kind="string", imports=imps)
            if op in {"+", "-", "*", "/", "^"}:
                python_op = "**" if op == "^" else op
                left_code, right_code = left.code, right.code
                if op == "/":
                    if right.is_series:
                        right_code = f"({right_code}).mask(lambda denominator: denominator.eq(0))"
                    elif isinstance(node.right, LiteralExpression) and isinstance(node.right.value, (int, float)):
                        if node.right.value == 0:
                            right_code = "float('nan')"
                    elif right.code != "None":
                        right_code = (
                            f"({right_code} if pd.notna({right_code}) and {right_code} != 0 else float('nan'))"
                        )
                code = f"({left_code} {python_op} {right_code})"
                return LoweredExpr(code, is_series=either_series, kind="numeric", imports=imps)

            if op in {"=", "==", "!=", "<", "<=", ">", ">="}:
                py_cmp = "==" if op == "=" else op
                if "None" in (left.code, right.code):
                    other = right if left.code == "None" else left
                    if py_cmp in {"==", "!="} and other.is_series:
                        method = "isna" if py_cmp == "==" else "notna"
                        return LoweredExpr(f"{other.code}.{method}()", True, "bool", imps)
                    return linked_binary(left, right, compare_values, py_cmp, kind="bool")

                if casefold_comparisons and (
                    "any" in kinds or kinds == {"string", "numeric"}
                    or ("string" in kinds and py_cmp not in {"==", "!="})
                ):
                    return linked_binary(left, right, compare_values, py_cmp, kind="bool")
                if not either_series:
                    if casefold_comparisons and left.kind == right.kind == "string":
                        return LoweredExpr(
                            f"({left.code}.casefold() {py_cmp} {right.code}.casefold())",
                            is_series=False,
                            kind="bool",
                            imports=imps,
                        )
                    return LoweredExpr(f"({left.code} {py_cmp} {right.code})", is_series=False, kind="bool", imports=imps)

                if {left.kind, right.kind} == {"string", "numeric"}:
                    return None
                na_val = py_cmp == "!="
                # Prefer idiomatic Series methods (.eq / .ne / .gt / .ge / .lt / .le) when left is Series & right is scalar
                method_map = {"==": "eq", "!=": "ne", "<": "lt", "<=": "le", ">": "gt", ">=": "ge"}
                if left.is_series and not right.is_series:
                    if casefold_comparisons and (left.kind == "string" or right.kind == "string") and py_cmp in {"==", "!="}:
                        r_cf = repr(str(node.right.value).casefold()) if isinstance(node.right, LiteralExpression) else f"str({right.code}).casefold()"
                        code = f'{left.code}.astype("string").str.casefold().{method_map[py_cmp]}({r_cf}).fillna({na_val!r})'
                        return LoweredExpr(code, is_series=True, kind="bool", imports=imps)
                    code = f"{left.code}.{method_map[py_cmp]}({right.code})"
                    if py_cmp not in {"==", "!="}:
                        return LoweredExpr(f"{code}.fillna(False)", True, "bool", imps)
                    return LoweredExpr(code, is_series=True, kind="bool", imports=imps, nullable_bool=True)

                if (py_cmp in {"==", "!="} and left.is_series and right.is_series
                        and left.kind != "string" and right.kind != "string"):
                    equal = f"(({left.code}.eq({right.code})).fillna(False) | ({left.code}.isna() & {right.code}.isna()))"
                    return LoweredExpr(f"~{equal}" if py_cmp == "!=" else equal, True, "bool", imps)
                if casefold_comparisons and (left.kind == "string" or right.kind == "string") and py_cmp in {"==", "!="}:
                    l_cf = f'{left.code}.astype("string").str.casefold()' if left.is_series else f"str({left.code}).casefold()"
                    r_cf = f'{right.code}.astype("string").str.casefold()' if right.is_series else f"str({right.code}).casefold()"
                    return LoweredExpr(
                        f"({l_cf} {py_cmp} {r_cf}).fillna({na_val!r})",
                        is_series=True,
                        kind="bool",
                        imports=imps,
                    )
                return LoweredExpr(
                    f"({left.code} {py_cmp} {right.code})",
                    is_series=True,
                    kind="bool",
                    imports=imps,
                    nullable_bool=True,
                )

            return None

        if isinstance(node, ConditionalExpression):
            condition = lower(node.condition)
            if condition is None:
                return None
            # np.where evaluates both values before selection. Keep row-dependent
            # branches and ELSEIF conditions on the compiler's lazy scalar path.
            if condition.is_series and not (is_constant(node.true_value) and is_constant(node.false_value)):
                return None
            when_true, when_false = lower(node.true_value), lower(node.false_value)
            if when_true is None or when_false is None:
                return None
            imps = condition.imports | when_true.imports | when_false.imports
            result_kind = when_true.kind if when_true.kind == when_false.kind else "any"
            mask, mask_imports = _ensure_bool_mask(condition)
            imps |= mask_imports
            if not condition.is_series:
                if condition.kind == "any":
                    if link is None:
                        return None
                    mask = f"{link(formula_truth)}({condition.code})"
                return LoweredExpr(
                    f"({when_true.code} if {mask} else {when_false.code})",
                    is_series=when_true.is_series or when_false.is_series,
                    kind=result_kind,
                    imports=imps,
                )

            imps.add("import numpy as np")
            true_code, false_code = when_true.code, when_false.code
            if when_true.kind != when_false.kind:
                true_code = f"np.asarray({true_code}, dtype=object)"
                false_code = f"np.asarray({false_code}, dtype=object)"
            return LoweredExpr(
                f"pd.Series(np.where({mask}, {true_code}, {false_code}), index={frame_var}.index)",
                is_series=True,
                kind=result_kind,
                imports=imps,
            )

        if isinstance(node, FunctionExpression):
            fn = node.name.upper()
            lowered_args = [lower(a) for a in node.args]
            if any(a is None for a in lowered_args):
                return None
            args = [a for a in lowered_args if a is not None]
            imps = {imp for a in args for imp in a.imports}
            any_series = any(a.is_series for a in args)

            if fn == "NULL" and len(args) == 0:
                return LoweredExpr("None", is_series=False, kind="any")

            if fn in {"DATETIMENOW", "DATETIMETODAY", "DATETIMESTART"} and len(args) == 0:
                as_of_var = param_names.get("__as_of__", "None")
                imps.add("from datetime import datetime")
                fmt = "%Y-%m-%d %H:%M:%S" if fn != "DATETIMETODAY" else "%Y-%m-%d"
                code = f"(pd.Timestamp({as_of_var}).strftime({fmt!r}) if {as_of_var} else datetime.now().strftime({fmt!r}))"
                return LoweredExpr(code, is_series=False, kind="string", imports=imps)

            if fn == "ISNULL" and len(args) == 1:
                a0 = args[0]
                if a0.is_series:
                    return LoweredExpr(f"{a0.code}.isna()", is_series=True, kind="bool", imports=imps)
                return LoweredExpr(f"pd.isna({a0.code})", is_series=False, kind="bool", imports=imps)

            if fn == "ISEMPTY" and len(args) == 1:
                a0 = args[0]
                if a0.is_series:
                    return LoweredExpr(f'({a0.code}.isna() | {a0.code}.astype("string").eq(""))', is_series=True, kind="bool", imports=imps)
                return LoweredExpr(f"({a0.code} is None or str({a0.code}) == '')", is_series=False, kind="bool", imports=imps)

            if fn in {"ISNUMBER", "ISINTEGER", "ISSTRING"} and len(args) == 1 and args[0].is_series:
                if link is None:
                    return None
                if fn != "ISINTEGER" and isinstance(node.args[0], FieldReference):
                    from alteryx2python.expressions.standard_functions import type_predicate_series

                    helper = link(type_predicate_series)
                    code = f"{helper}({args[0].code}, {frame_var}.attrs.get('alteryx_schema', ()), {fn!r})"
                    return LoweredExpr(code, True, "bool", imps)
                from alteryx2python.expressions.functions import FUNCTION_REGISTRY

                helper = link(FUNCTION_REGISTRY[fn])
                return LoweredExpr(f"{args[0].code}.map({helper})", True, "bool", imps)

            if fn == "IN" and len(args) > 1 and args[0].is_series and all(
                isinstance(arg, LiteralExpression) for arg in node.args[1:]
            ) and link is not None:
                from alteryx2python.expressions.numeric import membership_series

                values = [arg.value for arg in node.args[1:]]
                helper = link(membership_series)
                return LoweredExpr(f"{helper}({args[0].code}, {values!r})", True, "bool", imps)

            if fn in {"TRIM", "TRIMLEFT", "TRIMRIGHT", "UPPERCASE", "LOWERCASE"} and len(args) == 1:
                a0 = args[0]
                str_method = {
                    "TRIM": "strip()",
                    "TRIMLEFT": "lstrip()",
                    "TRIMRIGHT": "rstrip()",
                    "UPPERCASE": "upper()",
                    "LOWERCASE": "lower()",
                }[fn]
                if a0.is_series:
                    base = a0.code if a0.kind == "string" else f'{a0.code}.astype("string")'
                    return LoweredExpr(f"{base}.str.{str_method}", is_series=True, kind="string", imports=imps)
                return LoweredExpr(f"(None if pd.isna({a0.code}) else str({a0.code}).{str_method})",
                                   is_series=False, kind="string", imports=imps)

            if fn == "LENGTH" and len(args) == 1:
                a0 = args[0]
                if a0.is_series:
                    return LoweredExpr(f'{a0.code}.astype("string").str.len().fillna(0)', is_series=True, kind="numeric", imports=imps)
                return LoweredExpr(f"(0 if pd.isna({a0.code}) else len(str({a0.code})))", is_series=False, kind="numeric", imports=imps)

            if (fn in {"LEFT", "RIGHT"} and len(args) == 2 and args[0].is_series
                    and isinstance(node.args[1], LiteralExpression)
                    and isinstance(node.args[1].value, (int, float))):
                value = args[0]
                width = int(node.args[1].value)
                code = value.code if value.kind == "string" else f'{value.code}.astype("string")'
                if width == 0 or fn == "LEFT" and width > 0:
                    code += f".str.slice(stop={width})"
                elif width > 0:
                    code += f".str.slice(start={-width})"
                return LoweredExpr(code, True, "string", imps)

            if fn == "SUBSTRING" and len(args) == 3 and not args[1].is_series and not args[2].is_series:
                if any(arg.code == "None" for arg in args[1:]):
                    return None
                if not (
                    isinstance(node.args[1], LiteralExpression)
                    and isinstance(node.args[2], LiteralExpression)
                    and isinstance(node.args[1].value, (int, float))
                    and isinstance(node.args[2].value, (int, float))
                    and int(node.args[1].value) >= 0
                    and int(node.args[2].value) >= 0
                ):
                    return None
                a0, start_arg, len_arg = args
                if a0.is_series:
                    base = a0.code if a0.kind == "string" else f'{a0.code}.astype("string")'
                    return LoweredExpr(
                        f"{base}.str.slice(int({start_arg.code}), int({start_arg.code}) + int({len_arg.code}))",
                        is_series=True,
                        kind="string",
                        imports=imps,
                    )
                return LoweredExpr(
                    f"str({a0.code})[int({start_arg.code}):int({start_arg.code}) + int({len_arg.code})]",
                    is_series=False,
                    kind="string",
                    imports=imps,
                )

            if fn == "REPLACE" and len(args) == 3 and not args[1].is_series and not args[2].is_series:
                a0, pat_arg, rep_arg = args
                if not all(isinstance(arg, LiteralExpression) and isinstance(arg.value, str)
                           for arg in node.args[1:]) or not node.args[1].value:
                    return None
                if a0.is_series:
                    base = a0.code if a0.kind == "string" else f'{a0.code}.astype("string")'
                    return LoweredExpr(
                        f'{base}.fillna("").str.replace({pat_arg.code}, {rep_arg.code}, regex=False)',
                        is_series=True,
                        kind="string",
                        imports=imps,
                    )
                return LoweredExpr(f'(("" if pd.isna({a0.code}) else str({a0.code})).replace({pat_arg.code}, {rep_arg.code}))', is_series=False, kind="string", imports=imps)

            if (fn == "CONTAINS" and len(args) in {2, 3}
                    and isinstance(node.args[1], LiteralExpression) and isinstance(node.args[1].value, str)):
                a0 = args[0]
                case_ins = True
                if len(args) == 3 and isinstance(node.args[2], LiteralExpression):
                    case_ins = bool(node.args[2].value)
                elif len(args) == 3:
                    return None
                if a0.is_series:
                    base = f'{a0.code}.astype("string")'
                    target = node.args[1].value
                    if case_ins:
                        base += ".str.casefold()"
                        target = target.casefold()
                    return LoweredExpr(
                        f"{base}.str.contains({target!r}, regex=False, na=False)",
                        is_series=True,
                        kind="bool",
                        imports=imps,
                    )
                return None

            if (fn in {"STARTSWITH", "ENDSWITH"} and len(args) in {2, 3} and args[0].is_series
                    and isinstance(node.args[1], LiteralExpression) and isinstance(node.args[1].value, str)):
                if len(args) == 3 and not isinstance(node.args[2], LiteralExpression):
                    return None
                method = "startswith" if fn == "STARTSWITH" else "endswith"
                text = f'{args[0].code}.astype("string")'
                target = node.args[1].value
                if len(args) == 2 or node.args[2].value:
                    text += ".str.casefold()"
                    target = target.casefold()
                return LoweredExpr(f"{text}.str.{method}({target!r}, na=False)", True, "bool", imps)

            if fn == "TONUMBER" and len(args) == 1 and args[0].is_series:
                if link is not None:
                    from alteryx2python.expressions.functions import FUNCTION_REGISTRY

                    helper = link(FUNCTION_REGISTRY[fn])
                    return LoweredExpr(f"{args[0].code}.map({helper})", True, "numeric", imps)
                return LoweredExpr(f'pd.to_numeric({args[0].code}, errors="coerce")', True, "numeric", imps)

            if fn == "TOSTRING" and len(args) == 1:
                a0 = args[0]
                if a0.is_series:
                    code = f'{a0.code}.astype("string").fillna("")'
                    if a0.kind != "string" and stringify is not None:
                        sign = ", boolean_sign=-1" if is_predicate(node.args[0]) else ""
                        code = f"{stringify()}({a0.code}{sign})"
                    return LoweredExpr(code, is_series=True, kind="string", imports=imps)
                return None

            if fn == "REGEX_REPLACE" and len(args) == 3 and args[0].is_series and all(
                isinstance(arg, LiteralExpression) and isinstance(arg.value, str) for arg in node.args[1:]
            ):
                from alteryx2python.expressions.functions import normalize_regex_pattern, normalize_regex_replacement

                value = args[0]
                text = value.code if value.kind == "string" else f'{value.code}.astype("string")'
                pattern = normalize_regex_pattern(node.args[1].value)
                replacement = normalize_regex_replacement(node.args[2].value)
                return LoweredExpr(
                    f'{text}.fillna("").str.replace({pattern!r}, {replacement!r}, case=False, regex=True)',
                    is_series=True, kind="string", imports=imps,
                )

            if fn in {"PADLEFT", "PADRIGHT"} and len(args) in {2, 3} and args[0].is_series and all(
                isinstance(arg, LiteralExpression) for arg in node.args[1:]
            ):
                width = node.args[1].value
                fill = str(node.args[2].value) if len(args) == 3 else " "
                if type(width) is not int or not fill:
                    return None
                method = "rjust" if fn == "PADLEFT" else "ljust"
                value = args[0]
                text = f'{value.code}.astype("string")'
                return LoweredExpr(
                    f'{text}.str.{method}({width}, {fill[0]!r})',
                    is_series=True, kind="string", imports=imps,
                )

            if fn == "ABS" and len(args) == 1:
                a0 = args[0]
                code = f"{a0.code}.abs()" if a0.is_series else f"abs({a0.code})"
                return LoweredExpr(code, is_series=a0.is_series, kind="numeric", imports=imps)

            if fn == "ROUND" and len(args) == 2 and isinstance(node.args[1], LiteralExpression):
                mult = node.args[1].value
                if isinstance(mult, (int, float)):
                    decimals = _power_of_ten_decimals(float(mult))
                    if decimals is not None and args[0].is_series:
                        # Use half-away-from-zero safe fallback if needed; keep scalar fallback for exact Alteryx tie-breaking
                        return None
                return None

            if fn == "DATETIMEFORMAT" and len(args) == 2 and not args[1].is_series and link is not None:
                from alteryx2python.expressions.functions import FUNCTION_REGISTRY

                a0, fmt_arg = args
                formatter = link(FUNCTION_REGISTRY[fn])
                if a0.is_series:
                    return LoweredExpr(
                        f"{a0.code}.map(lambda value: {formatter}(value, {fmt_arg.code}))",
                        is_series=True,
                        kind="string",
                        imports=imps,
                    )
                return LoweredExpr(
                    f"{formatter}({a0.code}, {fmt_arg.code})",
                    is_series=False,
                    kind="string",
                    imports=imps,
                )

            if fn == "FILEADDPATHS" and len(args) == 2 and link is not None:
                from alteryx2python.expressions.functions import _file_join

                join = link(_file_join)
                a0, a1 = args
                if not any_series:
                    return LoweredExpr(f"{join}({a0.code}, {a1.code})", False, "string", imps)
                if a0.is_series and not a1.is_series:
                    return LoweredExpr(
                        f"{a0.code}.map(lambda path: {join}(path, {a1.code}))",
                        is_series=True,
                        kind="string",
                        imports=imps,
                    )
                if not a0.is_series and a1.is_series:
                    return LoweredExpr(
                        f"{a1.code}.map(lambda path: {join}({a0.code}, path))",
                        is_series=True,
                        kind="string",
                        imports=imps,
                    )

            return None

        return None

    return lower(expression)
