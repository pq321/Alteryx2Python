"""Macro call sites, scoped bindings and reusable or looping modules."""

from __future__ import annotations

import ast
import textwrap
from copy import deepcopy
from typing import Any

from alteryx2python.generator.config_extractor import ConfigSpec
from alteryx2python.generator.ir_optimizer import LoopMacroSpec, MacroSubgraphSpec, OptimizationResult
from alteryx2python.generator.pipeline_emitter import _SubgraphEmitter
from alteryx2python.generator.source_linker import SourceLinker, UnsupportedLowering
from alteryx2python.ir.models import WorkflowIR


def _scoped_binding_key(path, local, *, operation=False):
    prefix = "macro_" + "__".join(path) + "__"
    if operation:
        kind = next(
            kind
            for kind in ("dynamic_input_", "blob_input_", "directory_", "command_")
            if local.startswith(kind)
        )
        return kind + prefix + local.removeprefix(kind)
    return prefix + local


def _macro_scope_setup(spec, config):
    if spec.effect_summary.has_effects or config.inputs or config.operations or config.outputs:
        return [
            "    if _macro_scope is None:",
            '        raise ValueError("This macro requires a workflow I/O scope")',
        ]
    return [
        "    if _macro_scope is None:",
        "        from ..pipeline import _BindingScope",
        "        _macro_scope = _BindingScope(None, None, {})",
    ]


def _macro_call_sites(opt, failed_key):
    """Walk optimized call references to locate each use of a shared definition."""
    specs = {**opt.reusable_macros, **opt.loop_macros}

    def visit(workflow, call_path=(), chain=()):
        for node in workflow.nodes:
            key = node.metadata.get("loop_macro_key") or node.metadata.get("reusable_macro_key")
            if key not in specs:
                continue
            local_path = tuple(node.node_id.split("__"))
            local_chain = (*chain, *node.metadata.get("macro_definition_chain", ()), specs[key].macro_path)
            site = (*call_path, *local_path)
            if key == failed_key:
                yield {
                    "macro_call_path": list(site),
                    "macro_chain": list(local_chain),
                    "source": specs[key].workflow.source_file,
                }
            else:
                yield from visit(specs[key].workflow, site, local_chain)

    return list(visit(opt.workflow))


def _append_macro_bindings(opt, config, macro_configs):
    """Expose child bindings to the root adapter without moving physical files."""
    from alteryx2python.runtime.scheduling import normalize_static_file_path, scheduling_dependencies

    reads, writes, predecessors = [], [], {}

    def visit(workflow, local, path):
        by_id = {node.node_id: node for node in workflow.nodes}
        for before, after in scheduling_dependencies(workflow.nodes, workflow.edges):
            predecessors.setdefault((*path, after), set()).add((*path, before))
        sources = {key: f"input_{node_id}" for node_id, key in local.input_key_by_node.items()}
        sinks = {key: f"output_{node_id}" for node_id, key in local.output_key_by_node.items()}
        aliases = {"inputs": sources, "outputs": sinks, "operations": {}}
        if path:
            for section, by_key in aliases.items():
                for key, entry in getattr(local, section).items():
                    scoped = _scoped_binding_key(
                        path, by_key.get(key, key), operation=section == "operations"
                    )
                    bound = deepcopy(entry)
                    if producer := bound.get("generated_from_output"):
                        bound["generated_from_output"] = _scoped_binding_key(path, sinks[producer])
                    # The child supplies resolved overrides using its own parameters.
                    for name in ("parameter", "parameter_required", "parameter_prefix", "parameter_suffix"):
                        bound.pop(name, None)
                    getattr(config, section)[scoped] = bound
        for section, ids, records in (
            ("inputs", local.input_key_by_node, reads),
            ("outputs", local.output_key_by_node, writes),
        ):
            for node_id, key in ids.items():
                cfg = by_id[node_id].normalized_config
                if physical := normalize_static_file_path(cfg.get("file"), cfg.get("base_dir")):
                    scoped = _scoped_binding_key(path, aliases[section][key]) if path else key
                    records.append((path, node_id, physical, scoped))
        for node in workflow.nodes:
            macro_key = node.metadata.get("loop_macro_key") or node.metadata.get("reusable_macro_key")
            if macro_key:
                macro = opt.loop_macros.get(macro_key) or opt.reusable_macros[macro_key]
                visit(macro.workflow, macro_configs[macro_key], (*path, node.node_id))

    visit(opt.workflow, config, ())
    for read_path, read_node, physical, key in reads:
        same_file = set()
        for write_path, write_node, candidate, output_key in writes:
            if physical != candidate or read_path == write_path:
                continue
            common = 0
            for left, right in zip(write_path, read_path):
                if left != right:
                    break
                common += 1
            before = (*write_path, write_node)[: common + 1]
            after = (*read_path, read_node)[: common + 1]
            pending, seen = [after], set()
            while pending:
                current = pending.pop()
                if current == before:
                    same_file.add(output_key)
                    break
                if current not in seen:
                    seen.add(current)
                    pending.extend(predecessors.get(current, ()))
        if same_file:
            config.inputs[key]["macro_output_predecessors"] = sorted(same_file)


