"""Group linear operations and render compute functions and calls."""

from __future__ import annotations

import ast
import textwrap
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from alteryx2python.generator.stage_names import _annotation_name, _stage_docstring
from alteryx2python.ir.models import NodeIR


def _format_import_statement(stmt: ast.stmt, indent: str = "") -> str:
    if isinstance(stmt, ast.ImportFrom) and len(stmt.names) > 1:
        unparsed = ast.unparse(stmt)
        if len(indent) + len(unparsed) > 88:
            dots = "." * stmt.level
            module = stmt.module or ""
            names = [
                f"{alias.name} as {alias.asname}" if alias.asname else alias.name for alias in stmt.names
            ]
            inner = "\n".join(f"{indent}    {name}," for name in names)
            return f"{indent}from {dots}{module} import (\n{inner}\n{indent})"
    if isinstance(stmt, ast.If):
        parts = [f"{indent}if {ast.unparse(stmt.test)}:"]
        parts.extend(_format_import_statement(item, indent + "    ") for item in stmt.body)
        if stmt.orelse:
            parts.append(f"{indent}else:")
            parts.extend(_format_import_statement(item, indent + "    ") for item in stmt.orelse)
        return "\n".join(parts)
    return indent + ast.unparse(stmt)


@dataclass
class _CompiledOp:
    node_id: str
    source_tool_id: str
    tool_type: str
    func_name: str
    input_vars: dict[str, str]  # anchor_name -> pipeline var name
    arg_names: dict[str, str]  # anchor_name -> function parameter name
    output_anchors: tuple[str, ...]
    output_vars: list[str]
    param_kwargs: list[str]  # sorted python parameter names from config["parameters"]
    runtime_kwargs: list[str]
    body_lines: list[str]
    imports: set[str] = field(default_factory=set)
    can_inline_linear: bool = False
    annotated: bool = False
    guards: list[str] = field(default_factory=list)
    detour_guarded: bool = False
    audit_label: str = ""
    audit_summary: str = ""

    @cached_property
    def statement_count(self) -> int:
        """Formatting a call across multiple lines must not change audit boundaries."""
        return len(ast.parse("\n".join(self.body_lines)).body)

    @property
    def is_computation(self) -> bool:
        return not {"operations", "macro_scope"}.intersection(self.runtime_kwargs)


def _describe_node_audit(node: NodeIR, cfg: dict[str, Any]) -> tuple[str, str]:
    """Synthesize deterministic (tool_label, summary) metadata for step-by-step auditing."""
    tool_id = str(node.source_tool_id or node.node_id)
    label = f"{node.tool_type} #{tool_id}"
    kind = node.tool_type

    if kind == "Select":
        explicit = [
            f
            for f in cfg.get("select_fields", [])
            if f.get("selected", True) and f.get("source") != "*Unknown"
        ]
        names = [str(f.get("rename") or f["source"]) for f in explicit]
        casts = [f"{f.get('rename') or f['source']}:{f['dtype']}" for f in explicit if f.get("dtype")]
        col_part = f"[{', '.join(names[:5])}{', ...' if len(names) > 5 else ''}]" if names else "all columns"
        cast_part = f"; cast [{', '.join(casts[:4])}{', ...' if len(casts) > 4 else ''}]" if casts else ""
        return label, f"Select {col_part}{cast_part}"

    if kind == "Formula":
        computed = [str(f["field"]) for f in cfg.get("formula_fields", []) if f.get("enabled", True)]
        col_part = f"[{', '.join(computed[:5])}{', ...' if len(computed) > 5 else ''}]"
        return label, f"Compute {col_part}"

    if kind == "Filter":
        return label, "Filter rows"

    if kind == "Summarize":
        fields = cfg.get("summarize_fields") or cfg.get("fields", [])
        groups = [str(f["field"]) for f in fields if f.get("action") == "GroupBy"]
        aggs = [f"{f.get('action')}({f.get('field')})" for f in fields if f.get("action") != "GroupBy"]
        grp_part = f" by [{', '.join(groups[:4])}]" if groups else ""
        agg_part = f" -> [{', '.join(aggs[:4])}{', ...' if len(aggs) > 4 else ''}]" if aggs else ""
        return label, f"Summarize{grp_part}{agg_part}"

    if kind == "Join":
        if cfg.get("join_by_record_pos"):
            return label, "Join streams by record position"
        from alteryx2python.tools.join import join_keys

        l_k = join_keys(cfg, "Left")
        r_k = join_keys(cfg, "Right")
        return label, f"Join Left={l_k} with Right={r_k}"

    if kind == "Union":
        return label, f"Union streams ({cfg.get('mode', 'ByName')})"

    if kind == "Sort":
        sort_specs = cfg.get("sort_fields") or cfg.get("fields", [])
        keys = [
            f"{f.get('field')} {'Desc' if str(f.get('order', 'Asc')).lower().startswith('desc') else 'Asc'}"
            for f in sort_specs
        ]
        return label, f"Sort by [{', '.join(keys[:6])}]"

    if kind == "Unique":
        return label, f"Deduplicate on {cfg.get('unique_fields', [])}"

    if kind == "RecordID":
        grp = f" grouped by {cfg['group_fields']}" if cfg.get("group_fields") else ""
        return label, f"Assign {cfg.get('field_name', 'RecordID')} from {cfg.get('start_value', 1)}{grp}"

    if kind == "Sample":
        return label, f"Sample {cfg.get('mode', 'First')} N={cfg.get('n', '')}"

    if kind == "CrossTab":
        return label, f"CrossTab header={cfg.get('header_field')} value={cfg.get('data_field')}"

    if kind == "Transpose":
        data = [
            field.get("field") if isinstance(field, dict) else field for field in cfg.get("data_fields", [])
        ]
        return label, f"Transpose keys={cfg.get('key_fields', [])} data={data[:4]}"

    if kind == "RegEx":
        return label, f"RegEx {cfg.get('method', '')} on [{cfg.get('field', '')}]"

    if kind == "TextToColumns":
        return label, f"Split [{cfg.get('field', '')}] to columns"

    if kind == "AppendFields":
        return label, "Append source fields onto target rows"

    if kind == "MacroSubgraphCall":
        return label, f"Invoke reusable macro {node.metadata.get('reusable_macro_key', '')}"

    if kind == "MacroLoopCall":
        return label, f"Execute loop macro {node.metadata.get('loop_macro_key', '')}"

    ann = _annotation_name(node)
    return label, ann if ann else f"Execute {kind}"


