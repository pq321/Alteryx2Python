"""Simplify static column operations without crossing dynamic or effectful boundaries."""

from __future__ import annotations

import re
from collections import defaultdict
from copy import deepcopy
from dataclasses import replace
from typing import Any

from alteryx2python.expressions.ast import BinaryExpression, FieldReference, LiteralExpression
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.generator.scalar import referenced_fields
from alteryx2python.ir.models import NodeIR, WorkflowIR
from alteryx2python.runtime.executor import _topological_order

_NUMBERS = {"Double", "Float", "float64", "Byte", "Int16", "Int32", "Int64", "int64"}
_PASS_THROUGH = {"Filter", "Sort", "Unique", "Sample"}


def _safe_unused(expr, field, schema):
    """Only discard calculations whose evaluation and cast cannot reject a record."""
    dtype = field.get("type")
    if isinstance(expr, LiteralExpression) and type(expr.value) is int:
        if dtype in {"Byte", "Int16", "Int32", "Int64", "int64"}:
            return 0 <= expr.value <= 255
    if dtype not in {None, "", "Double", "float64"}:
        return False

    def numeric(node):
        if isinstance(node, LiteralExpression):
            return type(node.value) in (int, float) and abs(node.value) <= 2**53
        if isinstance(node, FieldReference):
            return schema.get(node.name) in _NUMBERS
        return (
            isinstance(node, BinaryExpression)
            and node.operator in {"+", "-", "*"}
            and numeric(node.left)
            and numeric(node.right)
        )

    return numeric(expr)


def _plain_projection(node, upstream):
    """A closed upstream is essential: saved schemas can omit future input columns."""
    cfg = node.normalized_config
    if upstream is None or cfg.get("order_changed") is not False or node.expected_output_schema:
        return False
    fields = [f for f in cfg.get("select_fields", []) if f.get("selected", True)]
    return (
        len(fields) == len(upstream)
        and bool(fields)
        and all(
            not f.get("dtype") and not f.get("forced") and not f.get("explicit_rename")
            and f.get("rename", f["source"]) == f["source"]
            for f in fields
        )
        and {f["source"] for f in fields} == upstream.keys()
    )


def _static_schema(node, upstream):
    cfg = node.normalized_config
    if node.tool_type == "Select":
        fields = [f for f in cfg.get("select_fields", []) if f.get("selected", True)]
        if not fields or any(f["source"] == "*Unknown" for f in fields):
            return None
        result = {
            f.get("rename", f["source"]): f.get("dtype") or (upstream or {}).get(f["source"]) for f in fields
        }
        if len({name.casefold() for name in result}) == len(fields):
            return result
    elif upstream is not None:
        if node.tool_type in _PASS_THROUGH:
            return upstream
        if node.tool_type == "Formula":
            result = dict(upstream)
            for f in cfg.get("formula_fields", []):
                if f.get("enabled", True):
                    result[f["field"]] = f.get("type")
            if len({name.casefold() for name in result}) == len(result):
                return result
    return None


def _expression(expressions, node, path, text):
    bound = expressions.get((node.node_id, path))
    return bound if bound is not None else parse_expression(text)


def _read_fields(expr):
    return {name.casefold() for name in referenced_fields(expr)}


def _arithmetic(expr):
    if isinstance(expr, LiteralExpression):
        return type(expr.value) in {float, int}
    if isinstance(expr, FieldReference):
        return not expr.name.startswith(("%", "Question.", "Engine.", "User."))
    return (
        isinstance(expr, BinaryExpression)
        and expr.operator in {"+", "-", "*", "/"}
        and _arithmetic(expr.left)
        and _arithmetic(expr.right)
    )