def _render_reusable_macro_module(
    spec: MacroSubgraphSpec,
    helper_linker: SourceLinker,
    delivery_profile: str | None,
    amp_engine: bool,
    available: OptimizationResult,
    macro_configs: dict[str, ConfigSpec],
    *,
    semantics: str = "strict",
) -> str:
    sub_opt = OptimizationResult(
        workflow=spec.workflow,
        parameters=spec.parameters,
        parameter_expressions=spec.parameter_expressions,
        reusable_macros=available.reusable_macros,
        loop_macros=available.loop_macros,
    )
    sub_cfg = macro_configs[spec.macro_key]
    sub_emitter = _SubgraphEmitter(
        sub_opt,
        sub_cfg,
        delivery_profile=delivery_profile,
        helper_linker=helper_linker,
        is_macro=True,
        macro_configs=macro_configs,
        amp_engine=amp_engine,
        semantics=semantics,
    )
    body_py, stages = sub_emitter.compile_pipeline()
    in_args = [f"_macro_input_{index}" for index in range(len(spec.input_anchors))]
    param_defs = [f"{py_n}={val!r}" for py_n, val in sub_cfg.parameters.items()]
    sig = ", ".join([*in_args, "*", *param_defs, "_macro_scope=None"])
    local_params = "{" + ", ".join(f"{py_n!r}: {py_n}" for py_n in sub_cfg.parameters) + "}"
    wrapper = [
        f"\n\ndef run_{spec.macro_key}({sig}):",
        *_macro_scope_setup(spec, sub_cfg),
        "    return _run_macro_body(" + ", ".join(["_macro_scope", local_params, *in_args]) + ")",
    ]
    return (
        _adapt_macro_body_module(body_py, spec.workflow, spec.input_anchors, spec.output_anchors, stages)
        + "\n".join(wrapper)
        + "\n"
    )


