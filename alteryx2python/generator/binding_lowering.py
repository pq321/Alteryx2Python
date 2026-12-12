"""Bindings shared by the script and package generators."""

from __future__ import annotations

import ast
import hashlib
import inspect
import textwrap

from alteryx2python.generator.action_bindings import emit_binding_expression
from alteryx2python.generator.source_linker import SourceLinker, UnsupportedLowering, strip_annotations


class BindingSourceLinker(SourceLinker):
    """Link the audited, pure Wave 1 boundary functions omitted by the legacy linker."""

    _EXTRA_HELPERS = {
        "alteryx2python.app_bindings": {
            "apply_macro_input_field_map",
            "parse_action_field_list",
            "parse_text_action_rows",
            "select_field_states",
            "_field_list",
        },
        "alteryx2python.generator.action_bindings": {
            "apply_select_field_states",
            "build_action_field_list",
            "serialize_action_list",
            "validate_action",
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

    edits = {
        tuple(binding["path"][1:]): binding["expression"]
        for binding in bindings
        if binding["path"][0] == root
    }

    def render(value, path):
        if path in edits:
            return emit_action_code(edits[path], names, linker)
        children = [
            candidate[len(path)]
            for candidate in edits
            if len(candidate) > len(path) and candidate[: len(path)] == path
        ]
        if not children:
            return repr(value)
        if isinstance(value, list):
            return "[" + ", ".join(render(item, (*path, index)) for index, item in enumerate(value)) + "]"
        if isinstance(value, dict) or value is None:
            value = value or {}
            return (
                "{"
                + ", ".join(
                    f"{key!r}: {render(value.get(key), (*path, key))}"
                    for key in dict.fromkeys((*value, *children))
                )
                + "}"
            )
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
        return [
            f"fields = {bound('select_fields')}",
            f"return {kernel}({frame}, fields, order_changed={cfg.get('order_changed')!r}, "
            f"saved_columns={expected!r}, semantics={getattr(compiler, 'semantics', 'strict')!r})",
        ]
    if kind == "Summarize" and "summarize_fields" in roots:
        from alteryx2python.tools.summarize import summarize_frame

        kernel = linker.function(summarize_frame)
        return [f"fields = {bound('summarize_fields')}", f"return {kernel}({frame}, fields, {sort_groups!r})"]
    if kind == "Sort" and roots & {"sort_fields", "sort_locale"}:
        from alteryx2python.tools.sort import _is_ascending, sort_frame, sort_locale_name

        kernel, ascending, locale = map(linker.function, (sort_frame, _is_ascending, sort_locale_name))
        return [
            f"fields = {bound('sort_fields')}",
            f"return {kernel}({frame}, [field['field'] for field in fields], "
            f"[{ascending}(field.get('order', 'Ascending')) for field in fields], {locale}({bound('sort_locale')}))",
        ]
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
    from alteryx2python.generator.python_tool import (
        canonical_python_output_port,
        matching_python_output_anchors,
    )

    matching = matching_python_output_anchors(outputs, connected)
    if missing := set(connected) - matching.keys():
        raise UnsupportedLowering(
            f"Python Tool #{node_id} does not write outputs: {', '.join(sorted(missing))}"
        )
    by_port = {canonical_python_output_port(anchor): anchor for anchor in outputs}
    return {alias: by_port[port] for alias, port in matching.items() if alias != by_port[port]}


# Emitted only when a package needs per-invocation bindings. The callbacks are
# owned by the root runner: all scopes share its adapter, audit and email queue.