def repeated_terms(assignments, *, whole_only=False):
    """Identify repeatable eager arithmetic by expression and input field versions."""
    from alteryx2python.generator.stage_names import _field_name

    versions = defaultdict(int)
    uses = defaultdict(list)
    for index, (target, expr) in enumerate(assignments):
        if _arithmetic(expr):
            term = expr
            while isinstance(term, BinaryExpression):
                reads = sorted(_read_fields(term))
                if reads:
                    key = repr(term), tuple(versions[name] for name in reads)
                    uses[key].append((index, term, target))
                if whole_only:
                    break
                # A left subtree can be lifted without changing evaluation order.
                term = term.left
        versions[target.casefold()] += 1

    result = defaultdict(list)
    reserved = set()
    for occurrences in uses.values():
        if len(occurrences) < 2:
            continue
        _, term, target = occurrences[0]
        stem = "_raw_" + _field_name(target)
        name = stem
        suffix = 1
        while name in reserved:
            suffix += 1
            name = f"{stem}_{suffix}"
        reserved.add(name)
        for index, expr, _ in occurrences:
            result[index].append((expr, name))
    return result


def _repeated_after_projection(node, by_id, outgoing, blocked, before, expressions):
    """An identical downstream calculation still reports invalid operands."""
    if before is None or len(outgoing[node.node_id]) != 1:
        return False
    projection = by_id[outgoing[node.node_id][0].target_node_id]
    if projection.tool_type != "Select" or len(outgoing[projection.node_id]) != 1:
        return False
    following = by_id[outgoing[projection.node_id][0].target_node_id]
    if following.tool_type != "Formula" or {projection.node_id, following.node_id} & blocked:
        return False
    fields = node.normalized_config.get("formula_fields", [])
    later = following.normalized_config.get("formula_fields", [])
    if (
        len(fields) != 1
        or not fields[0].get("enabled", True)
        or not later
        or not later[0].get("enabled", True)
    ):
        return False
    if any((n.node_id, ("formula_fields", 0, "expression")) in expressions for n in (node, following)):
        return False
    field, other = fields[0], later[0]
    if any(field.get(k) != other.get(k) for k in ("expression", "type", "size")):
        return False
    expr = parse_expression(field["expression"])
    if not _arithmetic(expr) or field["field"] in before or field["field"].casefold() in _read_fields(expr):
        return False
    selected = [f for f in projection.normalized_config.get("select_fields", []) if f.get("selected", True)]
    unchanged = {
        f["source"] for f in selected if not f.get("dtype") and f.get("rename", f["source"]) == f["source"]
    }
    return len(unchanged) == len(selected) and set(referenced_fields(expr)) <= unchanged <= before.keys()


def _formula_demand(node, needed, before, expressions, repeated):
    fields = node.normalized_config.get("formula_fields", [])
    schema = dict(before or {})
    ops = []
    for index, f in enumerate(fields):
        if not f.get("enabled", True):
            continue
        path = ("formula_fields", index, "expression")
        expr = _expression(expressions, node, path, f["expression"])
        name = f["field"]
        safe = _safe_unused(expr, f, schema)
        if name in schema and schema[name] not in _NUMBERS:
            safe = False
        ops.append((index, name, _read_fields(expr), safe, name in schema))
        schema[name] = f.get("type")

    live = set(needed)
    slots = set()
    skipped = set()
    for index, name, reads, safe, existing in reversed(ops):
        key = name.casefold()
        # A first assignment to a new column fixes its position even when overwritten.
        if key not in live and (safe or repeated) and (key not in needed or existing):
            skipped.add(index)
            continue
        if key in needed and existing and before is not None and name in before:
            # Preserve the input slot. A later assignment must not move the column.
            slots.add(key)
        live.discard(key)
        live.update(reads)
    if skipped:
        kept = []
        for index, f in enumerate(fields):
            bound = expressions.pop((node.node_id, ("formula_fields", index, "expression")), None)
            if index not in skipped:
                if bound is not None:
                    expressions[node.node_id, ("formula_fields", len(kept), "expression")] = bound
                kept.append(f)
        node.normalized_config["formula_fields"] = kept
    return live | slots, bool(skipped)