def _render_loop_macro_module(
    spec: LoopMacroSpec,
    helper_linker: SourceLinker,
    delivery_profile: str | None,
    amp_engine: bool,
    available: OptimizationResult,
    macro_configs: dict[str, ConfigSpec],
    *,
    semantics: str = "strict",
) -> str:
    sub_opt = OptimizationResult(
        workflow=spec.workflow,
        parameters=spec.parameters,
        parameter_expressions=spec.parameter_expressions,
        reusable_macros=available.reusable_macros,
        loop_macros=available.loop_macros,
    )
    sub_cfg = macro_configs[spec.macro_key]
    sub_emitter = _SubgraphEmitter(
        sub_opt,
        sub_cfg,
        delivery_profile=delivery_profile,
        helper_linker=helper_linker,
        is_macro=True,
        macro_configs=macro_configs,
        amp_engine=amp_engine,
        semantics=semantics,
    )
    if spec.kind == "batch" and spec.output_anchors:
        from alteryx2python.tools.macro_engine import concat_batch_frames, empty_batch_outputs

        concat_batch = helper_linker.function(concat_batch_frames)
        empty_batch = helper_linker.function(empty_batch_outputs)
    if spec.grouped:
        from alteryx2python.tools.macro_engine import grouped_batch_rows

        batch_rows = helper_linker.function(grouped_batch_rows)
    body_py, stages = sub_emitter.compile_pipeline()
    all_outs = list(spec.output_anchors)
    if spec.kind == "iterative" and spec.iteration_output and spec.iteration_output not in all_outs:
        all_outs = [spec.iteration_output, *all_outs]
    adapted = _adapt_macro_body_module(
        body_py, spec.workflow, spec.input_anchors, all_outs, stages, as_dict=True
    )

    in_args = [f"_macro_input_{index}" for index in range(len(spec.input_anchors))]
    if spec.kind == "batch":
        from alteryx2python.tools.select import _expected_output_columns

        control_parameters = {name: sub_cfg.python_param_names[name] for name in spec.control_parameters}
        output_columns = {name: spec.output_columns.get(name, []) for name in all_outs}
        for node in spec.workflow.nodes:
            if node.tool_type != "MacroOutput":
                continue
            name = node.normalized_config.get("name") or "Output"
            schema = node.expected_output_schema
            columns = _expected_output_columns(schema) or _expected_output_columns(schema.get("Input"))
            if name in output_columns and columns:
                output_columns[name] = columns
        parameters = ["control_df: pd.DataFrame", *(f"{arg}: pd.DataFrame" for arg in in_args)]
        keywords = ["control_field=None", "control_fields=None", "_macro_scope=None"]
        batch_loop = "for control_values in control_df[columns].itertuples(index=False, name=None):"
        batch_inputs = in_args
        empty_inputs = [f"{arg}.iloc[:0].copy()" for arg in in_args]
        setup = []
        if spec.grouped:
            keywords.extend(("control_group_field", "input_group_fields", "input_mappers"))
            setup = [
                f"data_inputs = ({', '.join(in_args)},)" if in_args else "data_inputs = ()",
                "def map_inputs(frames):",
                "    return [frame if mapper is None else mapper(frame)",
                "            for frame, mapper in zip(frames, input_mappers)]",
            ]
            empty_inputs = ["*map_inputs(frame.iloc[:0].copy() for frame in data_inputs)"]
            batch_loop = (
                f"for control_values, group_inputs in {batch_rows}("
                "control_df, columns, data_inputs, control_group_field, input_group_fields):"
            )
            batch_inputs = ["*map_inputs(group_inputs)"]
        signature = ", ".join([*parameters, "*", *keywords])
        body_args = ", ".join(["_macro_scope", "bound_parameters", *batch_inputs])
        empty_args = ", ".join(["_macro_scope.schema_probe()", repr(sub_cfg.parameters), *empty_inputs])
        if all_outs:
            empty_return = [
                f"empty = {empty_batch}({output_columns!r}, lambda: _run_macro_body({empty_args}))",
                "return next(iter(empty.values())) if len(empty) == 1 else tuple(empty.values())",
            ]
            start = [f"collected = {{name: [] for name in {spec.output_anchors!r}}}"]
            invoke = [
                f"step_out = _run_macro_body({body_args})",
                "for name, frames in collected.items():",
                "    frames.append(step_out[name])",
            ]
            end = [
                f"results = [{concat_batch}(frames, {spec.output_mode!r}) for frames in collected.values()]",
                "return results[0] if len(results) == 1 else tuple(results)",
            ]
        else:
            empty_return = ["return None"]
            start = []
            invoke = [f"_run_macro_body({body_args})"]
            end = ["return None"]
        lines = [
            f"def run_{spec.macro_key}_batch({signature}):",
            *_macro_scope_setup(spec, sub_cfg),
            *(f"    {line}" for line in setup),
            "    if len(control_df) == 0:",
            *(f"        {line}" for line in empty_return),
            f"    parameters = {control_parameters!r}",
            "    if control_fields is None:",
            "        if len(parameters) != 1:",
            '            raise ValueError("Batch macro requires explicit control fields")',
            "        control_fields = {next(iter(parameters)): control_field}",
            "    columns = [control_fields.get(name) for name in parameters]",
            "    if columns == [None] and len(control_df.columns) == 1:",
            "        columns = list(control_df.columns)",
            "    if any(column not in control_df for column in columns):",
            '        raise ValueError("Batch macro requires a valid control field for each parameter")',
            *(f"    {line}" for line in start),
            f"    {batch_loop}",
            f"        bound_parameters = {{**{sub_cfg.parameters!r}, **dict(zip(parameters.values(), control_values))}}",
            *(f"        {line}" for line in invoke),
            *(f"    {line}" for line in end),
        ]
        loop_fn = "\n\n" + "\n".join(lines) + "\n"
        return adapted + loop_fn

    iter_in_idx = (
        spec.input_anchors.index(spec.iteration_input) if spec.iteration_input in spec.input_anchors else 0
    )
    iter_var = in_args[iter_in_idx] if in_args else "iter_df"
    signature = ", ".join([*(f"{a}: pd.DataFrame" for a in in_args), "*", "_macro_scope=None"])
    header = f"\n\ndef run_{spec.macro_key}_iterative({signature}):\n"
    scope_setup = "\n".join(_macro_scope_setup(spec, sub_cfg))
    body = textwrap.dedent(
        f"""
            collected: dict[str, list[pd.DataFrame]] = {{name: [] for name in {spec.output_anchors!r}}}
            current = {iter_var}.copy()
            for _ in range({spec.iteration_limit}):
                {iter_var} = current
                step_out = _run_macro_body({", ".join(["_macro_scope", repr(sub_cfg.parameters), *in_args])})
                for name in {spec.output_anchors!r}:
                    if name in step_out:
                        collected[name].append(step_out[name])
                next_frame = step_out[{spec.iteration_output!r}]
                if next_frame.empty:
                    break
                current = next_frame
            else:
                if {spec.limit_behavior!r} != "Ignore":
                    raise ValueError("Iterative macro iteration limit reached")
            results = [
                pd.concat(collected[name], ignore_index=True) if collected[name] else pd.DataFrame()
                for name in {spec.output_anchors!r}
            ]
            return results[0] if len(results) == 1 else tuple(results)
        """
    )
    return adapted + header + scope_setup + "\n" + textwrap.indent(body.lstrip("\n"), "    ")


