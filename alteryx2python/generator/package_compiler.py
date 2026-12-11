"""Compile optimized WorkflowIR into a config-decoupled, idiomatic Python package."""

from __future__ import annotations

import ast
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
import hashlib
import inspect
import json
import keyword
from pathlib import Path
from pprint import pformat
import re
import textwrap
import unicodedata
from typing import Any
from xml.etree import ElementTree as ET

import pandas as pd

from alteryx2python.expressions.ast import FieldReference
from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.expressions.functions import to_string_series
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.generator.action_bindings import BindingExpression, emit_binding_expression
from alteryx2python.generator.config_extractor import ConfigSpec, extract_config
from alteryx2python.generator.ir_optimizer import (
    LoopMacroSpec,
    MacroSubgraphSpec,
    OptimizationResult,
    optimize_workflow_ir,
)
from alteryx2python.generator.package_templates import (
    render_audit_utils_py,
    render_cli_py,
    render_init_py,
    render_io_adapters,
    render_io_utils_py,
    render_main_py,
    render_runner_py,
)
from alteryx2python.generator.parameters import ParameterExpression, prepare_parameters
from alteryx2python.generator.source_linker import (
    RemoveTracing,
    SourceLinker,
    UnsupportedLowering,
    simplify_template,
    strip_annotations,
)
from alteryx2python.generator.vectorized_lowering import LoweredExpr, _ensure_bool_mask, expression_literal, try_lower_vectorized
from alteryx2python.expressions.fields import field_value as resolve_record_field
from alteryx2python.ir.models import NodeIR, WorkflowIR
from alteryx2python.tools.field_contracts import INTEGER_BYTES, STRING_TYPES, field_contract


PACKAGE_TEMPLATE_VERSION = "native-package/3.0.0"

IO_BOUNDARY_TOOLS = frozenset({
    "DbFileInput",
    "TextInput",
    "DbFileOutput",
    "PortfolioComposerRender",
    "Email",
})


class BindingSourceLinker(SourceLinker):
    """Link the audited, pure Wave 1 boundary functions omitted by the legacy linker."""

    _EXTRA_HELPERS = {
        "alteryx2python.app_bindings": {
            "apply_macro_input_field_map", "parse_action_field_list", "parse_text_action_rows", "select_field_states", "_field_list",
        },
        "alteryx2python.generator.action_bindings": {
            "apply_select_field_states", "build_action_field_list", "serialize_action_list", "validate_action",
        },
    }

    def function(self, function, bindings=None):
        if bindings or function.__name__ not in self._EXTRA_HELPERS.get(function.__module__, ()):
            return super().function(function, bindings)
        name = f"_{function.__module__.rsplit('.', 1)[-1]}_{function.__name__.lstrip('_')}"
        if name not in self.definitions:
            source = textwrap.dedent(inspect.getsource(function))
            tree = strip_annotations(ast.parse(source).body[0])
            tree.name = name
            linked = self.bind_globals(tree, function.__globals__)
            self.definitions[name] = ast.unparse(ast.fix_missing_locations(linked))
            self.digests[name] = hashlib.sha256(source.encode()).hexdigest()
        return name


def emit_action_code(expression, names, linker):
    """Link the Wave 1 expression's named helpers into a standalone artifact."""
    helpers = {}
    references = {name: f"_action_value_{index}" for index, name in enumerate(names)}
    code = emit_binding_expression(expression, references, required_helpers=helpers)
    values = {references[name]: value for name, value in names.items()}
    aliases = {name: linker.function(function) for name, function in helpers.items()}

    class ResolveBindingNames(ast.NodeTransformer):
        def visit_Name(self, node):
            if node.id in values:
                return ast.copy_location(ast.parse(values[node.id], mode="eval").body, node)
            if node.id in aliases:
                return ast.copy_location(ast.Name(aliases[node.id], node.ctx), node)
            return node

    return ast.unparse(ResolveBindingNames().visit(ast.parse(code, mode="eval")))


def action_configuration(config, root, bindings, names, linker):
    """Emit a single normalized config value with ordered native slot updates."""
    from alteryx2python.generator.source_linker import UnsupportedLowering

    edits = {tuple(binding["path"][1:]): binding["expression"] for binding in bindings
             if binding["path"][0] == root}

    def render(value, path):
        if path in edits:
            return emit_action_code(edits[path], names, linker)
        children = [candidate[len(path)] for candidate in edits
                    if len(candidate) > len(path) and candidate[:len(path)] == path]
        if not children:
            return repr(value)
        if isinstance(value, list):
            return "[" + ", ".join(render(item, (*path, index)) for index, item in enumerate(value)) + "]"
        if isinstance(value, dict) or value is None:
            value = value or {}
            return "{" + ", ".join(f"{key!r}: {render(value.get(key), (*path, key))}"
                                   for key in dict.fromkeys((*value, *children))) + "}"
        raise UnsupportedLowering(f"Cannot bind Action configuration at {(root, *path)!r}")

    return render(config.get(root), ())


def lower_action_tabular(compiler, kind, cfg, frame, bindings, names, *, sort_groups=True, outputs=None):
    """Use the same tabular kernels for runtime-built and statically lowered lists."""
    roots = {binding["path"][0] for binding in bindings}
    linker = compiler.linker

    def bound(root):
        return action_configuration(cfg, root, bindings, names, linker)

    if kind == "Select" and "select_fields" in roots:
        from alteryx2python.tools.select import _expected_output_columns, project_select

        kernel = linker.function(project_select)
        expected = _expected_output_columns(cfg.get("expected_output_schema"))
        return [f"fields = {bound('select_fields')}",
                f"return {kernel}({frame}, fields, order_changed={cfg.get('order_changed')!r}, "
                f"saved_columns={expected!r}, semantics={getattr(compiler, 'semantics', 'strict')!r})"]
    if kind == "Summarize" and "summarize_fields" in roots:
        from alteryx2python.tools.summarize import summarize_frame

        kernel = linker.function(summarize_frame)
        return [f"fields = {bound('summarize_fields')}",
                f"return {kernel}({frame}, fields, {sort_groups!r})"]
    if kind == "Sort" and roots & {"sort_fields", "sort_locale"}:
        from alteryx2python.tools.sort import _is_ascending, sort_frame, sort_locale_name

        kernel, ascending, locale = map(linker.function, (sort_frame, _is_ascending, sort_locale_name))
        return [f"fields = {bound('sort_fields')}",
                f"return {kernel}({frame}, [field['field'] for field in fields], "
                f"[{ascending}(field.get('order', 'Ascending')) for field in fields], {locale}({bound('sort_locale')}))"]
    from alteryx2python.generator.native_tabular import lower_bound_tabular

    return lower_bound_tabular(compiler, kind, cfg, frame, roots, bound, outputs)


def lower_action_sqlite(cfg, bindings, names, linker):
    from alteryx2python.generator.native_io import lower_sqlite_input

    query = next((item for item in bindings if item["path"] in (["query"], ["Query"])), None)
    if query is None:
        return lower_sqlite_input(cfg, linker)
    code = action_configuration(cfg, query["path"][0], bindings, names, linker)
    return [f"bound_query = {code}", *lower_sqlite_input({**cfg, "_query_parameter": "bound_query"}, linker)]


def python_anchor_aliases(outputs, connected, node_id):
    from alteryx2python.generator.python_tool import canonical_python_output_port, matching_python_output_anchors

    matching = matching_python_output_anchors(outputs, connected)
    if missing := set(connected) - matching.keys():
        raise UnsupportedLowering(f"Python Tool #{node_id} does not write outputs: {', '.join(sorted(missing))}")
    by_port = {canonical_python_output_port(anchor): anchor for anchor in outputs}
    return {alias: by_port[port] for alias, port in matching.items() if alias != by_port[port]}


# Emitted only when a package needs per-invocation bindings. The callbacks are
# owned by the root runner: all scopes share its adapter, audit and email queue.
_SCOPE_SOURCE = """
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

    def read_table(self, section, key, label, binding=None):
        return self.read(section, self.key(key), label, binding)

    def write_table(self, frame, key, label, binding=None):
        if not self.probe and self.write is not None:
            return self.write(frame, self.key(key), label, binding)

    def run_operation(self, key, *args, **kwargs):
        if self.probe and key.startswith("command_"):
            raise ValueError("A batch schema probe cannot run a command")
        return self.bound_operations[self.key(key, operation=True)](*args, **kwargs)
"""


def _scoped_binding_key(path, local, *, operation=False):
    prefix = "macro_" + "__".join(path) + "__"
    if operation:
        kind = next(kind for kind in ("dynamic_input_", "blob_input_", "directory_", "command_")
                    if local.startswith(kind))
        return kind + prefix + local.removeprefix(kind)
    return prefix + local


def _macro_scope_setup(spec, config):
    if spec.effect_summary.has_effects or config.inputs or config.operations or config.outputs:
        return ["    if _macro_scope is None:",
                '        raise ValueError("This macro requires a workflow I/O scope")']
    return ["    if _macro_scope is None:", "        from ..pipeline import _BindingScope",
            "        _macro_scope = _BindingScope(None, None, {})"]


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
                yield {"macro_call_path": list(site), "macro_chain": list(local_chain),
                       "source": specs[key].workflow.source_file}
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
                    scoped = _scoped_binding_key(path, by_key.get(key, key), operation=section == "operations")
                    bound = deepcopy(entry)
                    if producer := bound.get("generated_from_output"):
                        bound["generated_from_output"] = _scoped_binding_key(path, sinks[producer])
                    # The child supplies resolved overrides using its own parameters.
                    for name in ("parameter", "parameter_required", "parameter_prefix", "parameter_suffix"):
                        bound.pop(name, None)
                    getattr(config, section)[scoped] = bound
        for section, ids, records in (("inputs", local.input_key_by_node, reads),
                                       ("outputs", local.output_key_by_node, writes)):
            for node_id, key in ids.items():
                cfg = by_id[node_id].config.get("normalized", by_id[node_id].config)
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
            before = (*write_path, write_node)[:common + 1]
            after = (*read_path, read_node)[:common + 1]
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


def _extend_scoped_runner(source, *, native_email):
    """Add scoped dispatch at the existing runner's adapter/transform boundary."""
    old = '    audit.start_pipeline(parameters=parameters)'
    if source.count(old) != 1:
        raise ValueError("Generated runner is missing its scoped I/O insertion point")
    scope_setup = textwrap.dedent("""
        def scoped_config(section, key, binding):
            entry = dict(config[section][key])
            if entry.pop("action_file_format", None) is not None:
                if __package__:
                    from .io_utils import apply_table_binding
                else:
                    from io_utils import apply_table_binding

                fallback = entry["path"]
                if selector := entry.pop("action_selector", None):
                    fallback += "|||" + selector
                reference = binding.get("_bound_file") or fallback
                entry = apply_table_binding(
                    entry, reference, binding["_bound_format"], binding, input_side=section == "inputs",
                )
            else:
                entry.update(binding)
            active = {**config, "runtime": runtime, section: {**config[section], key: entry}}
            if path := entry.pop("_bound_file", None):
                entry.update(path=path, parameter="_bound_file")
                entry.pop("parameter_prefix", None)
                entry.pop("parameter_suffix", None)
                entry.pop("logical_path", None)
                entry.pop("logical_parameter_default", None)
                entry.pop("mounted_parameter_default", None)
                entry.pop("generated_from_output", None)
                entry.pop("external_path", None)
                active["parameters"] = {**parameters, "_bound_file": path}
            if selection := entry.pop("_input_selection", None):
                for name in ("sheet_name", "defined_name", "usecols", "sheet_list"):
                    entry.pop(name, None)
                entry.update({key: value for key, value in selection.items() if value is not None})
                entry["skip_rows"] = selection["skiprows"]
                entry["max_rows"] = selection.get("nrows")
            return active

        def scoped_adapter(section, key, binding):
            active = scoped_config(section, key, binding)
            if isinstance(adapter, LocalFilesystemAdapter):
                return adapter, {"config_override": active}
            if isinstance(adapter, (FabricOneLakeAdapter, DatabricksAdapter)):
                from copy import copy

                view = copy(adapter)
                view.config = active
                return view, {}
            if hasattr(adapter, "with_bindings"):
                return adapter.with_bindings(active), {}
            # Custom adapters that own their own data locations still receive
            # the namespaced key, never a replacement filesystem adapter.
            return adapter, {}

        def read_scoped(section, key, label, binding=None):
            # The shared table reader marks consumption from the actual read path,
            # after these scoped bindings and any mounted path aliases are resolved.
            binding = dict(binding or {})
            if section == "inputs" and not binding:
                predecessors = config["inputs"][key].get("macro_output_predecessors", ())
                if predecessors:
                    for written, path in reversed(list(written_outputs.items())):
                        if written in predecessors and path is not None:
                            from pathlib import PureWindowsPath

                            expected = PureWindowsPath(config["inputs"][key]["path"]).name.casefold()
                            if PureWindowsPath(path).name.casefold() != expected:
                                continue
                            binding["_bound_file"] = str(path)
                            binding["_produced_output"] = True
                            break
            if not binding:
                return adapter.read_table(section, key, label)
            view, options = scoped_adapter(section, key, binding)
            return view.read_table(section, key, label, **options)

        def write_scoped(frame, key, label, binding=None):
            __EMAIL__
            if binding:
                view, options = scoped_adapter("outputs", key, binding)
                path = view.write_table(frame, key, label, **options)
            else:
                path = adapter.write_table(frame, key, label)
            if path is not None:
                # Dict order represents the latest write even when a batch
                # writes the same sink more than once.
                written_outputs.pop(key, None)
                written_outputs[key] = path
            return path

        macro_scope = _BindingScope(read_scoped, write_scoped, bound_operations)
    """).strip()
    email = textwrap.dedent("""
        if config["outputs"][key]["format"].startswith("email_"):
            active = scoped_config("outputs", key, binding or {})
            snapshot = frame.copy()

            def deliver():
                path = write_output_table(snapshot, active, key, audit=audit, tool_label=label,
                                          output_paths=written_outputs)
                if path is not None:
                    written_outputs[key] = path

            queue_email_delivery(email_queue, deliver)
            return None
    """).strip()
    scope_setup = scope_setup.replace("    __EMAIL__\n", textwrap.indent(email, "    ") + "\n" if native_email else "")
    source = source.replace(old, textwrap.indent(scope_setup, "    ") + "\n\n" + old)
    source = source.replace("import _transform\n", "import _BindingScope, _transform\n")
    return source.replace("bound_operations, run_stage=", "bound_operations, macro_scope=macro_scope, run_stage=")