def _input_demand(node, needed, before, expressions, repeated):
    """None means all fields. Every branch contributes to its producer's demand."""
    cfg = node.normalized_config
    kind = node.tool_type
    if kind == "Select":
        fields = cfg.get("select_fields", [])
        selected = [f for f in fields if f.get("selected", True)]
        if not selected or any(f["source"] == "*Unknown" or f["source"].casefold().startswith("input_#")
                               for f in selected):
            return None, False
        names = {(f.get("rename") or f["source"]).casefold() for f in selected}
        if len(names) != len(selected):
            return None, False
        changed = False
        if needed is not None and names & needed:
            for f in selected:
                if (
                    not f.get("dtype")
                    and not f.get("forced")
                    and (f.get("rename") or f["source"]).casefold() not in needed
                ):
                    f["selected"] = False
                    changed = True
        return {f["source"].casefold() for f in selected if f.get("selected", True)}, changed
    if kind == "Summarize":
        fields = cfg.get("summarize_fields", [])
        if fields and all(f.get("field") for f in fields):
            return {f["field"].casefold() for f in fields}, False
    if needed is None:
        return None, False
    if kind == "Formula":
        return _formula_demand(node, needed, before, expressions, repeated)
    if kind == "Filter" and cfg.get("expression") and not cfg.get("simple_field"):
        expr = _expression(expressions, node, ("expression",), cfg["expression"])
        return needed | _read_fields(expr), False
    if kind == "Sort":
        return needed | {f["field"].casefold() for f in cfg.get("sort_fields", [])}, False
    if kind == "Unique" and cfg.get("unique_fields"):
        return needed | {f.casefold() for f in cfg["unique_fields"]}, False
    if kind in {"RecordID", "Sample"}:
        return needed | {f.casefold() for f in cfg.get("group_fields", [])}, False
    return None, False


def _merge(first, second, workflow, expressions):
    cfg1, cfg2 = first.normalized_config, second.normalized_config
    kind = first.tool_type
    if kind == "Select":
        # Composing projections discards the first saved schema. A field missing
        # from either saved output needs its own runtime presence check.
        from alteryx2python.tools.select import _expected_output_columns

        for node in (first, second):
            saved = set(_expected_output_columns(node.expected_output_schema))
            if saved and any(
                f.get("selected", True) and f["source"] != "*Unknown"
                and f.get("rename", f["source"]) not in saved
                for f in node.normalized_config.get("select_fields", [])
            ):
                return None
        composed = _compose_select_configs(
            {**cfg1, "expected_output_schema": first.expected_output_schema},
            cfg2,
        )
        if composed is None:
            return None
        first.normalized_config = composed
        first.expected_output_schema = deepcopy(second.expected_output_schema)
        return "fused_select_chain"
    if kind == "Sort" and cfg1 == cfg2 and cfg1.get("sort_fields"):
        return "duplicate_stable_sort"
    if kind != "Formula":
        return None
    defaults = workflow.metadata.get("workflow_constants") or {}
    consts1 = first.metadata.get("workflow_constants") or defaults
    consts2 = second.metadata.get("workflow_constants") or defaults
    if not _compatible_formula_constants(cfg1, cfg2, consts1, consts2):
        return None
    if consts1 or consts2:
        first.metadata["workflow_constants"] = {**consts1, **consts2}
    fields = cfg1["formula_fields"]
    for index, field in enumerate(cfg2["formula_fields"]):
        key = (second.node_id, ("formula_fields", index, "expression"))
        if key in expressions:
            expressions[first.node_id, ("formula_fields", len(fields), "expression")] = expressions.pop(key)
        fields.append(field)
    first.expected_output_schema = deepcopy(second.expected_output_schema or first.expected_output_schema)
    return "fused_formula_chain"


