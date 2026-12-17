"""Lower workflow tools to Pandas and specialized helper calls."""

from __future__ import annotations

import ast
import inspect
from itertools import groupby
import textwrap
from pprint import pformat
from typing import Any

import pandas as pd

from alteryx2python.expressions.ast import FieldReference
from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.expressions.fields import field_value as resolve_record_field
from alteryx2python.expressions.fields import record_fields
from alteryx2python.expressions.functions import to_string_series
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.generator.binding_lowering import (
    action_configuration,
    emit_action_code,
    lower_action_sqlite,
    lower_action_tabular,
)
from alteryx2python.generator.expression_layout import column_list, row_helper, series_assignment
from alteryx2python.generator.field_lowering import (
    _binding_params,
    _collect_expr_params,
    _declared_field_kind,
    _native_cast_expr,
    _scalar_expression,
)
from alteryx2python.generator.projection_plan import repeated_terms
from alteryx2python.generator.scalar import referenced_fields
from alteryx2python.generator.source_linker import (
    RemoveTracing,
    UnsupportedLowering,
    simplify_template,
    strip_annotations,
)
from alteryx2python.generator.stage_names import _field_name
from alteryx2python.generator.stateful_lowering import _lower_special_stateful
from alteryx2python.generator.vectorized_lowering import _ensure_bool_mask, try_lower_vectorized
from alteryx2python.ir.models import NodeIR
from alteryx2python.tools.field_contracts import STRING_TYPES


def _normalized_control_anchor(node, spec, arguments):
    config = node.normalized_config
    return config.get("control_anchor") or (
        "Control" if "Control" in arguments else spec.control_param or "Control"
    )


def _compact_select_field(field: dict[str, Any]) -> str | dict[str, Any]:
    source = field["source"]
    rename = field.get("rename", source)
    dtype = field.get("dtype")
    selected = bool(field.get("selected", True))
    size = field.get("size")
    if not selected:
        return {"source": source, "selected": False}
    if rename == source and dtype is None and size is None:
        return source
    compact: dict[str, Any] = {"source": source}
    if rename != source:
        compact["rename"] = rename
    if dtype is not None:
        compact["dtype"] = dtype
    if size is not None:
        compact["size"] = size
    return compact


def _select_assignment(fields):
    """Factor repeated declarations without moving the wildcard or any explicit field."""
    items = [_compact_select_field(field) for field in fields]
    if all(isinstance(field, str) for field in items):
        return column_list("select_fields = ", items)

    def options(field):
        if isinstance(field, dict):
            return {key: value for key, value in field.items() if key != "source"}
        return None

    lines = ["select_fields = ["]
    for settings, group in groupby(items, options):
        block = list(group)
        if len(block) < 4:
            lines.extend(f"    {field!r}," for field in block)
        elif settings is None:
            lines.extend(column_list("    *", block, ","))
        else:
            attributes = ", ".join(f"{key!r}: {value!r}" for key, value in settings.items())
            lines.append("    *({'source': column, " + attributes + "}")
            lines.extend(column_list("      for column in ", [item["source"] for item in block], "),"))
    return [*lines, "]"]


def _compact_summarize_field(field: dict[str, Any]) -> dict[str, Any]:
    action = field["action"]
    compact: dict[str, Any] = {"field": field["field"], "action": action}
    rename = field.get("rename")
    if rename and rename != field["field"]:
        compact["rename"] = rename
    is_concat = action in {"Concat", "ConcatDistinct"}
    for key, value in field.items():
        if key in {"field", "action", "rename"}:
            continue
        if key in {"concat_start", "separator", "concat_end"}:
            if is_concat and value != "":
                compact[key] = value
        elif value not in (None, "", False):
            compact[key] = value
    return compact


def _format_list_assignment(var_name: str, items: list[Any], *, single_line_limit: int = 88) -> list[str]:
    one_line = f"{var_name} = {items!r}"
    if len(items) <= 1 and len(one_line) <= single_line_limit:
        return [one_line]
    return [f"{var_name} = [", *(f"    {item!r}," for item in items), "]"]


def _row_source(emitter, frame, expression):
    names = referenced_fields(expression)
    if not names:
        return [f"_rows = {frame}.to_dict('records')"]
    project = emitter.linker.function(record_fields)
    return series_assignment("_rows", f"{project}({frame}, {names!r}).to_dict('records')")


