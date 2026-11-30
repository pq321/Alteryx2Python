"""Outbound-safe, strictly redacted diagnostic brief for parity and Phase 2 failures.

Every emitted identifier is synthetic (``col_1``, ``<FILE_1.xlsx>``, ``<SHEET_1>``,
``<STR>``, ``<NUM>``) so corporate workflows, file paths, column names, and data
values never leak outside restricted environments.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path, PureWindowsPath
import re
from typing import Any


_FIELD_REF_RE = re.compile(r"\[((?:Row[+-]\d+:)?)(.+?)\]")
_DOUBLE_QUOTED_RE = re.compile(r'"(?:""|[^"])*"')
_SINGLE_QUOTED_RE = re.compile(r"'(?:''|[^'])*'")
_DATE_LITERAL_RE = re.compile(r"#[^#]+#")
_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_:\-])\d+(?:\.\d+)?(?![A-Za-z0-9_])")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"'<>|]+")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|]+")
_POSIX_PATH_RE = re.compile(r"(?<!\w)/(?:[\w.\-]+/)+[\w.\-]*")

_SAFE_DELIMITERS = {
    ",": "comma",
    "\t": "tab",
    "\\t": "tab",
    "|": "pipe",
    ";": "semicolon",
    " ": "space",
    "\\0": "none",
}

_SAFE_SCALAR_KEYS = {
    "action",
    "auto_reset_mode",
    "code_page",
    "encoding",
    "first_row_data",
    "format",
    "has_header",
    "join_by_record_pos",
    "locale",
    "method",
    "mode",
    "multi_file",
    "null_behavior",
    "num_rows",
    "order",
    "order_changed",
    "output_mode",
    "output_option",
    "scale",
    "set_output_order",
    "size",
    "start_value",
    "type",
    "update_existing",
    "when",
}


class _Redactor:
    """Deterministic allowlist-first redactor for workflow metadata."""

    def __init__(self) -> None:
        self._cols: dict[str, str] = {}
        self._files: dict[str, str] = {}
        self._sheets: dict[str, str] = {}

    def col(self, name: Any) -> str:
        text = str(name or "").strip()
        if not text:
            return "col_unknown"
        if text not in self._cols:
            self._cols[text] = f"col_{len(self._cols) + 1}"
        return self._cols[text]

    def file_ref(self, raw_path: Any) -> str:
        text = str(raw_path or "").strip()
        if not text:
            return "<FILE_NONE>"
        base_part, _, sheet_part = text.partition("|||")
        ext = PureWindowsPath(base_part).suffix.lower()
        safe_ext = ext if re.fullmatch(r"\.[a-z0-9]{1,8}", ext) else ""
        if base_part not in self._files:
            self._files[base_part] = f"<FILE_{len(self._files) + 1}{safe_ext}>"
        token = self._files[base_part]
        if sheet_part:
            token = f"{token}|||{self.sheet(sheet_part)}"
        return token

    def sheet(self, name: Any) -> str:
        text = str(name or "").strip()
        if not text:
            return "<SHEET_NONE>"
        if text not in self._sheets:
            self._sheets[text] = f"<SHEET_{len(self._sheets) + 1}>"
        return self._sheets[text]

    def expr(self, raw: Any) -> str:
        text = str(raw or "").strip()
        if not text:
            return "<EMPTY>"

        def _replace_field(match: re.Match[str]) -> str:
            prefix, field = match.group(1), match.group(2)
            return f"[{prefix}{self.col(field)}]"

        text = _FIELD_REF_RE.sub(_replace_field, text)
        text = _DOUBLE_QUOTED_RE.sub("<STR>", text)
        text = _SINGLE_QUOTED_RE.sub("<STR>", text)
        text = _DATE_LITERAL_RE.sub("<DATE>", text)
        text = _NUMBER_RE.sub("<NUM>", text)
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) > 220:
            text = text[:217] + "..."
        return text

    def sanitize_error_text(self, error_type: Any, message: Any) -> str:
        etype = re.sub(r"[^A-Za-z0-9_]", "", str(error_type or "Error")) or "Error"
        raw = str(message or "")
        if match := re.search(
            r"not supported between instances of '([A-Za-z0-9_]+)' and '([A-Za-z0-9_]+)'", raw
        ):
            return f"{etype}: incompatible comparison between '{match.group(1)}' and '{match.group(2)}'"
        if match := re.search(r"AMP export batch (\d+/\d+) \(([a-z0-9_]+)\)", raw, re.I):
            return f"AMP export batch {match.group(1)} ({match.group(2)})"
        if "designer_not_idle" in raw or "ready Run control" in raw:
            return f"{etype}: Designer did not show the ready Run control within timeout"
        if "output_timeout" in raw or "did not produce all expected outputs" in raw:
            return f"{etype}: Designer timed out waiting for outputs"
        if "tab_close_blocked" in raw:
            return f"{etype}: Designer tab close blocked"
        if "timed out" in raw.lower() or "timeout" in raw.lower():
            return f"{etype}: timeout"
        if etype == "KeyError":
            return "KeyError: missing column or key reference"
        if etype == "ZeroDivisionError":
            return "ZeroDivisionError: division by zero"
        if "could not convert" in raw.lower() or "invalid literal" in raw.lower():
            return f"{etype}: numeric/type conversion error"
        if "workbook" in raw.lower() or "openpyxl" in raw.lower() or "bad zip" in raw.lower():
            return f"{etype}: workbook read/write error"
        return f"{etype}: <redacted runtime detail; inspect local acceptance.json>"

    def sanitize_config(self, tool_type: str, config: dict[str, Any] | None) -> dict[str, Any]:
        if not isinstance(config, dict):
            return {}
        out: dict[str, Any] = {}
        for key in sorted(_SAFE_SCALAR_KEYS):
            if key not in config:
                continue
            val = config[key]
            if isinstance(val, (bool, int, float)):
                out[key] = val
            elif isinstance(val, str) and len(val) <= 40 and re.fullmatch(r"[A-Za-z0-9_\- .]+", val):
                out[key] = val

        if "delimiter" in config:
            out["delimiter"] = _SAFE_DELIMITERS.get(str(config["delimiter"]), "custom")
        if "file" in config:
            out["file"] = self.file_ref(config["file"])
        if "template_file" in config:
            out["template_file"] = self.file_ref(config["template_file"])

        if tool_type == "Union":
            order = config.get("input_order")
            if isinstance(order, list):
                out["input_order_count"] = len(order)
            manual = config.get("manual_mapping") or config.get("mappings")
            if isinstance(manual, (list, dict)):
                out["manual_mapping_entries"] = len(manual)
        elif tool_type == "Sort":
            fields = config.get("sort_fields") or config.get("fields") or []
            if isinstance(fields, list):
                out["sort_fields"] = [
                    {
                        "field": self.col(item.get("field")),
                        "order": str(item.get("order", "Ascending")),
                    }
                    for item in fields[:10]
                    if isinstance(item, dict)
                ]
        elif tool_type == "Formula":
            exprs = config.get("expressions") or config.get("fields") or []
            if isinstance(exprs, list):
                out["expressions"] = [
                    {
                        "field": self.col(item.get("field")),
                        **({"type": str(item["type"])} if item.get("type") else {}),
                        "expr": self.expr(item.get("expression")),
                    }
                    for item in exprs[:8]
                    if isinstance(item, dict)
                ]
                if len(exprs) > 8:
                    out["expressions_omitted"] = len(exprs) - 8
        elif tool_type == "MultiRowFormula":
            if config.get("field"):
                out["field"] = self.col(config["field"])
            if isinstance(config.get("group_by"), list):
                out["group_by"] = [self.col(col) for col in config["group_by"][:8]]
            if config.get("expression"):
                out["expr"] = self.expr(config["expression"])
        elif tool_type == "Filter":
            if config.get("expression"):
                out["expr"] = self.expr(config["expression"])
            simple = config.get("simple")
            if isinstance(simple, dict):
                out["simple"] = {
                    **({"field": self.col(simple["field"])} if simple.get("field") else {}),
                    **({"operator": str(simple["operator"])} if simple.get("operator") else {}),
                    "has_operand": simple.get("operand") is not None,
                }
        elif tool_type in {"Join", "JoinMultiple"}:
            for key in ("left_keys", "right_keys", "keys"):
                vals = config.get(key)
                if isinstance(vals, list):
                    out[key] = [self.col(item) for item in vals[:10]]
            if isinstance(config.get("join_fields"), list):
                out["join_field_streams"] = len(config["join_fields"])
            if isinstance(config.get("select_fields"), list):
                out["select_field_count"] = len(config["select_fields"])
        elif tool_type == "Summarize":
            fields = config.get("fields") or []
            if isinstance(fields, list):
                out["fields"] = [
                    {
                        "field": self.col(item.get("field")),
                        "action": str(item.get("action", "")),
                        **({"rename": self.col(item["rename"])} if item.get("rename") else {}),
                    }
                    for item in fields[:12]
                    if isinstance(item, dict)
                ]
                if len(fields) > 12:
                    out["fields_omitted"] = len(fields) - 12
        elif tool_type in {"Select", "AutoField"}:
            fields = config.get("fields") or config.get("select_fields") or []
            if isinstance(fields, list):
                out["field_entries"] = len(fields)
                retyped = [
                    {"field": self.col(item.get("field")), "type": str(item.get("type"))}
                    for item in fields
                    if isinstance(item, dict) and item.get("type")
                ]
                if retyped:
                    out["retyped_fields"] = retyped[:8]
        elif tool_type == "DynamicInput":
            if config.get("field"):
                out["field"] = self.col(config["field"])
        elif tool_type in {"CrossTab", "Transpose", "Unique", "RunningTotal", "RecordID"}:
            for key in ("group_fields", "key_fields", "fields", "unique_fields", "running_fields"):
                vals = config.get(key)
                if isinstance(vals, list):
                    out[key] = [self.col(v.get("field") if isinstance(v, dict) else v) for v in vals[:10]]
            for key in ("header_field", "data_field", "field_name"):
                if config.get(key):
                    out[key] = self.col(config[key])
            if isinstance(config.get("methods"), list):
                out["methods"] = [str(m) for m in config["methods"][:6]]
        elif tool_type in {"RegEx", "TextToColumns", "DateTime"}:
            if config.get("field"):
                out["field"] = self.col(config["field"])
            if config.get("expression") or config.get("pattern"):
                pat = str(config.get("expression") or config.get("pattern") or "")
                out["pattern"] = f"<REGEX len={len(pat)}>"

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
    # Prefer upstream-most nodes (fewest mismatched ancestors).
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
    redactor: _Redactor,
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
        for col in cols[:12]:
            col_kind = kinds.get(col, "unknown")
            if isinstance(col_kind, list):
                col_kind = "+".join(str(k) for k in col_kind) or "unknown"
            typed.append(f"{redactor.col(col)}:{col_kind}")
        suffix = f" (+{len(cols) - 12} more)" if len(cols) > 12 else ""
        summary.append(f"schema=[{', '.join(typed)}]{suffix}")
    mixed = (runtime_facts.get("union_mixed_columns") or {}).get(node_id)
    if isinstance(mixed, dict) and mixed:
        mixed_desc = [
            f"{redactor.col(col)} ({'+'.join(str(k) for k in col_kinds)})"
            for col, col_kinds in list(mixed.items())[:8]
        ]
        summary.append(f"mixed_union_columns=[{', '.join(mixed_desc)}]")
    elif isinstance(mixed, list) and mixed:
        mixed_desc = [redactor.col(col) for col in mixed[:8]]
        summary.append(f"mixed_union_columns=[{', '.join(mixed_desc)}]")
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
    """Build a strictly redacted Markdown diagnostic brief."""
    redactor = _Redactor()
    manifest_nodes = manifest.get("nodes") or []
    edges = manifest.get("edges") or []
    tool_by_id = {str(node["node_id"]): str(node["tool_type"]) for node in manifest_nodes}
    config_by_id = {
        str(entry["id"]): entry.get("configuration") or {}
        for entry in (nodes_config or [])
        if isinstance(entry, dict) and entry.get("id") is not None
    }
    tool_counts = Counter(tool_by_id.values())
    workflow_ext = Path(str(manifest.get("source", "workflow.yxmd"))).suffix.lower() or ".yxmd"
    blame_layers = _classify_blame(acceptance, parity, export_issue)

    lines = [
        "# Sanitized Diagnostic Brief (Outbound-Safe)",
        "",
        "> All business file paths, sheet names, column names, literal strings, and cell values have been redacted to synthetic tokens (`col_1`, `<FILE_1.ext>`, `<SHEET_1>`, `<STR>`, `<NUM>`).",
        "",
        "## 1. Execution & Parity Verdict",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Workflow type | `{workflow_ext}` |",
        f"| Engine / probe mode | `{manifest.get('engine_mode', 'unknown')}` / `{manifest.get('probe_mode', 'full')}` |",
        f"| Graph size | {len(manifest_nodes)} nodes, {len(edges)} edges |",
        f"| Overall status | `{acceptance.get('status', 'unknown')}` |",
        f"| Designer / Phase 1 | `{acceptance.get('native_vs_phase_one', 'unknown')}` |",
        f"| Phase 1 / Phase 2 | `{acceptance.get('phase_one_vs_phase_two', 'unknown')}` |",
        f"| Standalone Phase 2 | `{acceptance.get('standalone_execution', 'unknown')}` |",
        f"| Phase 2 runtime facts used | `{'yes' if acceptance.get('phase_two_runtime_facts_used') else 'no'}` |",
        f"| Blame layer(s) | `{', '.join(blame_layers)}` |",
        "",
        "**Tool inventory:** "
        + (", ".join(f"`{tool}`×{count}" for tool, count in tool_counts.most_common(15)) or "none"),
    ]
    if len(tool_counts) > 15:
        lines[-1] += f" (+{len(tool_counts) - 15} more tool types)"

    lines.extend(["", "## 2. First Failing or Divergent Node", ""])
    focus_node_id: str | None = None
    focus_symptom: str | None = None
    has_finding = False

    # (A) Phase 2 stage runtime failure
    if stage_failure := acceptance.get("phase_two_stage_failure"):
        has_finding = True
        nids = [str(n) for n in (stage_failure.get("node_ids") or [])]
        primary_id = str(stage_failure.get("node_id") or (nids[0] if nids else ""))
        tool = str(stage_failure.get("tool") or tool_by_id.get(primary_id, "Unknown"))
        safe_err = redactor.sanitize_error_text(stage_failure.get("type"), stage_failure.get("message"))
        focus_node_id = primary_id or None
        focus_symptom = f"Phase 2 runtime failure at {tool} #{primary_id}: {safe_err}"
        lines.append(f"### Phase 2 Stage Failure: `{tool}` (`#{primary_id or 'multi'}`)")
        lines.append(f"- **Error:** `{safe_err}`")
        if stage_failure.get("line"):
            lines.append(f"- **Generated line:** `pipeline.py:{stage_failure['line']}`")
        if primary_id:
            chain = _upstream_chain(primary_id, edges, tool_by_id)
            lines.append(f"- **Upstream chain:** `{' -> '.join(chain)}`")
            sanitized_cfg = redactor.sanitize_config(tool, config_by_id.get(primary_id))
            if sanitized_cfg:
                lines.append("- **Failing node config (sanitized):**")
                lines.extend(_format_kv_lines(sanitized_cfg))
            # Also include immediate upstream node config (crucial for Union -> Sort bugs!)
            for edge in edges:
                if str(edge.get("target")) == primary_id:
                    src_id = str(edge.get("source"))
                    src_tool = tool_by_id.get(src_id, "Unknown")
                    src_cfg = redactor.sanitize_config(src_tool, config_by_id.get(src_id))
                    schema_info = _node_schema_summary(src_id, runtime_facts, redactor)
                    lines.append(f"- **Immediate upstream `{src_tool} #{src_id}`:**")
                    if schema_info:
                        lines.append(f"  - `runtime_facts`: `{'; '.join(schema_info)}`")
                    if src_cfg:
                        lines.extend(_format_kv_lines(src_cfg, indent="  "))
        lines.append("")

    # (B) Phase 2 generation failure
    if acceptance.get("phase_two_generation") == "failed" and acceptance.get("failure"):
        has_finding = True
        err = acceptance["failure"]
        safe_err = redactor.sanitize_error_text(err.get("type"), err.get("message"))
        focus_symptom = focus_symptom or f"Phase 2 compilation failure: {safe_err}"
        lines.append("### Phase 2 Compilation Failure")
        lines.append(f"- **Error:** `{safe_err}`")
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
            sanitized_cfg = redactor.sanitize_config(tool, config_by_id.get(nid))
            if sanitized_cfg:
                lines.append("- **Node config (sanitized):**")
                lines.extend(_format_kv_lines(sanitized_cfg))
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
            first_diff = val_diffs[0]
            exp_kind = (first_diff.get("expected") or {}).get("kind", "unknown")
            act_kind = (first_diff.get("actual") or {}).get("kind", "unknown")
            lines.append(
                f"- **First cell kind mismatch:** column `{redactor.col(first_diff.get('column'))}`, "
                f"expected_kind=`{exp_kind}` vs actual_kind=`{act_kind}` (sample count={len(val_diffs)})"
            )
        lines.append(f"- **Upstream chain:** `{' -> '.join(_upstream_chain(nid, edges, tool_by_id))}`")
        sanitized_cfg = redactor.sanitize_config(tool, config_by_id.get(nid))
        if sanitized_cfg:
            lines.append("- **Node config (sanitized):**")
            lines.extend(_format_kv_lines(sanitized_cfg))
        lines.append("")

    # (E) Output / workbook artifact differences (including coarse matches)
    artifact_diffs = (parity or {}).get("artifact_differences", [])
    if artifact_diffs:
        has_finding = True
        lines.append("### Output Artifact Differences (Redacted)")
        for item in artifact_diffs[:10]:
            status = item.get("status", "unknown")
            group = item.get("group", "artifact")
            nid = item.get("node_id")
            file_tok = redactor.file_ref(item.get("filename") or item.get("key") or "")
            parts = [f"group=`{group}`", f"status=`{status}`", f"file=`{file_tok}`"]
            if nid:
                parts.append(f"node=`#{nid}`")
            if item.get("reason"):
                parts.append(f"reason=`{item['reason']}`")
            if item.get("roundoff_cells"):
                parts.append(
                    f"roundoff_cells=`{item['roundoff_cells']}` max_abs_diff=`{item.get('max_abs_diff', 0.0):.2e}`"
                )
            detail = item.get("detail")
            if isinstance(detail, dict):
                dim = detail.get("dimension")
                if dim:
                    parts.append(f"dimension=`{dim}`")
                if dim == "cell":
                    exp_t = (detail.get("expected") or {}).get("type", "unknown")
                    act_t = (detail.get("actual") or {}).get("type", "unknown")
                    parts.append(f"cell_types=`{exp_t}` vs `{act_t}`")
                    if detail.get("sheet"):
                        parts.append(f"sheet=`{redactor.sheet(detail['sheet'])}`")
            lines.append("- " + ", ".join(parts))
        lines.append("")

    # (F) Phase 1 failure
    if p1_failure := acceptance.get("phase_one_failure"):
        has_finding = True
        safe_err = redactor.sanitize_error_text(p1_failure.get("type"), p1_failure.get("message"))
        focus_symptom = focus_symptom or f"Phase 1 runtime failure: {safe_err}"
        lines.append("### Phase 1 Execution Failure")
        lines.append(f"- **Error:** `{safe_err}`")
        lines.append("")

    if not has_finding:
        lines.append("No node-level or artifact mismatches recorded.")
        lines.append("")

    # Section 3: Runtime facts (structural only)
    lines.extend(["## 3. Observed Runtime Facts (Structural)", ""])
    if runtime_facts:
        lines.append(f"- Phase 1 capture status: `{runtime_facts.get('phase_one_status', 'unknown')}`")
        lines.append(f"- Nodes captured: `{len(runtime_facts.get('node_output_columns') or {})}`")
        lines.append(f"- Single-row tables detected: `{len(runtime_facts.get('single_row_nodes') or [])}`")
        mixed_unions = runtime_facts.get("union_mixed_columns") or {}
        homog_unions = runtime_facts.get("union_homogeneous_nodes") or []
        lines.append(
            f"- Unions analyzed: `{len(mixed_unions)}` mixed-type, `{len(homog_unions)}` homogeneous"
        )
        if mixed_unions:
            for uid, cols_map in list(mixed_unions.items())[:6]:
                lines.append(f"  - `Union #{uid}`: `{len(cols_map)}` mixed-type column(s)")
        failed_nodes = runtime_facts.get("failed_nodes") or []
        if failed_nodes:
            failed_labels = [
                f"{f.get('tool_type', 'Unknown')} #{f.get('node_id')}"
                if isinstance(f, dict)
                else f"{tool_by_id.get(str(f), 'Unknown')} #{f}"
                for f in failed_nodes[:6]
            ]
            lines.append(f"- Phase 1 failed nodes: `{', '.join(failed_labels)}`")
    else:
        lines.append("- No runtime facts recorded.")

    # Section 4: Incomplete / skipped evidence summary
    lines.extend(["", "## 4. Evidence & Automation Notes", ""])
    notes: list[str] = []
    if blocker := acceptance.get("designer_blocker"):
        notes.append(
            f"- Designer automation blocker: `{redactor.sanitize_error_text(blocker.get('reason') or 'blocked', blocker.get('detail') or blocker.get('stage'))}`"
        )
    if export_issue:
        notes.append(f"- AMP probe export issue: `{redactor.sanitize_error_text('AMPExport', export_issue)}`")
    incomplete_items = [item for item in comparisons if item.get("status") == "incomplete"]
    missing_items = [*(parity or {}).get("missing_native_outputs", []), *(parity or {}).get("unreadable_native_outputs", [])]
    if incomplete_items or missing_items:
        node_ids = {str(item["node_id"]) for item in [*incomplete_items, *missing_items] if item.get("node_id")}
        notes.append(
            f"- Intermediate probes incomplete: `{len(incomplete_items)}` anchor(s) across `{len(node_ids)}` node(s)."
        )
    if skipped_amp := (parity or {}).get("skipped_amp_probes"):
        notes.append(
            f"- Skipped `{skipped_amp}` AMP intermediate probe(s) (`--skip-amp-probes`); final outputs verified directly."
        )
    if manifest.get("probe_mode") == "outputs_only" and acceptance.get("native_vs_phase_one") == "mismatch":
        notes.append(
            "- Case ran in `outputs_only` (`--fast`) mode and outputs differed; re-run without `--fast` to locate the exact diverging node."
        )
    if not notes:
        notes.append("- All expected evidence was collected cleanly.")
    lines.extend(notes)

    # Section 5: Minimal synthetic repro recipe
    lines.extend(["", "## 5. Minimal Synthetic Repro Recipe", ""])
    if focus_node_id:
        tool = tool_by_id.get(focus_node_id, "Unknown")
        chain = _upstream_chain(focus_node_id, edges, tool_by_id, max_depth=2, max_nodes=4)
        lines.append(f"- **Target symptom:** `{focus_symptom}`")
        lines.append(f"- **Minimal graph:** `TextInput (synthetic) -> {' -> '.join(chain)}`")
        schema_bits = _node_schema_summary(focus_node_id, runtime_facts, redactor)
        if schema_bits:
            lines.append(f"- **Observed synthetic schema at target:** `{'; '.join(schema_bits)}`")
        lines.append(
            "- **How to reproduce safely:** Build a 2–3 node `.yxmd` via `WorkflowBuilder` matching the sanitized tool configs and synthetic column types above with dummy rows (`1`, `\"A\"`, `None`), then run `pytest`."
        )
    else:
        lines.append("- No failing node requires a synthetic repro.")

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