def simplify_columns(workflow: WorkflowIR, expressions, blocked, record, *, standalone=False):
    """Propagate field requirements backwards, then compact entire single-consumer chains."""
    if not any(node.tool_type in {"Select", "Formula", "Sort", "Filter"} for node in workflow.nodes):
        return False
    by_id = {n.node_id: n for n in workflow.nodes}
    order = _topological_order(workflow.nodes, workflow.edges)
    incoming, outgoing = defaultdict(list), defaultdict(list)
    for edge in workflow.edges:
        incoming[edge.target_node_id].append(edge)
        outgoing[edge.source_node_id].append(edge)
    blocked = set(blocked)
    schemas = {}
    before = {}
    for key in order:
        node = by_id[key]
        if _container_scope(node, by_id, blocked) or any(
            node.metadata.get(k)
            for k in ("select_parameter", "batch_select_fields", "disabled_parameter", "disabled_binding")
        ):
            blocked.add(key)
        edges = incoming[key]
        before[key] = schemas.get(edges[0].source_node_id) if len(edges) == 1 else None
        schemas[key] = None if key in blocked else _static_schema(node, before[key])

    required = {}
    changed = False
    empty = set()
    for key in reversed(order):
        node = by_id[key]
        downstream = [required[e.target_node_id] for e in outgoing[key]]
        if key in blocked or len(incoming[key]) != 1:
            required[key] = None
            continue
        needed = None if not downstream or None in downstream else set().union(*downstream)
        if node.tool_type == "Formula" and needed is None and schemas[key] is not None:
            needed = {name.casefold() for name in schemas[key]}
        repeated = node.tool_type == "Formula" and _repeated_after_projection(
            node,
            by_id,
            outgoing,
            blocked,
            before[key],
            expressions,
        )
        required[key], pruned = _input_demand(node, needed, before[key], expressions, repeated)
        changed |= pruned
        if (
            pruned
            and node.tool_type == "Formula"
            and not any(f.get("enabled", True) for f in node.normalized_config["formula_fields"])
        ):
            empty.add(key)

    redirects = {}
    for key in order:
        if key in blocked or len(incoming[key]) != 1:
            continue
        node = by_id[key]
        edge = incoming[key][0]
        source = edge.source_node_id
        parent, anchor = redirects.get(source, (source, edge.source_anchor))
        first = by_id[parent]
        if _container_scope(first, by_id) != _container_scope(node, by_id):
            continue
        identity = node.tool_type == "Select" and (
            (not node.expected_output_schema and _is_identity_select(node.normalized_config))
            or _plain_projection(node, before[key])
        )
        if key in empty or (identity and outgoing[key]):
            reason = "unused_formula" if key in empty else "identity_select"
            redirects[key] = parent, anchor
            record(key, parent, "eliminated", reason)
            # A bypass must not turn an earlier fork into a single-consumer stream.
            outgoing[parent] = [e for e in outgoing[parent] if e.target_node_id != key] + outgoing[key]
            continue
        if parent in blocked or first.tool_type != node.tool_type or len(outgoing[parent]) != 1:
            continue
        if node.tool_type == "Filter":
            if (
                standalone
                or not outgoing[key]
                or anchor != "True"
                or any(e.source_anchor != anchor for e in outgoing[key])
                or first.normalized_config != node.normalized_config
                or any(nid in {key, parent} for nid, _ in expressions)
            ):
                continue
            text = node.normalized_config.get("expression")
            if not text or not _static_predicate(parse_expression(text)):
                continue
            reason = "duplicate_filter"
        else:
            reason = _merge(first, node, workflow, expressions)
        if reason:
            redirects[key] = parent, anchor
            outgoing[parent] = outgoing[key]
            record(key, parent, "fused", reason)

    if redirects:
        workflow.nodes = [n for n in workflow.nodes if n.node_id not in redirects]
        workflow.edges = [
            replace(
                e, source_node_id=redirects[e.source_node_id][0], source_anchor=redirects[e.source_node_id][1]
            )
            if e.source_node_id in redirects
            else e
            for e in workflow.edges
            if e.target_node_id not in redirects
        ]
    return changed or bool(redirects)


def _static_predicate(node):
    if isinstance(node, LiteralExpression):
        return True
    if isinstance(node, FieldReference):
        return not node.name.startswith(("%", "Question.", "User.", "Engine."))
    return (
        isinstance(node, BinaryExpression)
        and node.operator in {"=", "==", "!=", ">", "<", ">=", "<=", "AND", "OR"}
        and _static_predicate(node.left)
        and _static_predicate(node.right)
    )


