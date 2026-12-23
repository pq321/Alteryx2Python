"""Schedule reads, transformations and writes, then map generated source lines."""

from __future__ import annotations

import ast
import builtins
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import PureWindowsPath
from typing import Any

from alteryx2python.expressions.errors import UnsupportedExpressionError

from alteryx2python.generator.binding_lowering import (
    BindingSourceLinker,
    emit_action_code,
    python_anchor_aliases,
)
from alteryx2python.generator.config_extractor import ConfigSpec
from alteryx2python.generator.component_plan import MODULES
from alteryx2python.generator.ir_optimizer import OptimizationResult
from alteryx2python.generator.node_lowering import _lower_pure_node, _lower_via_registry_template
from alteryx2python.generator.parameters import action_bindings_by_node
from alteryx2python.generator.package_templates import render_runner_py
from alteryx2python.generator.source_linker import SourceLinker, UnsupportedLowering
from alteryx2python.generator.stage_emitter import (
    _CompiledOp,
    _describe_node_audit,
    _emit_grouped_stages,
    _stage_module,
    _trace_lines,
)
from alteryx2python.generator.stage_names import _annotation_name, _ident, _result_name, _stage_name
from alteryx2python.ir.models import NodeIR

SCOPE_SOURCE = """from .audit_utils import SOURCE_LABELS


class _BindingScope:
    def __init__(self, read, write, operations, path=(), probe=False):
        self.read = read
        self.write = write
        self.bound_operations = operations
        self.path = path
        self.probe = probe

    def child(self, caller):
        return _BindingScope(self.read, self.write, self.bound_operations, (*self.path, caller), self.probe)

    def schema_probe(self):
        return _BindingScope(self.read, self.write, self.bound_operations, self.path, True)

    def key(self, local, operation=False):
        if not self.path:
            return local
        prefix = "macro_" + "__".join(self.path) + "__"
        if operation:
            for kind in ("dynamic_input_", "blob_input_", "directory_", "command_"):
                if local.startswith(kind):
                    return kind + prefix + local.removeprefix(kind)
        return prefix + local

    def read_table(self, section, key, binding=None):
        key = self.key(key)
        return self.read(section, key, SOURCE_LABELS[section][key], binding)

    def write_table(self, frame, key, binding=None):
        if not self.probe and self.write is not None:
            key = self.key(key)
            return self.write(frame, key, SOURCE_LABELS["outputs"][key], binding)

    def run_operation(self, key, *args, **kwargs):
        if self.probe and key.startswith("command_"):
            raise ValueError("A batch schema probe cannot run a command")
        return self.bound_operations[self.key(key, operation=True)](*args, **kwargs)
"""