def _lower_pure_node(
    emitter,
    node: NodeIR,
    cfg: dict[str, Any],
    arg_names: dict[str, str],
    input_vars: dict[str, str],
    consumed_anchors: set[str],
    outputs: tuple[str, ...],
    param_names: dict[str, str],
    static_consts: dict[str, Any],
) -> tuple[list[str], set[str], set[str], list[str], bool, dict[str, str]] | None:
    """Return (body_lines, imports, param_kwargs, runtime_kwargs, can_inline, out_col_kinds) or None."""
    kind = node.tool_type
    frame = next(iter(arg_names.values()), "df")
    in_var = next(iter(input_vars.values()), "")
    in_kinds = dict(emitter.column_kinds_by_var.get(in_var, {}))
    imps: set[str] = set()
    params_used: set[str] = set()

    bindings = emitter.action_bindings.get(node.node_id, ())
    dynamic_body = lower_action_tabular(
        emitter, kind, cfg, frame, bindings, param_names, sort_groups=not emitter.amp_engine, outputs=outputs
    )
    if dynamic_body is not None:
        return dynamic_body, imps, _binding_params(bindings, param_names), [], False, {}

    if kind == "Detour" and (route_binding := node.metadata.get("detour_binding")):
        test = emit_action_code(route_binding["expression"], param_names, emitter.linker)
        return (
            [f"return (None, {frame}.copy()) if ({test}) else ({frame}.copy(), None)"],
            imps,
            _binding_params([route_binding], param_names),
            [],
            False,
            {},
        )

    if kind == "Detour" and (route := node.metadata.get("detour_parameter")):
        param = param_names[route]
        return (
            [f"return (None, {frame}.copy()) if {param} else ({frame}.copy(), None)"],
            imps,
            {param},
            [],
            False,
            {},
        )

    if kind == "DetourEnd" and emitter.detour_anchors:
        args = ", ".join(arg_names.values())
        return (
            [
                f"frames = [frame for frame in [{args}] if frame is not None]",
                "return pd.concat(frames, ignore_index=True, sort=False) if frames else pd.DataFrame()",
            ],
            imps,
            params_used,
            [],
            False,
            {},
        )

    if kind in ("Select", "Formula", "Filter"):
        return _lower_projection(
            emitter, node, cfg, frame, consumed_anchors, param_names, static_consts, in_kinds
        )

    if kind == "BlobConvert" and cfg.get("to_blob") and cfg.get("mode", "").upper() == "HEX":
        field = cfg["field"]
        lines = [
            f"out = {frame}.copy()",
            f"out[{field!r}] = [None if pd.isna(value) else bytes.fromhex(str(value)) for value in out[{field!r}]]",
            "return out",
        ]
        return lines, imps, params_used, [], True, {}

    if kind in {"Sort", "DataCleansing"}:
        from alteryx2python.generator.native_tabular import lower_tabular

        body = lower_tabular(emitter, kind, cfg, frame)
        return body, imps, params_used, [], True, dict(in_kinds)

    if kind == "Summarize":
        from alteryx2python.tools.summarize import SUMMARY_ACTIONS, summarize_frame

        fields = cfg.get("summarize_fields", [])
        if not fields:
            raise UnsupportedLowering("Summarize requires fields")
        if cfg.get("_ordered_count_fallback"):
            from alteryx2python.generator.native_tabular import lower_tabular

            return lower_tabular(emitter, kind, cfg, frame), imps, params_used, [], False, {}
        for field in fields:
            if field["action"] not in SUMMARY_ACTIONS:
                raise UnsupportedLowering(f"Unsupported Summarize action: {field['action']}")
        summarize = emitter.linker.function(summarize_frame)
        compact_fields = [_compact_summarize_field(field) for field in fields]
        lines = [
            *_format_list_assignment("summarize_fields", compact_fields),
            f"return {summarize}({frame}, summarize_fields, {not emitter.amp_engine!r})",
        ]
        return lines, imps, params_used, [], False, {}

    if kind == "Unique":
        u_fields = cfg.get("unique_fields")
        subset = repr(u_fields) if u_fields else f"list({frame}.columns)"
        lines = [
            f"keys = {subset}",
            f'ordered = {frame}.sort_values(keys, kind="stable", na_position="first")',
        ]
        lines.append('duplicate = ordered.duplicated(subset=keys, keep="first")')
        want_u = "Unique" in consumed_anchors or not consumed_anchors
        want_d = "Duplicates" in consumed_anchors
        if want_u and not want_d:
            lines.append("return ordered.loc[~duplicate].copy()")
            return lines, imps, params_used, [], True, dict(in_kinds)
        if want_d and not want_u:
            lines.append("return ordered.loc[duplicate].copy()")
            return lines, imps, params_used, [], True, dict(in_kinds)
        lines.append("return ordered.loc[~duplicate].copy(), ordered.loc[duplicate].copy()")
        return lines, imps, params_used, [], False, dict(in_kinds)

    if kind == "RecordID":
        from alteryx2python.generator.native_tabular import lower_tabular

        field = cfg.get("field_name", "RecordID")
        type_kind = "string" if cfg.get("field_type") == "String" else "numeric"
        lines = lower_tabular(emitter, kind, cfg, frame)
        return lines, imps, params_used, [], True, {**in_kinds, field: type_kind}

    if kind == "Sample":
        from alteryx2python.generator.native_tabular import lower_tabular

        dummy_compiler = type("_C", (), {"linker": emitter.linker})()
        body = lower_tabular(dummy_compiler, "Sample", cfg, frame)
        return body, imps, params_used, [], True, dict(in_kinds)

    if kind in ("Union", "Join", "JoinMultiple", "FindReplace", "AppendFields"):
        return _lower_relational(emitter, node, cfg, arg_names, outputs, param_names, bindings)

    if kind in {"JSONParse", "XMLParse"}:
        from alteryx2python.generator.native_document import lower_document

        return lower_document(emitter, kind, cfg, frame), imps, params_used, [], False, {}

    if kind == "Rank" and emitter.amp_engine is False:
        return ['raise ValueError("Rank requires AMP")'], imps, params_used, [], False, {}

    if kind in {"RunningTotal", "Rank", "TextToColumns"}:
        from alteryx2python.generator.native_tabular import lower_tabular

        dummy_compiler = type("_C", (), {"linker": emitter.linker})()
        body = lower_tabular(dummy_compiler, kind, cfg, frame)
        return body, imps, params_used, [], False, {}

    if kind in {"Transpose", "AutoField", "RegEx", "CrossTab", "DateTime"}:
        from alteryx2python.generator.native_reshape import lower_reshape

        dummy_compiler = type("_C", (), {"linker": emitter.linker})()
        body = lower_reshape(dummy_compiler, kind, cfg, frame)
        return body, imps, params_used, [], False, {}

    if kind == "BlockUntilDone":
        count = len([a for a in outputs if a in consumed_anchors]) or len(outputs)
        copies = ", ".join(f"{frame}.copy()" for _ in range(count))
        return [f"return {copies}"], imps, params_used, [], False, dict(in_kinds)

    if kind in {"WaitASecond", "WaitSeconds", "CReWWaitASecond"}:
        import math

        from alteryx2python.tools.wait import wait_for_frame

        secs = float(cfg.get("seconds", 1))
        if frame is None or len(arg_names) != 1 or not math.isfinite(secs) or secs < 0:
            raise UnsupportedLowering(
                f"{kind} #{node.node_id} requires one input and a finite, nonnegative wait"
            )
        wait = emitter.linker.function(wait_for_frame)
        return (
            [f"return {wait}({frame}, {secs!r}, {cfg.get('per_record', False)!r})"],
            imps,
            params_used,
            [],
            False,
            dict(in_kinds),
        )

    from alteryx2python.tools.crew_macros import BARRIER_TYPES, barrier_routes, ensure_fields

    if kind in BARRIER_TYPES:
        try:
            routes = barrier_routes(arg_names, outputs)
        except ValueError as exc:
            raise UnsupportedLowering(f"{kind} #{node.node_id}: {exc}") from exc
        copies = ", ".join(f"{arg_names[routes[anchor]]}.copy()" for anchor in outputs)
        return [f"return {copies}"], imps, params_used, [], False, {}

    if kind == "CReWEnsureFields":
        if len(arg_names) != 1:
            raise UnsupportedLowering(f"{kind} #{node.node_id} requires one input")
        ensure = emitter.linker.function(ensure_fields)
        lines = [f"out = {ensure}({frame}, {cfg.get('fields', [])!r})"]
        result = ", ".join("out.copy()" for _ in outputs) if len(outputs) > 1 else "out"
        return [*lines, f"return {result}"], imps, params_used, [], False, dict(in_kinds)

    if kind == "FrequencyTable":
        from alteryx2python.tools.local_macros import _field, frequency_counts

        count = emitter.linker.function(frequency_counts)
        lines = [f"out = {count}({frame}, {_field(cfg)!r})"]
        result = ", ".join("out.copy()" for _ in outputs) if len(outputs) > 1 else "out"
        return [*lines, f"return {result}"], imps, params_used, [], False, {}

    if kind in {"MacroInput", "MacroBoundaryInput", "MacroOutput"}:
        return (
            ([f"return {frame}.copy()"] if arg_names else ["return pd.DataFrame()"]),
            imps,
            params_used,
            [],
            bool(arg_names),
            dict(in_kinds),
        )

    if kind == "TextInput" and (emitter.is_macro or bindings):
        from alteryx2python.generator.native_io import lower_io

        # Private macro reference tables are local to the body; the caller
        # only supplies frames at the declared macro input anchors.
        ref_key = emitter.config_spec.reference_key_by_node[node.node_id]
        cells = dict(emitter.config_spec.references[ref_key].get("cell_parameters", {}))
        params_used.update(cells.values())
        for binding in bindings:
            if binding["kind"] == "cell":
                row, column = binding["path"][1:]
                cells[f"{row}:{column}"] = emit_action_code(
                    binding["expression"], param_names, emitter.linker
                )
        params_used.update(_binding_params(bindings, param_names))
        cfg["_cell_parameters"] = cells
        body = lower_io(kind, cfg, None, emitter)
        return body, imps, params_used, [], False, {}

    if kind == "Download":
        from alteryx2python.tools.download import download_frame

        if str(cfg.get("output_mode", "String")).lower() != "string":
            raise UnsupportedLowering("Download supports String output")
        keys = ("url_field", "encode_urls", "headers", "header_fields", "payload", "timeout")
        request = {key: cfg[key] for key in keys if key in cfg}
        helper = emitter.linker.function(download_frame)
        lines = [
            "request = " + pformat(request, width=88, sort_dicts=False),
            f"return {helper}({frame}, request)",
        ]
        return lines, imps, params_used, [], False, {}

    if kind in ("DynamicRename", "DynamicSelect", "DynamicReplace"):
        return _lower_dynamic(emitter, node, cfg, frame, arg_names, outputs, param_names, static_consts)

    if kind == "LockInInput":
        return (
            lower_action_sqlite(cfg, bindings, param_names, emitter.linker),
            imps,
            _binding_params(bindings, param_names),
            [],
            False,
            {},
        )

    if kind == "LockInStreamOut":
        from alteryx2python.tools.indb import stream_out_frame, stream_out_options

        try:
            fields, directions = stream_out_options(cfg)
        except (ValueError, NotImplementedError) as exc:
            raise UnsupportedLowering(f"{kind} #{node.node_id}: {exc}") from exc
        function = emitter.linker.function(stream_out_frame)
        return [f"return {function}({frame}, {fields!r}, {directions!r})"], imps, params_used, [], False, {}

    if kind == "DateTimeNow":
        from alteryx2python.tools.datetime import datetime_tool_format
        from alteryx2python.tools.datetimenow import date_time_frame

        out_fmt = cfg.get("output_format", "yyyy-MM-dd")
        try:
            datetime_tool_format(out_fmt)
        except ValueError as exc:
            raise UnsupportedLowering(f"DateTimeNow output format is not supported: {out_fmt}") from exc
        h_dt = emitter.linker.function(date_time_frame)
        as_of_var = param_names.get("__as_of__", "None")
        if "__as_of__" in param_names:
            params_used.add(as_of_var)
        return (
            [f"return {h_dt}({as_of_var} or {cfg.get('now')!r}, {out_fmt!r})"],
            imps,
            params_used,
            [],
            False,
            {},
        )

    if kind in ("BlobInput", "Directory", "DynamicInput", "RunCommand"):
        return _lower_operations(emitter, node, cfg, frame, arg_names, param_names, bindings)

    if kind in {
        "PortfolioComposerTable",
        "PortfolioComposerText",
        "PortfolioComposerLayout",
        "AlteryxReportChartGui",
    }:
        from alteryx2python.tools.report_fragments import report_operation, report_text

        try:
            operation, options = report_operation(kind, cfg)
        except (ValueError, NotImplementedError) as exc:
            raise UnsupportedLowering(str(exc)) from exc
        function = emitter.linker.function(operation)
        arguments = [repr(value) for value in options]
        if operation is not report_text:
            arguments.insert(0, frame)
        return [f"return {function}({', '.join(arguments)})"], imps, params_used, [], False, {}

    if kind == "Tile" and cfg.get("method") == "UniqueValue" and not cfg.get("dont_sort"):
        tile_fields = list(dict.fromkeys(cfg.get("unique_fields", [])))
        group_fields = list(dict.fromkeys(cfg.get("group_fields", [])))
        if not tile_fields:
            raise UnsupportedLowering("Tile Unique Value requires at least one field")
        keys = list(dict.fromkeys([*group_fields, *tile_fields]))
        body = [
            f"out = {frame}.sort_values({keys!r}, kind='stable', na_position='first').reset_index(drop=True)",
            f"tiles = out.groupby({keys!r}, sort=False, dropna=False, observed=True)",
            "sequence = tiles.cumcount().add(1)",
        ]
        if group_fields:
            group_keys = ", ".join(f"out[{name!r}]" for name in group_fields)
            body.append(
                f"tile_number = sequence.eq(1).groupby([{group_keys}], sort=False, dropna=False).cumsum()"
            )
        else:
            body.append("tile_number = tiles.ngroup().add(1)")
        body.append(
            "return out.assign(Tile_Num=tile_number.astype('Int32'), Tile_SequenceNum=sequence.astype('Int32'))"
        )
        return (
            body,
            imps,
            params_used,
            [],
            False,
            {**in_kinds, "Tile_Num": "numeric", "Tile_SequenceNum": "numeric"},
        )

    if kind in {"GenerateRows", "MultiFieldFormula", "MultiRowFormula", "Message", "ControlContainer"}:
        return _lower_special_stateful(
            emitter, node, cfg, arg_names, outputs, param_names, static_consts, in_kinds
        )

    if kind in {"MacroSubgraphCall", "MacroLoopCall"}:
        from alteryx2python.app_bindings import apply_macro_input_field_map

        loop = kind == "MacroLoopCall"
        m_key = node.metadata["loop_macro_key" if loop else "reusable_macro_key"]
        spec = emitter.opt.loop_macros[m_key] if loop else emitter.opt.reusable_macros[m_key]
        fn_name = f"run_{m_key}_{spec.kind}" if loop else f"run_{m_key}"
        imps.add(f"from .macros.{m_key} import {fn_name}")
        args = []
        body = []
        data_args = dict(arg_names)
        caller = emitter.config_spec.macro_name_by_node[node.node_id]
        kwargs = [f"_macro_scope=macro_scope.child({caller!r})"]
        group_by = node.metadata.get("macro_group_by", {})
        if loop and spec.kind == "batch":
            anchor = _normalized_control_anchor(node, spec, data_args)
            if anchor not in data_args:
                raise UnsupportedLowering(f"Batch macro control input is missing: {anchor}")
            control = data_args.pop(anchor)
            args.append(control)
            if group_by:
                kwargs.extend(
                    (
                        f"control_group_field={group_by[anchor]!r}",
                        f"input_group_fields={tuple(group_by.get(name) for name in spec.input_anchors)!r}",
                    )
                )
            if not spec.output_anchors:
                body.extend([f"if len({control}) == 0:", "    return None"])
            kwargs.append(f"control_fields={node.metadata['macro_control_fields']!r}")
        input_fields = {
            (child.normalized_config.get("name") or "Input"): child.normalized_config.get("fields", ())
            for child in spec.workflow.nodes
            if child.tool_type in {"MacroInput", "MacroBoundaryInput"}
        }
        input_mappers = []
        for anchor in spec.input_anchors:
            value = data_args.get(anchor)
            if value is None and len(spec.input_anchors) == len(data_args) == 1:
                value = next(iter(data_args.values()))
            if value is None:
                raise UnsupportedLowering(f"Macro #{node.node_id} input is missing: {anchor}")
            if binding := node.metadata.get("macro_input_field_maps", {}).get(anchor):
                mapper = emitter.linker.function(apply_macro_input_field_map)
                map_args = f"{binding!r}, {input_fields.get(anchor, ())!r}"
                if group_by:
                    input_mappers.append(f"lambda frame: {mapper}(frame, {map_args})")
                else:
                    value = f"{mapper}({value}, {map_args})"
            elif group_by:
                input_mappers.append("None")
            args.append(value)
        if group_by:
            kwargs.append(f"input_mappers=[{', '.join(input_mappers)}]")
        if not loop:
            names = emitter.macro_configs[m_key].python_param_names
            answers = node.metadata.get("macro_call_answers", {})
            kwargs.extend(
                f"{names[p['name']]}={answers[p['name']]!r}" for p in spec.parameters if p["name"] in answers
            )
        return (
            [*body, f"return {fn_name}({', '.join([*args, *kwargs])})"],
            imps,
            params_used,
            ["macro_scope"],
            False,
            {},
        )

    return None