def _container_scope(node: NodeIR, by_id: dict[str, NodeIR], dynamic=()) -> tuple[str, ...]:
    chain: list[str] = []
    current = node.config.get("container_id") or node.normalized_config.get("container_id")
    while current and current in by_id:
        container = by_id[current]
        cfg = container.normalized_config
        is_dynamic = bool(
            container.metadata.get("disabled_parameter") or container.metadata.get("disabled_binding")
        )
        is_disabled = bool(cfg.get("disabled"))
        if container.tool_type == "ControlContainer" or is_dynamic or is_disabled or current in dynamic:
            chain.append(current)
        current = container.config.get("container_id") or cfg.get("container_id")
    return tuple(chain)


def _compatible_formula_constants(
    cfg1: dict[str, Any],
    cfg2: dict[str, Any],
    consts1: dict[str, Any],
    consts2: dict[str, Any],
) -> bool:
    if consts1 == consts2:
        return True
    shared_keys = set(consts1.keys()) & set(consts2.keys())
    conflicting = {k for k in shared_keys if consts1[k] != consts2[k]}
    if not conflicting:
        return True
    for cfg in (cfg1, cfg2):
        for entry in cfg.get("formula_fields", []):
            if not entry.get("enabled", True):
                continue
            text = str(entry.get("expression", ""))
            if any(k in text for k in conflicting):
                return False
    return True


def _is_identity_select(cfg: dict[str, Any]) -> bool:
    fields_list = cfg.get("select_fields", [])
    if not fields_list:
        return False
    if cfg.get("order_changed") or cfg.get("expected_output_schema"):
        return False
    if len(fields_list) == 1:
        f = fields_list[0]
        return (
            f.get("source") == "*Unknown"
            and bool(f.get("selected", True))
            and f.get("rename") in (None, "", "*Unknown")
            and not f.get("dtype")
        )
    return False


