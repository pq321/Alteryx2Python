"""Compile optimized WorkflowIR into standalone Python packages."""

from __future__ import annotations

import ast
import hashlib
import json
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from alteryx2python.generator.binding_lowering import BindingSourceLinker
from alteryx2python.generator.business_layout import TARGETS
from alteryx2python.generator.config_extractor import ConfigSpec, extract_config, secret_parameter
from alteryx2python.generator.ir_optimizer import OptimizationResult, optimize_workflow_ir
from alteryx2python.generator.macro_emitter import (
    _render_reusable_macro_module,
    _render_loop_macro_module,
    _append_macro_bindings,
    _macro_call_sites,
)
from alteryx2python.generator.package_docs import package_docs
from alteryx2python.generator.package_templates import (
    render_audit_utils_py,
    render_cli_py,
    render_init_py,
    render_io_adapters,
    render_io_utils_py,
    render_main_py,
    render_settings_py,
)
from alteryx2python.generator.parameters import (
    bind_target_inputs,
    prepare_parameters,
    validate_target_options,
)
from alteryx2python.generator.pipeline_emitter import SCOPE_SOURCE, _SubgraphEmitter
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.ir.models import WorkflowIR

PACKAGE_TEMPLATE_VERSION = "native-package/4.2.0"


def _isolate_untranslated_expressions(workflow, bound):
    """Keep an untranslatable expression out of adjacent Formula/Select optimizations."""
    from alteryx2python.expressions.errors import UnsupportedExpressionError
    from alteryx2python.expressions.parser import parse_expression
    from alteryx2python.ir.canonical import _expressions

    for node in workflow.nodes:
        try:
            for path, text in _expressions(node.tool_type, node.normalized_config):
                if (node.node_id, path) not in bound:
                    parse_expression(text)
        except UnsupportedExpressionError as exc:
            node.metadata = {**node.metadata, "manual_tool": node.tool_type, "manual_reason": str(exc)}
            node.tool_type = "ManualTransform"


def _clear_secret_defaults(workflow: WorkflowIR) -> None:
    """Remove saved parameter defaults from the source copy shipped in workflow.ir.json."""
    if not workflow.source_xml:
        return
    root = ET.fromstring(workflow.source_xml)
    changed = False
    for group in root.findall("./Properties/RuntimeProperties/Questions") + root.findall("Questions"):
        for item in group.iter():
            name = item.findtext("Name") or item.get("Name", "")
            description = item.findtext("Description") or item.get("Description", "")
            if not secret_parameter(name, description):
                continue
            for key in ("Default", "DefaultValue"):
                if key in item.attrib:
                    item.set(key, "")
                    changed = True
                default = item.find(key)
                if default is not None:
                    default.clear()
                    changed = True
    for item in root.findall("./Properties/Constants/Constant"):
        value = item.find("Value")
        if value is not None and secret_parameter(item.findtext("Name", "")):
            value.clear()
            changed = True
    if changed:
        workflow.source_xml = ET.tostring(root, encoding="unicode")


@dataclass
class PackageArtifact:
    """Self-contained generated Python package files and sidecar metadata."""

    files: dict[str, str]
    manifest: dict[str, Any]
    workflow: WorkflowIR
    config_spec: ConfigSpec
    entrypoint: str = "pipeline.py"

    @property
    def source(self) -> str:
        return self.files[self.entrypoint]

    @property
    def config_toml(self) -> str:
        return self.files["config.toml"]

    def delivery_files(self) -> dict[str, str]:
        """Use the same finalized sidecars for filesystem and in-memory exports."""
        return {
            **self.files,
            "manifest.json": json.dumps(self.manifest, indent=2, ensure_ascii=False) + "\n",
            "workflow.ir.json": json.dumps(asdict(self.workflow), indent=2, ensure_ascii=False) + "\n",
        }

    def write(self, destination: str | Path) -> list[Path]:
        dest = Path(destination)
        if dest.exists() and any(dest.iterdir() if dest.is_dir() else [dest]):
            raise FileExistsError(f"Use a fresh destination; target already exists: {dest}")
        dest.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for rel_posix, content in sorted(self.delivery_files().items()):
            target = dest / Path(rel_posix)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="")
            written.append(target)
        return written


