"""Lower row-dependent calculations and control operations."""

from __future__ import annotations

from typing import Any

from alteryx2python.expressions.fields import record_fields
from alteryx2python.expressions.functions import to_string_series
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.generator.binding_lowering import emit_action_code
from alteryx2python.generator.expression_layout import row_helper
from alteryx2python.generator.field_lowering import (
    _binding_params,
    _collect_expr_params,
    _native_cast_expr,
    _scalar_expression,
)
from alteryx2python.generator.scalar import row_references
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.generator.stage_names import _field_name
from alteryx2python.generator.vectorized_lowering import LoweredExpr, try_lower_vectorized
from alteryx2python.ir.models import NodeIR
from alteryx2python.tools.field_contracts import STRING_TYPES


def _lower_special_stateful(
    emitter,
    node: NodeIR,
    cfg: dict[str, Any],
    arg_names: dict[str, str],
    outputs: tuple[str, ...],
    param_names: dict[str, str],
    static_consts: dict[str, Any],
    in_kinds: dict[str, str],
) -> tuple[list[str], set[str], set[str], list[str], bool, dict[str, str]]:
    kind = node.tool_type
    frame = next(iter(arg_names.values()), None)
    imps: set[str] = set()
    params_used: set[str] = set()

    if kind == "ControlContainer":
        if not outputs:
            return ["return None"], imps, params_used, [], False, {}
        from alteryx2python.tools.canvas import control_log_frame

        active = f"len({arg_names['Control']}.index) > 0" if "Control" in arg_names else "True"
        disabled = [
            binding
            for binding in emitter.action_bindings.get(node.node_id, ())
            if binding["kind"] == "disabled"
        ]
        if disabled:
            test = emit_action_code(disabled[0]["expression"], param_names, emitter.linker)
            params_used.update(_binding_params(disabled, param_names))
            active = f"(not ({test})) and ({active})"
        elif cfg.get("disabled"):
            active = "False"
        h_log = emitter.linker.function(control_log_frame)
        source = repr(node.node_id)
        if emitter.business:
            # ToolID is actual output data in a control log. Keep its value in the source map.
            from alteryx2python.generator.business_layout import unique_key
            from alteryx2python.generator.stage_names import _annotation_name

            controls = emitter.io_labels.setdefault("controls", {})
            key = unique_key(_annotation_name(node) or "control", set(controls), "control")
            controls[key] = node.node_id
            source = f"SOURCE_LABELS['controls'][{key!r}]"
        return [f"return {h_log}({source}, {active})"], imps, params_used, [], False, {}

    if kind == "Message":
        when = (cfg.get("when") or "First").lower()
        severity = (cfg.get("type") or "Message").lower()
        if (
            frame is None
            or when not in {"first", "last", "filter", "all"}
            or severity not in {"message", "warning", "error", "errorstop"}
        ):
            raise UnsupportedLowering(f"Unsupported Message configuration: {when}/{severity}")
        parsed_msg = parse_expression(cfg["message_expression"])
        params_used |= _collect_expr_params(parsed_msg, param_names)
        msg_code = _scalar_expression(emitter, parsed_msg, param_names, static_consts)
        defer_error = severity in {"error", "errorstop"} and (
            when == "all" or (severity == "error" and not cfg.get("_cancel_on_error", True))
        )
        runtime_kwargs = ["workflow_errors"] if defer_error else []
        if severity in {"error", "errorstop"}:
            error = f"ValueError(str({msg_code}))"
            emit = f"workflow_errors.append({error})" if defer_error else f"raise {error}"
        elif severity == "warning":
            imps.add("import warnings")
            emit = f"warnings.warn(str({msg_code}), RuntimeWarning)"
        else:
            imps.add("import logging")
            emit = f'logging.getLogger("workflow.message").info(str({msg_code}))'
        if when == "all":
            return ["row = {}", emit, f"return {frame}.copy()"], imps, params_used, runtime_kwargs, False, {}
        if when == "filter":
            parsed_flt = parse_expression(cfg["filter"])
            params_used |= _collect_expr_params(parsed_flt, param_names)
            flt_code = _scalar_expression(emitter, parsed_flt, param_names, static_consts)
            rows_iter = f"(row for row in {frame}.to_dict('records') if {flt_code})"
        else:
            take = "head" if when == "first" else "tail"
            rows_iter = f"({frame}.{take}(1).to_dict('records') or [{{}}])"
        return (
            [f"for row in {rows_iter}:", f"    {emit}", f"return {frame}.copy()"],
            imps,
            params_used,
            runtime_kwargs,
            False,
            {},
        )

    if kind == "GenerateRows":
        from alteryx2python.expressions.standard_functions import to_date

        t_field = cfg.get("update_field_name") if cfg.get("update_field") else cfg.get("create_field_name")
        if not t_field:
            raise UnsupportedLowering("GenerateRows needs a target field")
        exprs = []
        for key in ("expression_init", "expression_cond", "expression_loop"):
            p_ast = emitter.operators[node.node_id].expression(key)
            params_used |= _collect_expr_params(p_ast, param_names)
            exprs.append(_scalar_expression(emitter, p_ast, param_names, static_consts))
        init_c, cond_c, loop_c = exprs
        if not cfg.get("update_field") and cfg.get("create_field_type") == "Date":
            cast = emitter.linker.function(to_date)
            init_c, loop_c = f"{cast}({init_c})", f"{cast}({loop_c})"
        return (
            [
                f"seeds = {frame}.to_dict('records')" if frame else "seeds = [{}]",
                "rows = []",
                "for seed in seeds:",
                "    row = dict(seed)",
                f"    row[{t_field!r}] = {init_c}",
                f"    while bool({cond_c}):",
                "        rows.append(dict(row))",
                "        if len(rows) > 100000:",
                '            raise RuntimeError("GenerateRows exceeded safety limit of 100000 rows")',
                f"        row[{t_field!r}] = {loop_c}",
                "return pd.DataFrame(rows)",
            ],
            imps,
            params_used,
            [],
            False,
            {},
        )

    if kind == "MultiFieldFormula":
        from alteryx2python.tools.formula import convert_formula_field
        from alteryx2python.tools.multifieldformula import multifield_output_contract

        dtype, size = multifield_output_contract(cfg)
        p_ast = emitter.operators[node.node_id].expression("expression")
        params_used |= _collect_expr_params(p_ast, param_names)
        flds = [str(f) for f in cfg.get("fields", [])]
        explicit = [f for f in flds if f != "*Unknown"]
        lines = [f"out = {frame}.copy()", f"fields = [f for f in {explicit!r} if f in {frame}.columns]"]
        if "*Unknown" in flds:
            lines.append(f"fields.extend(c for c in {frame}.columns if c not in fields)")
        if selector := node.metadata.get("batch_field_selector"):
            from alteryx2python.tools.multifieldformula import selected_batch_fields

            question, bypass = selector
            variable = param_names[question]
            params_used.add(variable)
            select = emitter.linker.function(selected_batch_fields)
            lines[1] = f"fields = {select}({variable}, {bypass!r}, {frame}.columns)"
        if emitter.amp_engine and cfg.get("copy_output") and not cfg.get("field_order_changed"):
            lines.append(f"fields = [column for column in {frame}.columns if column in fields]")
        apply_fields = "fields" if cfg.get("fields_configured") else f"fields or list({frame}.columns)"
        addon = str(cfg.get("new_field_add_on", ""))
        target = (
            "field"
            if not cfg.get("copy_output")
            else (
                f"{addon!r} + field"
                if str(cfg.get("new_field_add_on_pos", "Suffix")).lower() == "prefix"
                else f"field + {addon!r}"
            )
        )
        vector = try_lower_vectorized(
            p_ast,
            "out",
            param_names=param_names,
            static_constants=static_consts,
            row_references={
                "_CurrentField_": LoweredExpr("out[field]", True, "any"),
                "_CurrentFieldName_": LoweredExpr("field", False, "string"),
            },
            link=emitter.linker.function,
        )
        lines.append(f"for field in ({apply_fields}):")
        if vector is not None:
            imps.update(vector.imports)
            lines.append(f"    out[{target}] = {vector.code}")
        else:
            expr_c = _scalar_expression(emitter, p_ast, param_names, static_consts)
            lines.extend(
                [
                    "    values = []",
                    "    for row in out.to_dict('records'):",
                    '        row["_CurrentField_"] = row[field]',
                    '        row["_CurrentFieldName_"] = field',
                    f"        values.append({expr_c})",
                ]
            )
            values = "pd.Series(values, index=out.index, dtype=object)" if dtype else "values"
            lines.append(f"    out[{target}] = {values}")
        if dtype:
            convert = emitter.linker.function(convert_formula_field)
            lines.append(
                f"    {convert}(out, {target}, {dtype!r}, {size!r}, semantics={emitter.semantics!r})"
            )
        lines.append("return out")
        return lines, imps, params_used, [], False, {}

    if kind == "MultiRowFormula":
        from alteryx2python.tools.multirowformula import (
            _empty_row_values,
            _target_field,
            other_rows_mode,
        )

        target = _target_field(cfg)
        p_ast = emitter.operators[node.node_id].expression("expression")
        params_used |= _collect_expr_params(p_ast, param_names)
        groups, dtype = cfg.get("group_by_fields", []), cfg.get("create_field_type", "")
        refs = row_references(p_ast, int(cfg.get("num_rows", 1)))
        other_rows = other_rows_mode(cfg)
        nearest = other_rows == "Nearest"
        empty = other_rows == "Empty"
        independent_lags = (
            not groups
            and not nearest
            and all(offset < 0 and fld.casefold() != target.casefold() for offset, fld in refs.values())
        )
        if independent_lags:
            aliases = {ref: f"lag_{i}" for i, ref in enumerate(refs, 1)}
            lowered = try_lower_vectorized(
                p_ast,
                "out",
                param_names=param_names,
                param_meta=emitter.config_spec.parameter_meta,
                static_constants=static_consts,
                known_column_kinds=in_kinds,
                stringify=lambda: emitter.linker.function(to_string_series),
                row_references={
                    ref: LoweredExpr(aliases[ref], True, in_kinds.get(fld, "any"))
                    for ref, (_, fld) in refs.items()
                },
            )
            if lowered is not None:
                lines = [f"out = {frame}.copy()"]
                if empty and any(in_kinds.get(fld, "any") == "any" for _, fld in refs.values()):
                    lines.append(f"boundary = {emitter.linker.function(_empty_row_values)}(out)")
                for ref, (offset, fld) in refs.items():
                    fill = ""
                    if empty:
                        field_kind = in_kinds.get(fld, "any")
                        if field_kind == "any":
                            fill = f", fill_value=boundary.get({fld!r})"
                        else:
                            defaults = {"numeric": 0, "decimal": 0, "bool": False, "string": ""}
                            if field_kind in defaults:
                                fill = f", fill_value={defaults[field_kind]!r}"
                    lines.append(f"{aliases[ref]} = out[{fld!r}].shift({-offset}{fill})")
                lines.append(f"out[{target!r}] = {lowered.code}")
                kind_out = lowered.kind
                if dtype:
                    size = cfg.get("create_field_size") if dtype in STRING_TYPES | {"FixedDecimal"} else None
                    cast, kind_out = _native_cast_expr(emitter, f"out[{target!r}]", dtype, size)
                    lines.append(f"out[{target!r}] = {cast}")
                return (
                    lines + ["return out.reset_index(drop=True)"],
                    lowered.imports,
                    params_used,
                    [],
                    False,
                    {**in_kinds, target: kind_out},
                )

        expr_c = _scalar_expression(emitter, p_ast, param_names, static_consts)
        lines = lower_multirow_scalar(emitter.linker, frame, cfg, refs, expr_c)
        return lines, imps, params_used, [], False, {}

    raise UnsupportedLowering(f"Unhandled stateful tool: {kind}")