def _stage_module(description, imports, blocks):
    body = "\n\n\n".join(blocks)
    used = {node.id for node in ast.walk(ast.parse(body)) if isinstance(node, ast.Name)}
    headers = [f'"""{description}"""']
    for source in imports:
        tree = ast.parse(source)
        for statement in ast.walk(tree):
            if isinstance(statement, (ast.Import, ast.ImportFrom)):
                statement.names = [
                    alias
                    for alias in statement.names
                    if (alias.asname or alias.name.split(".")[0]) in used
                    or isinstance(statement, ast.ImportFrom)
                    and statement.module == "__future__"
                ]
        for statement in tree.body:
            if isinstance(statement, ast.If):
                statement.body = [line for line in statement.body if line.names]
                statement.orelse = [line for line in statement.orelse if line.names]
                if not statement.body:
                    continue
            elif not statement.names:
                continue
            headers.append(_format_import_statement(statement))
    return "\n\n".join(headers) + ("\n\n\n" + body if body else "") + "\n"


def _emit_grouped_stages(
    emitter, raw_orchestration: list[str | _CompiledOp], consumers_count: dict[tuple[str, str], int]
) -> tuple[list[str], list[dict[str, Any]]]:
    """Group linear business derivation blocks (Formula+Filter+Select or Summarize+Sort) cleanly."""
    final_orch: list[str] = []
    mappings: list[dict[str, Any]] = []
    idx = 0

    while idx < len(raw_orchestration):
        line = raw_orchestration[idx]
        if isinstance(line, str):
            final_orch.append(line)
            idx += 1
            continue

        first_op = line
        group = [first_op]
        idx += 1

        # Keep branching, guarded, and I/O stages explicit. Combine compatible
        # operations along a single-consumer stream in their original order.
        while not emitter.debug_trace and idx < len(raw_orchestration):
            cand = raw_orchestration[idx]
            if isinstance(cand, str):
                break
            prev = group[-1]
            if prev.guards or cand.guards:
                break
            if len(prev.output_vars) != 1 or len(cand.input_vars) != 1:
                break
            prev_out_anchor = prev.output_anchors[0]
            if consumers_count.get((prev.node_id, prev_out_anchor), 0) != 1:
                break
            if next(iter(cand.input_vars.values())) != prev.output_vars[0]:
                break

            # Rule A: Summarize or linear derivation -> trailing Sort cohesive stage
            if cand.tool_type == "Sort" and (
                (prev.tool_type == "Summarize" and len(group) == 1)
                or (
                    prev.can_inline_linear
                    and all(
                        g.tool_type
                        in {"Select", "Formula", "Filter", "DataCleansing", "RecordID", "AutoField"}
                        for g in group
                    )
                    and sum(g.statement_count for g in group) + cand.statement_count <= 32
                )
            ):
                group.append(cand)
                idx += 1
                break

            if (
                prev.can_inline_linear
                and cand.can_inline_linear
                and prev.tool_type
                in {"Select", "Formula", "Filter", "DataCleansing", "RecordID", "AutoField"}
                and cand.tool_type
                in {"Select", "Formula", "Filter", "DataCleansing", "RecordID", "AutoField"}
                and sum(g.statement_count for g in group) + cand.statement_count <= 36
            ):
                group.append(cand)
                idx += 1
                continue

            break

        if len(group) == 1:
            fn_code = _render_single_stage(first_op)
            emitter.stage_defs.append((first_op.func_name, [first_op.node_id], fn_code))
            final_orch.extend(_render_stage_call(emitter, first_op))
            mappings.append(
                {
                    "node_id": first_op.node_id,
                    "source_tool_id": first_op.source_tool_id,
                    "tool_type": first_op.tool_type,
                    "function": first_op.func_name,
                    "outputs": list(first_op.output_anchors),
                    "variables": dict(zip(first_op.output_anchors, first_op.output_vars)),
                }
            )
        else:
            fn_name, fn_code, combined_op = _render_fused_stage(group)
            emitter.stage_defs.append((fn_name, [g.node_id for g in group], fn_code))
            final_orch.extend(_render_stage_call(emitter, combined_op))
            for g in group:
                mappings.append(
                    {
                        "node_id": g.node_id,
                        "source_tool_id": g.source_tool_id,
                        "tool_type": g.tool_type,
                        "function": fn_name,
                        "stage_boundary": g is group[-1],
                        "outputs": list(g.output_anchors),
                        "variables": dict(zip(g.output_anchors, g.output_vars)),
                    }
                )

    return final_orch, mappings