class _SubgraphEmitter:
    """Lower an optimized WorkflowIR into pure stage functions + orchestration lines."""

    def __init__(
        self,
        opt: OptimizationResult,
        config_spec: ConfigSpec,
        *,
        delivery_profile: str | None = None,
        helper_linker: SourceLinker | None = None,
        is_macro: bool = False,
        amp_engine: bool | None = None,
        debug_trace: bool = False,
        semantics: str = "strict",
        target: str = "local",
        macro_configs: dict[str, ConfigSpec] | None = None,
        editable: bool = False,
    ) -> None:
        from alteryx2python.ir.canonical import build_canonical_plan

        self.opt = opt
        self.editable = editable
        self.manual_steps = []
        self.canonical_plan = build_canonical_plan(opt.workflow, opt.parameter_expressions)
        self.operators = {operator.node_id: operator for operator in self.canonical_plan.operators}
        self.workflow = opt.workflow
        self.action_bindings, self.dynamic_containers = action_bindings_by_node(self.workflow)
        self.config_spec = config_spec
        self.macro_configs = macro_configs or {}
        if not is_macro:
            # A direct file parameter (including a fixed sheet) is already
            # resolved by the ordinary adapter. Only computed Actions need a scope.
            for binding in opt.parameter_bindings:
                key = binding["node_id"]
                actions = self.action_bindings.get(key, ())
                if (binding["kind"] == "file" and len(actions) == 1 and actions[0]["kind"] == "file"
                        and (key in config_spec.input_key_by_node or key in config_spec.output_key_by_node)
                        and actions[0]["path"][0] == "file"):
                    del self.action_bindings[key]
        self.uses_scope = is_macro or any(
            node.tool_type in {"MacroSubgraphCall", "MacroLoopCall"}
            or (
                node.tool_type
                in {"DbFileInput", "DbFileOutput", "BlobOutput", "PortfolioComposerRender", "Email"}
                and self.action_bindings.get(node.node_id)
            )
            for node in self.workflow.nodes
        )
        self.writes_yxdb = any(entry.get("format") == "yxdb" for entry in config_spec.outputs.values())
        self.delivery_profile = delivery_profile
        self.linker = helper_linker if helper_linker is not None else BindingSourceLinker()
        self.is_macro = is_macro
        self.amp_engine = amp_engine
        self.debug_trace = debug_trace
        self.semantics = semantics
        self.business = not debug_trace and not is_macro
        self.target = target
        self.stage_modules: dict[str, str] = {}
        self.shared_stages: dict[str, str] = {}
        self.component_files: dict[str, str] = {}
        self.terminal_keys: dict[str, dict[str, str]] = {}
        self.script_sources: dict[str, dict[str, str]] = {}
        self.io_labels = {"inputs": {}, "references": {}, "outputs": {}}
        self.trace_anchor_aliases = {
            node.node_id: node.metadata["trace_anchor_aliases"]
            for node in self.workflow.nodes
            if debug_trace and node.metadata.get("trace_anchor_aliases")
        }
        self.pipeline_imports: set[str] = {"from __future__ import annotations", "import pandas as pd"}
        self.stage_defs: list[tuple[str, list[str], str]] = []  # (func_name, source_node_ids, code)
        self.stage_audit: dict[str, tuple[str, str]] = {}
        self.needs_commands = False
        self.needs_render_html = False
        self.needs_render_xlsx = False
        self.needs_render_pdf = False
        self.needs_email = False
        self.needs_file_exists = False
        self.expression_needs_file_exists = False
        self.needs_excel_in = any(v.get("format") == "excel" for v in config_spec.inputs.values())
        self.needs_excel_out = any(v.get("format") == "excel" for v in config_spec.outputs.values())
        self.column_kinds_by_var: dict[str, dict[str, str]] = {}

    def _manual_step(self, node, inputs, outputs, reason):
        from alteryx2python.diagnostics import redact_diagnostic_xml

        tool = node.metadata.get("manual_tool", node.tool_type)
        name = f"implement_{_ident(tool)}_{len(self.manual_steps) + 1}"
        self.manual_steps.append({
            "function": name, "tool": tool, "node_id": node.node_id,
            "inputs": list(inputs), "outputs": list(outputs),
            "reason": redact_diagnostic_xml(str(reason)).split("\n", 1)[0][:240],
        })
        args = ", ".join(inputs.values())
        return [f"from .manual_steps import {name}", f"return {name}({args})"]

    def manual_source(self):
        lines = ['"""Finish these transformations using the saved settings in workflow.ir.json."""']
        for step in self.manual_steps:
            name = step["function"]
            args = ", ".join(f"frame_{i}" for i in range(1, len(step["inputs"]) + 1))
            label = f"{step['tool']} #{step['node_id']}"
            contract = (f"{label}. Inputs in order: {step['inputs']}. Return one DataFrame per output "
                        f"in order: {step['outputs']}. {step['reason']}")
            error = f"Complete {name} in manual_steps.py ({label})"
            lines.extend(["", "", f"def {name}({args}):", f"    {contract!r}",
                          f"    raise NotImplementedError({error!r})"])
        return "\n".join(lines) + "\n"

    def compile_pipeline(self) -> tuple[str, list[dict[str, Any]]]:
        """Return (pipeline_py_source, node_mapping_entries)."""
        from alteryx2python.runtime.executor import (
            _edge_connection_name,
            _next_input_anchor_name,
            _normalized_config,
            _topological_order,
            cancels_on_error,
        )
        from alteryx2python.runtime.scheduling import container_guards
        from alteryx2python.tools.crew_macros import BARRIER_TYPES, ordered_anchors
        from alteryx2python.tools.local_macros import FREQUENCY_OUTPUTS
        from alteryx2python.tools.registry import TOOL_REGISTRY

        by_id = {n.node_id: n for n in self.workflow.nodes}
        order = _topological_order(self.workflow.nodes, self.workflow.edges)
        stop_on_error = cancels_on_error(self.workflow.source_xml)
        self.deferred_outputs = []
        handoffs = {entry.get("generated_from_output") for entry in self.config_spec.inputs.values()}
        shared = {entry["path"].casefold() for key, entry in self.config_spec.outputs.items()
                  if key in handoffs and entry.get("path")}
        handoffs.update(key for key, entry in self.config_spec.outputs.items()
                        if entry.get("path", "").casefold() in shared)

        # Determine which output anchors of each node are actually consumed downstream
        consumed_by_node: dict[str, set[str]] = {n.node_id: set() for n in self.workflow.nodes}
        consumers_count: dict[tuple[str, str], int] = {}
        for edge in self.workflow.edges:
            consumed_by_node.setdefault(edge.source_node_id, set()).add(edge.source_anchor)
            consumers_count[(edge.source_node_id, edge.source_anchor)] = (
                consumers_count.get((edge.source_node_id, edge.source_anchor), 0) + 1
            )

        param_names = self.config_spec.python_param_names
        static_consts = {
            k: v
            for k, v in (self.workflow.metadata.get("workflow_constants") or {}).items()
            if k not in param_names
        }

        used_func_names = {
            "tx",
            "pd",
            "np",
            "run_pipeline",
            "transform",
            "_transform",
            "_call_stage",
            "run_stage",
        }
        used_var_names: set[str] = (
            set(dir(builtins))
            | {
                "tx",
                "pd",
                "np",
                "macro_scope",
                "trace_hook",
                "audit",
                "config",
                "params",
                "results",
                "read_table",
                "write_result",
                "operations",
                "run_stage",
                "workflow_errors",
            }
            | set(param_names.values())
        )
        if self.business:
            used_var_names.update((*MODULES, "publish", "SOURCE_LABELS"))
        var_by_anchor: dict[tuple[str, str], str] = {}
        action_names = {name: f"params[{py!r}]" for name, py in param_names.items()}
        orchestration_lines: list[str | _CompiledOp] = [
            ("    if not macro_scope.probe: " if self.is_macro else "    ")
            + emit_action_code(validation, action_names, self.linker)
            for validation in self.workflow.metadata.get("action_validations", ())
        ]
        mapping_entries: list[dict[str, Any]] = []
        compiled_ops: dict[str, _CompiledOp] = {}

        def alloc_var(stem: str) -> str:
            base = _ident(stem, "df")
            cand, idx = base, 1
            while cand in used_var_names or cand in used_func_names:
                idx += 1
                cand = f"{base}_{idx}"
            used_var_names.add(cand)
            return cand

        def alloc_func(stem: str) -> str:
            base = _ident(stem, "transform")
            cand, idx = base, 1
            while cand in used_func_names or cand in used_var_names:
                idx += 1
                cand = f"{base}_{idx}"
            used_func_names.add(cand)
            return cand

        # Track whether pipeline needs io_utils imports
        used_io_helpers: set[str] = set()
        self.detour_guards = self._detour_guards(param_names)
        sink_keys: list[str] = []

        for node_id in order:
            node = by_id[node_id]
            cfg = deepcopy(_normalized_config(node))
            cfg.update(
                node_id=node_id,
                source_tool_id=node.source_tool_id,
                expected_output_schema=node.expected_output_schema,
            )
            if node.tool_type in {"AppendFields", "Message"}:
                cfg["_cancel_on_error"] = stop_on_error

            # Handle I/O & Reference Boundary Nodes directly in run_pipeline(config)
            if node.tool_type == "DbFileInput":
                in_key = self.config_spec.input_key_by_node[node_id]
                var_name = alloc_var(in_key)
                var_by_anchor[(node_id, "Output")] = var_name
                used_io_helpers.add("read_input_table")
                tool_lbl = f"DbFileInput #{node.source_tool_id or node_id}"
                self.io_labels["inputs"][in_key] = tool_lbl
                binding = self._io_binding(node, cfg, "inputs", in_key, action_names)
                if self.uses_scope:
                    args = f", {binding}" if binding != "None" else ""
                    read = f"macro_scope.read_table('inputs', {in_key!r}{args})"
                else:
                    label = "" if self.business else f", {tool_lbl!r}"
                    read = f"read_table('inputs', {in_key!r}{label})"
                read_lines = [
                    f"    {var_name} = {read}",
                    *_trace_lines(self, node_id, ("Output",), (var_name,)),
                ]
                guards = self._build_guards(node, by_id, var_by_anchor, param_names, container_guards)
                if guards:
                    fields = (node.expected_output_schema or {}).get("fields", [])
                    columns = [field["name"] for field in fields]
                    orchestration_lines.append(f"    if {' and '.join(guards)}:")
                    orchestration_lines.extend("    " + line for line in read_lines)
                    orchestration_lines.extend(
                        ["    else:", f"        {var_name} = pd.DataFrame(columns={columns!r})"]
                    )
                else:
                    orchestration_lines.extend(read_lines)
                mapping_entries.append(
                    {
                        "node_id": node_id,
                        "source_tool_id": node.source_tool_id,
                        "tool_type": node.tool_type,
                        "function": "run_pipeline",
                        "outputs": ["Output"],
                        "variables": {"Output": var_name},
                        "guarded": bool(guards),
                    }
                )
                continue

            if (
                node.tool_type == "TextInput"
                and not self.is_macro
                and not self.action_bindings.get(node.node_id)
            ):
                ref_key = self.config_spec.reference_key_by_node[node_id]
                var_name = alloc_var(_annotation_name(node) or ref_key)
                var_by_anchor[(node_id, "Output")] = var_name
                used_io_helpers.add("read_reference_table")
                tool_lbl = f"TextInput #{node.source_tool_id or node_id}"
                self.io_labels["references"][ref_key] = tool_lbl
                label_arg = "" if self.business else f", {tool_lbl!r}"
                orchestration_lines.append(f"    {var_name} = read_table('references', {ref_key!r}{label_arg})")
                orchestration_lines.extend(_trace_lines(self, node_id, ("Output",), (var_name,)))
                ref_dtypes = self.config_spec.references[ref_key].get("dtypes", {})
                self.column_kinds_by_var[var_name] = {
                    col: (
                        "numeric"
                        if dt in {"int64", "Int64", "float64"}
                        else ("bool" if dt in {"bool", "boolean"} else "string" if dt == "string" else "any")
                    )
                    for col, dt in ref_dtypes.items()
                }
                mapping_entries.append(
                    {
                        "node_id": node_id,
                        "source_tool_id": node.source_tool_id,
                        "tool_type": node.tool_type,
                        "function": "run_pipeline",
                        "outputs": ["Output"],
                        "variables": {"Output": var_name},
                    }
                )
                continue

            if node.tool_type in {"DbFileOutput", "BlobOutput", "PortfolioComposerRender", "Email"}:
                out_key = self.config_spec.output_key_by_node[node_id]
                in_edges = [e for e in self.workflow.edges if e.target_node_id == node_id]
                if not in_edges:
                    raise UnsupportedLowering(f"{node.tool_type} #{node_id} requires an input connection")
                src_var = var_by_anchor[(in_edges[0].source_node_id, in_edges[0].source_anchor)]
                used_io_helpers.add("write_output_table")
                out_fmt = self.config_spec.outputs[out_key].get("format", "")
                if out_fmt == "render_html":
                    self.needs_render_html = True
                elif out_fmt == "render_xlsx":
                    self.needs_render_xlsx = True
                elif out_fmt == "render_pdf":
                    self.needs_render_pdf = True
                elif out_fmt.startswith("email"):
                    self.needs_email = True

                guards = self._build_guards(node, by_id, var_by_anchor, param_names, container_guards)
                if (in_edges[0].source_node_id, in_edges[0].source_anchor) in self.detour_anchors:
                    guards.append(f"{src_var} is not None")
                if node.tool_type == "DbFileOutput" and cfg.get("disabled"):
                    guards.append("False")
                if "False" not in guards:
                    sink_keys.append(out_key)
                tool_lbl = f"{node.tool_type} #{node.source_tool_id or node_id}"
                self.io_labels["outputs"][out_key] = tool_lbl
                binding = self._io_binding(node, cfg, "outputs", out_key, action_names)
                write_lines = [] if self.is_macro else [f"results[{out_key!r}] = {src_var}"]
                if self.business:
                    args = f", {binding}" if self.uses_scope and binding != "None" else ""
                    write_lines = [f"publish({out_key!r}, {src_var}{args})"]
                elif self.uses_scope:
                    args = f", {binding}" if binding != "None" else ""
                    write_lines.append(f"macro_scope.write_table({src_var}, {out_key!r}{args})")
                else:
                    write_lines.extend(
                        [
                            "if write_result is not None:",
                            f"    write_result({src_var}, {out_key!r}, {tool_lbl!r})",
                        ]
                    )
                terminal_excel = (out_fmt == "excel" and self.semantics == "modern"
                                  and out_key not in handoffs and not self.is_macro)
                if terminal_excel:
                    self.config_spec.outputs[out_key]["recover_excel_conflicts"] = True
                if (node.tool_type == "DbFileOutput" and (not stop_on_error or terminal_excel)
                        and out_key not in handoffs and "False" not in guards):
                    self.deferred_outputs.append(out_key)
                    if not self.business:
                        write_lines = [
                            "try:", *("    " + line for line in write_lines),
                            "except (OSError, ValueError) as exc:",
                            f"    exc.add_note({('Writing output ' + out_key)!r})",
                            "    workflow_errors.append(exc)",
                        ]
                if node.tool_type == "DbFileOutput" and cfg.get("disabled"):
                    if not self.is_macro:
                        orchestration_lines.extend([
                            "    if audit is not None:",
                            f"        audit.skip_step({out_key!r}, {tool_lbl!r}, 'Disabled output')",
                        ])
                elif guards:
                    orchestration_lines.append(f"    if {' and '.join(guards)}:")
                    orchestration_lines.extend("        " + line for line in write_lines)
                    if not self.is_macro:
                        orchestration_lines.append("    elif audit is not None:")
                        label = f"SOURCE_LABELS['outputs'][{out_key!r}]" if self.business else repr(tool_lbl)
                        orchestration_lines.append(
                            f"        audit.skip_step({out_key!r}, {label}, {f'Write output {out_key}'!r})"
                        )
                else:
                    orchestration_lines.extend("    " + line for line in write_lines)
                mapping_entries.append(
                    {
                        "node_id": node_id,
                        "source_tool_id": node.source_tool_id,
                        "tool_type": node.tool_type,
                        "function": "run_pipeline",
                        "outputs": [],
                        "inputs": {in_edges[0].target_anchor: src_var},
                        "guarded": bool(guards),
                        "variables": {},
                    }
                )
                continue

            # Pure / Stage Transformation Node
            arg_names: dict[str, str] = {}
            input_vars: dict[str, str] = {}
            conn_names: dict[str, str] = {}
            python_input_edges = {}
            for edge in self.workflow.edges:
                if edge.target_node_id != node_id:
                    continue
                anchor = _next_input_anchor_name(arg_names, edge.target_anchor)
                arg_names[anchor] = (
                    "df" if len(arg_names) == 0 and edge.target_anchor == "Input" else f"{_ident(anchor)}_df"
                )
                input_vars[anchor] = var_by_anchor[(edge.source_node_id, edge.source_anchor)]
                if node.tool_type == "JupyterCode":
                    python_input_edges[anchor] = edge
                c_name = _edge_connection_name(edge)
                if c_name:
                    conn_names[anchor] = c_name
            if len(arg_names) == 1 and node.tool_type in {
                "Select",
                "Formula",
                "Filter",
                "DataCleansing",
                "RecordID",
                "AutoField",
                "Sort",
                "Summarize",
            }:
                arg_names[next(iter(arg_names))] = "df"
            elif len(arg_names) > 1 and "Input" in arg_names and arg_names["Input"] == "df":
                arg_names["Input"] = "input_df"
            if conn_names:
                cfg["input_connection_names"] = conn_names

            consumed = consumed_by_node.get(node_id, set())
            node_consts = node.metadata.get("workflow_constants") or static_consts
            python_body = None
            aliases = {}
            if node.tool_type == "ManualTransform" and self.editable and node.metadata.get("manual_reason"):
                all_outputs = tuple(sorted(consumed)) or tuple(a.name for a in node.output_anchors)
                if not arg_names or not all_outputs:
                    raise UnsupportedLowering(node.metadata["manual_reason"])
                python_body = self._manual_step(node, arg_names, all_outputs, node.metadata["manual_reason"])
            elif node.tool_type in {"MacroSubgraphCall", "MacroLoopCall", "DateTimeNow"}:
                all_outputs = tuple(a.name for a in node.output_anchors)
            elif node.tool_type == "ControlContainer":
                all_outputs = (
                    ("Log",) if "Log" in consumed or any(a.name == "Log" for a in node.output_anchors) else ()
                )
            elif node.tool_type in BARRIER_TYPES | {"CReWEnsureFields"}:
                all_outputs = tuple(ordered_anchors(consumed or {a.name for a in node.output_anchors})) or (
                    "Output",
                )
            elif node.tool_type == "FrequencyTable":
                declared = consumed or {a.name for a in node.output_anchors}
                all_outputs = tuple(a for a in FREQUENCY_OUTPUTS if a in declared) or ("Output",)
            elif node.tool_type == "JupyterCode":
                from alteryx2python.generator.python_tool import (
                    lower_python_script,
                    saved_python_script,
                    skipped_python_outputs,
                )

                if None in container_guards(
                    node, by_id, self.workflow.edges, dynamic_containers=self.dynamic_containers
                ):
                    python_body = ["return None"]
                    all_outputs = skipped_python_outputs(consumed)
                else:
                    script = saved_python_script(cfg)
                    self.script_sources[node_id] = {
                        "source": "production_mode_script" if str(cfg.get("production_mode_script") or "").strip() else "notebook",
                        "sha256": sha256(script.encode()).hexdigest(),
                    }
                    python_body, all_outputs = lower_python_script(
                        script,
                        arg_names,
                        node_consts,
                        self.linker,
                        input_edges=python_input_edges,
                    )
                aliases = python_anchor_aliases(all_outputs, consumed, node_id)
            elif node.tool_type in {"MacroInput", "MacroBoundaryInput", "MacroOutput"}:
                all_outputs = ("Output",)
            else:
                try:
                    all_outputs = TOOL_REGISTRY.get(node.tool_type).output_anchors
                except KeyError as exc:
                    if not (self.editable and arg_names and consumed):
                        raise UnsupportedLowering(
                            f"Unsupported tool/connector: {node.tool_type} (node #{node_id})"
                        ) from exc
                    all_outputs = tuple(sorted(consumed))
                    python_body = self._manual_step(node, arg_names, all_outputs, "Unsupported workflow tool")

            # For Filter / Unique / Join / BlockUntilDone, only return anchors actually consumed (unless terminal!)
            if self.debug_trace:
                consumed = set(all_outputs)
                eff_outputs = all_outputs
            elif consumed and node.tool_type in {"Filter", "Unique", "Join", "BlockUntilDone"}:
                eff_outputs = tuple(a for a in all_outputs if a in consumed)
            elif not consumed and node.tool_type in {"Filter", "Unique"}:
                eff_outputs = ("True" if node.tool_type == "Filter" else "Unique",)
            else:
                eff_outputs = all_outputs

            self.expression_needs_file_exists = False
            try:
                lowered = None if python_body is not None else _lower_pure_node(
                    self, node, cfg, arg_names, input_vars, consumed, eff_outputs, param_names, node_consts
                )
                if lowered is None:
                    body = python_body if python_body is not None else _lower_via_registry_template(
                        self, node, cfg, arg_names, eff_outputs
                    )
                    lowered = body, set(), set(), [], False, {}
            except (UnsupportedLowering, UnsupportedExpressionError) as error:
                if not (self.editable and arg_names and eff_outputs and node.tool_type in {
                    "Formula", "Filter", "Select", "Sort", "Summarize", "Join", "Union", "Unique",
                    "MultiFieldFormula", "MultiRowFormula", "Sample", "DynamicSelect", "DynamicRename",
                    "RegEx", "DateTime", "TextToColumns", "CrossTab", "Transpose", "FindReplace",
                }):
                    raise
                self.expression_needs_file_exists = False
                body = self._manual_step(node, arg_names, eff_outputs, error)
                lowered = body, set(), set(), [], False, {}
            body_lines, imps, p_used, rt_kwargs, can_inline, out_kinds = lowered
            if bypass := node.metadata.get("batch_bypass"):
                control, sentinel = bypass
                param = param_names[control]
                frame = next(iter(arg_names.values()))
                body_lines = [f"if {param} == {sentinel!r}:", f"    return {frame}", *body_lines]
                p_used.add(param)
                can_inline = False
            if self.expression_needs_file_exists:
                if self.is_macro:
                    raise UnsupportedLowering(
                        f"{node.tool_type} #{node_id} needs a FileExists binding in a reusable macro"
                    )
                self.needs_file_exists = True
                rt_kwargs = [*rt_kwargs, "operations"]

            self.pipeline_imports |= imps
            fn_stem = _stage_name(node, cfg, operator=self.operators[node_id] if self.business else None)
            fn_name = alloc_func(fn_stem)

            out_vars: list[str] = []
            for anch in eff_outputs:
                suffix = (
                    ""
                    if len(eff_outputs) == 1
                    else "_" + {"True": "matched", "False": "rejected"}.get(anch, _ident(anch))
                )
                result_name = _result_name(fn_name)
                v_name = alloc_var(result_name + suffix)
                out_vars.append(v_name)
                var_by_anchor[(node_id, anch)] = v_name
                if len(eff_outputs) == 1 and out_kinds:
                    self.column_kinds_by_var[v_name] = out_kinds
                elif anch in {"True", "False", "Unique", "Duplicates"} and out_kinds:
                    self.column_kinds_by_var[v_name] = out_kinds

            guards = self._build_guards(node, by_id, var_by_anchor, param_names, container_guards)
            for alias, canonical in aliases.items():
                var_by_anchor[node_id, alias] = var_by_anchor[node_id, canonical]

            audit_lbl, audit_sum = _describe_node_audit(node, cfg)
            op = _CompiledOp(
                node_id=node_id,
                source_tool_id=node.source_tool_id,
                tool_type=node.tool_type,
                func_name=fn_name,
                input_vars=input_vars,
                arg_names=arg_names,
                output_anchors=eff_outputs,
                output_vars=out_vars,
                param_kwargs=sorted(p_used),
                runtime_kwargs=rt_kwargs,
                body_lines=body_lines,
                imports=imps,
                annotated=bool(_annotation_name(node)),
                can_inline_linear=can_inline and not guards and len(arg_names) == 1 and len(eff_outputs) == 1,
                guards=guards,
                detour_guarded=node_id in self.detour_guards,
                audit_label=audit_lbl,
                audit_summary=audit_sum,
            )
            compiled_ops[node_id] = op
            orchestration_lines.append(op)

        # Fuse cohesive linear blocks (e.g. Formula -> single-branch Filter -> projection Select,
        # or Summarize -> Sort) into clean, readable stage functions!
        orchestration_lines, stage_mappings = _emit_grouped_stages(self, orchestration_lines, consumers_count)
        mapping_entries.extend(stage_mappings)

        run_lines = self._entry_points(
            orchestration_lines, compiled_ops, var_by_anchor, consumers_count, used_io_helpers, sink_keys
        )
        full_source, compute_names = self._render_modules(run_lines, compiled_ops)
        self._map_statements(mapping_entries, full_source, compute_names)
        if not self.is_macro:
            io_imports = sorted(used_io_helpers)
            if self.uses_scope:
                io_imports = sorted(
                    set(io_imports)
                    | ({"read_input_table"} if self.config_spec.inputs else set())
                    | ({"write_output_table"} if self.config_spec.outputs else set())
                )
            self.runner_source = render_runner_py(
                self.config_spec,
                io_imports,
                self._link_operations(),
                debug_trace=self.debug_trace,
                uses_scope=self.uses_scope,
                business=self.business,
                target=self.target,
            )
        return full_source, mapping_entries

    def _entry_points(
        self, orchestration_lines, compiled_ops, var_by_anchor, consumers_count, used_io_helpers, sink_keys
    ):
        # Collect terminal non-sink frames (for pure-transform workflows & Macro bodies)
        consumed_vars = {variable for route, variable in var_by_anchor.items() if consumers_count.get(route)}
        terminals = {}
        if "write_output_table" not in used_io_helpers or self.is_macro:
            for (nid, anchor), variable in var_by_anchor.items():
                if variable not in consumed_vars:
                    key = variable if self.business else f"{nid}:{anchor}"
                    self.terminal_keys.setdefault(nid, {})[anchor] = key
                    terminals[key] = variable
        terminal_items = ", ".join(f"{key!r}: {var}" for key, var in terminals.items())

        has_deferred_errors = bool(self.deferred_outputs) or any("workflow_errors" in op.runtime_kwargs for op in compiled_ops.values())
        error_setup = ["    workflow_errors = []"] if has_deferred_errors else []
        error_check = (
            [
                "    if workflow_errors:",
                "        workflow_errors[0]._alteryx_run_errors = tuple(map(str, workflow_errors))",
                "        for error in workflow_errors[1:]:",
                "            workflow_errors[0].add_note(str(error))",
                "        raise workflow_errors[0]",
            ]
            if has_deferred_errors
            else []
        )
        if not self.is_macro:
            has_sinks = "write_output_table" in used_io_helpers
            trace_arg = ", trace_hook=None" if self.debug_trace else ""
            trace_call = ", trace_hook=trace_hook" if self.debug_trace else ""
            scope_arg = ", macro_scope=None" if self.uses_scope else ""
            scope_setup = (
                [
                    "    if macro_scope is None:",
                    "        macro_scope = _BindingScope(lambda section, key, label, binding: read_table(section, key, label),",
                    "                                    None, operations)",
                ]
                if self.uses_scope
                else []
            )
            clock_parameter = self.config_spec.python_param_names.get("__as_of__")
            clock_setup = []
            if clock_parameter:
                self.pipeline_imports.add("from datetime import datetime as _RunClock")
                clock_setup = [
                    f"    params = {{**params, {clock_parameter!r}: params.get({clock_parameter!r}) or _RunClock.now().isoformat()}}"
                ]
            run_lines = [
                "def _call_stage(func, /, *args, _stage=None, **kwargs):",
                "    return func(*args, **kwargs)",
                "",
                "",
                f"def _transform(read_table, params, operations, *, run_stage=_call_stage, audit=None, write_result=None{scope_arg}{trace_arg}):",
                *scope_setup,
                *clock_setup,
                *(["    results = {}"] if has_sinks else []),
                *error_setup,
                *(self._publish_lines() if self.business and has_sinks else []),
                *orchestration_lines,
                *error_check,
            ]
            if has_sinks:
                run_lines.append("    return results")
            else:
                run_lines.append(f"    return {{{terminal_items}}}")
            final_keys = sink_keys if has_sinks else list(terminals)
            return_expr = f"results.get({final_keys[0]!r})" if len(final_keys) == 1 else "results"
            setup = ['    sources = {"inputs": tables, "references": references or {}}']
            run_lines += [
                "",
                "",
                f"def transform(tables, *, parameters=None, references=None, operations=None{trace_arg}):",
                '    """Apply workflow rules to in-memory tables and return the final result."""',
                *setup,
                "",
                "    def read_table(section, key, _label=None):",
                "        return sources[section][key]",
                "",
                f"    results = _transform(read_table, parameters or {{}}, operations or {{}}{trace_call})",
                f"    return {return_expr}",
            ]
        else:
            run_lines = ["def run_pipeline(macro_scope, params):"]
            run_lines.extend(error_setup)
            run_lines.extend(orchestration_lines)
            run_lines.extend(error_check)
            run_lines.append('    return {"frames": {' + terminal_items + "}}")
        return run_lines

    def _publish_lines(self):
        lines = [
            "",
            "    def publish(key, frame, binding=None):" if self.uses_scope else "    def publish(key, frame):",
            "        results[key] = frame",
        ]
        if self.uses_scope:
            lines.append("        macro_scope.write_table(frame, key, binding)")
        else:
            lines += ["        if write_result is not None:", "            write_result(frame, key, SOURCE_LABELS['outputs'][key])"]
        if self.deferred_outputs:
            body = lines[3:]
            lines[3:] = ["        try:", *("    " + line for line in body),
                         "        except (OSError, ValueError) as exc:"]
            if set(self.deferred_outputs) != set(self.io_labels["outputs"]):
                lines += [f"            if key not in {tuple(self.deferred_outputs)!r}:", "                raise"]
            lines += ['            exc.add_note(f"Writing output {key}")', "            workflow_errors.append(exc)"]
        return [*lines, ""]

    def _render_modules(self, run_lines, compiled_ops):
        all_imports = set(self.pipeline_imports)
        if self.business:
            all_imports.add("from .audit_utils import SOURCE_LABELS")
        if self.linker.imports:
            all_imports |= {imp for imp in self.linker.imports if not imp.startswith("from __future__")}
        if self.linker.definitions:
            helper_names = ", ".join(sorted(self.linker.definitions))
            all_imports.add(f"from .helpers import {helper_names}")
        future = "from __future__ import annotations"
        imports = [future, *sorted(all_imports - {future})]
        stage_blocks = [code for _, _, code in self.stage_defs]
        orchestration = [*stage_blocks, "\n".join(run_lines)]
        compute_names = set()
        if not self.is_macro:
            compute_stages = [
                (name, code)
                for name, node_ids, code in self.stage_defs
                if all(compiled_ops[node_id].is_computation for node_id in node_ids)
            ]
            compute_names = {name for name, _ in compute_stages}
            orchestration = [
                *(code for name, _, code in self.stage_defs if name not in compute_names),
            ]
            orchestration.append("\n".join(run_lines))
            pipeline_imports = imports.copy()
            if self.uses_scope:
                pipeline_imports.append("from .bindings import _BindingScope")
            for module, description in MODULES.items():
                blocks = [code for name, code in compute_stages if self.stage_modules.get(name, "transforms") == module]
                if blocks:
                    self.component_files[f"{module}.py"] = _stage_module(description, imports, blocks)
                    imported = "transforms as tx" if module == "transforms" else module
                    pipeline_imports.append(f"from . import {imported}")
            full_source = _stage_module(
                "Workflow orchestration and in-memory entry points.", pipeline_imports, orchestration
            )
        else:
            # The macro wrapper appended later can use helpers absent from its body.
            full_source = "\n".join(imports) + "\n\n\n" + "\n\n\n".join(orchestration) + "\n"
        return full_source, compute_names

    def _map_statements(self, mapping_entries, full_source, compute_names):
        entry_name = "run_pipeline" if self.is_macro else "_transform"
        functions = {
            file: {item.name: item for item in ast.parse(source).body if isinstance(item, ast.FunctionDef)}
            for file, source in {"pipeline.py": full_source, **self.component_files}.items()
        }
        io_lines = {}
        call_lines = {}
        if not self.is_macro:
            for statement in ast.walk(functions["pipeline.py"][entry_name]):
                if isinstance(statement, ast.Assign) and isinstance(statement.targets[0], ast.Name):
                    io_lines.setdefault(("read", statement.targets[0].id), statement.lineno)
                if isinstance(statement, ast.Call) and isinstance(statement.func, ast.Name) and statement.args:
                    if statement.func.id == "run_stage":
                        callee = statement.args[0]
                        name = callee.attr if isinstance(callee, ast.Attribute) else callee.id
                        logical = next((kw.value.value for kw in statement.keywords if kw.arg == "_stage"), name)
                        call_lines[logical] = statement.lineno
                if isinstance(statement, ast.Call) and len(statement.args) >= 2:
                    func = statement.func
                    if isinstance(func, ast.Name) and func.id == "publish" and isinstance(statement.args[0], ast.Constant):
                        io_lines["write", statement.args[0].value] = statement.lineno
                    if (isinstance(func, ast.Name) and func.id == "write_result") or (
                        isinstance(func, ast.Attribute) and func.attr == "write_table"
                    ):
                        key = statement.args[1]
                        if isinstance(key, ast.Constant):
                            io_lines["write", key.value] = statement.lineno

        for entry in mapping_entries:
            name = entry["function"]
            node_id = entry["node_id"]
            if node_id in self.script_sources:
                entry["embedded_python"] = self.script_sources[node_id]
            for section, keys in (("inputs", self.config_spec.input_key_by_node),
                                  ("references", self.config_spec.reference_key_by_node),
                                  ("outputs", self.config_spec.output_key_by_node),
                                  ("operations", self.config_spec.operation_key_by_node)):
                if node_id in keys:
                    entry["binding"] = {"section": section, "key": keys[node_id]}
                    break
            location = None
            if name == "run_pipeline":
                name = entry["function"] = entry_name
                key = self.config_spec.output_key_by_node.get(entry["node_id"])
                location = ("write", key) if key else ("read", entry["variables"].get("Output"))
            filename = self.stage_modules.get(name, "transforms") + ".py" if name in compute_names else "pipeline.py"
            function = functions[filename][name]
            entry.update(file=filename, line=io_lines.get(location, function.lineno))
            call_line = io_lines.get(location) if location else call_lines.get(entry.get("stage", name))
            if call_line:
                entry.update(call_line=call_line, call_file="pipeline.py")

    def _io_binding(self, node, cfg, section, key, names):
        bindings = self.action_bindings.get(node.node_id, ())
        entry = getattr(self.config_spec, section)[key]
        fmt = entry.get("format")
        input_side = section == "inputs"
        dynamic_format = "action_file_format" in entry
        if dynamic_format and fmt not in {"csv", "excel"}:
            raise UnsupportedLowering(
                f"Unsupported saved format for {node.tool_type} FileFormat Action: {fmt}"
            )
        fields = []
        for binding in bindings:
            path = binding["path"]
            value = emit_action_code(binding["expression"], names, self.linker)
            if binding["kind"] == "file_format":
                fields.append(f"'_bound_format': {value}")
            elif binding["kind"] == "file":
                if path[0] in {"output_file", "file_name"}:
                    fields.append(f"'path': str({value})")
                    continue
                from alteryx2python.file_capabilities import split_table_reference

                suffix = PureWindowsPath(split_table_reference(cfg["file"])[0]).suffix.lower()
                fields.append(f"'_bound_file': {value}")
                if not dynamic_format:
                    fields.append(f"'expected_suffix': {suffix!r}")
                if input_side and fmt == "excel" and not dynamic_format:
                    from alteryx2python.tools.dbfileinput import excel_selection_options

                    selection = self.linker.function(excel_selection_options)
                    options = {
                        "skiprows": entry.get("skip_rows", 0),
                        "nrows": entry.get("max_rows"),
                        "header": 0 if entry.get("has_header", True) else None,
                    }
                    split_reference = self.linker.function(split_table_reference)
                    fields.append(
                        f"'_input_selection': {selection}({split_reference}({value}, '25')[2], {options!r}) "
                        f"if {split_reference}({value}, '25')[1] else None"
                    )
            elif binding["kind"] == "option":
                if path[0] in {"subject", "modify_method", "modify_filename_field", "blob_field"}:
                    name = "filename_field" if path[0] == "modify_filename_field" else path[0]
                    fields.append(f"{name!r}: str({value})")
                    continue
                option = path[1]
                boolean = f"str({value}).strip().casefold() in ('true', '1')"
                if path[0] == "file_attributes" and option in {"RecordLimit", "MaxRecords"}:
                    field = "action_max_rows" if dynamic_format and input_side else "max_rows"
                    fields.append(f"{field!r}: int({value}) if {value} else None")
                elif option == "SuppressBlankFile" and not input_side:
                    fields.append(f"'suppress_blank_file': {boolean}")
                elif option == "PreserveFormat" and (fmt == "excel" or dynamic_format) and not input_side:
                    field = "_action_preserve_format" if dynamic_format else "preserve_format"
                    fields.append(f"{field!r}: {boolean}")
                elif option in {"HeaderRow", "FirstRowData"}:
                    fields.append(
                        f"'has_header': {'not (' + boolean + ')' if option == 'FirstRowData' else boolean}"
                    )
                elif option == "ImportLine" and input_side:
                    field = "action_skip_rows" if dynamic_format else "skip_rows"
                    fields.append(f"{field!r}: max(int({value} or 1) - 1, 0)")
                elif option == "Delimeter" and (fmt == "csv" or dynamic_format):
                    field = "_action_delimiter" if dynamic_format else "delimiter"
                    fields.append(
                        f"{field!r}: '\\t' if {value} == r'\\t' else "
                        f"('' if {value} == r'\\0' else ({value} or ','))"
                    )
                elif option == "OutputOption" and dynamic_format and not input_side:
                    fields.append(f"'_action_output_option': {value}")
                elif option == "OutputOption" and fmt == "excel" and not input_side:
                    fields.append(f"'_action_output_option': {value}")
                elif option == "ForceQuotes" and (fmt == "csv" or dynamic_format) and not input_side:
                    field = "_action_quote_mode" if dynamic_format else "quote_mode"
                    fields.append(f"{field!r}: str({value}).strip().casefold()")
                else:
                    raise UnsupportedLowering(
                        f"Unsupported dynamic {node.tool_type} option at {binding['native_destination']}"
                    )
        return "{" + ", ".join(fields) + "}" if fields else "None"

    def _link_operations(self) -> dict[str, str]:
        from alteryx2python.file_capabilities import split_table_reference
        from alteryx2python.tools.delivery import run_checked_command
        from alteryx2python.tools.dynamicinput import dynamic_source_reference, read_file_list

        helpers = {}
        if any(key.startswith("dynamic_input_") for key in self.config_spec.operations):
            helpers["dynamic"] = self.linker.function(read_file_list)
            helpers["split_table_reference"] = self.linker.function(split_table_reference)
            helpers["dynamic_reference"] = self.linker.function(dynamic_source_reference)
        if any(key.startswith("directory_") for key in self.config_spec.operations):
            from alteryx2python.generator.native_directory import directory_frame

            helpers["directory"] = self.linker.function(directory_frame)
        if any(key.startswith("blob_input_") for key in self.config_spec.operations):
            from alteryx2python.generator.native_io import target_read_blob_rows
            from alteryx2python.tools.blobinput import blob_input_options

            helpers["blob_input"] = self.linker.function(target_read_blob_rows)
            if any("blob_config" in entry for entry in self.config_spec.operations.values()):
                helpers["blob_input_options"] = self.linker.function(blob_input_options)
        if self.needs_commands or any(key.startswith("command_") for key in self.config_spec.operations):
            self.needs_commands = True
            helpers["command"] = self.linker.function(run_checked_command)
        if self.needs_file_exists:
            from alteryx2python.expressions.functions import _file_exists

            helpers["file_exists"] = self.linker.function(_file_exists)
        if "dynamic" in helpers or "file_exists" in helpers:
            from alteryx2python.tools.table_files import completed_file

            helpers["completed_file"] = self.linker.function(completed_file)
        if "directory" in helpers or "file_exists" in helpers:
            from alteryx2python.tools.table_files import mounted_input_path

            helpers["mounted_input_path"] = self.linker.function(mounted_input_path)
        return helpers

    def _detour_guards(self, param_names):
        from alteryx2python.runtime.scheduling import detour_exclusions

        names = {name: f"params[{py!r}]" for name, py in param_names.items()}
        routes = {}
        for node in self.workflow.nodes:
            if binding := node.metadata.get("detour_binding"):
                routes[node.node_id] = emit_action_code(binding["expression"], names, self.linker)
            elif parameter := node.metadata.get("detour_parameter"):
                routes[node.node_id] = names[parameter]
        self.detour_anchors = {(node, anchor) for node in routes for anchor in ("Left", "Right")}
        guards = {}
        for node_id, parameter in routes.items():
            for right in (False, True):
                nodes = [
                    replace(node, config={"detour_right": right}) if node.node_id == node_id else node
                    for node in self.workflow.nodes
                ]
                _, skipped = detour_exclusions(
                    nodes, self.workflow.edges, dynamic_detours=routes.keys() - {node_id}
                )
                check = f"({parameter})"
                for target in skipped:
                    guards.setdefault(target, []).append(f"not {check}" if right else check)
        return guards

    def _build_guards(
        self,
        node: NodeIR,
        by_id: dict[str, NodeIR],
        var_by_anchor: dict[tuple[str, str], str],
        param_names: dict[str, str],
        container_guards_fn,
    ) -> list[str]:
        guards = container_guards_fn(
            node, by_id, self.workflow.edges, dynamic_containers=self.dynamic_containers
        )
        if None in guards:
            return ["False"]
        conds = []
        for guard in guards:
            if guard not in var_by_anchor:
                source, anchor = guard
                raise UnsupportedLowering(
                    f"Control input {source}/{anchor} for node #{node.node_id} is unavailable"
                )
            conds.append(f"not {var_by_anchor[guard]}.empty")
        parent = node.config.get("container_id")
        names = {name: f"params[{py!r}]" for name, py in param_names.items()}
        while parent:
            for binding in self.action_bindings.get(parent, ()):
                if binding["kind"] == "disabled":
                    test = emit_action_code(binding["expression"], names, self.linker)
                    conds.append(f"not ({test})")
            parent = by_id[parent].config.get("container_id")
        return [*conds, *self.detour_guards.get(node.node_id, ())]