def _lower_projection(emitter, node, cfg, frame, consumed_anchors, param_names, static_consts, in_kinds):
    kind = node.tool_type
    imps: set[str] = set()
    params_used: set[str] = set()
    if kind == "Select":
        if selection := node.metadata.get("batch_select_fields"):
            from alteryx2python.generator.native_fields import project_batch_schema

            control, replacements = selection
            param = param_names[control]
            kernel = emitter.linker.function(project_batch_schema)
            return (
                [f"return {kernel}({frame}, {param}, {replacements!r}, {cfg.get('order_changed')!r})"],
                imps,
                {param},
                [],
                False,
                {},
            )
        from alteryx2python.tools.select import (
            _expected_output_columns,
            _normalize_select_fields,
            project_select,
        )

        fields = _normalize_select_fields(cfg)
        lines = []
        if selection := node.metadata.get("select_parameter"):
            from alteryx2python.runtime.app_config import select_field_states

            control, choices = selection
            param = param_names[control]
            params_used.add(param)
            parse_states = emitter.linker.function(select_field_states)
            lines = [
                f"states = {parse_states}({param}, {choices!r})",
                *_format_list_assignment("base_fields", fields),
                f"fields = [{{**field, 'selected': (field['source'] == '*Unknown' or field['source'] in {frame}.columns)"
                " and states.get(field['source'], field['selected'])} for field in base_fields]",
            ]
            fields_arg = "fields"
        else:
            lines.extend(_select_assignment(fields))
            fields_arg = "select_fields"
        explicit = {field["source"] for field in fields}
        unknown = any(field["source"] == "*Unknown" and field["selected"] for field in fields)
        out_kinds = {name: value for name, value in in_kinds.items() if unknown and name not in explicit}
        for field in fields:
            source = field["source"]
            if source != "*Unknown" and (field["selected"] or selection):
                dtype = field["dtype"]
                out_kinds[field["rename"]] = (
                    _declared_field_kind(dtype) if dtype else in_kinds.get(source, "any")
                )
        order_changed = cfg.get("order_changed")
        if not selection:
            from alteryx2python.generator.native_tabular import simple_projection

            projection = simple_projection(emitter, frame, cfg, fields, preserve_order=order_changed is False)
            if projection:
                return projection, imps, params_used, [], True, out_kinds
        kernel = emitter.linker.function(project_select)
        expected = [] if order_changed is False else _expected_output_columns(cfg.get("expected_output_schema"))
        saved = repr(expected)
        if len(saved) > 40:
            lines.extend(column_list("saved_columns = ", expected))
            saved = "saved_columns"
        lines.append(
            f"return {kernel}({frame}, {fields_arg}, order_changed={order_changed!r}, "
            f"saved_columns={saved}, semantics={emitter.semantics!r})"
        )
        return lines, imps, params_used, [], not selection, out_kinds

    if kind == "Formula":
        from alteryx2python.tools.formula import convert_formula_field

        lines = [f"{frame} = {frame}.copy()"]
        out_kinds = dict(in_kinds)
        used_calc_names: set[str] = set()
        assignments = [
            (entry, emitter.operators[node.node_id].expression("formula_fields", idx, "expression"))
            for idx, entry in enumerate(cfg.get("formula_fields", [])) if entry.get("enabled", True)
        ]
        shared = {} if emitter.debug_trace else repeated_terms(
            (entry["field"], expr) for entry, expr in assignments
        )
        values = {}
        for idx, (f_entry, parsed) in enumerate(assignments):
            target_col = str(f_entry["field"])
            params_used |= _collect_expr_params(parsed, param_names)
            materialized = {}

            def vectorize(expr):
                return try_lower_vectorized(
                    expr, frame, param_names=param_names, param_meta=emitter.config_spec.parameter_meta,
                    static_constants=static_consts, known_column_kinds=out_kinds,
                    link=emitter.linker.function, resolve_field=lambda: emitter.linker.function(resolve_record_field),
                    stringify=lambda: emitter.linker.function(to_string_series), materialized=materialized,
                )

            lowered = vectorize(parsed)
            if lowered is not None and shared.get(idx):
                from dataclasses import replace

                for term, name in reversed(shared[idx]):
                    if name not in values:
                        raw = vectorize(term)
                        if raw is None or not raw.is_series:
                            continue
                        lines.extend(series_assignment(name, raw.code))
                        imps |= raw.imports
                        values[name] = replace(raw, code=name)
                    materialized[id(term)] = values[name]
                lowered = vectorize(parsed)
            if lowered is not None:
                imps |= lowered.imports
                lines.extend(series_assignment(f"{frame}[{target_col!r}]", lowered.code))
                k_tag = lowered.kind
            else:
                scalar_code = _scalar_expression(emitter, parsed, param_names, static_consts)
                base_helper = f"_calc_{_field_name(target_col)}"
                helper_name = base_helper
                suffix = 1
                while helper_name in used_calc_names:
                    suffix += 1
                    helper_name = f"{base_helper}_{suffix}"
                if len(scalar_code) > 68 or " if " in scalar_code:
                    used_calc_names.add(helper_name)
                    lines.extend(row_helper(helper_name, scalar_code))
                    scalar_code = f"{helper_name}(row)"
                lines.extend(
                    [
                        *_row_source(emitter, frame, parsed),
                        f"{frame}[{target_col!r}] = pd.Series(",
                        f"    [{scalar_code} for row in _rows],",
                        f"    index={frame}.index, dtype=object,",
                        ")",
                    ]
                )
                k_tag = "any"

            f_type = f_entry.get("type")
            if f_type:
                if f_type in STRING_TYPES and isinstance(parsed, FieldReference):
                    field = f"{frame}[{target_col!r}]"
                    stringify = emitter.linker.function(to_string_series)
                    lines.append(f"{field} = {stringify}({field}).mask({field}.isna())")
                convert = emitter.linker.function(convert_formula_field)
                lines.append(
                    f"{convert}({frame}, {target_col!r}, {f_type!r}, {f_entry.get('size')!r}, semantics={emitter.semantics!r})"
                )
                k_tag = _declared_field_kind(f_type)
            out_kinds[target_col] = k_tag

        lines.append(f"return {frame}")
        return lines, imps, params_used, [], True, out_kinds

    if kind == "Filter":
        if cfg.get("unsupported_operator"):
            raise UnsupportedLowering(f"Unsupported Filter operator: {cfg['unsupported_operator']}")
        parsed = emitter.operators[node.node_id].expression("expression")
        params_used |= _collect_expr_params(parsed, param_names)
        lowered = try_lower_vectorized(
            parsed,
            frame,
            param_names=param_names,
            param_meta=emitter.config_spec.parameter_meta,
            static_constants=static_consts,
            known_column_kinds=in_kinds,
            link=emitter.linker.function,
            resolve_field=lambda: emitter.linker.function(resolve_record_field),
            stringify=lambda: emitter.linker.function(to_string_series),
        )
        if lowered is not None:
            imps |= lowered.imports
            if lowered.is_series:
                mask_code, mask_imps = _ensure_bool_mask(lowered)
                imps |= mask_imps
                lines = series_assignment("mask", mask_code)
            else:
                lines = [f"mask = pd.Series(bool({lowered.code}), index={frame}.index, dtype=bool)"]
        else:
            scalar_code = _scalar_expression(emitter, parsed, param_names, static_consts)
            lines = []
            if len(scalar_code) > 60:
                lines.extend(row_helper("_matches", scalar_code))
                scalar_code = "_matches(row)"
            lines.extend(
                [
                    *_row_source(emitter, frame, parsed),
                    "mask = pd.Series(",
                    f"    [bool({scalar_code}) for row in _rows],",
                    f"    index={frame}.index, dtype=bool,",
                    ")",
                ]
            )

        want_true = "True" in consumed_anchors or not consumed_anchors
        want_false = "False" in consumed_anchors
        if want_true and not want_false:
            lines.append(f"return {frame}.loc[mask].copy()")
            return lines, imps, params_used, [], True, dict(in_kinds)
        if want_false and not want_true:
            lines.append(f"return {frame}.loc[~mask].copy()")
            return lines, imps, params_used, [], True, dict(in_kinds)
        lines.append(f"return {frame}.loc[mask].copy(), {frame}.loc[~mask].copy()")
        return lines, imps, params_used, [], False, dict(in_kinds)