def _render_single_stage(op: _CompiledOp) -> str:
    pos_args = [f"{a}: pd.DataFrame" for a in op.arg_names.values()]
    kw_args = [*op.runtime_kwargs, *op.param_kwargs]
    sig_parts = list(pos_args)
    if kw_args:
        sig_parts.append("*")
        sig_parts.extend(kw_args)
    ret_ann = (
        "pd.DataFrame"
        if len(op.output_vars) == 1
        else (
            "tuple[" + ", ".join("pd.DataFrame" for _ in op.output_vars) + "]" if op.output_vars else "None"
        )
    )
    header = f"def {op.func_name}({', '.join(sig_parts)}) -> {ret_ann}:"
    body = textwrap.indent(
        "\n".join([*_stage_docstring(op.audit_summary), *(op.body_lines or ["pass"])]), "    "
    )
    return f"{header}\n{body}"


def _render_fused_stage(group: list[_CompiledOp]) -> tuple[str, str, _CompiledOp]:
    first, last = group[0], group[-1]
    fn_name = first.func_name
    if not first.annotated and {op.tool_type for op in group} == {"Select", "Formula"}:
        # Name projection/calculation stages after their business result.
        fn_name = next(op.func_name for op in group if op.tool_type == "Formula")
    in_arg = next(iter(first.arg_names.values()))
    all_params = sorted({p for g in group for p in g.param_kwargs})
    all_rt = sorted({r for g in group for r in g.runtime_kwargs})

    body_lines: list[str] = []
    current_var = in_arg
    for step_idx, g in enumerate(group):
        step_arg = next(iter(g.arg_names.values()))
        lines = list(g.body_lines)
        # A private projection or mask already owns its result. Never mutate a
        # caller's frame or an input shared with a different consuming stage.
        if (step_idx and group[step_idx - 1].tool_type in {"Select", "Filter", "Formula"}
                and g.tool_type == "Formula" and lines[0] == f"{step_arg} = {step_arg}.copy()"):
            lines.pop(0)
        is_last = step_idx == len(group) - 1
        if step_arg == current_var and lines:
            if is_last:
                body_lines.extend(lines)
                continue
            if lines[-1].startswith("return "):
                # Inlineable operations end with a single top-level return.
                result = lines[-1].removeprefix("return ").strip()
                body_lines.extend(lines[:-1])
                if result != "df":
                    body_lines.append(f"df = {result}")
                current_var = "df"
                continue
        # Rename step's input variable to current_var cleanly via AST
        fn_ast = ast.parse("\n".join(lines))

        class _Rebind(ast.NodeTransformer):
            def visit_Name(emitter, n: ast.Name):
                if n.id == step_arg:
                    return ast.copy_location(ast.Name(id=current_var, ctx=n.ctx), n)
                return n

        fn_ast = _Rebind().visit(fn_ast)
        stmts = fn_ast.body
        if not is_last:
            # Replace trailing `return expr` with `df = expr`
            ret_stmt = stmts[-1]
            assert isinstance(ret_stmt, ast.Return) and ret_stmt.value is not None
            next_var = "df"
            for stmt in stmts[:-1]:
                body_lines.append(ast.unparse(ast.fix_missing_locations(stmt)))
            ret_code = ast.unparse(ast.fix_missing_locations(ret_stmt.value))
            if ret_code != next_var:
                body_lines.append(f"{next_var} = {ret_code}")
            current_var = next_var
        else:
            for stmt in stmts:
                body_lines.append(ast.unparse(ast.fix_missing_locations(stmt)))

    sig_parts = [f"{in_arg}: pd.DataFrame"]
    kw_args = [*all_rt, *all_params]
    if kw_args:
        sig_parts.append("*")
        sig_parts.extend(kw_args)
    header = f"def {fn_name}({', '.join(sig_parts)}) -> pd.DataFrame:"
    fused_tools = "->".join(g.tool_type for g in group)
    fused_ids = ",".join(str(g.source_tool_id or g.node_id) for g in group)
    fused_summary = " -> ".join(g.audit_summary for g in group if g.audit_summary)
    code = f"{header}\n" + textwrap.indent("\n".join([*_stage_docstring(fused_summary), *body_lines]), "    ")
    combined = _CompiledOp(
        node_id=last.node_id,
        source_tool_id=last.source_tool_id,
        tool_type=last.tool_type,
        func_name=fn_name,
        input_vars=first.input_vars,
        arg_names=first.arg_names,
        output_anchors=last.output_anchors,
        output_vars=last.output_vars,
        param_kwargs=all_params,
        runtime_kwargs=all_rt,
        body_lines=body_lines,
        audit_label=f"{fused_tools} #{fused_ids}",
        audit_summary=fused_summary,
    )
    return fn_name, code, combined


