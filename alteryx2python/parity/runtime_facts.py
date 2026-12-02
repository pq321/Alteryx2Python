"""Extract optional, structural runtime facts from Phase 1 execution for Phase 2."""

from __future__ import annotations

from typing import Any

from alteryx2python.ir.models import WorkflowIR
from alteryx2python.tools.field_contracts import STRING_TYPES

_NUMERIC_KINDS = frozenset({"int", "float", "decimal", "bool", "Byte", "Int16", "Int32", "Int64", "Float", "Double", "FixedDecimal", "Bool"})
_TEXT_KINDS = frozenset({"string"}) | STRING_TYPES


def _column_kinds(snapshot: dict[str, Any]) -> dict[str, list[str]]:
    columns = list(snapshot.get("columns") or [])
    by_col: dict[str, set[str]] = {col: set() for col in columns}
    for entry in snapshot.get("schema") or []:
        name = entry.get("name")
        dtype = entry.get("type")
        if name in by_col and dtype:
            by_col[name].add(str(dtype))
    for row in snapshot.get("rows") or []:
        for col, cell in zip(columns, row):
            if isinstance(cell, dict):
                kind = cell.get("kind")
                if kind and kind != "null":
                    by_col[col].add(str(kind))
    return {col: sorted(kinds) for col, kinds in by_col.items()}


def extract_runtime_facts(workflow: WorkflowIR, capture: dict[str, Any] | None) -> dict[str, Any]:
    """Summarize the observed Phase 1 run for diagnostics without exposing raw data.

    Captured columns and Union kinds describe one run. They cannot guarantee
    future inputs have the same schema, field types, widths, or scales.
    """
    if not isinstance(capture, dict) or not capture.get("nodes"):
        return {}

    nodes_data = capture.get("nodes") or {}
    node_output_columns: dict[str, dict[str, list[str]]] = {}
    node_output_kinds: dict[str, dict[str, dict[str, list[str]]]] = {}
    node_row_counts: dict[str, dict[str, int]] = {}
    single_row_nodes: dict[str, dict[str, Any]] = {}
    failed_nodes: list[str] = []

    for node_id, entry in nodes_data.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "failed":
            failed_nodes.append(str(node_id))
        outputs = entry.get("outputs") or {}
        for anchor, snapshot in outputs.items():
            if not isinstance(snapshot, dict) or "columns" not in snapshot:
                continue
            cols = [str(col) for col in snapshot.get("columns") or []]
            rows = snapshot.get("rows") or []
            node_output_columns.setdefault(str(node_id), {})[str(anchor)] = cols
            node_output_kinds.setdefault(str(node_id), {})[str(anchor)] = _column_kinds(snapshot)
            node_row_counts.setdefault(str(node_id), {})[str(anchor)] = len(rows)
            if len(rows) == 1 and anchor == "Output":
                single_row_nodes[str(node_id)] = {"anchor": str(anchor), "columns": cols}

    incoming_by_node: dict[str, list[tuple[str, str]]] = {}
    for edge in workflow.edges:
        incoming_by_node.setdefault(edge.target_node_id, []).append((edge.source_node_id, edge.source_anchor))

    union_mixed_columns: dict[str, list[str]] = {}
    union_homogeneous_nodes: list[str] = []

    for node in workflow.nodes:
        if node.tool_type != "Union":
            continue
        entry = nodes_data.get(node.node_id)
        if not isinstance(entry, dict) or entry.get("status") != "success":
            continue
        incoming = incoming_by_node.get(node.node_id, [])
        if not incoming:
            continue
        all_observed = True
        col_kinds_across: dict[str, set[str]] = {}
        for src_id, src_anchor in incoming:
            src_kinds = node_output_kinds.get(src_id, {}).get(src_anchor)
            if src_kinds is None:
                all_observed = False
                break
            for col, kinds in src_kinds.items():
                col_kinds_across.setdefault(col, set()).update(kinds)
        if not all_observed:
            continue
        mixed = sorted(
            col
            for col, kinds in col_kinds_across.items()
            if (kinds & _TEXT_KINDS) and (kinds & _NUMERIC_KINDS)
        )
        if mixed:
            union_mixed_columns[node.node_id] = mixed
        else:
            union_homogeneous_nodes.append(node.node_id)

    return {
        "phase_one_status": capture.get("status"),
        "node_output_columns": node_output_columns,
        "node_output_kinds": node_output_kinds,
        "node_row_counts": node_row_counts,
        "single_row_nodes": single_row_nodes,
        "union_mixed_columns": union_mixed_columns,
        "union_homogeneous_nodes": sorted(union_homogeneous_nodes),
        "failed_nodes": sorted(failed_nodes),
    }