def _lower_relational(emitter, node, cfg, arg_names, outputs, param_names, bindings):
    kind = node.tool_type
    imps: set[str] = set()
    params_used: set[str] = set()
    if kind == "Union":
        from alteryx2python.generator.native_relational import lower_union_by_name
        from alteryx2python.tools.union import (
            _align_manual,
            _expected_output_columns,
            _ordered_input_anchors,
            rename_union_fields,
            stack_union_rows,
        )

        ordered = _ordered_input_anchors(arg_names, cfg)
        if not ordered:
            raise UnsupportedLowering("Union needs input data")
        frames_expr = "[" + ", ".join(arg_names[a] for a in ordered) + "]"
        mode = str(cfg.get("mode", "ByName")).lower()
        lines = [f"frames = {frames_expr}"]
        if mode == "byname":
            lines.extend(lower_union_by_name(emitter, cfg))
        elif mode == "bypos":
            expected = _expected_output_columns(cfg.get("expected_output_schema"))
            h_rename = emitter.linker.function(rename_union_fields)
            lines.extend(
                [
                    f"columns = {expected!r}" if expected else "columns = list(frames[0].columns)",
                    f"frames = [{h_rename}(f, columns[:len(f.columns)]) for f in frames]",
                ]
            )
        elif mode in {"manual", "manualdelayed"}:
            h_manual = emitter.linker.function(_align_manual)
            manual_cfg = {key: cfg.get(key, {}) for key in ("manual_inputs", "input_connection_names")}
            lines.append(
                f"columns, frames = {h_manual}({ordered!r}, dict(zip({ordered!r}, frames)), {manual_cfg!r})"
            )
        else:
            raise UnsupportedLowering(f"Unsupported Union mode: {mode}")

        h_stack = emitter.linker.function(stack_union_rows)
        lines.append(f"return {h_stack}(frames, columns)")
        return lines, imps, params_used, [], False, {}

    if kind in {"FindReplace", "JoinMultiple"}:
        from alteryx2python.generator.native_relational import lower_relational

        lines = lower_relational(emitter, kind, cfg, arg_names)
        return lines, imps, params_used, [], False, {}

    if kind == "Join":
        from alteryx2python.generator.native_relational import lower_relational
        from alteryx2python.parser.tool_parsers.common import as_list, attributes, child

        saved_select = child(child(node.raw_config, "SelectConfiguration"), "Configuration")
        explicit_renames = None
        if saved_select:
            saved_fields = as_list(child(saved_select, "SelectFields").get("SelectField"))
            explicit_renames = tuple(
                attributes(field)["field"]
                for field in saved_fields
                if {"field", "rename"} <= attributes(field).keys()
            )
        join_selection = None
        if any(binding["path"][0] == "select_fields" for binding in bindings):
            join_selection = action_configuration(cfg, "select_fields", bindings, param_names, emitter.linker)
            params_used.update(_binding_params(bindings, param_names))
        lines = lower_relational(
            emitter,
            kind,
            cfg,
            arg_names,
            join_anchors=outputs,
            explicit_renames=explicit_renames,
            join_selection=join_selection,
        )
        return lines, imps, params_used, [], False, {}

    if kind == "AppendFields":
        from alteryx2python.generator.native_relational import lower_appendfields_limit
        from alteryx2python.tools.appendfields import append_rows

        t_arg, s_arg = arg_names["Targets"], arg_names["Source"]
        lines = lower_appendfields_limit(cfg, s_arg, imps)
        defer_error = (
            not cfg["_cancel_on_error"] and str(cfg.get("cartesian_mode", "Error")).casefold() == "error"
        )
        sel = [
            {k: f[k] for k in ("source", "selected", "rename") if k in f}
            for f in cfg.get("select_fields", [])
        ]
        h_app = emitter.linker.function(append_rows)
        lines.append(
            f"out, col_names = {h_app}({t_arg}, {s_arg}, {sel!r}, {bool(cfg.get('order_changed'))!r})"
        )
        for f in cfg.get("select_fields", []):
            ref, dtype = f["source"], f.get("dtype")
            if dtype and f.get("selected", True) and ref != "*Unknown":
                cast_c, _ = _native_cast_expr(emitter, "out[col_name]", dtype, f.get("size"))
                lines.extend(
                    [
                        f"if {ref!r} in col_names:",
                        f"    col_name = col_names[{ref!r}]",
                        f"    out[col_name] = {cast_c}",
                    ]
                )
        lines.append("return out")
        return lines, imps, params_used, ["workflow_errors"] if defer_error else [], False, {}