def _complete_source_map(original, opt, mappings):
    """Account for removed tools without inventing a location in the delivered Python."""
    source = {node.node_id: node for node in original.nodes}
    emitted = {item["node_id"]: item for item in mappings}
    for item in mappings:
        item["original"] = item["node_id"] in source
        status = opt.provenance.get(item["node_id"], {}).get("status", "retained")
        item["status"] = status if item.get("stage_boundary", True) else "fused"
    for key in dict.fromkeys([*source, *opt.provenance]):
        if key in emitted:
            continue
        info = opt.provenance.get(key, {"status": "eliminated", "reason": "configuration_only"})
        target = emitted.get(info.get("target_node_id"), {})
        node = source.get(key)
        entry = {
            "node_id": key, "source_tool_id": node.source_tool_id if node else key,
            "tool_type": node.tool_type if node else info["reason"],
            "original": key in source, "status": info["status"], "optimization": info,
            "outputs": [], "variables": {},
        }
        if not target and entry["status"] == "retained":
            entry["status"] = "configuration_only"
        for field in ("function", "file", "line", "stage", "call_file", "call_line"):
            if field in target:
                entry[field] = target[field]
        mappings.append(entry)


class ModularPackageGenerator:
    """Compile WorkflowIR into an adaptive, config-decoupled native Python package."""

    def generate(
        self,
        workflow: WorkflowIR,
        *,
        answers: dict[str, Any] | None = None,
        constants: dict[str, Any] | None = None,
        parameter_mode: str = "dynamic",
        delivery_profile: str | None = None,
        log_event_ids: tuple[str, ...] | list[str] = (),
        input_bindings: dict[str, str] | None = None,
        runtime_facts: dict[str, Any] | None = None,
        portable_staged_inputs: bool = False,
        optimization_level: int = 2,
        semantics: str = "strict",
        target: str = "local",
        setup_notes: tuple[str, ...] = (),
        editable: bool = False,
    ) -> PackageArtifact:
        log_event_ids = tuple(log_event_ids)
        original = deepcopy(workflow)

        validate_target_options(optimization_level, semantics)
        if target not in TARGETS:
            raise ValueError(f"Unknown package target: {target}")
        if parameter_mode != "dynamic":
            raise UnsupportedLowering("Phase 2 packages require dynamic parameter bindings")
        if workflow.metadata.get("configuration_applied"):
            raise UnsupportedLowering("Phase 2 requires workflow IR before app answers are applied")
        if workflow.source_xml and any(node.tool_type == "ControlContainer" for node in workflow.nodes):
            from alteryx2python.runtime.executor import workflow_uses_amp

            properties = ET.fromstring(workflow.source_xml).find("Properties")
            if (
                properties is not None
                and (
                    properties.find("RunWithE2") is not None
                    or properties.find("RuntimeProperties/EnableEngine2") is not None
                )
                and not workflow_uses_amp(workflow.source_xml)
            ):
                raise UnsupportedLowering("Control Containers require AMP")
        for node in workflow.nodes:
            cfg = node.normalized_config
            if node.tool_type == "DynamicInput" and str(cfg.get("read_list_field", "")).startswith(
                "__a2p_path_"
            ):
                raise UnsupportedLowering(
                    f"DynamicInput #{node.node_id} uses a replay-only path field. Compile the original workflow."
                )
        prepared, param_exprs, param_specs = prepare_parameters(
            workflow, answers, constants, bind_for_package=True
        )
        if portable_staged_inputs:
            from alteryx2python.input_bindings import portable_staging_bindings

            parameterized = {
                item["node_id"]
                for item in prepared.metadata.get("parameter_bindings", [])
                if item["kind"] == "file"
            }
            portable = {
                node: value
                for node, value in portable_staging_bindings(prepared).items()
                if node not in parameterized
            }
            input_bindings = {**portable, **(input_bindings or {})}
        if input_bindings:
            bind_target_inputs(prepared, input_bindings)

        if editable:
            _isolate_untranslated_expressions(prepared, param_exprs)
        opt = optimize_workflow_ir(
            prepared,
            parameters=param_specs,
            parameter_bindings=prepared.metadata.get("parameter_bindings", []),
            parameter_expressions=param_exprs,
            preserve_anchors=optimization_level == 0,
        )

        return self._emit_package(
            original,
            opt,
            delivery_profile=delivery_profile,
            log_event_ids=log_event_ids,
            runtime_facts=runtime_facts,
            debug_trace=optimization_level == 0,
            setup_notes=setup_notes,
            editable=editable,
            target=target,
            semantics=semantics,
        )

    def _emit_package(
        self,
        original: WorkflowIR,
        opt: OptimizationResult,
        *,
        delivery_profile: str | None,
        log_event_ids: tuple[str, ...],
        runtime_facts: dict[str, Any] | None = None,
        debug_trace: bool = False,
        semantics: str = "strict",
        target: str = "local",
        setup_notes: tuple[str, ...] = (),
        editable: bool = False,
    ) -> PackageArtifact:
        config_spec = extract_config(
            opt, original_workflow=original, delivery_profile=delivery_profile, log_event_ids=log_event_ids
        )

        macro_specs = {**opt.reusable_macros, **opt.loop_macros}
        macro_configs = {
            key: extract_config(
                OptimizationResult(
                    workflow=spec.workflow,
                    parameters=spec.parameters,
                    parameter_bindings=spec.workflow.metadata.get("parameter_bindings", []),
                ),
                delivery_profile=delivery_profile,
            )
            for key, spec in macro_specs.items()
        }
        macro_labels = _append_macro_bindings(opt, config_spec, macro_configs)
        for entry in config_spec.inputs.values():
            if entry.get("format") == "excel" and not entry.get("generated_from_output"):
                entry["allow_single_sheet_fallback"] = semantics == "modern"

        from alteryx2python.runtime.executor import workflow_uses_amp

        amp_engine = workflow_uses_amp(original.source_xml) if original.source_xml else None
        helper_linker = BindingSourceLinker()
        emitter = _SubgraphEmitter(
            opt,
            config_spec,
            delivery_profile=delivery_profile,
            helper_linker=helper_linker,
            amp_engine=amp_engine,
            debug_trace=debug_trace,
            target=target,
            semantics=semantics,
            macro_configs=macro_configs,
            editable=editable,
        )
        formats = {entry.get("format", "") for entry in config_spec.outputs.values()}
        emitter.needs_render_html = "render_html" in formats
        emitter.needs_render_xlsx = "render_xlsx" in formats
        emitter.needs_render_pdf = "render_pdf" in formats
        emitter.needs_email = any(fmt.startswith("email_") for fmt in formats)
        pipeline_py, node_mappings = emitter.compile_pipeline()
        for section, labels in macro_labels.items():
            emitter.io_labels[section].update(labels)

        # Emit macro modules ONLY when reusable or loop macros exist
        macro_files: dict[str, str] = {}
        if opt.reusable_macros or opt.loop_macros:
            macro_files["macros/__init__.py"] = '"""Reusable and iterative/batch macro modules."""\n'
            for key in (*sorted(opt.reusable_macros), *sorted(opt.loop_macros)):
                macro = macro_specs[key]
                render = (
                    _render_loop_macro_module if key in opt.loop_macros else _render_reusable_macro_module
                )
                try:
                    macro_files[f"macros/{key}.py"] = render(
                        macro,
                        helper_linker,
                        delivery_profile,
                        amp_engine,
                        opt,
                        macro_configs,
                        semantics=semantics,
                    )
                except UnsupportedLowering as error:
                    error.macro_call_sites = _macro_call_sites(opt, key)
                    raise

        config_toml = config_spec.to_toml()
        files: dict[str, str] = {
            "__init__.py": render_init_py(),
            "__main__.py": render_main_py(),
            "config.toml": config_toml,
            "audit_utils.py": render_audit_utils_py(),
            "audit.json": json.dumps({"stages": emitter.stage_audit, "labels": emitter.io_labels},
                                     ensure_ascii=False, indent=2) + "\n",
            "pipeline.py": pipeline_py,
            **emitter.component_files,
            "canonical.ir.json": json.dumps(emitter.canonical_plan.to_dict(), indent=2, ensure_ascii=False)
            + "\n",
            "runner.py": emitter.runner_source,
            "cli.py": render_cli_py(config_spec),
            "settings.py": render_settings_py(config_spec),
            "io_utils.py": render_io_utils_py(
                config_spec,
                needs_excel_in=emitter.needs_excel_in,
                needs_excel_out=emitter.needs_excel_out,
                excel_actions=any(
                    binding["kind"] == "option" and binding["path"][-1] == "OutputOption"
                    for graph in (opt.workflow, *(macro.workflow for macro in macro_specs.values()))
                    for binding in graph.metadata.get("action_bindings", ())
                ),
                needs_render_html=emitter.needs_render_html,
                needs_render_xlsx=emitter.needs_render_xlsx,
                needs_render_pdf=emitter.needs_render_pdf,
                needs_email=emitter.needs_email,
                needs_commands=emitter.needs_commands,
                needs_events=bool(config_spec.events),
                mounted=target != "local",
                shared_helpers=helper_linker,
            ),
        }
        if emitter.uses_scope:
            files["bindings.py"] = SCOPE_SOURCE
        files.update(render_io_adapters(target))

        if helper_linker.definitions:
            imported = {
                alias.name
                for path, source in {**files, **macro_files}.items() if path.endswith(".py") and "helpers import" in source
                for stmt in ast.walk(ast.parse(source)) if isinstance(stmt, ast.ImportFrom) and stmt.module == "helpers"
                for alias in stmt.names
            }
            helper_linker.retain_dependencies(imported)
        if helper_linker.definitions:
            files["helpers.py"] = (
                '"""Specialized pure helper routines."""\n\n' + helper_linker.render() + "\n"
            )

        if any(entry.get("format") == "yxdb" for entry in config_spec.inputs.values()) or any(
            key.startswith("dynamic_input_") and entry.get("expected_suffix") == ".yxdb"
            for key, entry in config_spec.operations.items()
        ):
            from alteryx2python import yxdb_amp

            decoder = Path(yxdb_amp.__file__).read_text(encoding="utf-8")
            _, _, implementation = decoder.split('"""', 2)
            files["_yxdb_amp.py"] = '"""Decode AMP YXDB data."""\n' + implementation

        files.update(macro_files)
        files.update(config_spec.reference_files)
        if emitter.manual_steps:
            files["manual_steps.py"] = emitter.manual_source()
            setup_notes = (*setup_notes, "Complete the marked functions in manual_steps.py before running.",
                           *(f"{item['function']} — {item['tool']} #{item['node_id']}: {item['reason']}"
                             for item in emitter.manual_steps))

        # Safety gate: zero project imports or graph/expression interpreters in any generated .py file!
        forbidden_tokens = (
            "run_workflow_graph",
            "WorkflowContext",
            "NODE_DATA",
            "EDGE_DATA",
            "evaluate_expression",
            "parse_expression",
        )
        trees = {}
        for rel_path, content in files.items():
            if not rel_path.endswith(".py"):
                continue
            try:
                parsed = ast.parse(content, filename=rel_path)
            except SyntaxError as err:
                source_line = err.text.rstrip("\r\n") if err.text else ""
                message = f"{rel_path}, line {err.lineno}: {err.msg}"
                if source_line:
                    message += f"\n{source_line}"
                raise SyntaxError(message, (rel_path, err.lineno, err.offset, err.text)) from err
            trees[rel_path] = parsed
            for item in ast.walk(parsed):
                mods = (
                    [item.module or ""]
                    if isinstance(item, ast.ImportFrom)
                    else ([alias.name for alias in item.names] if isinstance(item, ast.Import) else [])
                )
                if any(m.startswith(("alteryx2python", "alteryx_runtime")) for m in mods):
                    raise UnsupportedLowering(f"Project dependency leaked into generated file {rel_path}")
            if any(tok in content for tok in forbidden_tokens):
                raise UnsupportedLowering(f"Runtime interpreter leaked into generated file {rel_path}")

        _complete_source_map(original, opt, node_mappings)
        files.update(package_docs(original, config_spec, files, trees, node_mappings, extra_notes=setup_notes))

        from alteryx2python.runtime.app_config import FILE_QUESTIONS

        file_hashes = {k: hashlib.sha256(v.encode("utf-8")).hexdigest() for k, v in sorted(files.items())}
        manifest: dict[str, Any] = {
            "format_version": 3,
            "target": target,
            "code_layout": "traceable" if debug_trace else "business",
            "template_version": PACKAGE_TEMPLATE_VERSION,
            "artifact_kind": "package",
            "entrypoint": "pipeline.py",
            "cli_entrypoint": "cli.py",
            "config_file": "config.toml",
            "components": sorted(emitter.component_files),
            "manual_steps": emitter.manual_steps,
            "maintenance_report": "reports/maintainability.json",
            "workflow_id": original.workflow_id,
            "source_sha256": original.source_hash,
            "generated_sha256": file_hashes["pipeline.py"],
            "file_sha256": file_hashes,
            "delivery_profile": delivery_profile,
            "config_schema": config_spec.to_dict(),
            "terminal_keys": emitter.terminal_keys,
            "clock_parameter": config_spec.python_param_names.get("__as_of__"),
            "file_parameters": sorted(
                key for key, meta in config_spec.parameter_meta.items() if meta.get("kind") in FILE_QUESTIONS
            ),
            "parameter_mode": "dynamic",
            "semantics": semantics,
            "optimization_level": 0 if debug_trace else 2,
            "runtime_facts_used": bool(runtime_facts),
            "optimization_provenance": opt.provenance,
            "native_equivalence": "unverified",
            "python_differential": "unverified",
            "nodes": sorted(node_mappings, key=lambda x: str(x["node_id"])),
        }
        _clear_secret_defaults(original)
        return PackageArtifact(files=files, manifest=manifest, workflow=original, config_spec=config_spec)