def _normalized_control_anchor(node, spec, arguments):
    config = node.config.get("normalized", node.config)
    return config.get("control_anchor") or ("Control" if "Control" in arguments else spec.control_param or "Control")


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


def _ident(value: str, default: str = "step") -> str:
    normalized = unicodedata.normalize("NFKC", str(value)).lower()
    cleaned = re.sub(r"[\W_]+", "_", normalized).strip("_") or default
    if not cleaned.isidentifier() or keyword.iskeyword(cleaned):
        cleaned = f"{default}_{cleaned}"
    return cleaned if cleaned.isidentifier() else default


def _field_name(value: str) -> str:
    value = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", value)
    return _ident(re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value))


def _stage_docstring(summary: str) -> list[str]:
    clean = " ".join(summary.splitlines()).strip()
    return [repr(f"{clean}.")] if clean else []


def _annotation_name(node: NodeIR) -> str:
    ann = node.metadata.get("annotation", {}).get("Name", "")
    if isinstance(ann, dict):
        ann = ann.get("text", "")
    return str(ann or "").strip()


_GUARANTEED_BOOL_FUNCTIONS = frozenset({
    "ISNULL",
    "ISEMPTY",
    "CONTAINS",
    "STARTSWITH",
    "REGEX_MATCH",
})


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


def _conditional_branch_count(node) -> int:
    from alteryx2python.expressions.ast import ConditionalExpression

    if not isinstance(node, ConditionalExpression):
        return 0
    return 1 + _conditional_branch_count(node.true_value) + _conditional_branch_count(node.false_value)


def _compact_select_field(field: dict[str, Any]) -> str | dict[str, Any]:
    source = field["source"]
    rename = field.get("rename", source)
    dtype = field.get("dtype")
    selected = bool(field.get("selected", True))
    size = field.get("size")
    forced = bool(field.get("forced", False))
    if rename == source and dtype is None and selected and size is None and not forced:
        return source
    compact: dict[str, Any] = {"source": source}
    if rename != source:
        compact["rename"] = rename
    if dtype is not None:
        compact["dtype"] = dtype
    if not selected:
        compact["selected"] = False
    if size is not None:
        compact["size"] = size
    if forced:
        compact["forced"] = True
    return compact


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