def _compose_select_configs(cfg1: dict[str, Any], cfg2: dict[str, Any]) -> dict[str, Any] | None:
    """Compose Select_1 -> Select_2 into a single Select config when lossless."""
    from alteryx2python.tools.select import _normalize_select_fields

    fields1 = _normalize_select_fields(cfg1)
    fields2 = _normalize_select_fields(cfg2)
    if any(field.get("explicit_rename") or field["source"].casefold().startswith("input_#")
           for field in (*fields1, *fields2)):
        return None
    input_fields1 = [f for f in fields1 if f["source"] != "*Unknown"]
    sources1 = {f["source"] for f in input_fields1}
    if len(sources1) != len(input_fields1):
        return None
    unknown1 = any(f["source"] == "*Unknown" and f["selected"] for f in fields1)
    unknown2 = any(f["source"] == "*Unknown" and f["selected"] for f in fields2)
    explicit1 = [f for f in input_fields1 if f["selected"]]
    preserve_first = cfg1.get("order_changed") is False
    preserve_second = cfg2.get("order_changed") is False
    # A second Select that preserves input order must see any reorder by the first.
    if preserve_second and not preserve_first:
        return None
    if unknown2 and (
        (not preserve_first and cfg1.get("expected_output_schema"))
        or (not preserve_second and preserve_first and explicit1)
        or (unknown1 and explicit1)
    ):
        return None

    # Map intermediate column name -> Select_1 explicit entry
    produced_by_1: dict[str, dict[str, Any]] = {}
    dropped_by_1: set[str] = set()
    for f1 in input_fields1:
        if f1["selected"]:
            produced_by_1[str(f1["rename"])] = f1
        else:
            dropped_by_1.add(str(f1["source"]))

    mentioned_in_2 = {str(f2["source"]) for f2 in fields2 if f2["source"] != "*Unknown"}
    composed_fields: list[dict[str, Any]] = []
    excluded_from_unknown: set[str] = set(dropped_by_1)

    for f2 in fields2:
        src2 = str(f2["source"])
        if src2 == "*Unknown":
            if not f2["selected"]:
                continue
            # Expand any explicit Select_1 outputs not mentioned in Select_2
            for mid_name, f1 in produced_by_1.items():
                if mid_name not in mentioned_in_2:
                    composed_fields.append(deepcopy(f1))
                    excluded_from_unknown.add(str(f1["source"]))
            if unknown1:
                composed_fields.append(
                    {
                        "source": "*Unknown",
                        "rename": "*Unknown",
                        "dtype": None,
                        "selected": True,
                        "size": None,
                        "forced": False,
                    }
                )
            continue

        if not f2["selected"]:
            if src2 in produced_by_1:
                excluded_from_unknown.add(str(produced_by_1[src2]["source"]))
            else:
                excluded_from_unknown.add(src2)
            continue

        # f2 is explicitly selected
        if src2 in produced_by_1:
            f1 = produced_by_1[src2]
            dtype1, size1 = f1.get("dtype"), f1.get("size")
            dtype2, size2 = f2.get("dtype"), f2.get("size")
            if dtype1 is not None and dtype2 is not None and (dtype1, size1) != (dtype2, size2):
                # Avoid losing intermediate narrow width/overflow cast semantics
                return None
            final_dtype = dtype2 if dtype2 is not None else dtype1
            final_size = size2 if dtype2 is not None else size1
            composed_fields.append(
                {
                    "source": f1["source"],
                    "rename": f2["rename"],
                    "dtype": final_dtype,
                    "selected": True,
                    "size": final_size,
                    "forced": bool(f1.get("forced") or f2.get("forced")),
                }
            )
            excluded_from_unknown.add(str(f1["source"]))
        else:
            if src2 in sources1 or not unknown1:
                # Select_2 references a column dropped by Select_1 -> let runtime raise missing field error
                return None
            composed_fields.append(deepcopy(f2))
            excluded_from_unknown.add(src2)

    if unknown1 and unknown2:
        already_explicit = {str(f["source"]) for f in composed_fields if f["source"] != "*Unknown"}
        for dropped in sorted(excluded_from_unknown - already_explicit):
            composed_fields.append(
                {
                    "source": dropped,
                    "rename": dropped,
                    "dtype": None,
                    "selected": False,
                    "size": None,
                    "forced": False,
                }
            )

    selected_names = [f["rename"] for f in composed_fields if f["selected"] and f["source"] != "*Unknown"]
    if len(selected_names) != len(set(selected_names)):
        return None
    # Keep an earlier cast if the following projection drops its result.
    # The cast can reject invalid values even when the output is unused.
    retained = {f["source"] for f in composed_fields if f.get("selected", True)}
    if any(f.get("dtype") and f["source"] not in retained for f in explicit1):
        return None
    if not composed_fields:
        return None

    return {
        **cfg2,
        "select_fields": composed_fields,
        # Two order-preserving projections retain the order of surviving source fields.
        "order_changed": not preserve_second,
    }


def standalone_plan(workflow, expressions, bindings):
    """Plan delivery bodies independently of the original per-anchor checkpoints."""
    plan = deepcopy(workflow)
    blocked = set(bindings) | {key for key, _ in expressions}
    for node in workflow.nodes:
        if node.tool_type == "Formula":
            # Keep the original signature for action, clock, and workflow bindings.
            for field in node.normalized_config.get("formula_fields", []):
                text = field.get("expression", "")
                if re.search(
                    r"Question\.|Engine\.|User\.|DateTime(?:Now|Today|Start)|FileExists", text, re.I
                ):
                    blocked.add(node.node_id)
        if node.tool_type == "Select" and node.expected_output_schema:
            blocked.add(node.node_id)

    removed = {}

    def record(key, parent, status, reason):
        removed[key] = {"status": status, "target_node_id": parent, "reason": reason}
        for info in removed.values():
            if info["target_node_id"] == key:
                info["target_node_id"] = parent

    # A removed calculation can make projections on either side adjacent.
    while simplify_columns(plan, {}, blocked, record, standalone=True):
        continue
    originals = {node.node_id: node for node in workflow.nodes}
    changed = {
        node.node_id: node
        for node in plan.nodes
        if node.normalized_config != originals[node.node_id].normalized_config
    }
    return changed, removed