def lower_multirow_scalar(linker, frame, cfg, refs, expr_c):
    """Share ordered, group-aware row evaluation across both export modes."""
    from alteryx2python.tools.multirowformula import _target_field, multirow_frame, other_rows_mode

    target = _target_field(cfg)
    groups = cfg.get("group_by_fields", [])
    dtype = cfg.get("create_field_type", "")
    other_rows = other_rows_mode(cfg)
    apply_rows = linker.function(multirow_frame)
    helper = f"_calc_{_field_name(target)}"
    lines = row_helper(helper, expr_c, multirow=True)
    # Shift only the referenced columns. The formula still short-circuits row by row.
    previous = []
    if refs and not groups and other_rows != "Nearest" and all(
        offset == -1 and fld.casefold() != target.casefold() for offset, fld in refs.values()
    ):
        fields = list(dict.fromkeys(fld for _, fld in refs.values()))
        project = linker.function(record_fields)
        lines.append(f"previous = {project}({frame}, {fields!r}).astype(object).shift(1)")
        previous = ["    previous=previous,"]
    lines.extend(
        [
            f"return {apply_rows}(",
            f"    {frame}, {target!r}, {helper},",
            *previous,
            f"    group_by_fields={groups!r}, num_rows={int(cfg.get('num_rows', 1))!r},",
            f"    other_rows={other_rows!r}, update_field={bool(cfg.get('update_field'))!r},",
            f"    create_type={dtype!r}, create_size={cfg.get('create_field_size', '')!r},",
            ")",
        ]
    )
    return lines