def _format_import_statement(stmt: ast.stmt, indent: str = "") -> str:
    if isinstance(stmt, ast.ImportFrom) and len(stmt.names) > 1:
        unparsed = ast.unparse(stmt)
        if len(indent) + len(unparsed) > 88:
            dots = "." * stmt.level
            module = stmt.module or ""
            names = [
                f"{alias.name} as {alias.asname}" if alias.asname else alias.name
                for alias in stmt.names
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

    def write(self, destination: str | Path) -> list[Path]:
        dest = Path(destination)
        if dest.exists() and any(dest.iterdir() if dest.is_dir() else [dest]):
            raise FileExistsError(f"Use a fresh destination; target already exists: {dest}")
        dest.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for rel_posix, content in sorted(self.files.items()):
            target = dest / Path(rel_posix)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="")
            written.append(target)
        manifest_path = dest / "manifest.json"
        ir_path = dest / "workflow.ir.json"
        manifest_path.write_text(json.dumps(self.manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        ir_path.write_text(json.dumps(asdict(self.workflow), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        written.extend([manifest_path, ir_path])
        return written


@dataclass
class _CompiledOp:
    node_id: str
    source_tool_id: str
    tool_type: str
    func_name: str
    input_vars: dict[str, str]  # anchor_name -> pipeline var name
    arg_names: dict[str, str]   # anchor_name -> function parameter name
    output_anchors: tuple[str, ...]
    output_vars: list[str]
    param_kwargs: list[str]     # sorted python parameter names from config["parameters"]
    runtime_kwargs: list[str]
    body_lines: list[str]
    imports: set[str] = field(default_factory=set)
    can_inline_linear: bool = False
    guards: list[str] = field(default_factory=list)
    detour_guarded: bool = False
    audit_label: str = ""
    audit_summary: str = ""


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
        macro_configs: dict[str, ConfigSpec] | None = None,
    ) -> None:
        from alteryx2python.ir.canonical import build_canonical_plan

        self.opt = opt
        self.canonical_plan = build_canonical_plan(opt.workflow, opt.parameter_expressions)
        self.operators = {operator.node_id: operator for operator in self.canonical_plan.operators}
        self.workflow = opt.workflow
        self.action_bindings: dict[str, list[dict[str, Any]]] = {}
        for binding in self.workflow.metadata.get("action_bindings", ()):
            if binding["kind"] != "expression":
                self.action_bindings.setdefault(binding["node_id"], []).append(binding)
        self.dynamic_containers = {
            node.node_id for node in self.workflow.nodes
            if any(binding["kind"] == "disabled" for binding in self.action_bindings.get(node.node_id, ()))
        }
        self.config_spec = config_spec
        self.macro_configs = macro_configs or {}
        self.uses_scope = is_macro or any(
            node.tool_type in {"MacroSubgraphCall", "MacroLoopCall"}
            or (node.tool_type in {"DbFileInput", "DbFileOutput", "BlobOutput", "PortfolioComposerRender", "Email"}
                and self.action_bindings.get(node.node_id))
            for node in self.workflow.nodes
        )
        self.writes_yxdb = any(entry.get("format") == "yxdb" for entry in config_spec.outputs.values())
        self.delivery_profile = delivery_profile
        self.linker = helper_linker if helper_linker is not None else BindingSourceLinker()
        self.is_macro = is_macro
        self.amp_engine = amp_engine
        self.debug_trace = debug_trace
        self.semantics = semantics
        self.trace_anchor_aliases = {node.node_id: node.metadata["trace_anchor_aliases"]
                                     for node in self.workflow.nodes
                                     if debug_trace and node.metadata.get("trace_anchor_aliases")}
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

    def _scalar_expression(self, expr, param_names: dict[str, str], static_consts: dict[str, Any]) -> str:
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
            add_nullable, arithmetic_operand, compare_values, divide, formula_truth, modulo,
        )

        def truth_expr(node) -> str:
            rendered = render(node)
            if _is_guaranteed_bool_expr(node):
                return rendered
            return f"{self.linker.function(formula_truth)}({rendered})"

        def render(node) -> str:
            if isinstance(node, ParameterExpression):
                return param_names.get(node.name, node.name)
            if isinstance(node, LiteralExpression):
                return expression_literal(node.value)
            if isinstance(node, FieldReference):
                clean = node.name.strip("%")
                if clean.startswith(("Question.", "User.", "Engine.")):
                    if clean in param_names:
                        return f"row.get({node.name!r}, {param_names[clean]})"
                    if clean.startswith("Question.") and clean[9:] in param_names:
                        return f"row.get({node.name!r}, {param_names[clean[9:]]})"
                    if clean in static_consts:
                        return f"row.get({node.name!r}, {static_consts[clean]!r})"
                return f"{self.linker.function(resolve_record_field)}(row, {node.name!r})"
            if isinstance(node, ConditionalExpression):
                return f"({render(node.true_value)} if {truth_expr(node.condition)} else {render(node.false_value)})"
            if isinstance(node, UnaryExpression) and node.operator == "!":
                return f"(not {truth_expr(node.operand)})"
            if isinstance(node, UnaryExpression) and node.operator in {"-", "+"}:
                return f"({node.operator}{self.linker.function(arithmetic_operand)}({render(node.operand)}))"
            if isinstance(node, FunctionExpression):
                fn_up = node.name.upper()
                if fn_up == "FILEEXISTS" and len(node.args) == 1:
                    self.expression_needs_file_exists = True
                    return f"operations['file_exists']({render(node.args[0])})"
                fn = FUNCTION_REGISTRY.get(fn_up)
                if fn is None:
                    raise UnsupportedLowering(f"Unknown expression function: {node.name}")
                h_name = self.linker.function(fn)
                if fn_up in {"DATETIMENOW", "DATETIMETODAY", "DATETIMESTART"}:
                    as_of_var = param_names.get("__as_of__", "None")
                    return f"{h_name}({as_of_var} or None)"
                arguments = [render(arg) for arg in node.args]
                if fn_up == "TOSTRING" and node.args and is_predicate(node.args[0]):
                    arguments.append("boolean_sign=-1")
                return f"{h_name}(" + ", ".join(arguments) + ")"
            if isinstance(node, BinaryExpression):
                op = node.operator
                if op in {"AND", "OR"}:
                    clauses = [truth_expr(part) for part in _flatten_logical_chain(node, op)]
                    return "(" + f" {op.lower()} ".join(clauses) + ")"
                left, right = render(node.left), render(node.right)
                if op == "+":
                    return f"{self.linker.function(add_nullable)}({left}, {right})"
                if op == "%":
                    return f"{self.linker.function(modulo)}({left}, {right})"
                if op == "/":
                    return f"{self.linker.function(divide)}({left}, {right})"
                if op in {"-", "*", "^"}:
                    h_op = self.linker.function(arithmetic_operand)
                    l_code = left if isinstance(node.left, LiteralExpression) and node.left.value is not None else f"{h_op}({left})"
                    r_code = right if isinstance(node.right, LiteralExpression) and node.right.value is not None else f"{h_op}({right})"
                    operator = "**" if op == "^" else op
                    return f"({l_code} {operator} {r_code})"
                if op in {"=", "==", "!=", ">", ">=", "<", "<="}:
                    return f"{self.linker.function(compare_values)}({left}, {right}, {op!r})"
            raise UnsupportedLowering(f"Unsupported expression AST: {type(node).__name__}")

        return render(expr)

    def _scalar_conditional_helper(
        self,
        helper_name: str,
        expr,
        scalar_code: str,
        param_names: dict[str, str],
        static_consts: dict[str, Any],
    ) -> list[str] | None:
        """Emit a readable multi-branch if/elif/else helper for complex conditional formulas."""
        from alteryx2python.expressions.ast import (
            BinaryExpression,
            ConditionalExpression,
            FunctionExpression,
            LiteralExpression,
        )
        from alteryx2python.expressions.functions import FUNCTION_REGISTRY
        from alteryx2python.expressions.numeric import formula_truth

        wrapper_fn: tuple[str, list[str], int] | None = None
        target_cond = None
        if isinstance(expr, ConditionalExpression):
            if _conditional_branch_count(expr) >= 2 or len(scalar_code) > 120:
                target_cond = expr
        elif isinstance(expr, FunctionExpression) and len(scalar_code) > 120:
            fn_up = expr.name.upper()
            if fn_up not in {"FILEEXISTS", "DATETIMENOW", "DATETIMETODAY", "DATETIMESTART", "TOSTRING"}:
                cond_indices = [i for i, arg in enumerate(expr.args) if isinstance(arg, ConditionalExpression)]
                if len(cond_indices) == 1 and all(
                    i == cond_indices[0] or isinstance(arg, LiteralExpression)
                    for i, arg in enumerate(expr.args)
                ):
                    fn = FUNCTION_REGISTRY.get(fn_up)
                    if fn is not None:
                        idx = cond_indices[0]
                        target_cond = expr.args[idx]
                        rendered_args = [
                            "value" if i == idx else expression_literal(arg.value)
                            for i, arg in enumerate(expr.args)
                        ]
                        wrapper_fn = (self.linker.function(fn), rendered_args, idx)

        if target_cond is None:
            return None

        def truth_code(cond_node) -> str:
            rendered = self._scalar_expression(cond_node, param_names, static_consts)
            if _is_guaranteed_bool_expr(cond_node):
                return rendered
            return f"{self.linker.function(formula_truth)}({rendered})"

        def emit_cond_header(keyword: str, cond_node, indent: str) -> list[str]:
            if isinstance(cond_node, BinaryExpression) and cond_node.operator in {"AND", "OR"}:
                clauses = [truth_code(part) for part in _flatten_logical_chain(cond_node, cond_node.operator)]
                op_word = cond_node.operator.lower()
                single = f" {op_word} ".join(clauses)
                if len(indent) + len(keyword) + 2 + len(single) <= 104:
                    return [f"{indent}{keyword} {single}:"]
                return [
                    f"{indent}{keyword} (",
                    f"{indent}    {clauses[0]}",
                    *(f"{indent}    {op_word} {clause}" for clause in clauses[1:]),
                    f"{indent}):",
                ]
            return [f"{indent}{keyword} {truth_code(cond_node)}:"]

        def emit_branches(node, indent: str, assign_target: str | None) -> list[str]:
            if not isinstance(node, ConditionalExpression):
                rendered = self._scalar_expression(node, param_names, static_consts)
                if assign_target:
                    return [f"{indent}{assign_target} = {rendered}"]
                return [f"{indent}return {rendered}"]
            out_lines: list[str] = []
            cur = node
            keyword = "if"
            while isinstance(cur, ConditionalExpression):
                out_lines.extend(emit_cond_header(keyword, cur.condition, indent))
                out_lines.extend(emit_branches(cur.true_value, indent + "    ", assign_target))
                cur = cur.false_value
                keyword = "elif"
            out_lines.append(f"{indent}else:")
            out_lines.extend(emit_branches(cur, indent + "    ", assign_target))
            return out_lines

        lines = [f"def {helper_name}(row):"]
        if wrapper_fn is None:
            lines.extend(emit_branches(target_cond, "    ", None))
        else:
            fn_name, rendered_args, _ = wrapper_fn
            lines.extend(emit_branches(target_cond, "    ", "value"))
            lines.append(f"    return {fn_name}({', '.join(rendered_args)})")
        return lines

    def _collect_expr_params(self, expr, param_names: dict[str, str]) -> set[str]:
        from dataclasses import fields as dc_fields, is_dataclass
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
            if isinstance(node, FunctionExpression) and node.name.upper() in {"DATETIMENOW", "DATETIMETODAY", "DATETIMESTART"}:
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

    def _native_cast_expr(
        self,
        series_code: str,
        dtype: str | None,
        size: Any = None,
    ) -> tuple[str, str]:
        """Return (cast_code, kind_tag) using clean native Pandas by default."""
        if not dtype:
            return series_code, "any"

        if dtype in STRING_TYPES:
            from alteryx2python.generator.native_fields import coerce
            if self.semantics == "modern":
                return coerce(self, series_code, dtype, size), "string"
            contract = field_contract(dtype, size)
            code = coerce(self, series_code, dtype, size)
            if contract and contract.get("size"):
                code = f"{code}.str.slice(0, {contract['size']!r})"
            return code, "string"

        if dtype in INTEGER_BYTES or dtype == "int64":
            if dtype in INTEGER_BYTES:
                if self.semantics == "modern":
                    from alteryx2python.generator.native_fields import coerce
                    return coerce(self, series_code, dtype, size), "numeric"
                from alteryx2python.tools.field_contracts import coerce_field

                h_coerce = self.linker.function(coerce_field)
                return f"{h_coerce}({series_code}, {dtype!r}, {size!r})", "numeric"
            target = "UInt8" if dtype == "Byte" else ("Int64" if dtype == "int64" else dtype)
            return f'pd.to_numeric({series_code}, errors="coerce").astype({target!r})', "numeric"

        if dtype in {"Float", "Double", "float64"}:
            from alteryx2python.generator.native_fields import coerce
            return coerce(self, series_code, dtype, size), "numeric"

        if dtype == "FixedDecimal":
            contract = field_contract(dtype, size)
            width = str((contract or {}).get("size") or size or "19.2")
            _, _, scale_str = width.partition(".")
            scale = int(scale_str or "2")
            from alteryx2python.tools.field_contracts import _fixed_decimal

            prec = int(width.partition(".")[0] or "19")
            h_dec = self.linker.function(_fixed_decimal)
            return f"pd.Series([{h_dec}(v, {prec}, {scale}) for v in {series_code}], index={series_code}.index, dtype=object)", "decimal"

        if dtype in {"Bool", "bool"}:
            from alteryx2python.tools.field_contracts import coerce_bool

            helper = self.linker.function(coerce_bool)
            return f"{series_code}.map({helper}).astype('boolean')", "bool"

        if dtype in {"Date", "DateTime", "Time"}:
            from alteryx2python.tools.field_contracts import coerce_temporal

            helper = self.linker.function(coerce_temporal)
            return f'{series_code}.map(lambda value: {helper}(value, {dtype!r})).astype("string")', "string"

        raise UnsupportedLowering(f"Unsupported declared field type: {dtype}")

    def _lower_pure_node(
        self,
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
        in_kinds = dict(self.column_kinds_by_var.get(in_var, {}))
        imps: set[str] = set()
        params_used: set[str] = set()

        bindings = self.action_bindings.get(node.node_id, ())
        dynamic_body = lower_action_tabular(self, kind, cfg, frame, bindings, param_names,
                                           sort_groups=not self.amp_engine, outputs=outputs)
        if dynamic_body is not None:
            return dynamic_body, imps, self._binding_params(bindings, param_names), [], False, {}

        if kind == "Detour" and (route_binding := node.metadata.get("detour_binding")):
            test = emit_action_code(route_binding["expression"], param_names, self.linker)
            return [f"return (None, {frame}.copy()) if ({test}) else ({frame}.copy(), None)"], imps, self._binding_params([route_binding], param_names), [], False, {}

        if kind == "Detour" and (route := node.metadata.get("detour_parameter")):
            param = param_names[route]
            return [
                f"return (None, {frame}.copy()) if {param} else ({frame}.copy(), None)"
            ], imps, {param}, [], False, {}

        if kind == "DetourEnd" and self.detour_anchors:
            args = ", ".join(arg_names.values())
            return [
                f"frames = [frame for frame in [{args}] if frame is not None]",
                "return pd.concat(frames, ignore_index=True, sort=False) if frames else pd.DataFrame()",
            ], imps, params_used, [], False, {}

        if kind == "Select":
            if selection := node.metadata.get("batch_select_fields"):
                from alteryx2python.generator.native_fields import project_batch_schema

                control, replacements = selection
                param = param_names[control]
                kernel = self.linker.function(project_batch_schema)
                return [f"return {kernel}({frame}, {param}, {replacements!r}, {cfg.get('order_changed')!r})"], imps, {param}, [], False, {}
            from alteryx2python.tools.select import _expected_output_columns, _normalize_select_fields, project_select

            fields = _normalize_select_fields(cfg)
            kernel = self.linker.function(project_select)
            lines = []
            if selection := node.metadata.get("select_parameter"):
                from alteryx2python.runtime.app_config import select_field_states

                control, choices = selection
                param = param_names[control]
                params_used.add(param)
                parse_states = self.linker.function(select_field_states)
                lines = [
                    f"states = {parse_states}({param}, {choices!r})",
                    *_format_list_assignment("base_fields", fields),
                    f"fields = [{{**field, 'selected': (field['source'] == '*Unknown' or field['source'] in {frame}.columns)"
                    " and states.get(field['source'], field['selected'])} for field in base_fields]",
                ]
                fields_arg = "fields"
            else:
                compact_fields = [_compact_select_field(field) for field in fields]
                lines.extend(_format_list_assignment("select_fields", compact_fields))
                fields_arg = "select_fields"
            explicit = {field["source"] for field in fields}
            unknown = any(field["source"] == "*Unknown" and field["selected"] for field in fields)
            out_kinds = {name: value for name, value in in_kinds.items() if unknown and name not in explicit}
            for field in fields:
                source = field["source"]
                if source != "*Unknown" and (field["selected"] or selection):
                    dtype = field["dtype"]
                    out_kinds[field["rename"]] = _declared_field_kind(dtype) if dtype else in_kinds.get(source, "any")
            order_changed = cfg.get("order_changed")
            expected = _expected_output_columns(cfg.get("expected_output_schema"))
            lines.append(
                f"return {kernel}({frame}, {fields_arg}, order_changed={order_changed!r}, "
                f"saved_columns={expected!r}, semantics={self.semantics!r})"
            )
            return lines, imps, params_used, [], not selection, out_kinds

        if kind == "Formula":
            from alteryx2python.tools.formula import convert_formula_field

            lines = [f"out = {frame}.copy()"]
            out_kinds = dict(in_kinds)
            used_calc_names: set[str] = set()
            for idx, f_entry in enumerate(cfg.get("formula_fields", [])):
                if not f_entry.get("enabled", True):
                    continue
                target_col = str(f_entry["field"])
                parsed = self.operators[node.node_id].expression("formula_fields", idx, "expression")
                params_used |= self._collect_expr_params(parsed, param_names)

                lowered = try_lower_vectorized(
                    parsed,
                    "out",
                    param_names=param_names,
                    param_meta=self.config_spec.parameter_meta,
                    static_constants=static_consts,
                    known_column_kinds=out_kinds,
                    link=self.linker.function,
                    resolve_field=lambda: self.linker.function(resolve_record_field),
                    stringify=lambda: self.linker.function(to_string_series),
                )
                if lowered is not None:
                    imps |= lowered.imports
                    lines.append(f"out[{target_col!r}] = {lowered.code}")
                    k_tag = lowered.kind
                else:
                    scalar_code = self._scalar_expression(parsed, param_names, static_consts)
                    base_helper = f"_calc_{_field_name(target_col)}"
                    helper_name = base_helper
                    suffix = 1
                    while helper_name in used_calc_names:
                        suffix += 1
                        helper_name = f"{base_helper}_{suffix}"
                    helper_lines = self._scalar_conditional_helper(
                        helper_name, parsed, scalar_code, param_names, static_consts
                    )
                    if helper_lines is not None:
                        used_calc_names.add(helper_name)
                        lines.extend(helper_lines)
                        lines.append(
                            f"out[{target_col!r}] = pd.Series([{helper_name}(row) for row in out.to_dict('records')], index=out.index, dtype=object)"
                        )
                    else:
                        lines.append(
                            f"out[{target_col!r}] = pd.Series([{scalar_code} for row in out.to_dict('records')], index=out.index, dtype=object)"
                        )
                    k_tag = "any"

                f_type = f_entry.get("type")
                if f_type:
                    if f_type in STRING_TYPES and isinstance(parsed, FieldReference):
                        field = f"out[{target_col!r}]"
                        stringify = self.linker.function(to_string_series)
                        lines.append(f"{field} = {stringify}({field}).mask({field}.isna())")
                    convert = self.linker.function(convert_formula_field)
                    lines.append(f"{convert}(out, {target_col!r}, {f_type!r}, {f_entry.get('size')!r}, semantics={self.semantics!r})")
                    k_tag = _declared_field_kind(f_type)
                out_kinds[target_col] = k_tag

            lines.append("return out")
            return lines, imps, params_used, [], True, out_kinds

        if kind == "Filter":
            if cfg.get("unsupported_operator"):
                raise UnsupportedLowering(f"Unsupported Filter operator: {cfg['unsupported_operator']}")
            parsed = self.operators[node.node_id].expression("expression")
            params_used |= self._collect_expr_params(parsed, param_names)
            lowered = try_lower_vectorized(
                parsed,
                frame,
                param_names=param_names,
                param_meta=self.config_spec.parameter_meta,
                static_constants=static_consts,
                known_column_kinds=in_kinds,
                link=self.linker.function,
                resolve_field=lambda: self.linker.function(resolve_record_field),
                stringify=lambda: self.linker.function(to_string_series),
            )
            if lowered is not None:
                imps |= lowered.imports
                if lowered.is_series:
                    mask_code, mask_imps = _ensure_bool_mask(lowered)
                    imps |= mask_imps
                    lines = [f"mask = {mask_code}"]
                else:
                    lines = [f"mask = pd.Series(bool({lowered.code}), index={frame}.index, dtype=bool)"]
            else:
                scalar_code = self._scalar_expression(parsed, param_names, static_consts)
                lines = [f"mask = pd.Series([bool({scalar_code}) for row in {frame}.to_dict('records')], index={frame}.index, dtype=bool)"]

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

            body = lower_tabular(self, kind, cfg, frame)
            return body, imps, params_used, [], True, dict(in_kinds)

        if kind == "Summarize":
            from alteryx2python.tools.summarize import SUMMARY_ACTIONS, summarize_frame

            fields = cfg.get("summarize_fields", [])
            if not fields:
                raise UnsupportedLowering("Summarize requires fields")
            if cfg.get("_ordered_count_fallback"):
                from alteryx2python.generator.native_tabular import lower_tabular

                return lower_tabular(self, kind, cfg, frame), imps, params_used, [], False, {}
            for field in fields:
                if field["action"] not in SUMMARY_ACTIONS:
                    raise UnsupportedLowering(f"Unsupported Summarize action: {field['action']}")
            summarize = self.linker.function(summarize_frame)
            compact_fields = [_compact_summarize_field(field) for field in fields]
            lines = [
                *_format_list_assignment("summarize_fields", compact_fields),
                f"return {summarize}({frame}, summarize_fields, {not self.amp_engine!r})",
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
            lines = lower_tabular(self, kind, cfg, frame)
            return lines, imps, params_used, [], True, {**in_kinds, field: type_kind}

        if kind == "Sample":
            from alteryx2python.generator.native_tabular import lower_tabular

            dummy_compiler = type("_C", (), {"linker": self.linker})()
            body = lower_tabular(dummy_compiler, "Sample", cfg, frame)
            return body, imps, params_used, [], True, dict(in_kinds)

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
                lines.extend(lower_union_by_name(self, cfg))
            elif mode == "bypos":
                expected = _expected_output_columns(cfg.get("expected_output_schema"))
                h_rename = self.linker.function(rename_union_fields)
                lines.extend([
                    f"columns = {expected!r}" if expected else "columns = list(frames[0].columns)",
                    f"frames = [{h_rename}(f, columns[:len(f.columns)]) for f in frames]",
                ])
            elif mode in {"manual", "manualdelayed"}:
                h_manual = self.linker.function(_align_manual)
                manual_cfg = {key: cfg.get(key, {}) for key in ("manual_inputs", "input_connection_names")}
                lines.append(f"columns, frames = {h_manual}({ordered!r}, dict(zip({ordered!r}, frames)), {manual_cfg!r})")
            else:
                raise UnsupportedLowering(f"Unsupported Union mode: {mode}")

            h_stack = self.linker.function(stack_union_rows)
            lines.append(f"return {h_stack}(frames, columns)")
            return lines, imps, params_used, [], False, {}

        if kind in {"FindReplace", "JoinMultiple"}:
            from alteryx2python.generator.native_relational import lower_relational

            lines = lower_relational(self, kind, cfg, arg_names)
            return lines, imps, params_used, [], False, {}

        if kind == "Join":
            from alteryx2python.generator.native_relational import lower_relational
            from alteryx2python.parser.tool_parsers.common import as_list, attributes, child
            saved_select = child(child(node.config.get("raw", {}), "SelectConfiguration"), "Configuration")
            explicit_renames = None
            if saved_select:
                saved_fields = as_list(child(saved_select, "SelectFields").get("SelectField"))
                explicit_renames = tuple(attributes(field)["field"] for field in saved_fields
                                         if {"field", "rename"} <= attributes(field).keys())
            join_selection = None
            if any(binding["path"][0] == "select_fields" for binding in bindings):
                join_selection = action_configuration(cfg, "select_fields", bindings, param_names, self.linker)
                params_used.update(self._binding_params(bindings, param_names))
            lines = lower_relational(
                self, kind, cfg, arg_names, join_anchors=outputs, explicit_renames=explicit_renames,
                join_selection=join_selection,
            )
            return lines, imps, params_used, [], False, {}

        if kind == "AppendFields":
            from alteryx2python.generator.native_relational import lower_appendfields_limit
            from alteryx2python.tools.appendfields import append_rows

            t_arg, s_arg = arg_names["Targets"], arg_names["Source"]
            lines = lower_appendfields_limit(cfg, s_arg, imps)
            defer_error = not cfg["_cancel_on_error"] and str(cfg.get("cartesian_mode", "Error")).casefold() == "error"
            sel = [{k: f[k] for k in ("source", "selected", "rename") if k in f} for f in cfg.get("select_fields", [])]
            h_app = self.linker.function(append_rows)
            lines.append(f"out, col_names = {h_app}({t_arg}, {s_arg}, {sel!r}, {bool(cfg.get('order_changed'))!r})")
            for f in cfg.get("select_fields", []):
                ref, dtype = f["source"], f.get("dtype")
                if dtype and f.get("selected", True) and ref != "*Unknown":
                    cast_c, _ = self._native_cast_expr("out[col_name]", dtype, f.get("size"))
                    lines.extend([
                        f"if {ref!r} in col_names:",
                        f"    col_name = col_names[{ref!r}]",
                        f"    out[col_name] = {cast_c}",
                    ])
            lines.append("return out")
            return lines, imps, params_used, ["workflow_errors"] if defer_error else [], False, {}

        if kind in {"JSONParse", "XMLParse"}:
            from alteryx2python.generator.native_document import lower_document

            return lower_document(self, kind, cfg, frame), imps, params_used, [], False, {}

        if kind == "Rank" and self.amp_engine is False:
            return ['raise ValueError("Rank requires AMP")'], imps, params_used, [], False, {}

        if kind in {"RunningTotal", "Rank", "TextToColumns"}:
            from alteryx2python.generator.native_tabular import lower_tabular

            dummy_compiler = type("_C", (), {"linker": self.linker})()
            body = lower_tabular(dummy_compiler, kind, cfg, frame)
            return body, imps, params_used, [], False, {}

        if kind in {"Transpose", "AutoField", "RegEx", "CrossTab", "DateTime"}:
            from alteryx2python.generator.native_reshape import lower_reshape

            dummy_compiler = type("_C", (), {"linker": self.linker})()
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
                raise UnsupportedLowering(f"{kind} #{node.node_id} requires one input and a finite, nonnegative wait")
            wait = self.linker.function(wait_for_frame)
            return [f"return {wait}({frame}, {secs!r}, {cfg.get('per_record', False)!r})"], imps, params_used, [], False, dict(in_kinds)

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
            ensure = self.linker.function(ensure_fields)
            lines = [f"out = {ensure}({frame}, {cfg.get('fields', [])!r})"]
            result = ", ".join("out.copy()" for _ in outputs) if len(outputs) > 1 else "out"
            return [*lines, f"return {result}"], imps, params_used, [], False, dict(in_kinds)

        if kind == "FrequencyTable":
            from alteryx2python.tools.local_macros import _field, frequency_counts

            count = self.linker.function(frequency_counts)
            lines = [f"out = {count}({frame}, {_field(cfg)!r})"]
            result = ", ".join("out.copy()" for _ in outputs) if len(outputs) > 1 else "out"
            return [*lines, f"return {result}"], imps, params_used, [], False, {}

        if kind in {"MacroInput", "MacroBoundaryInput", "MacroOutput"}:
            return ([f"return {frame}.copy()"] if arg_names else ["return pd.DataFrame()"]), imps, params_used, [], bool(arg_names), dict(in_kinds)

        if kind == "TextInput" and (self.is_macro or bindings):
            from alteryx2python.generator.native_io import lower_io

            # Private macro reference tables are local to the body; the caller
            # only supplies frames at the declared macro input anchors.
            ref_key = self.config_spec.reference_key_by_node[node.node_id]
            cells = dict(self.config_spec.references[ref_key].get("cell_parameters", {}))
            params_used.update(cells.values())
            for binding in bindings:
                if binding["kind"] == "cell":
                    row, column = binding["path"][1:]
                    cells[f"{row}:{column}"] = emit_action_code(binding["expression"], param_names, self.linker)
            params_used.update(self._binding_params(bindings, param_names))
            cfg["_cell_parameters"] = cells
            body = lower_io(kind, cfg, None, self)
            return body, imps, params_used, [], False, {}

        if kind == "Download":
            from alteryx2python.tools.download import download_frame

            if str(cfg.get("output_mode", "String")).lower() != "string":
                raise UnsupportedLowering("Download supports String output")
            keys = ("url_field", "encode_urls", "headers", "header_fields", "payload", "timeout")
            request = {key: cfg[key] for key in keys if key in cfg}
            helper = self.linker.function(download_frame)
            return [f"return {helper}({frame}, {request!r})"], imps, params_used, [], False, {}

        if kind == "DynamicRename":
            from alteryx2python.tools.dynamicrename import rename_fields

            target = arg_names["Targets"]
            selections = cfg.get("selected_fields", {"*Unknown": True})
            mode = str(cfg.get("rename_mode", "")).lower()
            body = [
                f"selections = {pformat(selections, width=78, sort_dicts=False)}",
                f"fields = [name for name in {target} if selections.get(name, selections.get('*Unknown', False))]",
            ]
            if mode == "formula":
                expression = parse_expression(cfg["expression"])
                params_used |= self._collect_expr_params(expression, param_names)
                formula = self._scalar_expression(expression, param_names, static_consts)
                body += [
                    "renames = {}",
                    "for name in fields:",
                    "    row = {'_CurrentField_': name}",
                    f"    renames[name] = {formula}",
                ]
            else:
                helper = self.linker.function(rename_fields)
                inputs = ", ".join(f"{name!r}: {argument}" for name, argument in arg_names.items())
                imps.add("import warnings")
                body.append(f"renames = {helper}({{{inputs}}}, fields, {mode!r}, {cfg.get('options', {})!r}, warnings.warn)")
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
                selector = self.linker.function(_select_by_field_types)
                body = [
                    f"columns = {selector}({frame}, {cfg.get('field_types', [])!r})",
                ]
            elif mode == "Formula":
                expression = parse_expression(cfg.get("expression", "").replace("&&", " AND ").replace("||", " OR "))
                params_used |= self._collect_expr_params(expression, param_names)
                predicate = self._scalar_expression(expression, param_names, static_consts)
                schema_row = self.linker.function(_schema_row)
                is_selected = self.linker.function(_is_selected)
                body = [
                    "columns = []",
                    f"for position, column in enumerate({frame}.columns, start=1):",
                    f"    row = {schema_row}({frame}, column, position)",
                    f"    if {is_selected}({predicate}):",
                    "        columns.append(column)",
                ]
            else:
                raise UnsupportedLowering(f"Unsupported Dynamic Select mode: {mode}")
            body.extend([
                f"output = {frame}.loc[:, columns].copy()",
                'if "alteryx_schema" in output.attrs:',
                '    output.attrs["alteryx_schema"] = [field for field in output.attrs["alteryx_schema"]',
                '                                    if field["name"] in columns]',
                'return output',
            ])
            return body, imps, params_used, [], False, {}

        if kind == "DynamicReplace":
            from alteryx2python.runtime.executor import _normalized_config
            from alteryx2python.tools.dynamicreplace import apply_replacement_rules, replacement_rule_rows
            from alteryx2python.tools.textinput import _infer_types

            source_id = next(
                (edge.source_node_id for edge in self.workflow.edges
                 if edge.target_node_id == node.node_id and edge.target_anchor == "Expressions"), None,
            )
            source = next((item for item in self.workflow.nodes if item.node_id == source_id), None)
            if source is None or source.tool_type != "TextInput" or any(
                str(binding.get("node_id")) == source_id for binding in self.opt.parameter_bindings
            ):
                raise UnsupportedLowering("Dynamic Replace requires a fixed workflow-defined expression table")
            source_config = _normalized_config(source)
            rules = _infer_types(pd.DataFrame(source_config["rows"], columns=source_config["fields"], dtype=object))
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
                for expression, enabled in ((condition, condition is not None), (value, cfg.get("value_is_expression"))):
                    if enabled:
                        try:
                            parsed = parse_expression(str(expression))
                        except UnsupportedExpressionError as exc:
                            raise UnsupportedLowering(f"Dynamic Replace expression for {field!r}: {exc}") from exc
                        params_used |= self._collect_expr_params(parsed, param_names)
                        lowered.append("lambda row: " + self._scalar_expression(parsed, param_names, static_consts))
                    else:
                        lowered.append("None")
                body.append(f"    ({field!r}, {value!r}, {lowered[0]}, {lowered[1]}),")
            body.append("]")
            helper = self.linker.function(apply_replacement_rules)
            behavior = str(cfg.get("unmatched_behavior") or "").lower()
            body.append(
                f"output, counts = {helper}({arg_names['Input']}, rules, "
                f"conditional={bool(cfg.get('field_expression'))!r}, "
                f"expression_count=len(rules_table), unmatched_behavior={behavior!r})"
            )
            names = {"Output": "output", "Counts": "counts"}
            body.append("return " + ", ".join(names[anchor] for anchor in outputs))
            return body, imps, params_used, [], False, {}

        if kind == "LockInInput":
            return lower_action_sqlite(cfg, bindings, param_names, self.linker), imps, self._binding_params(bindings, param_names), [], False, {}

        if kind == "LockInStreamOut":
            from alteryx2python.tools.indb import stream_out_frame, stream_out_options

            try:
                fields, directions = stream_out_options(cfg)
            except (ValueError, NotImplementedError) as exc:
                raise UnsupportedLowering(f"{kind} #{node.node_id}: {exc}") from exc
            function = self.linker.function(stream_out_frame)
            return [f"return {function}({frame}, {fields!r}, {directions!r})"], imps, params_used, [], False, {}

        if kind == "DateTimeNow":
            from alteryx2python.tools.datetime import datetime_tool_format
            from alteryx2python.tools.datetimenow import date_time_frame

            out_fmt = cfg.get("output_format", "yyyy-MM-dd")
            try:
                datetime_tool_format(out_fmt)
            except ValueError as exc:
                raise UnsupportedLowering(f"DateTimeNow output format is not supported: {out_fmt}") from exc
            h_dt = self.linker.function(date_time_frame)
            as_of_var = param_names.get("__as_of__", "None")
            if "__as_of__" in param_names:
                params_used.add(as_of_var)
            return [f"return {h_dt}({as_of_var} or {cfg.get('now')!r}, {out_fmt!r})"], imps, params_used, [], False, {}

        if kind == "BlobInput":
            if not bindings and self.amp_engine and cfg.get("native_output") and str(cfg.get("modify_method", "")).casefold() == "none":
                return ['raise ValueError("AMP Blob Input does not accept ModifyMethod=None")'], imps, params_used, [], False, {}
            key = f"blob_input_{node.node_id}"
            dispatch = f"macro_scope.run_operation({key!r}, " if self.is_macro else f"operations[{key!r}]("
            args = [frame if arg_names else "None"]
            if bindings:
                fields = [
                    f"{binding['path'][0]!r}: {emit_action_code(binding['expression'], param_names, self.linker)}"
                    for binding in bindings
                ]
                args.extend(["binding={" + ", ".join(fields) + "}", f"amp={self.amp_engine!r}"])
                params_used.update(self._binding_params(bindings, param_names))
            return [f"return {dispatch}{', '.join(args)})"], imps, params_used, ["macro_scope" if self.is_macro else "operations"], False, {}

        if kind in {"Directory", "DynamicInput", "RunCommand"}:
            if kind == "Directory":
                key = f"directory_{node.node_id}"
                call_args = ""
            elif kind == "DynamicInput":
                key = f"dynamic_input_{node.node_id}"
                call_args = f"{frame}, {cfg['read_list_field']!r}"
            else:
                self.needs_commands = True
                key = f"command_{node.node_id}"
                args = [frame if arg_names else "None"]
                for binding in bindings:
                    if binding["kind"] == "command":
                        value = emit_action_code(binding["expression"], param_names, self.linker)
                        args.append(f"{binding['path'][0]}={value}")
                params_used.update(self._binding_params(bindings, param_names))
                call_args = ", ".join(args)
            if self.is_macro:
                args = f", {call_args}" if call_args else ""
                return [f"return macro_scope.run_operation({key!r}{args})"], imps, params_used, ["macro_scope"], False, {}
            return [f"return operations[{key!r}]({call_args})"], imps, params_used, ["operations"], False, {}

        if kind in {"PortfolioComposerTable", "PortfolioComposerText", "PortfolioComposerLayout", "AlteryxReportChartGui"}:
            from alteryx2python.tools.report_fragments import report_operation, report_text

            try:
                operation, options = report_operation(kind, cfg)
            except (ValueError, NotImplementedError) as exc:
                raise UnsupportedLowering(str(exc)) from exc
            function = self.linker.function(operation)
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
            body.append("return out.assign(Tile_Num=tile_number.astype('Int32'), Tile_SequenceNum=sequence.astype('Int32'))")
            return body, imps, params_used, [], False, {
                **in_kinds, "Tile_Num": "numeric", "Tile_SequenceNum": "numeric",
            }

        if kind in {"GenerateRows", "MultiFieldFormula", "MultiRowFormula", "Message", "ControlContainer"}:
            return self._lower_special_stateful(node, cfg, arg_names, outputs, param_names, static_consts, in_kinds)

        if kind in {"MacroSubgraphCall", "MacroLoopCall"}:
            from alteryx2python.app_bindings import apply_macro_input_field_map

            loop = kind == "MacroLoopCall"
            m_key = node.metadata["loop_macro_key" if loop else "reusable_macro_key"]
            spec = self.opt.loop_macros[m_key] if loop else self.opt.reusable_macros[m_key]
            fn_name = f"run_{m_key}_{spec.kind}" if loop else f"run_{m_key}"
            imps.add(f"from .macros.{m_key} import {fn_name}")
            args = []
            body = []
            data_args = dict(arg_names)
            kwargs = [f"_macro_scope=macro_scope.child({node.node_id!r})"]
            group_by = node.metadata.get("macro_group_by", {})
            if loop and spec.kind == "batch":
                anchor = _normalized_control_anchor(node, spec, data_args)
                if anchor not in data_args:
                    raise UnsupportedLowering(f"Batch macro control input is missing: {anchor}")
                control = data_args.pop(anchor)
                args.append(control)
                if group_by:
                    kwargs.extend((
                        f"control_group_field={group_by[anchor]!r}",
                        f"input_group_fields={tuple(group_by.get(name) for name in spec.input_anchors)!r}",
                    ))
                if not spec.output_anchors:
                    body.extend([f"if len({control}) == 0:", "    return None"])
                kwargs.append(f"control_fields={node.metadata['macro_control_fields']!r}")
            input_fields = {
                (child.config.get("normalized", child.config).get("name") or "Input"):
                    child.config.get("normalized", child.config).get("fields", ())
                for child in spec.workflow.nodes if child.tool_type in {"MacroInput", "MacroBoundaryInput"}
            }
            input_mappers = []
            for anchor in spec.input_anchors:
                value = data_args.get(anchor)
                if value is None and len(spec.input_anchors) == len(data_args) == 1:
                    value = next(iter(data_args.values()))
                if value is None:
                    raise UnsupportedLowering(f"Macro #{node.node_id} input is missing: {anchor}")
                if binding := node.metadata.get("macro_input_field_maps", {}).get(anchor):
                    mapper = self.linker.function(apply_macro_input_field_map)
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
                names = self.macro_configs[m_key].python_param_names
                answers = node.metadata.get("macro_call_answers", {})
                kwargs.extend(f"{names[p['name']]}={answers[p['name']]!r}"
                              for p in spec.parameters if p["name"] in answers)
            return [*body, f"return {fn_name}({', '.join([*args, *kwargs])})"], imps, params_used, ["macro_scope"], False, {}

        return None

    def _lower_special_stateful(
        self,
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
            disabled = [binding for binding in self.action_bindings.get(node.node_id, ()) if binding["kind"] == "disabled"]
            if disabled:
                test = emit_action_code(disabled[0]["expression"], param_names, self.linker)
                params_used.update(self._binding_params(disabled, param_names))
                active = f"(not ({test})) and ({active})"
            elif cfg.get("disabled"):
                active = "False"
            h_log = self.linker.function(control_log_frame)
            return [f"return {h_log}({node.node_id!r}, {active})"], imps, params_used, [], False, {}

        if kind == "Message":
            when = (cfg.get("when") or "First").lower()
            severity = (cfg.get("type") or "Message").lower()
            if frame is None or when not in {"first", "last", "filter", "all"} or severity not in {"message", "warning", "error", "errorstop"}:
                raise UnsupportedLowering(f"Unsupported Message configuration: {when}/{severity}")
            parsed_msg = parse_expression(cfg["message_expression"])
            params_used |= self._collect_expr_params(parsed_msg, param_names)
            msg_code = self._scalar_expression(parsed_msg, param_names, static_consts)
            defer_error = severity == "error" and not cfg.get("_cancel_on_error", True)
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
                params_used |= self._collect_expr_params(parsed_flt, param_names)
                flt_code = self._scalar_expression(parsed_flt, param_names, static_consts)
                rows_iter = f"(row for row in {frame}.to_dict('records') if {flt_code})"
            else:
                take = "head" if when == "first" else "tail"
                rows_iter = f"({frame}.{take}(1).to_dict('records') or [{{}}])"
            return [f"for row in {rows_iter}:", f"    {emit}", f"return {frame}.copy()"], imps, params_used, runtime_kwargs, False, {}

        if kind == "GenerateRows":
            from alteryx2python.expressions.standard_functions import to_date

            t_field = cfg.get("update_field_name") if cfg.get("update_field") else cfg.get("create_field_name")
            if not t_field:
                raise UnsupportedLowering("GenerateRows needs a target field")
            exprs = []
            for key in ("expression_init", "expression_cond", "expression_loop"):
                p_ast = self.operators[node.node_id].expression(key)
                params_used |= self._collect_expr_params(p_ast, param_names)
                exprs.append(self._scalar_expression(p_ast, param_names, static_consts))
            init_c, cond_c, loop_c = exprs
            if not cfg.get("update_field") and cfg.get("create_field_type") == "Date":
                cast = self.linker.function(to_date)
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
            p_ast = self.operators[node.node_id].expression("expression")
            params_used |= self._collect_expr_params(p_ast, param_names)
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
                select = self.linker.function(selected_batch_fields)
                lines[1] = f"fields = {select}({variable}, {bypass!r}, {frame}.columns)"
            if self.amp_engine and cfg.get("copy_output") and not cfg.get("field_order_changed"):
                lines.append(f"fields = [column for column in {frame}.columns if column in fields]")
            apply_fields = "fields" if cfg.get("fields_configured") else f"fields or list({frame}.columns)"
            addon = str(cfg.get("new_field_add_on", ""))
            target = (
                "field"
                if not cfg.get("copy_output")
                else (f"{addon!r} + field" if str(cfg.get("new_field_add_on_pos", "Suffix")).lower() == "prefix" else f"field + {addon!r}")
            )
            vector = try_lower_vectorized(
                p_ast, "out", param_names=param_names, static_constants=static_consts,
                row_references={
                    "_CurrentField_": LoweredExpr("out[field]", True, "any"),
                    "_CurrentFieldName_": LoweredExpr("field", False, "string"),
                },
                link=self.linker.function,
            )
            lines.append(f"for field in ({apply_fields}):")
            if vector is not None:
                imps.update(vector.imports)
                lines.append(f"    out[{target}] = {vector.code}")
            else:
                expr_c = self._scalar_expression(p_ast, param_names, static_consts)
                lines.extend([
                    "    values = []",
                    "    for row in out.to_dict('records'):",
                    '        row["_CurrentField_"] = row[field]',
                    '        row["_CurrentFieldName_"] = field',
                    f"        values.append({expr_c})",
                ])
                values = "pd.Series(values, index=out.index, dtype=object)" if dtype else "values"
                lines.append(f"    out[{target}] = {values}")
            if dtype:
                convert = self.linker.function(convert_formula_field)
                lines.append(f"    {convert}(out, {target}, {dtype!r}, {size!r}, semantics={self.semantics!r})")
            lines.append("return out")
            return lines, imps, params_used, [], False, {}

        if kind == "MultiRowFormula":
            from dataclasses import fields as dc_fields, is_dataclass
            from alteryx2python.expressions.ast import FieldReference
            from alteryx2python.tools.multirowformula import (
                _empty_row_values, _target_field, multirow_frame, other_rows_mode,
            )

            target = _target_field(cfg)
            p_ast = self.operators[node.node_id].expression("expression")
            params_used |= self._collect_expr_params(p_ast, param_names)
            groups, dtype = cfg.get("group_by_fields", []), cfg.get("create_field_type", "")
            refs: dict[str, tuple[int, str]] = {}

            def collect_refs(v) -> None:
                if isinstance(v, FieldReference):
                    m = re.fullmatch(r"Row([+-]?\d+):(.+)", v.name)
                    if m and 0 < abs(int(m[1])) <= int(cfg.get("num_rows", 1)):
                        refs[v.name] = (int(m[1]), m[2])
                elif is_dataclass(v):
                    for f in dc_fields(v):
                        collect_refs(getattr(v, f.name))
                elif isinstance(v, list):
                    for item in v:
                        collect_refs(item)

            collect_refs(p_ast)
            other_rows = other_rows_mode(cfg)
            nearest = other_rows == "Nearest"
            empty = other_rows == "Empty"
            if not groups and not nearest and all(
                offset < 0 and fld.casefold() != target.casefold() for offset, fld in refs.values()
            ):
                aliases = {ref: f"lag_{i}" for i, ref in enumerate(refs, 1)}
                lowered = try_lower_vectorized(
                    p_ast, "out", param_names=param_names, param_meta=self.config_spec.parameter_meta,
                    static_constants=static_consts, known_column_kinds=in_kinds,
                    stringify=lambda: self.linker.function(to_string_series),
                    row_references={
                        ref: LoweredExpr(aliases[ref], True, in_kinds.get(fld, "any"))
                        for ref, (_, fld) in refs.items()
                    },
                )
                if lowered is not None:
                    lines = [f"out = {frame}.copy()"]
                    if empty and any(in_kinds.get(fld, "any") == "any" for _, fld in refs.values()):
                        lines.append(f"boundary = {self.linker.function(_empty_row_values)}(out)")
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
                        cast, kind_out = self._native_cast_expr(f"out[{target!r}]", dtype, size)
                        lines.append(f"out[{target!r}] = {cast}")
                    return lines + ["return out.reset_index(drop=True)"], lowered.imports, params_used, [], False, {
                        **in_kinds, target: kind_out,
                    }

            expr_c = self._scalar_expression(p_ast, param_names, static_consts)
            apply_rows = self.linker.function(multirow_frame)
            lines = [
                f"return {apply_rows}({frame}, {target!r}, lambda row, _field_types: {expr_c}, "
                f"group_by_fields={groups!r}, num_rows={int(cfg.get('num_rows', 1))!r}, "
                f"other_rows={other_rows!r}, update_field={bool(cfg.get('update_field'))!r}, "
                f"create_type={dtype!r}, create_size={cfg.get('create_field_size', '')!r})",
            ]
            return lines, imps, params_used, [], False, {}

        raise UnsupportedLowering(f"Unhandled stateful tool: {kind}")

    def _lower_via_registry_template(
        self,
        node: NodeIR,
        cfg: dict[str, Any],
        arg_names: dict[str, str],
        outputs: tuple[str, ...],
    ) -> list[str]:
        """Fallback AST specialization for other audited tools such as JSONParse."""
        from alteryx2python.generator.readable import _ReturnFrames, _Specialize
        from alteryx2python.tools.registry import TOOL_REGISTRY

        try:
            meta = TOOL_REGISTRY.get(node.tool_type)
        except KeyError as exc:
            raise UnsupportedLowering(f"Unsupported tool/connector: {node.tool_type} (node #{node.node_id})") from exc
        if meta.execution_profile == "unavailable":
            raise UnsupportedLowering(f"No executable native template for {node.tool_type}")
        fn = inspect.unwrap(meta.function)
        if fn.__module__.endswith((".baseline", ".unavailable", ".reporting")):
            raise UnsupportedLowering(f"Metadata/passthrough implementation is not an executable template: {node.tool_type}")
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
            keys = ("method", "group_fields", "num_tiles", "sort_field", "sum_field", "field",
                    "cutoffs", "unique_fields", "dont_sort", "name_field", "equal_records_group_field")
            cfg = {key: cfg[key] for key in keys if key in cfg}
        tree = _Specialize(cfg, arg_names, {}).visit(tree)
        tree = _ReturnFrames(outputs).visit(tree)
        tree = simplify_template(tree)
        ns = {**fn.__globals__, **inspect.getclosurevars(fn).nonlocals, **tracing.globals()}
        tree = self.linker.bind_globals(tree, ns)
        tree = simplify_template(tree)
        return [ast.unparse(ast.fix_missing_locations(stmt)) for stmt in tree.body]

    def _describe_node_audit(self, node: NodeIR, cfg: dict[str, Any]) -> tuple[str, str]:
        """Synthesize deterministic (tool_label, summary) metadata for step-by-step auditing."""
        tool_id = str(node.source_tool_id or node.node_id)
        label = f"{node.tool_type} #{tool_id}"
        kind = node.tool_type

        if kind == "Select":
            explicit = [f for f in cfg.get("select_fields", []) if f.get("selected", True) and f.get("source") != "*Unknown"]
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
            return label, f"Transpose keys={cfg.get('key_fields', [])} data={cfg.get('data_fields', [])[:4]}"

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

        used_func_names = {"run_pipeline", "transform", "_transform", "_call_stage", "run_stage"}
        used_var_names: set[str] = {"audit", "config", "params", "results", "read_table", "write_result", "operations", "run_stage", "workflow_errors"} | set(param_names.values())
        var_by_anchor: dict[tuple[str, str], str] = {}
        action_names = {name: f"params[{py!r}]" for name, py in param_names.items()}
        orchestration_lines = [
            ("    if not macro_scope.probe: " if self.is_macro else "    ")
            + emit_action_code(validation, action_names, self.linker)
            for validation in self.workflow.metadata.get("action_validations", ())
        ]
        mapping_entries: list[dict[str, Any]] = []
        compiled_ops: dict[str, _CompiledOp] = {}

        def alloc_var(stem: str) -> str:
            base = _ident(stem, "df")
            cand, idx = base, 1
            while cand in used_var_names:
                idx += 1
                cand = f"{base}_{idx}"
            used_var_names.add(cand)
            return cand

        def alloc_func(stem: str) -> str:
            base = _ident(stem, "transform")
            cand, idx = base, 1
            while cand in used_func_names:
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
                var_name = alloc_var(f"{in_key}_df")
                var_by_anchor[(node_id, "Output")] = var_name
                used_io_helpers.add("read_input_table")
                tool_lbl = f"DbFileInput #{node.source_tool_id or node_id}"
                binding = self._io_binding(node, cfg, "inputs", in_key, action_names)
                scope_key = f"input_{node_id}" if self.is_macro else in_key
                read = (f"macro_scope.read_table('inputs', {scope_key!r}, {tool_lbl!r}, {binding})"
                        if self.uses_scope else f"read_table('inputs', {in_key!r}, {tool_lbl!r})")
                read_lines = [f"    {var_name} = {read}", *self._trace_lines(node_id, ("Output",), (var_name,))]
                guards = self._build_guards(node, by_id, var_by_anchor, param_names, container_guards)
                if guards:
                    fields = (node.expected_output_schema or {}).get("fields", [])
                    columns = [field["name"] for field in fields]
                    orchestration_lines.append(f"    if {' and '.join(guards)}:")
                    orchestration_lines.extend("    " + line for line in read_lines)
                    orchestration_lines.extend(["    else:", f"        {var_name} = pd.DataFrame(columns={columns!r})"])
                else:
                    orchestration_lines.extend(read_lines)
                mapping_entries.append({
                    "node_id": node_id,
                    "source_tool_id": node.source_tool_id,
                    "tool_type": node.tool_type,
                    "function": "run_pipeline",
                    "outputs": ["Output"],
                    "variables": {"Output": var_name},
                })
                continue

            if node.tool_type == "TextInput" and not self.is_macro and not self.action_bindings.get(node.node_id):
                ref_key = self.config_spec.reference_key_by_node[node_id]
                var_name = alloc_var(f"{ref_key}_df")
                var_by_anchor[(node_id, "Output")] = var_name
                used_io_helpers.add("read_reference_table")
                tool_lbl = f"TextInput #{node.source_tool_id or node_id}"
                orchestration_lines.append(f"    {var_name} = read_table('references', {ref_key!r}, {tool_lbl!r})")
                orchestration_lines.extend(self._trace_lines(node_id, ("Output",), (var_name,)))
                ref_dtypes = self.config_spec.references[ref_key].get("dtypes", {})
                self.column_kinds_by_var[var_name] = {
                    col: ("numeric" if dt in {"int64", "Int64", "float64"} else ("bool" if dt in {"bool", "boolean"} else "string" if dt == "string" else "any"))
                    for col, dt in ref_dtypes.items()
                }
                mapping_entries.append({
                    "node_id": node_id,
                    "source_tool_id": node.source_tool_id,
                    "tool_type": node.tool_type,
                    "function": "run_pipeline",
                    "outputs": ["Output"],
                    "variables": {"Output": var_name},
                })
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
                if "False" not in guards:
                    sink_keys.append(out_key)
                tool_lbl = f"{node.tool_type} #{node.source_tool_id or node_id}"
                binding = self._io_binding(node, cfg, "outputs", out_key, action_names)
                write_lines = [] if self.is_macro else [f"results[{out_key!r}] = {src_var}"]
                if self.uses_scope:
                    scope_key = f"output_{node_id}" if self.is_macro else out_key
                    write_lines.append(f"macro_scope.write_table({src_var}, {scope_key!r}, {tool_lbl!r}, {binding})")
                else:
                    write_lines.extend(["if write_result is not None:",
                                        f"    write_result({src_var}, {out_key!r}, {tool_lbl!r})"])
                if guards:
                    orchestration_lines.append(f"    if {' and '.join(guards)}:")
                    orchestration_lines.extend("        " + line for line in write_lines)
                    if not self.is_macro:
                        orchestration_lines.append("    elif audit is not None:")
                        orchestration_lines.append(f"        audit.skip_step({out_key!r}, {tool_lbl!r}, {f'Write output {out_key}'!r})")
                else:
                    orchestration_lines.extend("    " + line for line in write_lines)
                mapping_entries.append({
                    "node_id": node_id,
                    "source_tool_id": node.source_tool_id,
                    "tool_type": node.tool_type,
                    "function": "run_pipeline",
                    "outputs": [],
                    "variables": {},
                })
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
                arg_names[anchor] = "df" if len(arg_names) == 0 and edge.target_anchor == "Input" else f"{_ident(anchor)}_df"
                input_vars[anchor] = var_by_anchor[(edge.source_node_id, edge.source_anchor)]
                if node.tool_type == "JupyterCode":
                    python_input_edges[anchor] = edge
                c_name = _edge_connection_name(edge)
                if c_name:
                    conn_names[anchor] = c_name
            if len(arg_names) > 1 and "Input" in arg_names and arg_names["Input"] == "df":
                arg_names["Input"] = "input_df"
            if conn_names:
                cfg["input_connection_names"] = conn_names

            consumed = consumed_by_node.get(node_id, set())
            node_consts = node.metadata.get("workflow_constants") or static_consts
            python_body = None
            aliases = {}
            if node.tool_type in {"MacroSubgraphCall", "MacroLoopCall", "DateTimeNow"}:
                all_outputs = tuple(a.name for a in node.output_anchors)
            elif node.tool_type == "ControlContainer":
                all_outputs = ("Log",) if "Log" in consumed or any(a.name == "Log" for a in node.output_anchors) else ()
            elif node.tool_type in BARRIER_TYPES | {"CReWEnsureFields"}:
                all_outputs = tuple(ordered_anchors(consumed or {a.name for a in node.output_anchors})) or ("Output",)
            elif node.tool_type == "FrequencyTable":
                declared = consumed or {a.name for a in node.output_anchors}
                all_outputs = tuple(a for a in FREQUENCY_OUTPUTS if a in declared) or ("Output",)
            elif node.tool_type == "JupyterCode":
                from alteryx2python.generator.python_tool import (
                    lower_python_script, saved_python_script, skipped_python_outputs,
                )

                if None in container_guards(node, by_id, self.workflow.edges, dynamic_containers=self.dynamic_containers):
                    python_body = ["return None"]
                    all_outputs = skipped_python_outputs(consumed)
                else:
                    python_body, all_outputs = lower_python_script(
                        saved_python_script(cfg), arg_names, node_consts, self.linker,
                        input_edges=python_input_edges,
                    )
                aliases = python_anchor_aliases(all_outputs, consumed, node_id)
            elif node.tool_type in {"MacroInput", "MacroBoundaryInput", "MacroOutput"}:
                all_outputs = ("Output",)
            else:
                try:
                    all_outputs = TOOL_REGISTRY.get(node.tool_type).output_anchors
                except KeyError as exc:
                    raise UnsupportedLowering(f"Unsupported tool/connector: {node.tool_type} (node #{node_id})") from exc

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
            lowered_res = (
                (python_body, set(), set(), [], False, {})
                if python_body is not None else self._lower_pure_node(
                    node, cfg, arg_names, input_vars, consumed, eff_outputs, param_names, node_consts,
                )
            )
            if lowered_res is not None:
                body_lines, imps, p_used, rt_kwargs, can_inline, out_kinds = lowered_res
            else:
                body_lines = self._lower_via_registry_template(node, cfg, arg_names, eff_outputs)
                imps, p_used, rt_kwargs, can_inline, out_kinds = set(), set(), [], False, {}
            if bypass := node.metadata.get("batch_bypass"):
                control, sentinel = bypass
                param = param_names[control]
                frame = next(iter(arg_names.values()))
                body_lines = [f"if {param} == {sentinel!r}:", f"    return {frame}", *body_lines]
                p_used.add(param)
                can_inline = False
            if self.expression_needs_file_exists:
                if self.is_macro:
                    raise UnsupportedLowering(f"{node.tool_type} #{node_id} needs a FileExists binding in a reusable macro")
                self.needs_file_exists = True
                rt_kwargs = [*rt_kwargs, "operations"]

            self.pipeline_imports |= imps
            fn_stem = self._stage_name(node, cfg)
            fn_name = alloc_func(fn_stem)

            out_vars: list[str] = []
            for anch in eff_outputs:
                suffix = "" if len(eff_outputs) == 1 else "_" + {"True": "matched", "False": "rejected"}.get(anch, _ident(anch))
                v_name = alloc_var(f"{fn_name}{suffix}_df")
                out_vars.append(v_name)
                var_by_anchor[(node_id, anch)] = v_name
                if len(eff_outputs) == 1 and out_kinds:
                    self.column_kinds_by_var[v_name] = out_kinds
                elif anch in {"True", "False", "Unique", "Duplicates"} and out_kinds:
                    self.column_kinds_by_var[v_name] = out_kinds

            guards = self._build_guards(node, by_id, var_by_anchor, param_names, container_guards)
            for alias, canonical in aliases.items():
                var_by_anchor[node_id, alias] = var_by_anchor[node_id, canonical]

            audit_lbl, audit_sum = self._describe_node_audit(node, cfg)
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
                can_inline_linear=can_inline and not guards and len(arg_names) == 1 and len(eff_outputs) == 1,
                guards=guards,
                detour_guarded=node_id in self.detour_guards,
                audit_label=audit_lbl,
                audit_summary=audit_sum,
            )
            compiled_ops[node_id] = op
            orchestration_lines.append(f"    __OP__:{node_id}")

        # Fuse cohesive linear blocks (e.g. Formula -> single-branch Filter -> projection Select,
        # or Summarize -> Sort) into clean, readable stage functions!
        orchestration_lines, stage_mappings = self._emit_grouped_stages(
            orchestration_lines, compiled_ops, consumers_count
        )
        mapping_entries.extend(stage_mappings)

        # Collect terminal non-sink frames (for pure-transform workflows & Macro bodies)
        consumed_vars = {variable for route, variable in var_by_anchor.items() if consumers_count.get(route)}
        terminals = {
            f"{nid}:{anchor}": variable
            for (nid, anchor), variable in var_by_anchor.items() if variable not in consumed_vars
        }
        terminal_items = ", ".join(f"{key!r}: {var}" for key, var in terminals.items())

        io_imports = sorted(used_io_helpers)
        all_imports = set(self.pipeline_imports)
        entry_name = "run_pipeline" if self.is_macro else "transform"
        has_deferred_errors = any("workflow_errors" in op.runtime_kwargs for op in compiled_ops.values())
        error_setup = ["    workflow_errors = []"] if has_deferred_errors else []
        error_check = [
            "    if workflow_errors:",
            "        workflow_errors[0]._alteryx_run_errors = tuple(map(str, workflow_errors))",
            "        raise workflow_errors[0]",
        ] if has_deferred_errors else []
        if not self.is_macro:
            has_sinks = "write_output_table" in used_io_helpers
            trace_arg = ", trace_hook=None" if self.debug_trace else ""
            trace_call = ", trace_hook=trace_hook" if self.debug_trace else ""
            scope_arg = ", macro_scope=None" if self.uses_scope else ""
            scope_setup = (["    if macro_scope is None:",
                            "        macro_scope = _BindingScope(lambda section, key, label, binding: read_table(section, key, label),",
                            "                                    None, operations)"] if self.uses_scope else [])
            clock_parameter = param_names.get("__as_of__")
            clock_setup = []
            if clock_parameter:
                all_imports.add("from datetime import datetime as _RunClock")
                clock_setup = [f"    params = {{**params, {clock_parameter!r}: params.get({clock_parameter!r}) or _RunClock.now().isoformat()}}"]
            run_lines = [
                "def _call_stage(func, /, *args, **kwargs):",
                "    return func(*args, **kwargs)",
                "",
                "",
                f"def _transform(read_table, params, operations, *, run_stage=_call_stage, audit=None, write_result=None{scope_arg}{trace_arg}):",
                *scope_setup,
                *clock_setup,
                *(["    results = {}"] if has_sinks else []),
                *error_setup,
                *orchestration_lines,
                *error_check,
            ]
            if has_sinks:
                run_lines.append("    return results")
            else:
                run_lines.append(f"    return {{{terminal_items}}}")
            final_keys = sink_keys if has_sinks else list(terminals)
            return_expr = f"results.get({final_keys[0]!r})" if len(final_keys) == 1 else "results"
            run_lines += [
                "",
                "",
                f"def transform(tables, *, parameters=None, references=None, operations=None{trace_arg}):",
                '    """Apply workflow rules to in-memory tables and return the final result."""',
                '    sources = {"inputs": tables, "references": references or {}}',
                "",
                "    def read_table(section, key, _label):",
                "        return sources[section][key]",
                "",
                f"    results = _transform(read_table, parameters or {{}}, operations or {{}}{trace_call})",
                f"    return {return_expr}",
            ]
            io_block = ""
        else:
            run_lines = [
                "def run_pipeline(macro_scope, params):",
            ]
            run_lines.extend(error_setup)
            run_lines.extend(orchestration_lines)
            run_lines.extend(error_check)
            run_lines.append('    return {"frames": {' + terminal_items + "}}")

        io_block = ""

        if self.linker.imports:
            all_imports |= {imp for imp in self.linker.imports if not imp.startswith("from __future__")}
        helper_names = sorted(self.linker.definitions.keys())
        if helper_names:
            helper_import_block = (
                "if __package__:\n"
                f"    from .helpers import {', '.join(helper_names)}\n"
                "else:\n"
                f"    from helpers import {', '.join(helper_names)}"
            )
        else:
            helper_import_block = ""

        # Fix relative macro imports for dual package/script execution if any
        macro_imports = sorted(imp for imp in all_imports if imp.startswith("from .macros."))
        all_imports -= set(macro_imports)
        if macro_imports:
            rel_m = "\n    ".join(macro_imports)
            abs_m = "\n    ".join(imp.replace("from .macros.", "from macros.") for imp in macro_imports)
            macro_import_block = f"if __package__:\n    {rel_m}\nelse:\n    {abs_m}"
        else:
            macro_import_block = ""

        future_imp = "from __future__ import annotations"
        other_imps = sorted(all_imports - {future_imp})
        header_parts = [
            '"""Modular native Python data pipeline. Configuration lives in config.toml."""',
            future_imp,
        ]
        if other_imps:
            header_parts.append("\n".join(other_imps))
        for block in (io_block, helper_import_block, macro_import_block):
            if block:
                header_parts.append(block)

        stage_blocks = [code for _, _, code in self.stage_defs]
        scope_blocks = [_SCOPE_SOURCE.strip()] if self.uses_scope and not self.is_macro else []
        orchestration = [*scope_blocks, *stage_blocks, "\n".join(run_lines)]
        compute_names = set()
        if not self.is_macro:
            compute_stages = [
                (name, code) for name, node_ids, code in self.stage_defs
                if all(not {"operations", "macro_scope"}.intersection(compiled_ops[node_id].runtime_kwargs) for node_id in node_ids)
            ]
            compute_names = {name for name, _ in compute_stages}
            orchestration = [*scope_blocks, *(code for name, _, code in self.stage_defs if name not in compute_names)]
            orchestration.append("\n".join(run_lines))
            self.transforms_source = self._stage_module(
                "Workflow computations over in-memory tables.", header_parts[1:], [code for _, code in compute_stages],
            )
            if compute_names:
                names = ", ".join(sorted(compute_names))
                header_parts.append(f"if __package__:\n    from .transforms import {names}\nelse:\n    from transforms import {names}")
            header_parts[0] = '"""Workflow orchestration and in-memory entry points."""'
        if self.is_macro:
            # Macro wrappers appended by the parent emitter share these helper imports.
            full_source = "\n\n".join(header_parts) + "\n\n\n" + "\n\n\n".join(orchestration) + "\n"
        else:
            full_source = self._stage_module("Workflow orchestration and in-memory entry points.",
                                             header_parts[1:], orchestration)

        # Compute line numbers for node -> stage function mapping
        for entry in mapping_entries:
            name = entry["function"]
            if name == "run_pipeline":
                name = entry["function"] = entry_name
            if name in compute_names:
                entry["file"] = "transforms.py"
                source = self.transforms_source
            else:
                entry["file"] = "pipeline.py"
                source = full_source
            entry["line"] = next((i for i, line in enumerate(source.splitlines(), 1)
                                  if line.startswith(f"def {name}(")), 1)

        if not self.is_macro:
            if self.uses_scope:
                io_imports = sorted(set(io_imports) | ({"read_input_table"} if self.config_spec.inputs else set())
                                    | ({"write_output_table"} if self.config_spec.outputs else set()))
            self.runner_source = render_runner_py(
                self.config_spec, io_imports, self._link_operations(), debug_trace=self.debug_trace,
            )
            if self.uses_scope:
                self.runner_source = _extend_scoped_runner(self.runner_source, native_email=self.needs_email)
            full_source += (
                '\n\ndef run_pipeline(config, **options):\n'
                '    """Run the generated workflow with an optional I/O adapter."""\n'
                '    if __package__:\n'
                '        from .runner import run_pipeline as run\n'
                '    else:\n'
                '        from runner import run_pipeline as run\n'
                '    return run(config, **options)\n'
            )
        return full_source, mapping_entries

    @staticmethod
    def _stage_module(description, imports, blocks):
        body = "\n\n\n".join(blocks)
        used = {node.id for node in ast.walk(ast.parse(body)) if isinstance(node, ast.Name)}
        headers = [f'"""{description}"""']
        for source in imports:
            tree = ast.parse(source)
            for statement in ast.walk(tree):
                if isinstance(statement, (ast.Import, ast.ImportFrom)):
                    statement.names = [
                        alias for alias in statement.names
                        if (alias.asname or alias.name.split(".")[0]) in used
                        or isinstance(statement, ast.ImportFrom) and statement.module == "__future__"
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

    def _io_binding(self, node, cfg, section, key, names):
        bindings = self.action_bindings.get(node.node_id, ())
        entry = getattr(self.config_spec, section)[key]
        fmt = entry.get("format")
        input_side = section == "inputs"
        dynamic_format = "action_file_format" in entry
        if dynamic_format and fmt not in {"csv", "excel"}:
            raise UnsupportedLowering(f"Unsupported saved format for {node.tool_type} FileFormat Action: {fmt}")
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
                # Retain the old replay-binding contract for simple root file
                # parameters; richer expressions and child files resolve here.
                if not self.is_macro and "parameter" in entry and len(bindings) == 1:
                    from alteryx2python.generator.action_bindings import ConfigurationBinding, legacy_parameter_binding

                    simple = legacy_parameter_binding(ConfigurationBinding(
                        binding["node_id"], tuple(path), binding["kind"],
                        BindingExpression.from_dict(binding["expression"]), binding["native_destination"],
                    ))
                    if simple and not simple.get("prefix") and not simple.get("suffix"):
                        continue
                from pathlib import PureWindowsPath

                from alteryx2python.file_capabilities import split_table_reference

                suffix = PureWindowsPath(split_table_reference(cfg["file"])[0]).suffix.lower()
                fields.append(f"'_bound_file': {value}")
                if not dynamic_format:
                    fields.append(f"'expected_suffix': {suffix!r}")
                if input_side and fmt == "excel" and not dynamic_format:
                    from alteryx2python.tools.dbfileinput import excel_selection_options

                    selection = self.linker.function(excel_selection_options)
                    options = {"skiprows": entry.get("skip_rows", 0), "nrows": entry.get("max_rows"),
                               "header": 0 if entry.get("has_header", True) else None}
                    split_reference = self.linker.function(split_table_reference)
                    fields.append(f"'_input_selection': {selection}({split_reference}({value}, '25')[2], {options!r}) "
                                  f"if {split_reference}({value}, '25')[1] else None")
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
                    fields.append(f"'has_header': {'not (' + boolean + ')' if option == 'FirstRowData' else boolean}")
                elif option == "ImportLine" and input_side:
                    field = "action_skip_rows" if dynamic_format else "skip_rows"
                    fields.append(f"{field!r}: max(int({value} or 1) - 1, 0)")
                elif option == "Delimeter" and (fmt == "csv" or dynamic_format):
                    field = "_action_delimiter" if dynamic_format else "delimiter"
                    fields.append(f"{field!r}: '\\t' if {value} == r'\\t' else "
                                  f"('' if {value} == r'\\0' else ({value} or ','))")
                elif option == "OutputOption" and dynamic_format and not input_side:
                    fields.append(f"'_action_output_option': {value}")
                elif option == "OutputOption" and fmt == "excel" and not input_side:
                    fields.append(f"'_action_output_option': {value}")
                elif option == "ForceQuotes" and (fmt == "csv" or dynamic_format) and not input_side:
                    field = "_action_quote_mode" if dynamic_format else "quote_mode"
                    fields.append(f"{field!r}: str({value}).strip().casefold()")
                else:
                    raise UnsupportedLowering(f"Unsupported dynamic {node.tool_type} option at {binding['native_destination']}")
        return "{" + ", ".join(fields) + "}" if fields else "None"

    def _link_operations(self) -> dict[str, str]:
        from alteryx2python.tools.delivery import run_checked_command
        from alteryx2python.file_capabilities import split_table_reference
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

    def _stage_name(self, node: NodeIR, cfg: dict[str, Any]) -> str:
        ann = _annotation_name(node)
        if ann:
            return ann
        kind = node.tool_type
        if kind == "Select":
            cols = [
                f.get("rename") or f["source"]
                for f in cfg.get("select_fields", [])
                if f.get("selected", True) and f.get("source") != "*Unknown"
            ]
            return "select_" + "_and_".join(cols[:2]) if cols else "select_columns"
        if kind == "Formula":
            cols = [f["field"] for f in cfg.get("formula_fields", []) if f.get("enabled", True)]
            return "compute_" + "_and_".join(cols[:2]) if cols else "compute_fields"
        if kind == "Filter":
            return "filter_rows"
        if kind == "Summarize":
            cols = [f["field"] for f in cfg.get("summarize_fields", []) if f.get("action") == "GroupBy"]
            return "summarize_by_" + "_and_".join(cols[:2]) if cols else "summarize_rows"
        if kind == "Sort":
            cols = [f["field"] for f in cfg.get("sort_fields", [])]
            return "sort_by_" + "_and_".join(cols[:2]) if cols else "sort_rows"
        if kind == "Join":
            from alteryx2python.tools.join import join_keys

            left = "_and_".join(map(_field_name, join_keys(cfg, "Left")))
            right = "_and_".join(map(_field_name, join_keys(cfg, "Right")))
            if not left or not right or cfg.get("by_position"):
                return "join_by_position"
            return f"join_on_{left}" if left == right else f"join_{left}_to_{right}"
        if kind == "MultiRowFormula":
            from alteryx2python.tools.multirowformula import _target_field

            return "compute_" + _field_name(_target_field(cfg))
        if kind == "CrossTab":
            return f"crosstab_{_field_name(cfg.get('data_field') or 'values')}_by_{_field_name(cfg.get('header_field') or 'category')}"
        if kind == "DynamicRename":
            return "rename_fields_by_" + _field_name(cfg.get("rename_mode") or "configuration")
        if kind == "Union":
            return "union_streams"
        if kind == "Unique":
            return "deduplicate_rows"
        if kind == "DynamicInput":
            field = cfg.get("read_list_field")
            return f"load_{_field_name(str(field))}_files" if field else "load_dynamic_files"
        if kind == "Directory":
            return "list_directory_files"
        return kind.lower()

    @staticmethod
    def _binding_params(bindings, names):
        return {names[key] for binding in bindings
                for key in BindingExpression.from_dict(binding["expression"]).parameters}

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
                nodes = [replace(node, config={"detour_right": right}) if node.node_id == node_id else node
                         for node in self.workflow.nodes]
                _, skipped = detour_exclusions(nodes, self.workflow.edges, dynamic_detours=routes.keys() - {node_id})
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
        guards = container_guards_fn(node, by_id, self.workflow.edges, dynamic_containers=self.dynamic_containers)
        if None in guards:
            return ["False"]
        conds = []
        for guard in guards:
            if guard not in var_by_anchor:
                source, anchor = guard
                raise UnsupportedLowering(f"Control input {source}/{anchor} for node #{node.node_id} is unavailable")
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

    def _emit_grouped_stages(
        self,
        raw_orchestration: list[str],
        compiled_ops: dict[str, _CompiledOp],
        consumers_count: dict[tuple[str, str], int],
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Group linear business derivation blocks (Formula+Filter+Select or Summarize+Sort) cleanly."""
        final_orch: list[str] = []
        mappings: list[dict[str, Any]] = []
        idx = 0

        while idx < len(raw_orchestration):
            line = raw_orchestration[idx]
            if not line.startswith("    __OP__:"):
                final_orch.append(line)
                idx += 1
                continue

            nid = line.split(":", 1)[1]
            first_op = compiled_ops[nid]
            group = [first_op]
            idx += 1

            # Keep branching, guarded, and I/O stages explicit. Combine compatible
            # operations along a single-consumer stream in their original order.
            while not self.debug_trace and idx < len(raw_orchestration) and raw_orchestration[idx].startswith("    __OP__:"):
                next_id = raw_orchestration[idx].split(":", 1)[1]
                cand = compiled_ops[next_id]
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
                if (
                    cand.tool_type == "Sort"
                    and (
                        (prev.tool_type == "Summarize" and len(group) == 1)
                        or (
                            prev.can_inline_linear
                            and all(g.tool_type in {"Select", "Formula", "Filter", "DataCleansing", "RecordID", "AutoField"} for g in group)
                            and sum(len(g.body_lines) for g in group) + len(cand.body_lines) <= 32
                        )
                    )
                ):
                    group.append(cand)
                    idx += 1
                    break

                if (
                    prev.can_inline_linear
                    and cand.can_inline_linear
                    and prev.tool_type in {"Select", "Formula", "Filter", "DataCleansing", "RecordID", "AutoField"}
                    and cand.tool_type in {"Select", "Formula", "Filter", "DataCleansing", "RecordID", "AutoField"}
                    and sum(len(g.body_lines) for g in group) + len(cand.body_lines) <= 36
                ):
                    group.append(cand)
                    idx += 1
                    continue

                break

            if len(group) == 1:
                fn_code = self._render_single_stage(first_op)
                self.stage_defs.append((first_op.func_name, [first_op.node_id], fn_code))
                final_orch.extend(self._render_stage_call(first_op))
                mappings.append({
                    "node_id": first_op.node_id,
                    "source_tool_id": first_op.source_tool_id,
                    "tool_type": first_op.tool_type,
                    "function": first_op.func_name,
                    "outputs": list(first_op.output_anchors),
                    "variables": dict(zip(first_op.output_anchors, first_op.output_vars)),
                })
            else:
                fn_name, fn_code, combined_op = self._render_fused_stage(group)
                self.stage_defs.append((fn_name, [g.node_id for g in group], fn_code))
                final_orch.extend(self._render_stage_call(combined_op))
                for g in group:
                    mappings.append({
                        "node_id": g.node_id,
                        "source_tool_id": g.source_tool_id,
                        "tool_type": g.tool_type,
                        "function": fn_name,
                        "stage_boundary": g is group[-1],
                        "outputs": list(g.output_anchors),
                        "variables": dict(zip(g.output_anchors, g.output_vars)),
                    })

        return final_orch, mappings

    def _render_single_stage(self, op: _CompiledOp) -> str:
        pos_args = [f"{a}: pd.DataFrame" for a in op.arg_names.values()]
        kw_args = [*op.runtime_kwargs, *op.param_kwargs]
        sig_parts = list(pos_args)
        if kw_args:
            sig_parts.append("*")
            sig_parts.extend(kw_args)
        ret_ann = "pd.DataFrame" if len(op.output_vars) == 1 else ("tuple[" + ", ".join("pd.DataFrame" for _ in op.output_vars) + "]" if op.output_vars else "None")
        header = f"def {op.func_name}({', '.join(sig_parts)}) -> {ret_ann}:"
        body = textwrap.indent("\n".join([*_stage_docstring(op.audit_summary), *(op.body_lines or ["pass"])]), "    ")
        return f"{header}\n{body}"

    def _render_fused_stage(self, group: list[_CompiledOp]) -> tuple[str, str, _CompiledOp]:
        first, last = group[0], group[-1]
        fn_name = first.func_name
        in_arg = next(iter(first.arg_names.values()))
        all_params = sorted({p for g in group for p in g.param_kwargs})
        all_rt = sorted({r for g in group for r in g.runtime_kwargs})

        body_lines: list[str] = []
        current_var = in_arg
        for step_idx, g in enumerate(group):
            step_arg = next(iter(g.arg_names.values()))
            lines = list(g.body_lines)
            is_last = step_idx == len(group) - 1
            preserved = False
            if step_arg == current_var and lines:
                if is_last:
                    body_lines.extend(lines)
                    preserved = True
                elif lines[-1].startswith("return "):
                    tail_ret = lines[-1][len("return "):].strip()
                    try:
                        tail_mod = ast.parse(f"def _t():\n    return {tail_ret}\n")
                        if len(tail_mod.body[0].body) == 1 and isinstance(tail_mod.body[0].body[0], ast.Return):
                            body_lines.extend(lines[:-1])
                            if tail_ret != "df":
                                body_lines.append(f"df = {tail_ret}")
                            current_var = "df"
                            preserved = True
                    except SyntaxError:
                        preserved = False
            if preserved:
                continue
            # Rename step's input variable to current_var cleanly via AST
            step_mod = ast.parse("def _tmp():\n" + textwrap.indent("\n".join(lines), "    "))
            fn_ast = step_mod.body[0]

            class _Rebind(ast.NodeTransformer):
                def visit_Name(self, n: ast.Name):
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

    def _render_stage_call(self, op: _CompiledOp) -> list[str]:
        pos_vals = list(op.input_vars.values())
        kw_vals = [*(f"{r}={r}" for r in op.runtime_kwargs), *(f'{p}=params[{p!r}]' for p in op.param_kwargs)]
        all_args = [*pos_vals, *kw_vals]
        if self.is_macro or op.tool_type in {"MacroInput", "MacroBoundaryInput", "MacroOutput"}:
            call_expr = f"{op.func_name}({', '.join(all_args)})"
        else:
            arg_tail = (", " + ", ".join(all_args)) if all_args else ""
            self.stage_audit[op.func_name] = (op.audit_label, op.audit_summary)
            call_expr = f"run_stage({op.func_name}{arg_tail})"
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
        traces = self._trace_lines(op.node_id, op.output_anchors, op.output_vars)
        if not op.guards:
            return [*call_lines, *traces]
        lines = [f"    if {' and '.join(op.guards)}:", *call_lines]
        lines.extend("    " + line for line in traces)
        if op.output_vars or not self.is_macro:
            lines.append("    else:")
            if not self.is_macro:
                lines.append("        if audit is not None:")
                lines.append(f"            audit.skip_stage({op.func_name})")
            if op.output_vars:
                fallback_src = next(iter(op.input_vars.values()), None)
                for v in op.output_vars:
                    if op.detour_guarded or op.tool_type == "Detour":
                        lines.append(f"        {v} = None")
                    else:
                        lines.append(f"        {v} = {fallback_src}.iloc[:0].copy()" if fallback_src else f"        {v} = pd.DataFrame()")
        return lines

    def _trace_lines(self, node_id, anchors, variables) -> list[str]:
        if not self.debug_trace or not anchors:
            return []
        frames = dict(zip(anchors, variables))
        callbacks = [(node_id, anchor, variable) for anchor, variable in frames.items()]
        callbacks.extend((caller, output, frames[anchor])
                         for anchor, caller, output in self.trace_anchor_aliases.get(node_id, ()) if anchor in frames)
        lines = ["    if trace_hook is not None:"]
        for owner, anchor, variable in callbacks:
            if (node_id, anchor) in self.detour_anchors:
                lines.append(f"        if {variable} is not None:")
                lines.append(f"            trace_hook({owner!r}, {anchor!r}, {variable})")
            else:
                lines.append(f"        trace_hook({owner!r}, {anchor!r}, {variable})")
        return lines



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
    ) -> PackageArtifact:
        log_event_ids = tuple(log_event_ids)
        original = deepcopy(workflow)

        if optimization_level not in {0, 2}:
            raise ValueError("Target optimization level must be 0 or 2")
        if semantics not in {"strict", "modern"}:
            raise ValueError("Target semantics must be 'strict' or 'modern'")
        if parameter_mode != "dynamic":
            raise UnsupportedLowering("Phase 2 packages require dynamic parameter bindings")
        if workflow.metadata.get("configuration_applied"):
            raise UnsupportedLowering("Phase 2 requires workflow IR before app answers are applied")
        if workflow.source_xml and any(node.tool_type == "ControlContainer" for node in workflow.nodes):
            from alteryx2python.runtime.executor import workflow_uses_amp

            properties = ET.fromstring(workflow.source_xml).find("Properties")
            if properties is not None and (
                properties.find("RunWithE2") is not None
                or properties.find("RuntimeProperties/EnableEngine2") is not None
            ) and not workflow_uses_amp(workflow.source_xml):
                raise UnsupportedLowering("Control Containers require AMP")
        for node in workflow.nodes:
            cfg = node.config.get("normalized", node.config)
            if node.tool_type == "DynamicInput" and str(cfg.get("read_list_field", "")).startswith("__a2p_path_"):
                raise UnsupportedLowering(
                    f"DynamicInput #{node.node_id} uses a replay-only path field. Compile the original workflow."
                )
        prepared, param_exprs, param_specs = prepare_parameters(workflow, answers, constants, bind_for_package=True)
        if portable_staged_inputs:
            from alteryx2python.input_bindings import portable_staging_bindings

            parameterized = {
                item["node_id"] for item in prepared.metadata.get("parameter_bindings", []) if item["kind"] == "file"
            }
            portable = {node: value for node, value in portable_staging_bindings(prepared).items()
                        if node not in parameterized}
            input_bindings = {**portable, **(input_bindings or {})}
        if input_bindings:
            from alteryx2python.input_bindings import apply_input_bindings

            apply_input_bindings(prepared, input_bindings)
            for key in ("parameter_bindings", "action_bindings"):
                prepared.metadata[key] = [
                    item for item in prepared.metadata.get(key, [])
                    if item["kind"] != "file" or item["node_id"] not in input_bindings
                ]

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
    ) -> PackageArtifact:
        config_spec = extract_config(
            opt,
            original_workflow=original,
            delivery_profile=delivery_profile,
            log_event_ids=log_event_ids,
        )

        macro_specs = {**opt.reusable_macros, **opt.loop_macros}
        macro_configs = {
            key: extract_config(OptimizationResult(
                workflow=spec.workflow,
                parameters=spec.parameters,
                parameter_bindings=spec.workflow.metadata.get("parameter_bindings", []),
            ), delivery_profile=delivery_profile)
            for key, spec in macro_specs.items()
        }
        _append_macro_bindings(opt, config_spec, macro_configs)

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
            semantics=semantics,
            macro_configs=macro_configs,
        )
        formats = {entry.get("format", "") for entry in config_spec.outputs.values()}
        emitter.needs_render_html = "render_html" in formats
        emitter.needs_render_xlsx = "render_xlsx" in formats
        emitter.needs_render_pdf = "render_pdf" in formats
        emitter.needs_email = any(fmt.startswith("email_") for fmt in formats)
        pipeline_py, node_mappings = emitter.compile_pipeline()

        # Emit macro modules ONLY when reusable or loop macros exist
        macro_files: dict[str, str] = {}
        if opt.reusable_macros or opt.loop_macros:
            macro_files["macros/__init__.py"] = '"""Reusable and iterative/batch macro modules."""\n'
            for key in (*sorted(opt.reusable_macros), *sorted(opt.loop_macros)):
                macro = macro_specs[key]
                render = self._render_loop_macro_module if key in opt.loop_macros else self._render_reusable_macro_module
                try:
                    macro_files[f"macros/{key}.py"] = render(
                        macro, helper_linker, delivery_profile, amp_engine, opt, macro_configs, semantics=semantics)
                except UnsupportedLowering as error:
                    error.macro_call_sites = _macro_call_sites(opt, key)
                    raise

        config_toml = config_spec.to_toml()
        import tomllib

        config_yaml = {
            **tomllib.loads(config_toml),
            "profile": {"adapter": "local_fs"},
        }
        files: dict[str, str] = {
            "__init__.py": render_init_py(),
            "__main__.py": render_main_py(),
            "config.toml": config_toml,
            "config.yaml": json.dumps(config_yaml, ensure_ascii=False, indent=2) + "\n",
            "audit_utils.py": render_audit_utils_py(emitter.stage_audit),
            "pipeline.py": pipeline_py,
            "transforms.py": emitter.transforms_source,
            "canonical.ir.json": json.dumps(emitter.canonical_plan.to_dict(), indent=2, ensure_ascii=False) + "\n",
            "runner.py": emitter.runner_source,
            "cli.py": render_cli_py(config_spec),
            "io_utils.py": render_io_utils_py(
                config_spec,
                needs_excel_in=emitter.needs_excel_in,
                needs_excel_out=emitter.needs_excel_out,
                needs_render_html=emitter.needs_render_html,
                needs_render_xlsx=emitter.needs_render_xlsx,
                needs_render_pdf=emitter.needs_render_pdf,
                needs_email=emitter.needs_email,
                needs_commands=emitter.needs_commands,
                needs_events=bool(config_spec.events),
            ),
        }
        files.update(render_io_adapters())

        if helper_linker.definitions:
            files["helpers.py"] = '"""Specialized pure helper routines."""\n\n' + helper_linker.render() + "\n"

        if (any(entry.get("format") == "yxdb" for entry in config_spec.inputs.values())
                or any(key.startswith("dynamic_input_") and entry.get("expected_suffix") == ".yxdb"
                       for key, entry in config_spec.operations.items())):
            from alteryx2python import yxdb_amp

            decoder = Path(yxdb_amp.__file__).read_text(encoding="utf-8")
            _, _, implementation = decoder.split('"""', 2)
            files["_yxdb_amp.py"] = '"""Decode AMP YXDB data."""\n' + implementation

        files.update(macro_files)
        files.update(config_spec.reference_files)

        # Safety gate: zero project imports or graph/expression interpreters in any generated .py file!
        forbidden_tokens = ("run_workflow_graph", "WorkflowContext", "NODE_DATA", "EDGE_DATA", "evaluate_expression", "parse_expression")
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

        # Attach provenance mapping for eliminated/fused source nodes so `demo deliver` can locate every original node_id!
        mapped_by_id = {m["node_id"]: m for m in node_mappings}
        for orig_id, prov in opt.provenance.items():
            if orig_id in mapped_by_id:
                continue
            target_id = prov.get("target_node_id")
            target_entry = mapped_by_id.get(target_id) if target_id else None
            node_mappings.append({
                "node_id": orig_id,
                "source_tool_id": orig_id,
                "tool_type": prov.get("reason", "optimized"),
                "function": target_entry["function"] if target_entry else "transform",
                "line": target_entry["line"] if target_entry else 1,
                "file": target_entry["file"] if target_entry else "pipeline.py",
                "optimization": prov,
                "outputs": [],
                "variables": {},
            })

        from alteryx2python.runtime.app_config import FILE_QUESTIONS

        file_hashes = {k: hashlib.sha256(v.encode("utf-8")).hexdigest() for k, v in sorted(files.items())}
        manifest: dict[str, Any] = {
            "format_version": 2,
            "template_version": PACKAGE_TEMPLATE_VERSION,
            "artifact_kind": "package",
            "entrypoint": "pipeline.py",
            "cli_entrypoint": "cli.py",
            "config_file": "config.toml",
            "transforms_file": "transforms.py",
            "workflow_id": original.workflow_id,
            "source_sha256": original.source_hash,
            "generated_sha256": file_hashes["pipeline.py"],
            "file_sha256": file_hashes,
            "delivery_profile": delivery_profile,
            "config_schema": config_spec.to_dict(),
            "clock_parameter": config_spec.python_param_names.get("__as_of__"),
            "file_parameters": sorted(key for key, meta in config_spec.parameter_meta.items()
                                      if meta.get("kind") in FILE_QUESTIONS),
            "parameter_mode": "dynamic",
            "semantics": semantics,
            "optimization_level": 0 if debug_trace else 2,
            "runtime_facts_used": bool(runtime_facts),
            "optimization_provenance": opt.provenance,
            "native_equivalence": "unverified",
            "python_differential": "unverified",
            "nodes": sorted(node_mappings, key=lambda x: str(x["node_id"])),
        }
        return PackageArtifact(
            files=files,
            manifest=manifest,
            workflow=original,
            config_spec=config_spec,
        )

    def _render_reusable_macro_module(
        self,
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
        return self._adapt_macro_body_module(
            body_py, spec.workflow, spec.input_anchors, spec.output_anchors, stages,
        ) + "\n".join(wrapper) + "\n"

    def _render_loop_macro_module(
        self,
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
        adapted = self._adapt_macro_body_module(body_py, spec.workflow, spec.input_anchors, all_outs, stages, as_dict=True)

        in_args = [f"_macro_input_{index}" for index in range(len(spec.input_anchors))]
        if spec.kind == "batch":
            from alteryx2python.tools.select import _expected_output_columns

            control_parameters = {name: sub_cfg.python_param_names[name] for name in spec.control_parameters}
            output_columns = {name: spec.output_columns.get(name, []) for name in all_outs}
            for node in spec.workflow.nodes:
                if node.tool_type != "MacroOutput":
                    continue
                name = node.config.get("normalized", node.config).get("name") or "Output"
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
                end = [f"results = [{concat_batch}(frames, {spec.output_mode!r}) for frames in collected.values()]",
                       "return results[0] if len(results) == 1 else tuple(results)"]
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

        iter_in_idx = spec.input_anchors.index(spec.iteration_input) if spec.iteration_input in spec.input_anchors else 0
        iter_var = in_args[iter_in_idx] if in_args else "iter_df"
        signature = ", ".join([*(f"{a}: pd.DataFrame" for a in in_args), "*", "_macro_scope=None"])
        scope_setup = textwrap.indent("\n".join(_macro_scope_setup(spec, sub_cfg)), " " * 12)
        loop_fn = textwrap.dedent(
            f'''

            def run_{spec.macro_key}_iterative({signature}):
{scope_setup}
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
            '''
        )
        return adapted + loop_fn

    def _adapt_macro_body_module(
        self,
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
            cfg_name = m_out.config.get("normalized", m_out.config).get("name") or (
                output_anchors[idx] if idx < len(output_anchors) else "Output"
            )
            out_name_to_id[cfg_name] = m_out.node_id

        tree = ast.parse(body_py)
        for statement in ast.walk(tree):
            if (isinstance(statement, ast.ImportFrom) and statement.level == 1
                    and statement.module and statement.module.startswith("macros.")):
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
                    if isinstance(stmt, ast.ImportFrom) and stmt.module in {"helpers", "io_utils"} and stmt.level == 1:
                        stmt.level = 2

        stage_by_id = {stage["node_id"]: stage["function"] for stage in stages}
        for idx, m_in in enumerate(in_nodes):
            if idx >= len(in_arg_names) or m_in.node_id not in stage_by_id:
                continue
            in_name = m_in.config.get("normalized", m_in.config).get("name")
            fn_by_node_id[stage_by_id[m_in.node_id]] = anchor_to_arg.get(in_name, in_arg_names[idx])

        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "run_pipeline":
                node.name = "_run_macro_body"
                node.args.args.extend(ast.arg(arg=name) for name in in_arg_names)

                ret_stmt = node.body[-1]
                frame_var_by_nid: dict[str, str] = {}
                if isinstance(ret_stmt, ast.Return) and isinstance(ret_stmt.value, ast.Dict):
                    for k_node, v_node in zip(ret_stmt.value.keys, ret_stmt.value.values):
                        if isinstance(k_node, ast.Constant) and k_node.value == "frames" and isinstance(v_node, ast.Dict):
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
                            func=ast.Attribute(value=ast.Name(id=mapped_arg, ctx=ast.Load()), attr="copy", ctx=ast.Load()),
                            args=[],
                            keywords=[],
                        )
                out_vars: dict[str, str] = {}
                for o_name in output_anchors:
                    nid = out_name_to_id.get(o_name)
                    if nid and nid in frame_var_by_nid:
                        out_vars[o_name] = frame_var_by_nid[nid]
                    else:
                        raise UnsupportedLowering(f"Unmapped macro output anchor {o_name!r} in {macro_wf.source_file}")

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
                        elts=[ast.Name(id=v, ctx=ast.Load()) for v in out_vars.values()],
                        ctx=ast.Load(),
                    )
                node.body[-1] = ast.Return(value=ret_expr)

        return ast.unparse(ast.fix_missing_locations(tree)) + "\n"