def _lower_dynamic(emitter, node, cfg, frame, arg_names, outputs, param_names, static_consts):
    kind = node.tool_type
    imps: set[str] = set()
    params_used: set[str] = set()
    if kind == "DynamicRename":
        from alteryx2python.generator.native_reshape import column_selection
        from alteryx2python.tools.dynamicrename import rename_fields

        target = arg_names["Targets"]
        selections = cfg.get("selected_fields", {"*Unknown": True})
        mode = str(cfg.get("rename_mode", "")).lower()
        body = column_selection(target, selections)
        if mode == "formula":
            expression = parse_expression(cfg["expression"])
            params_used |= _collect_expr_params(expression, param_names)
            formula = _scalar_expression(emitter, expression, param_names, static_consts)
            body += [
                "renames = {}",
                "for name in fields:",
                "    row = {'_CurrentField_': name}",
                f"    renames[name] = {formula}",
            ]
        else:
            helper = emitter.linker.function(rename_fields)
            inputs = ", ".join(f"{name!r}: {argument}" for name, argument in arg_names.items())
            imps.add("import warnings")
            body.append(
                f"renames = {helper}({{{inputs}}}, fields, {mode!r}, {cfg.get('options', {})!r}, warnings.warn)"
            )
        body += [
            f"names = [renames.get(field, field) for field in {target}]",
            "if len(set(names)) != len(names):",
            '    raise ValueError("DynamicRename produced duplicate output field names")',
            f"output = {target}.rename(columns=renames)",
            "return output.iloc[1:].reset_index(drop=True)" if mode == "firstrow" else "return output",
        ]
        return body, imps, params_used, [], False, {}

    if kind == "DynamicSelect":
        from alteryx2python.tools.dynamicselect import _is_selected, _schema_row, _select_by_field_types

        mode = cfg.get("mode") or "FieldTypes"
        if mode == "FieldTypes":
            selector = emitter.linker.function(_select_by_field_types)
            body = [f"columns = {selector}({frame}, {cfg.get('field_types', [])!r})"]
        elif mode == "Formula":
            expression = parse_expression(
                cfg.get("expression", "").replace("&&", " AND ").replace("||", " OR ")
            )
            params_used |= _collect_expr_params(expression, param_names)
            predicate = _scalar_expression(emitter, expression, param_names, static_consts)
            schema_row = emitter.linker.function(_schema_row)
            is_selected = emitter.linker.function(_is_selected)
            body = [
                "columns = []",
                f"for position, column in enumerate({frame}.columns, start=1):",
                f"    row = {schema_row}({frame}, column, position)",
                f"    if {is_selected}({predicate}):",
                "        columns.append(column)",
            ]
        else:
            raise UnsupportedLowering(f"Unsupported Dynamic Select mode: {mode}")
        body.extend(
            [
                f"output = {frame}.loc[:, columns].copy()",
                'if "alteryx_schema" in output.attrs:',
                '    output.attrs["alteryx_schema"] = [field for field in output.attrs["alteryx_schema"]',
                '                                    if field["name"] in columns]',
                "return output",
            ]
        )
        return body, imps, params_used, [], False, {}

    if kind == "DynamicReplace":
        from alteryx2python.runtime.executor import _normalized_config
        from alteryx2python.tools.dynamicreplace import apply_replacement_rules, replacement_rule_rows
        from alteryx2python.tools.textinput import _infer_types

        source_id = next(
            (
                edge.source_node_id
                for edge in emitter.workflow.edges
                if edge.target_node_id == node.node_id and edge.target_anchor == "Expressions"
            ),
            None,
        )
        source = next((item for item in emitter.workflow.nodes if item.node_id == source_id), None)
        if (
            source is None
            or source.tool_type != "TextInput"
            or any(str(binding.get("node_id")) == source_id for binding in emitter.opt.parameter_bindings)
        ):
            raise UnsupportedLowering("Dynamic Replace requires a fixed workflow-defined expression table")
        source_config = _normalized_config(source)
        rules = _infer_types(
            pd.DataFrame(source_config["rows"], columns=source_config["fields"], dtype=object)
        )
        wanted = [cfg.get(key) for key in ("field_field_name", "field_output_value", "field_expression")]
        columns = list(dict.fromkeys(name for name in wanted if name))
        try:
            rule_rows = list(replacement_rule_rows(rules, cfg))
        except KeyError as exc:
            raise UnsupportedLowering(f"Dynamic Replace rule table: {exc}") from exc
        expected = rules[columns].astype("string").fillna("").to_numpy().tolist()
        body = [
            f"rules_table = {arg_names['Expressions']}[{columns!r}]",
            f"if rules_table.astype('string').fillna('').to_numpy().tolist() != {expected!r}:",
            "    raise ValueError('Dynamic Replace rules changed since compilation')",
            "rules = [",
        ]
        for field, value, condition in rule_rows:
            lowered = []
            for expression, enabled in (
                (condition, condition is not None),
                (value, cfg.get("value_is_expression")),
            ):
                if enabled:
                    try:
                        parsed = parse_expression(str(expression))
                    except UnsupportedExpressionError as exc:
                        raise UnsupportedLowering(f"Dynamic Replace expression for {field!r}: {exc}") from exc
                    params_used |= _collect_expr_params(parsed, param_names)
                    lowered.append(
                        "lambda row: " + _scalar_expression(emitter, parsed, param_names, static_consts)
                    )
                else:
                    lowered.append("None")
            body.append(f"    ({field!r}, {value!r}, {lowered[0]}, {lowered[1]}),")
        body.append("]")
        helper = emitter.linker.function(apply_replacement_rules)
        behavior = str(cfg.get("unmatched_behavior") or "").lower()
        body.append(
            f"output, counts = {helper}({arg_names['Input']}, rules, "
            f"conditional={bool(cfg.get('field_expression'))!r}, "
            f"expression_count=len(rules_table), unmatched_behavior={behavior!r})"
        )
        names = {"Output": "output", "Counts": "counts"}
        body.append("return " + ", ".join(names[anchor] for anchor in outputs))
        return body, imps, params_used, [], False, {}