def _render_stage_call(emitter, op: _CompiledOp) -> list[str]:
    func = op.func_name
    if not emitter.is_macro and op.is_computation:
        func = f"tx.{func}"
    pos_vals = list(op.input_vars.values())
    kw_vals = [*(f"{r}={r}" for r in op.runtime_kwargs), *(f"{p}=params[{p!r}]" for p in op.param_kwargs)]
    all_args = [*pos_vals, *kw_vals]
    if emitter.is_macro or op.tool_type in {"MacroInput", "MacroBoundaryInput", "MacroOutput"}:
        call_expr = f"{func}({', '.join(all_args)})"
    else:
        arg_tail = (", " + ", ".join(all_args)) if all_args else ""
        emitter.stage_audit[op.func_name] = (op.audit_label, op.audit_summary)
        call_expr = f"run_stage({func}{arg_tail})"
    lhs = ", ".join(op.output_vars)
    stmt = f"{lhs} = {call_expr}" if lhs else call_expr
    indent = "        " if op.guards else "    "
    if len(op.output_vars) > 1 and len(indent) + len(stmt) > 110:
        call_lines = [
            f"{indent}(",
            *(f"{indent}    {var}," for var in op.output_vars),
            f"{indent}) = {call_expr}",
        ]
    else:
        call_lines = [f"{indent}{stmt}"]
    traces = _trace_lines(emitter, op.node_id, op.output_anchors, op.output_vars)
    if not op.guards:
        return [*call_lines, *traces]
    lines = [f"    if {' and '.join(op.guards)}:", *call_lines]
    lines.extend("    " + line for line in traces)
    if op.output_vars or not emitter.is_macro:
        lines.append("    else:")
        if not emitter.is_macro:
            lines.append("        if audit is not None:")
            lines.append(f"            audit.skip_stage({func})")
        if op.output_vars:
            fallback_src = next(iter(op.input_vars.values()), None)
            for v in op.output_vars:
                if op.detour_guarded or op.tool_type == "Detour":
                    lines.append(f"        {v} = None")
                else:
                    lines.append(
                        f"        {v} = {fallback_src}.iloc[:0].copy()"
                        if fallback_src
                        else f"        {v} = pd.DataFrame()"
                    )
    return lines


def _trace_lines(emitter, node_id, anchors, variables) -> list[str]:
    if not emitter.debug_trace or not anchors:
        return []
    frames = dict(zip(anchors, variables))
    callbacks = [(node_id, anchor, variable) for anchor, variable in frames.items()]
    callbacks.extend(
        (caller, output, frames[anchor])
        for anchor, caller, output in emitter.trace_anchor_aliases.get(node_id, ())
        if anchor in frames
    )
    lines = ["    if trace_hook is not None:"]
    for owner, anchor, variable in callbacks:
        if (node_id, anchor) in emitter.detour_anchors:
            lines.append(f"        if {variable} is not None:")
            lines.append(f"            trace_hook({owner!r}, {anchor!r}, {variable})")
        else:
            lines.append(f"        trace_hook({owner!r}, {anchor!r}, {variable})")
    return lines