def _adapt_macro_body_module(
    body_py: str,
    macro_wf: WorkflowIR,
    input_anchors: list[str],
    output_anchors: list[str],
    stages: list[dict[str, Any]],
    *,
    as_dict: bool = False,
) -> str:
    """Bind a generated macro computation to its caller's frames and scope."""
    in_nodes = [n for n in macro_wf.nodes if n.tool_type in {"MacroInput", "MacroBoundaryInput"}]
    out_nodes = [n for n in macro_wf.nodes if n.tool_type == "MacroOutput"]
    in_arg_names = [f"_macro_input_{index}" for index in range(len(input_anchors))]
    anchor_to_arg = dict(zip(input_anchors, in_arg_names))

    # Map MacroInput stage function name -> corresponding input parameter name
    fn_by_node_id: dict[str, str] = {}
    # Also map MacroOutput node_id -> output anchor name
    out_name_to_id: dict[str, str] = {}
    for idx, m_out in enumerate(out_nodes):
        cfg_name = m_out.normalized_config.get("name") or (
            output_anchors[idx] if idx < len(output_anchors) else "Output"
        )
        out_name_to_id[cfg_name] = m_out.node_id

    tree = ast.parse(body_py)
    for statement in ast.walk(tree):
        if (
            isinstance(statement, ast.ImportFrom)
            and statement.level == 1
            and statement.module
            and statement.module.startswith("macros.")
        ):
            statement.module = statement.module.removeprefix("macros.")
    # Fix helper imports inside macros/ subpackage (`if __package__ and "." in __package__: from ..helpers ... else: from helpers ...`)
    for node in tree.body:
        if isinstance(node, ast.If) and any(
            isinstance(s, ast.ImportFrom) and s.module in {"helpers", "io_utils"} and s.level == 1
            for s in node.body
        ):
            node.test = ast.BoolOp(
                op=ast.And(),
                values=[
                    ast.Name(id="__package__", ctx=ast.Load()),
                    ast.Compare(
                        left=ast.Constant(value="."),
                        ops=[ast.In()],
                        comparators=[ast.Name(id="__package__", ctx=ast.Load())],
                    ),
                ],
            )
            for stmt in node.body:
                if (
                    isinstance(stmt, ast.ImportFrom)
                    and stmt.module in {"helpers", "io_utils"}
                    and stmt.level == 1
                ):
                    stmt.level = 2

    stage_by_id = {stage["node_id"]: stage["function"] for stage in stages}
    for idx, m_in in enumerate(in_nodes):
        if idx >= len(in_arg_names) or m_in.node_id not in stage_by_id:
            continue
        in_name = m_in.normalized_config.get("name")
        fn_by_node_id[stage_by_id[m_in.node_id]] = anchor_to_arg.get(in_name, in_arg_names[idx])

    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "run_pipeline":
            node.name = "_run_macro_body"
            node.args.args.extend(ast.arg(arg=name) for name in in_arg_names)

            ret_stmt = node.body[-1]
            frame_var_by_nid: dict[str, str] = {}
            if isinstance(ret_stmt, ast.Return) and isinstance(ret_stmt.value, ast.Dict):
                for k_node, v_node in zip(ret_stmt.value.keys, ret_stmt.value.values):
                    if (
                        isinstance(k_node, ast.Constant)
                        and k_node.value == "frames"
                        and isinstance(v_node, ast.Dict)
                    ):
                        for fk, fv in zip(v_node.keys, v_node.values):
                            if isinstance(fk, ast.Constant) and isinstance(fv, ast.Name):
                                nid_part = str(fk.value).split(":", 1)[0]
                                frame_var_by_nid[nid_part] = fv.id

            for stmt in ast.walk(node):
                if (
                    isinstance(stmt, ast.Assign)
                    and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Name)
                    and not stmt.value.args
                    and stmt.value.func.id in fn_by_node_id
                ):
                    mapped_arg = fn_by_node_id[stmt.value.func.id]
                    stmt.value = ast.Call(
                        func=ast.Attribute(
                            value=ast.Name(id=mapped_arg, ctx=ast.Load()), attr="copy", ctx=ast.Load()
                        ),
                        args=[],
                        keywords=[],
                    )
            out_vars: dict[str, str] = {}
            for o_name in output_anchors:
                nid = out_name_to_id.get(o_name)
                if nid and nid in frame_var_by_nid:
                    out_vars[o_name] = frame_var_by_nid[nid]
                else:
                    raise UnsupportedLowering(
                        f"Unmapped macro output anchor {o_name!r} in {macro_wf.source_file}"
                    )

            if not out_vars:
                ret_expr = ast.Constant(value=None)
            elif as_dict:
                ret_expr = ast.Dict(
                    keys=[ast.Constant(k) for k in out_vars],
                    values=[ast.Name(id=v, ctx=ast.Load()) for v in out_vars.values()],
                )
            elif len(out_vars) == 1:
                ret_expr = ast.Name(id=next(iter(out_vars.values())), ctx=ast.Load())
            else:
                ret_expr = ast.Tuple(
                    elts=[ast.Name(id=v, ctx=ast.Load()) for v in out_vars.values()], ctx=ast.Load()
                )
            node.body[-1] = ast.Return(value=ret_expr)

    return ast.unparse(ast.fix_missing_locations(tree)) + "\n"