def _lower_operations(emitter, node, cfg, frame, arg_names, param_names, bindings):
    kind = node.tool_type
    imps: set[str] = set()
    params_used: set[str] = set()
    if kind == "BlobInput":
        if (
            not bindings
            and emitter.amp_engine
            and cfg.get("native_output")
            and str(cfg.get("modify_method", "")).casefold() == "none"
        ):
            return (
                ['raise ValueError("AMP Blob Input does not accept ModifyMethod=None")'],
                imps,
                params_used,
                [],
                False,
                {},
            )
        key = emitter.config_spec.operation_key_by_node[node.node_id]
        dispatch = f"macro_scope.run_operation({key!r}, " if emitter.is_macro else f"operations[{key!r}]("
        args = [frame if arg_names else "None"]
        if bindings:
            fields = [
                f"{binding['path'][0]!r}: {emit_action_code(binding['expression'], param_names, emitter.linker)}"
                for binding in bindings
            ]
            args.extend(["binding={" + ", ".join(fields) + "}", f"amp={emitter.amp_engine!r}"])
            params_used.update(_binding_params(bindings, param_names))
        return (
            [f"return {dispatch}{', '.join(args)})"],
            imps,
            params_used,
            ["macro_scope" if emitter.is_macro else "operations"],
            False,
            {},
        )

    if kind in {"Directory", "DynamicInput", "RunCommand"}:
        if kind == "Directory":
            call_args = ""
        elif kind == "DynamicInput":
            call_args = f"{frame}, {cfg['read_list_field']!r}"
        else:
            emitter.needs_commands = True
            args = [frame if arg_names else "None"]
            for binding in bindings:
                if binding["kind"] == "command":
                    value = emit_action_code(binding["expression"], param_names, emitter.linker)
                    args.append(f"{binding['path'][0]}={value}")
            params_used.update(_binding_params(bindings, param_names))
            call_args = ", ".join(args)
        key = emitter.config_spec.operation_key_by_node[node.node_id]
        if emitter.is_macro:
            args = f", {call_args}" if call_args else ""
            return (
                [f"return macro_scope.run_operation({key!r}{args})"],
                imps,
                params_used,
                ["macro_scope"],
                False,
                {},
            )
        return [f"return operations[{key!r}]({call_args})"], imps, params_used, ["operations"], False, {}


