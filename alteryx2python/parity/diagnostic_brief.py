"""Concise diagnostic brief for parity and Phase 2 troubleshooting.

Preserves real workflow names, sheet names, column names, cell coordinates,
Alteryx expressions, and exact error messages so diverging columns and nodes
can be pinpointed immediately, without dumping bulk business data rows.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path, PureWindowsPath
from typing import Any


def _basename(raw_path: Any) -> str:
    text = str(raw_path or "").strip()
    if not text:
        return ""
    base_part, sep, sheet_part = text.partition("|||")
    name = PureWindowsPath(base_part).name or base_part
    return f"{name}|||{sheet_part}" if sep else name


def _format_config(tool_type: str, config: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(config, dict):
        return {}
    out: dict[str, Any] = {}
    for key in (
        "mode", "output_mode", "set_output_order", "locale", "action",
        "method", "join_by_record_pos", "delimiter", "has_header",
        "first_row_data", "encoding", "code_page", "output_option",
        "update_existing", "num_rows", "null_behavior", "when",
    ):
        if key in config and config[key] not in (None, ""):
            out[key] = config[key]

    if config.get("file"):
        out["file"] = _basename(config["file"])
    if config.get("template_file"):
        out["template_file"] = _basename(config["template_file"])

    if tool_type == "Sort":
        fields = config.get("sort_fields") or config.get("fields") or []
        if isinstance(fields, list):
            out["sort_fields"] = [
                f"{item.get('field')} ({item.get('order', 'Ascending')})"
                for item in fields[:12]
                if isinstance(item, dict)
            ]
    elif tool_type == "Formula":
        exprs = config.get("expressions") or config.get("formula_fields") or config.get("fields") or []
        if isinstance(exprs, list):
            out["expressions"] = [
                {
                    "field": item.get("field"),
                    **({"type": item["type"]} if item.get("type") else {}),
                    "expression": str(item.get("expression", "")).strip()[:240],
                }
                for item in exprs[:10]
                if isinstance(item, dict)
            ]
            if len(exprs) > 10:
                out["expressions_omitted"] = len(exprs) - 10
    elif tool_type == "MultiRowFormula":
        if config.get("field"):
            out["field"] = config["field"]
        if isinstance(config.get("group_by"), list):
            out["group_by"] = config["group_by"][:10]
        if config.get("expression"):
            out["expression"] = str(config["expression"]).strip()[:240]
    elif tool_type == "Filter":
        if config.get("expression"):
            out["expression"] = str(config["expression"]).strip()[:240]
        if isinstance(config.get("simple"), dict):
            out["simple"] = config["simple"]
    elif tool_type in {"Join", "JoinMultiple"}:
        for key in ("left_keys", "right_keys", "keys"):
            if isinstance(config.get(key), list):
                out[key] = config[key][:12]
    elif tool_type == "Summarize":
        fields = config.get("fields") or []
        if isinstance(fields, list):
            out["fields"] = [
                f"{item.get('action', '')}({item.get('field')})"
                + (f" -> {item['rename']}" if item.get("rename") else "")
                for item in fields[:15]
                if isinstance(item, dict)
            ]
            if len(fields) > 15:
                out["fields_omitted"] = len(fields) - 15
    elif tool_type in {"Select", "AutoField"}:
        fields = config.get("select_fields") or config.get("fields") or []
        if isinstance(fields, list):
            out["field_entries"] = len(fields)
            retyped = [
                f"{item.get('source') or item.get('field')}: {item.get('dtype') or item.get('type')}"
                for item in fields
                if isinstance(item, dict) and (item.get("dtype") or item.get("type"))
            ]
            if retyped:
                out["retyped_fields"] = retyped[:12]
    elif tool_type == "DynamicInput":
        if config.get("field"):
            out["field"] = config["field"]
    elif tool_type in {"CrossTab", "Transpose", "Unique", "RunningTotal", "RecordID", "RegEx", "TextToColumns", "DateTime"}:
        for key in ("group_fields", "key_fields", "unique_fields", "running_fields", "methods"):
            if isinstance(config.get(key), list):
                out[key] = config[key][:12]
        for key in ("field", "header_field", "data_field", "field_name", "expression", "pattern"):
            if config.get(key):
                out[key] = str(config[key])[:200]

    if not out:
        out["config_keys"] = sorted(str(k) for k in config.keys())[:20]
    return out


def _classify_blame(
    acceptance: dict[str, Any],
    parity: dict[str, Any] | None,
    export_issue: str | None,
) -> list[str]:
    layers: list[str] = []
    if acceptance.get("designer_blocker") or export_issue:
        layers.append("designer_automation")
    p2_gen_failed = acceptance.get("phase_two_generation") == "failed"
    p2_stage_failed = bool(acceptance.get("phase_two_stage_failure"))
    p2_mismatch = acceptance.get("phase_one_vs_phase_two") == "mismatch"
    native_status = acceptance.get("native_vs_phase_one")
    p1_outcome = acceptance.get("phase_one_outcome")

    if p2_gen_failed or p2_stage_failed or p2_mismatch:
        layers.append("phase_two_compiler")
    if p1_outcome in {"failed", "blocked"} and (parity or {}).get("native_status") == "success":
        layers.append("phase_one_runtime")
    elif native_status == "mismatch":
        layers.append("phase_one_runtime")
    elif native_status == "coarse_match" and not layers:
        artifacts = (parity or {}).get("artifact_differences", [])
        if artifacts and all(item.get("reason") == "excel_numeric_roundoff" for item in artifacts):
            layers.append("workbook_precision_only")
        else:
            layers.append("coarse_match_only")

    if not layers:
        if acceptance.get("status") == "match":
            layers.append("verified_match")
        else:
            layers.append("incomplete_evidence")
    return layers


def _upstream_chain(
    target_id: str,
    edges: list[dict[str, Any]],
    tool_by_id: dict[str, str],
    *,
    max_depth: int = 4,
    max_nodes: int = 8,
) -> list[str]:
    parents: dict[str, list[str]] = defaultdict(list)
    for edge in edges:
        src = str(edge.get("source", ""))
        dst = str(edge.get("target", ""))
        if src and dst and src not in parents[dst]:
            parents[dst].append(src)

    visited: list[str] = []
    seen: set[str] = {target_id}
    frontier = [target_id]
    depth = 0
    while frontier and depth < max_depth and len(visited) < max_nodes:
        next_frontier: list[str] = []
        for current in frontier:
            for parent in sorted(parents.get(current, []), key=lambda x: (len(x), x)):
                if parent not in seen:
                    seen.add(parent)
                    visited.append(parent)
                    next_frontier.append(parent)
                    if len(visited) >= max_nodes:
                        break
        frontier = next_frontier
        depth += 1
    visited.reverse()
    visited.append(target_id)
    return [f"{tool_by_id.get(nid, 'Unknown')} #{nid}" for nid in visited]


def _pick_first_node_mismatch(
    comparisons: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> dict[str, Any] | None:
    mismatches = [
        item for item in comparisons
        if item.get("status") == "mismatch" and not item.get("duplicates_upstream")
    ]
    if not mismatches:
        return None
    mismatched_ids = {str(item["node_id"]) for item in mismatches if item.get("node_id")}
    upstream_of: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        upstream_of[str(edge.get("target", ""))].add(str(edge.get("source", "")))

    def _score(item: dict[str, Any]) -> tuple[int, int, int, str]:
        nid = str(item.get("node_id", ""))
        has_mismatched_parent = 1 if (upstream_of.get(nid, set()) & mismatched_ids) else 0
        is_input = 1 if item.get("direction") == "inputs" else 0
        return (has_mismatched_parent, is_input, len(nid), nid)

    return min(mismatches, key=_score)


def _format_kv_lines(mapping: dict[str, Any], indent: str = "  ") -> list[str]:
    lines: list[str] = []
    for key, value in mapping.items():
        if isinstance(value, list):
            if not value:
                lines.append(f"{indent}- `{key}`: `[]`")
            elif all(isinstance(item, (str, int, float, bool)) for item in value):
                joined = ", ".join(str(item) for item in value)
                lines.append(f"{indent}- `{key}`: `[{joined}]`")
            else:
                lines.append(f"{indent}- `{key}`:")
                for item in value:
                    if isinstance(item, dict):
                        parts = ", ".join(f"{k}={v}" for k, v in item.items())
                        lines.append(f"{indent}  - `{parts}`")
                    else:
                        lines.append(f"{indent}  - `{item}`")
        elif isinstance(value, dict):
            parts = ", ".join(f"{k}={v}" for k, v in value.items())
            lines.append(f"{indent}- `{key}`: `{{{parts}}}`")
        else:
            lines.append(f"{indent}- `{key}`: `{value}`")
    return lines


def _node_schema_summary(
    node_id: str,
    runtime_facts: dict[str, Any] | None,
) -> list[str]:
    if not runtime_facts:
        return []
    raw_cols = (runtime_facts.get("node_output_columns") or {}).get(node_id)
    raw_kinds = (runtime_facts.get("node_output_kinds") or {}).get(node_id)
    raw_rows = (runtime_facts.get("node_row_counts") or {}).get(node_id)

    if isinstance(raw_cols, dict):
        anchor = "Output" if "Output" in raw_cols else next(iter(raw_cols), None)
        cols = list(raw_cols.get(anchor) or []) if anchor else []
        kinds = (raw_kinds.get(anchor) or {}) if isinstance(raw_kinds, dict) and anchor else {}
        rows = raw_rows.get(anchor) if isinstance(raw_rows, dict) and anchor else raw_rows
    else:
        cols = list(raw_cols or [])
        kinds = raw_kinds if isinstance(raw_kinds, dict) else {}
        rows = raw_rows

    summary: list[str] = []
    if rows is not None:
        summary.append(f"observed_rows={rows}")
    if cols:
        typed: list[str] = []
        for col in cols[:15]:
            col_kind = kinds.get(col, "unknown")
            if isinstance(col_kind, list):
                col_kind = "+".join(str(k) for k in col_kind) or "unknown"
            typed.append(f"{col}:{col_kind}")
        suffix = f" (+{len(cols) - 15} more)" if len(cols) > 15 else ""
        summary.append(f"schema=[{', '.join(typed)}]{suffix}")
    mixed = (runtime_facts.get("union_mixed_columns") or {}).get(node_id)
    if isinstance(mixed, dict) and mixed:
        mixed_desc = [
            f"{col} ({'+'.join(str(k) for k in col_kinds)})"
            for col, col_kinds in list(mixed.items())[:10]
        ]
        summary.append(f"mixed_union_columns=[{', '.join(mixed_desc)}]")
    elif isinstance(mixed, list) and mixed:
        summary.append(f"mixed_union_columns=[{', '.join(str(col) for col in mixed[:10])}]")
    return summary


def build_diagnostic_brief(
    *,
    manifest: dict[str, Any],
    nodes_config: list[dict[str, Any]] | None,
    acceptance: dict[str, Any],
    parity: dict[str, Any] | None,
    phase_two_report: dict[str, Any] | None = None,
    runtime_facts: dict[str, Any] | None = None,
    export_issue: str | None = None,
) -> str:
    """Build a concise Markdown diagnostic brief with real column, sheet, and error details."""
    manifest_nodes = manifest.get("nodes") or []
    edges = manifest.get("edges") or []
    tool_by_id = {str(node["node_id"]): str(node["tool_type"]) for node in manifest_nodes}
    config_by_id = {
        str(entry["id"]): entry.get("configuration") or {}
        for entry in (nodes_config or [])
        if isinstance(entry, dict) and entry.get("id") is not None
    }
    tool_counts = Counter(tool_by_id.values())
    workflow_name = _basename(manifest.get("original_source") or manifest.get("source") or "workflow.yxmd")
    blame_layers = _classify_blame(acceptance, parity, export_issue)

    lines = [
        "# Diagnostic Brief",
        "",
        "## 1. Execution & Parity Verdict",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Workflow | `{workflow_name}` |",
        f"| Engine / probe mode | `{manifest.get('engine_mode', 'unknown')}` / `{manifest.get('probe_mode', 'full')}` |",
        f"| Graph size | {len(manifest_nodes)} nodes, {len(edges)} edges |",
        f"| Overall status | `{acceptance.get('status', 'unknown')}` |",
        f"| Designer / Phase 1 | `{acceptance.get('native_vs_phase_one', 'unknown')}` |",
        f"| Phase 1 / Phase 2 | `{acceptance.get('phase_one_vs_phase_two', 'unknown')}` |",
        f"| Phase 2 compilation | `{acceptance.get('phase_two_generation', 'unknown')}` |",
        f"| Standalone Phase 2 | `{acceptance.get('standalone_execution', 'unknown')}` |",
        f"| Phase 2 runtime facts used | `{'yes' if acceptance.get('phase_two_runtime_facts_used') else 'no'}` |",
        f"| Blame layer(s) | `{', '.join(blame_layers)}` |",
        "",
        "**Tool inventory:** "
        + (", ".join(f"`{tool}`×{count}" for tool, count in tool_counts.most_common(15)) or "none"),
    ]
    if len(tool_counts) > 15:
        lines[-1] += f" (+{len(tool_counts) - 15} more tool types)"

    lines.extend(["", "## 2. Findings & Root Cause Details", ""])
    focus_node_id: str | None = None
    focus_symptom: str | None = None
    has_finding = False

    # (A) Phase 2 compilation failure
    if acceptance.get("phase_two_generation") == "failed" and acceptance.get("failure"):
        has_finding = True
        err = acceptance["failure"]
        err_text = f"{err.get('type', 'Error')}: {err.get('message', '')}"
        focus_symptom = f"Phase 2 compilation failure: {err_text}"
        lines.append("### Phase 2 Compilation Failure")
        lines.append(f"- **Error:** `{err_text}`")
        lines.append("")

    # (B) Phase 2 stage runtime failure
    if stage_failure := acceptance.get("phase_two_stage_failure"):
        has_finding = True
        nids = [str(n) for n in (stage_failure.get("node_ids") or [])]
        primary_id = str(stage_failure.get("node_id") or (nids[0] if nids else ""))
        tool = str(stage_failure.get("tool") or tool_by_id.get(primary_id, "Unknown"))
        err_text = f"{stage_failure.get('type', 'Error')}: {stage_failure.get('message', '')}"
        focus_node_id = primary_id or None
        focus_symptom = focus_symptom or f"Phase 2 runtime failure at {tool} #{primary_id}: {err_text}"
        lines.append(f"### Phase 2 Stage Failure: `{tool}` (`#{primary_id or 'multi'}`)")
        if stage_failure.get("function"):
            lines.append(f"- **Function:** `{stage_failure['function']}`")
        lines.append(f"- **Error:** `{err_text}`")
        if stage_failure.get("line"):
            lines.append(f"- **Generated line:** `pipeline.py:{stage_failure['line']}`")
        if primary_id:
            chain = _upstream_chain(primary_id, edges, tool_by_id)
            lines.append(f"- **Upstream chain:** `{' -> '.join(chain)}`")
            cfg_view = _format_config(tool, config_by_id.get(primary_id))
            if cfg_view:
                lines.append("- **Failing node config:**")
                lines.extend(_format_kv_lines(cfg_view))
            for edge in edges:
                if str(edge.get("target")) == primary_id:
                    src_id = str(edge.get("source"))
                    src_tool = tool_by_id.get(src_id, "Unknown")
                    src_cfg = _format_config(src_tool, config_by_id.get(src_id))
                    schema_info = _node_schema_summary(src_id, runtime_facts)
                    lines.append(f"- **Immediate upstream `{src_tool} #{src_id}`:**")
                    if schema_info:
                        lines.append(f"  - `runtime_facts`: `{'; '.join(schema_info)}`")
                    if src_cfg:
                        lines.extend(_format_kv_lines(src_cfg, indent="  "))
        lines.append("")

    # (C) Phase 1 vs Phase 2 first stage divergence
    if divergence := acceptance.get("phase_two_first_divergence"):
        has_finding = True
        nid = str(divergence.get("node_id", ""))
        tool = tool_by_id.get(nid, "Unknown")
        focus_node_id = focus_node_id or nid or None
        focus_symptom = focus_symptom or f"Phase 1 vs Phase 2 divergence at {tool} #{nid} ({divergence.get('anchor')})"
        lines.append(f"### Phase 1 / Phase 2 Stage Divergence: `{tool}` (`#{nid}`)")
        lines.append(f"- **Anchor:** `{divergence.get('anchor', 'Output')}`")
        if divergence.get("line"):
            lines.append(f"- **Generated line:** `pipeline.py:{divergence['line']}`")
        if nid:
            lines.append(f"- **Upstream chain:** `{' -> '.join(_upstream_chain(nid, edges, tool_by_id))}`")
            cfg_view = _format_config(tool, config_by_id.get(nid))
            if cfg_view:
                lines.append("- **Node config:**")
                lines.extend(_format_kv_lines(cfg_view))
        lines.append("")

    # (D) Designer vs Phase 1 first node-level mismatch
    comparisons = (parity or {}).get("comparisons", [])
    first_mismatch = _pick_first_node_mismatch(comparisons, edges)
    if first_mismatch is not None:
        has_finding = True
        nid = str(first_mismatch["node_id"])
        tool = tool_by_id.get(nid, "Unknown")
        focus_node_id = focus_node_id or nid
        dims = sorted({str(d.get("dimension")) for d in first_mismatch.get("differences", []) if d.get("dimension")})
        focus_symptom = focus_symptom or f"Designer vs Phase 1 mismatch at {tool} #{nid} ({', '.join(dims) or 'data'})"
        lines.append(f"### Designer / Phase 1 First Node Mismatch: `{tool}` (`#{nid}`)")
        lines.append(
            f"- **Direction / Anchor:** `{first_mismatch.get('direction')}` / `{first_mismatch.get('anchor')}`"
        )
        lines.append(f"- **Dimensions:** `{', '.join(dims) or 'unknown'}`")
        if "expected_row_count" in first_mismatch and "actual_row_count" in first_mismatch:
            lines.append(
                f"- **Row count:** expected `{first_mismatch['expected_row_count']}` vs actual `{first_mismatch['actual_row_count']}`"
            )
        val_diffs = first_mismatch.get("value_differences") or []
        if val_diffs:
            cols_seen: list[str] = []
            for entry in val_diffs:
                col_name = str(entry.get("column", ""))
                if col_name and col_name not in cols_seen:
                    cols_seen.append(col_name)
            first_diff = val_diffs[0]
            exp_kind = (first_diff.get("expected") or {}).get("kind", "unknown")
            act_kind = (first_diff.get("actual") or {}).get("kind", "unknown")
            lines.append(f"- **Differing column(s):** `{', '.join(cols_seen[:10])}`")
            lines.append(
                f"- **First cell mismatch:** row `{first_diff.get('row')}`, column `{first_diff.get('column')}`, "
                f"expected_kind=`{exp_kind}` vs actual_kind=`{act_kind}` (sample count={len(val_diffs)})"
            )
        lines.append(f"- **Upstream chain:** `{' -> '.join(_upstream_chain(nid, edges, tool_by_id))}`")
        cfg_view = _format_config(tool, config_by_id.get(nid))
        if cfg_view:
            lines.append("- **Node config:**")
            lines.extend(_format_kv_lines(cfg_view))
        lines.append("")

    # (E) Output / workbook artifact differences (including coarse matches)
    artifact_diffs = (parity or {}).get("artifact_differences", [])
    if artifact_diffs:
        has_finding = True
        lines.append("### Output Artifact Summary")
        for item in artifact_diffs[:10]:
            status = item.get("status", "unknown")
            group = item.get("group", "artifact")
            nid = item.get("node_id")
            file_name = _basename(item.get("filename") or item.get("key") or "")
            parts = [f"file=`{file_name}`", f"status=`{status}`", f"group=`{group}`"]
            if nid:
                parts.append(f"node=`#{nid}`")
            if item.get("reason"):
                parts.append(f"reason=`{item['reason']}`")
            if item.get("roundoff_cells"):
                parts.append(
                    f"roundoff_cells=`{item['roundoff_cells']}` max_abs_diff=`{item.get('max_abs_diff', 0.0):.2e}`"
                )
            if item.get("roundoff_sheets"):
                parts.append(f"sheets=`{', '.join(item['roundoff_sheets'][:6])}`")
            if item.get("sample_cells"):
                parts.append(f"cells=`{', '.join(item['sample_cells'][:6])}`")
            detail = item.get("detail")
            if isinstance(detail, dict):
                dim = detail.get("dimension")
                if dim:
                    parts.append(f"dimension=`{dim}`")
                if dim == "cell":
                    sheet = detail.get("sheet", "")
                    cell = detail.get("cell", "")
                    exp_t = (detail.get("expected") or {}).get("type", "unknown")
                    act_t = (detail.get("actual") or {}).get("type", "unknown")
                    parts.append(f"first_cell=`{sheet}!{cell}` (types: `{exp_t}` vs `{act_t}`)")
                elif dim == "sheet_rows":
                    parts.append(
                        f"sheet=`{detail.get('sheet')}` rows: expected `{detail.get('expected')}` vs actual `{detail.get('actual')}`"
                    )
                elif dim == "sheets":
                    parts.append(f"expected_sheets=`{detail.get('expected')}` vs actual_sheets=`{detail.get('actual')}`")
            lines.append("- " + ", ".join(parts))
        lines.append("")

    # (F) Phase 1 failure
    if p1_failure := acceptance.get("phase_one_failure"):
        has_finding = True
        err_text = f"{p1_failure.get('type', 'Error')}: {p1_failure.get('message', '')}"
        focus_symptom = focus_symptom or f"Phase 1 runtime failure: {err_text}"
        lines.append("### Phase 1 Execution Failure")
        lines.append(f"- **Error:** `{err_text}`")
        lines.append("")

    if not has_finding:
        lines.append("No node-level or artifact mismatches recorded.")
        lines.append("")

    # Section 3: Runtime facts
    lines.extend(["## 3. Observed Runtime Facts", ""])
    if runtime_facts:
        lines.append(f"- Phase 1 capture status: `{runtime_facts.get('phase_one_status', 'unknown')}`")
        lines.append(f"- Nodes captured: `{len(runtime_facts.get('node_output_columns') or {})}`")
        lines.append(f"- Single-row tables detected: `{len(runtime_facts.get('single_row_nodes') or [])}`")
        mixed_unions = runtime_facts.get("union_mixed_columns") or {}
        homog_unions = runtime_facts.get("union_homogeneous_nodes") or []
        lines.append(f"- Unions analyzed: `{len(mixed_unions)}` mixed-type, `{len(homog_unions)}` homogeneous")
        if mixed_unions:
            for uid, cols_map in list(mixed_unions.items())[:8]:
                col_list = list(cols_map.keys()) if isinstance(cols_map, dict) else list(cols_map)
                lines.append(f"  - `Union #{uid}` mixed columns: `{', '.join(str(c) for c in col_list[:10])}`")
        failed_nodes = runtime_facts.get("failed_nodes") or []
        if failed_nodes:
            failed_labels = [
                f"{f.get('tool_type', 'Unknown')} #{f.get('node_id')}"
                if isinstance(f, dict)
                else f"{tool_by_id.get(str(f), 'Unknown')} #{f}"
                for f in failed_nodes[:8]
            ]
            lines.append(f"- Phase 1 failed nodes: `{', '.join(failed_labels)}`")
    else:
        lines.append("- No runtime facts recorded.")

    # Section 4: Evidence & automation notes
    lines.extend(["", "## 4. Evidence & Automation Notes", ""])
    notes: list[str] = []
    if blocker := acceptance.get("designer_blocker"):
        detail = blocker.get("detail") or blocker.get("stage") or blocker.get("reason", "blocked")
        notes.append(f"- Designer automation blocker: `{detail}`")
    if export_issue:
        notes.append(f"- AMP probe export issue: `{export_issue}`")
    incomplete_items = [item for item in comparisons if item.get("status") == "incomplete"]
    missing_items = [*(parity or {}).get("missing_native_outputs", []), *(parity or {}).get("unreadable_native_outputs", [])]
    if incomplete_items or missing_items:
        node_ids = {str(item["node_id"]) for item in [*incomplete_items, *missing_items] if item.get("node_id")}
        notes.append(f"- Intermediate probes incomplete: `{len(incomplete_items)}` anchor(s) across `{len(node_ids)}` node(s).")
    if skipped_amp := (parity or {}).get("skipped_amp_probes"):
        notes.append(f"- Skipped `{skipped_amp}` AMP intermediate probe(s) (`--skip-amp-probes`); verified final outputs directly.")
    if manifest.get("probe_mode") == "outputs_only" and acceptance.get("native_vs_phase_one") == "mismatch":
        notes.append("- Case ran in fast `outputs_only` mode and outputs differed; re-run `demo designer --probes` to inspect intermediate nodes.")
    if not notes:
        notes.append("- All expected evidence was collected cleanly.")
    lines.extend(notes)

    # Section 5: Minimal repro recipe
    lines.extend(["", "## 5. Minimal Repro Recipe", ""])
    if focus_node_id:
        chain = _upstream_chain(focus_node_id, edges, tool_by_id, max_depth=2, max_nodes=4)
        lines.append(f"- **Target symptom:** `{focus_symptom}`")
        lines.append(f"- **Minimal graph:** `TextInput -> {' -> '.join(chain)}`")
        schema_bits = _node_schema_summary(focus_node_id, runtime_facts)
        if schema_bits:
            lines.append(f"- **Observed schema at target:** `{'; '.join(schema_bits)}`")
    else:
        lines.append("- No failing node requires a repro.")

    return "\n".join(lines) + "\n"


def write_diagnostic_brief(
    destination: Path,
    *,
    manifest: dict[str, Any],
    nodes_config: list[dict[str, Any]] | None,
    acceptance: dict[str, Any],
    parity: dict[str, Any] | None,
    phase_two_report: dict[str, Any] | None = None,
    runtime_facts: dict[str, Any] | None = None,
    export_issue: str | None = None,
) -> Path:
    content = build_diagnostic_brief(
        manifest=manifest,
        nodes_config=nodes_config,
        acceptance=acceptance,
        parity=parity,
        phase_two_report=phase_two_report,
        runtime_facts=runtime_facts,
        export_issue=export_issue,
    )
    destination.write_text(content, encoding="utf-8")
    return destination