def _lower_via_registry_template(
    emitter, node: NodeIR, cfg: dict[str, Any], arg_names: dict[str, str], outputs: tuple[str, ...]
) -> list[str]:
    """Fallback AST specialization for other audited tools such as JSONParse."""
    from alteryx2python.generator.readable import _ReturnFrames, _Specialize
    from alteryx2python.tools.registry import TOOL_REGISTRY

    try:
        meta = TOOL_REGISTRY.get(node.tool_type)
    except KeyError as exc:
        raise UnsupportedLowering(
            f"Unsupported tool/connector: {node.tool_type} (node #{node.node_id})"
        ) from exc
    if meta.execution_profile == "unavailable":
        raise UnsupportedLowering(f"No executable native template for {node.tool_type}")
    fn = inspect.unwrap(meta.function)
    if fn.__module__.endswith((".baseline", ".unavailable", ".reporting")):
        raise UnsupportedLowering(
            f"Metadata/passthrough implementation is not an executable template: {node.tool_type}"
        )
    src = textwrap.dedent(inspect.getsource(fn))
    tree = strip_annotations(ast.parse(src).body[0])
    tree.name, tree.decorator_list = "_stage_impl", []
    tracing = RemoveTracing()
    tree = tracing.apply(tree)
    tree.args = ast.arguments(
        posonlyargs=[],
        args=[ast.arg(v) for v in arg_names.values()],
        kwonlyargs=[],
        kw_defaults=[],
        defaults=[],
        vararg=None,
        kwarg=None,
    )
    if node.tool_type == "Tile":
        keys = (
            "method",
            "group_fields",
            "num_tiles",
            "sort_field",
            "sum_field",
            "field",
            "cutoffs",
            "unique_fields",
            "dont_sort",
            "name_field",
            "equal_records_group_field",
        )
        cfg = {key: cfg[key] for key in keys if key in cfg}
    tree = _Specialize(cfg, arg_names, {}).visit(tree)
    tree = _ReturnFrames(outputs).visit(tree)
    tree = simplify_template(tree)
    ns = {**fn.__globals__, **inspect.getclosurevars(fn).nonlocals, **tracing.globals()}
    tree = emitter.linker.bind_globals(tree, ns)
    tree = simplify_template(tree)
    return [ast.unparse(ast.fix_missing_locations(stmt)) for stmt in tree.body]
