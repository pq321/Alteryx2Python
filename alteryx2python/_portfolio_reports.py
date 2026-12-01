"""Local reports and allowlisted external portfolio summaries."""
from __future__ import annotations

import csv
import html
import json
import os
import tempfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path

from alteryx2python._portfolio_analysis import (
    FORMAT_NAMES, KNOWN_TOOLS, PUBLIC_FUNCTIONS, PUBLIC_OPTIONS, PUBLIC_SUFFIXES,
    SYSTEM_MACROS, UNLOCK_CATEGORIES,
)
from alteryx2python._portfolio_assets import XML_TYPES, filesystem_path
from alteryx2python.expressions.parser import SUPPORTED_FUNCTIONS

_SYSTEM_NAMES = frozenset(SYSTEM_MACROS.values())
_FORMAT_LABELS = frozenset(FORMAT_NAMES) | frozenset(PUBLIC_SUFFIXES) | {"blob", "unspecified"}


class _Labels:
    """Map unrestricted input identifiers to opaque, report-local labels."""

    def __init__(self):
        self.aliases = defaultdict(dict)

    def name(self, category, value, allowed=()):
        if value in allowed:
            return value
        names = self.aliases[category]
        if value not in names:
            names[value] = f"Private {category} #{len(names) + 1}"
        return names[value]

    def gap(self, gap):
        allowed = {
            "tool": KNOWN_TOOLS, "format": _FORMAT_LABELS, "function": PUBLIC_FUNCTIONS,
        }.get(gap.category, ())
        return self.name(gap.category, gap.item, allowed)


def _rank_assets(portfolio, attribute, project, *, group=None):
    occurrences = Counter()
    assets = Counter()
    workflows = Counter()
    per_asset = {}
    for record in portfolio.unique:
        counts = Counter()
        for key, count in getattr(record, attribute).items():
            counts[group(key) if group else key] += count
        per_asset[record.asset] = counts
    for counts in per_asset.values():
        occurrences.update(counts)
        assets.update(counts.keys())
    for record in portfolio.workflows:
        keys = set(per_asset[record.asset])
        for child in portfolio.macro_reach[record.asset]:
            keys.update(per_asset[child])
        workflows.update(keys)
    return [
        {**project(key), "workflow_hits": workflows[key], "asset_hits": assets[key], "occurrences": occurrences[key]}
        for key in sorted(occurrences, key=lambda key: (-workflows[key], -occurrences[key], key))
    ]


def _macro_rows(portfolio, category, label):
    calls = Counter()
    workflows = Counter()
    locations = defaultdict(Counter)
    known = {row.asset: row for row in portfolio.unique}
    for row in known.values():
        for call in row.macro_calls:
            if call["category"] == category:
                name = call["name"]
                calls[name] += 1
                locations[name][call["location"]] += 1
    for workflow in portfolio.workflows:
        hits = set()
        for asset in (*portfolio.macro_reach[workflow.asset], workflow.asset):
            hits.update(call["name"] for call in known[asset].macro_calls if call["category"] == category)
        workflows.update(hits)
    return [
        {"macro": label(name), "workflow_hits": workflows[name], "calls": calls[name],
         "locations": dict(sorted(locations[name].items()))}
        for name in sorted(calls, key=lambda name: (-workflows[name], -calls[name], name))
    ]


def _unlock(portfolio, top, label):
    all_blockers = Counter()
    independently_unlocked = Counter()
    eligible = {}
    baseline = 0
    for row in portfolio.workflows:
        gaps = set(portfolio.blockers[row.asset])
        if not gaps:
            baseline += 1
            continue
        candidates = {gap for gap in gaps if gap.category in UNLOCK_CATEGORIES}
        all_blockers.update(candidates)
        if candidates == gaps:
            eligible[row.asset] = gaps
            if len(gaps) == 1:
                independently_unlocked.update(gaps)

    rank = sorted(all_blockers, key=lambda gap: (-independently_unlocked[gap], -all_blockers[gap], gap))
    ranking = [
        {"category": gap.category, "item": label(gap), "workflow_hits": all_blockers[gap],
         "newly_green": independently_unlocked[gap]}
        for gap in rank[:top]
    ]
    remaining = set(all_blockers)
    curve = []
    total = baseline
    for step in range(1, min(top, len(remaining)) + 1):
        immediate = Counter()
        affected = Counter()
        for gaps in eligible.values():
            affected.update(gaps)
            if len(gaps) == 1:
                immediate.update(gaps)
        if not affected:
            break
        gap = min(affected, key=lambda gap: (-immediate[gap], -affected[gap], -all_blockers[gap], gap))
        remaining.remove(gap)
        eligible = {asset: gaps - {gap} for asset, gaps in eligible.items() if gaps != {gap}}
        total += immediate[gap]
        curve.append({"step": step, "category": gap.category, "item": label(gap),
                      "newly_green": immediate[gap], "cumulative_green": total})
    return {"baseline_green": baseline, "workflow_count": len(portfolio.workflows),
            "ranking": ranking, "curve": curve}


def _engine_stats(records):
    counts = Counter(row.engine for row in records if row.engine)
    total = sum(counts.values())
    return {engine: {"count": counts[engine], "percent": round(100 * counts[engine] / total, 2) if total else 0}
            for engine in ("Classic", "AMP")}


def _node_band(count):
    for maximum, band in ((0, "0"), (10, "1–10"), (50, "11–50"), (100, "51–100"), (500, "101–500")):
        if count <= maximum:
            return band
    return "501+"


def _summary(portfolio, top, labels=None):
    def tool_name(kind, plugin="", public=False):
        if labels is None:
            return kind
        return labels.name("tool", kind, KNOWN_TOOLS) if public or not plugin else labels.name("tool", plugin)

    def tool_row(key):
        kind, plugin, _, parser, audit, native = key
        row = {"tool_type": kind, "parser": parser, "audit": audit, "native": native}
        if labels is None:
            row["plugin"] = plugin
        return row

    def public_tool_key(key):
        kind, plugin, public, *support = key
        return (tool_name(kind, plugin, public), "", True, *support)

    def format_row(key):
        kind, code, declared = key
        item = labels.name("format", code, _FORMAT_LABELS) if labels else code
        name = FORMAT_NAMES.get(code) if declared else PUBLIC_SUFFIXES.get(code)
        if code == "blob" and not declared:
            name = "Binary blob"
        return {"tool_type": tool_name(kind), "format": item, "declared": declared,
                "name": name or "Unknown"}

    records = portfolio.unique
    workflows = portfolio.workflows
    wave_counts = Counter(portfolio.wave(row) for row in workflows)
    asset_waves = Counter(portfolio.wave(row) for row in records)
    by_type = Counter(row.asset.kind for row in records if row.asset.kind in XML_TYPES)
    by_type.update(asset.kind for asset in portfolio.archives)
    result = {
        "schema_version": 1,
        "assets": {
            "by_type": {kind: by_type[kind] for kind in (".yxmd", ".yxwz", ".yxmc", ".yxzp", ".zip")},
            "workflow_count": len(workflows), "duplicates": len(portfolio.observations) - len(records),
            "scan_errors": sum(bool(row.error) for row in records),
            "node_size_bands": dict(sorted(Counter(_node_band(row.node_count) for row in records if row.engine).items())),
            "engines": _engine_stats(workflows),
            "features": dict(sorted(Counter(feature for row in records for feature in row.features).items())),
        },
        "waves": {str(wave): wave_counts[wave] for wave in (1, 2, 3)},
        "all_asset_waves": {str(wave): asset_waves[wave] for wave in (1, 2, 3)},
        "tools": _rank_assets(portfolio, "tools", tool_row, group=public_tool_key if labels else None),
        "formats": _rank_assets(portfolio, "formats", format_row),
        "format_options": _rank_assets(portfolio, "options", lambda key: {
            "tool_type": tool_name(key[0]), "option": labels.name("option", key[1], PUBLIC_OPTIONS) if labels else key[1],
        }),
        "functions": _rank_assets(portfolio, "functions", lambda name: {
            "function": labels.name("function", name, PUBLIC_FUNCTIONS) if labels else name,
            "supported": name in PUBLIC_FUNCTIONS and name in SUPPORTED_FUNCTIONS,
        }),
        "expression_issues": _rank_assets(portfolio, "syntax", lambda key: {"issue": key}),
        "external_connections": _rank_assets(portfolio, "connections", lambda key: {"connection": key}),
        "side_effects": _rank_assets(portfolio, "effects", lambda key: {"effect": key}),
        "wildcards": {
            "asset_hits": sum(any(row["wildcard"] for row in record.io) for record in records),
            "file_references": sum(row["wildcard"] for record in records for row in record.io),
        },
        "system_macros": _macro_rows(portfolio, "system", lambda name: (
            labels.name("macro", name, _SYSTEM_NAMES) if labels else name
        )),
        "unlock": _unlock(portfolio, top, labels.gap if labels else lambda gap: gap.item),
    }
    if labels is None:
        result["custom_macros"] = _macro_rows(portfolio, "custom", lambda name: name)
    return result


def _row(portfolio, record):
    return {
        "path": record.asset.label, "name": record.name, "source": record.asset.source,
        "type": record.asset.kind, "status": "scan_error" if record.error else "scanned",
        "scan_error": {"type": record.error_type, "message": record.error} if record.error else None,
        "duplicate_of": record.duplicate_of.label if record.duplicate_of else None,
        "wave": portfolio.wave(record), "engine": record.engine or None, "nodes": record.node_count,
        "features": sorted(record.features),
        "blockers": [{"category": gap.category, "item": gap.item, "complex": complex_gap}
                     for gap, complex_gap in sorted(portfolio.blockers[record.asset].items())],
        "tools": [{"tool_type": kind, "plugin": plugin, "parser": parser, "audit": audit,
                   "native": native, "nodes": count}
                  for (kind, plugin, _, parser, audit, native), count in sorted(record.tools.items())],
        "io": record.io, "expressions": record.expressions, "macro_calls": record.macro_calls,
        "connections": dict(record.connections), "side_effects": dict(record.effects),
        "audit_findings": record.audit,
    }


def _cell(value):
    if value is None:
        return ""
    return html.escape(str(value), quote=False).replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def _table(title, columns, rows):
    if not rows:
        return []
    return [f"## {title}", "", "| " + " | ".join(columns) + " |",
            "| " + " | ".join("---" for _ in columns) + " |",
            *("| " + " | ".join(_cell(row.get(key)) for key in columns) + " |" for row in rows), ""]


def _markdown(summary, workflows=None):
    assets = summary["assets"]
    title = "Portfolio scan" if workflows is not None else "Portfolio aggregate summary"
    lines = [f"# {title}", "", f"Workflow and app count **{assets['workflow_count']}**",
             f"Scan errors **{assets['scan_errors']}**", f"Duplicates **{assets['duplicates']}**", "",
             "Waves and unlock gains use distinct workflows and apps. Macro dependencies contribute to their callers.",
             "Green status reflects the static checks in this scan.", ""]
    lines += _table("Asset types", ("type", "count"),
                    [{"type": key, "count": value} for key, value in assets["by_type"].items()])
    lines += _table("Node size", ("nodes", "assets"),
                    [{"nodes": key, "assets": value} for key, value in assets["node_size_bands"].items()])
    lines += _table("Engines", ("engine", "count", "percent"),
                    [{"engine": engine, **counts} for engine, counts in assets["engines"].items()])
    lines += _table("Workflow features", ("feature", "assets"),
                    [{"feature": key, "assets": value} for key, value in assets["features"].items()])
    lines += _table("Waves", ("wave", "workflows"),
                    [{"wave": wave, "workflows": count} for wave, count in summary["waves"].items()])
    counts = ("workflow_hits", "asset_hits", "occurrences")
    tool_columns = ("tool_type", "parser", "audit", "native", *counts)
    if workflows is not None:
        tool_columns = ("tool_type", "plugin", "parser", "audit", "native", *counts)
    lines += _table("Tools", tool_columns, summary["tools"])
    lines += _table("File formats", ("tool_type", "format", "name", "declared", *counts), summary["formats"])
    lines += _table("Format-specific options", ("tool_type", "option", *counts), summary["format_options"])
    lines += _table("Expressions", ("function", "supported", *counts), summary["functions"])
    lines += _table("Expression syntax issues", ("issue", *counts), summary["expression_issues"])
    lines += _table("External connections", ("connection", *counts), summary["external_connections"])
    lines += _table("Side effects", ("effect", *counts), summary["side_effects"])
    lines += _table("Wildcard references", ("asset_hits", "file_references"), [summary["wildcards"]])
    macro_columns = ("macro", "workflow_hits", "calls", "locations")
    lines += _table("System macros", macro_columns, summary["system_macros"])
    lines += _table("Custom macros", macro_columns, summary.get("custom_macros", []))
    unlock = summary["unlock"]
    lines += [f"Baseline green workflows **{unlock['baseline_green']}**", "",
              "Independent gains assume a single item is fully implemented. The curve applies each fix in order.", ""]
    lines += _table("Independent unlock ranking", ("category", "item", "workflow_hits", "newly_green"), unlock["ranking"])
    lines += _table("Unlock curve", ("step", "category", "item", "newly_green", "cumulative_green"), unlock["curve"])
    if workflows is not None:
        rows = [{**row, "blockers": ", ".join(f"{gap['category']} / {gap['item']}" for gap in row["blockers"]),
                 "scan_error": row["scan_error"]["message"] if row["scan_error"] else None}
                for row in workflows]
        lines += _table("Workflow and asset details",
                        ("path", "source", "status", "wave", "nodes", "blockers", "duplicate_of", "scan_error"), rows)
    return "\n".join(lines) + "\n"


@contextmanager
def _report_file(directory, filename, *, newline=None, encoding="utf-8"):
    handle = tempfile.NamedTemporaryFile("w", dir=directory, encoding=encoding, newline=newline,
                                         prefix=".portfolio-", delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            yield handle
        temporary.replace(directory / filename)
    finally:
        temporary.unlink(missing_ok=True)


def _csv_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def write_reports(portfolio, output, *, top=20):
    """Write the two reports. Only the local report contains original identifiers."""
    if top < 1:
        raise ValueError("top must be at least 1")
    directory = filesystem_path(Path(os.path.abspath(output)))
    directory.mkdir(parents=True, exist_ok=True)
    rows = [_row(portfolio, record) for record in portfolio.observations]
    local = _summary(portfolio, top)
    labels = _Labels()
    shared = _summary(portfolio, top, labels)
    local["workflows"] = rows
    local["archives"] = [{"path": asset.label, "source": asset.source} for asset in portfolio.archives]
    local["private_labels"] = {category: {alias: name for name, alias in items.items()}
                               for category, items in labels.aliases.items()}
    for basename, report, details in (
        ("portfolio-scan", local, rows), ("portfolio-aggregate-summary", shared, None),
    ):
        with _report_file(directory, basename + ".json") as handle:
            json.dump(report, handle, indent=2, ensure_ascii=True)
            handle.write("\n")
        with _report_file(directory, basename + ".md") as handle:
            handle.write(_markdown(report, details))
    columns = ("path", "name", "source", "type", "status", "wave", "engine", "nodes",
               "blockers", "duplicate_of", "scan_error")
    with _report_file(directory, "workflows.csv", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            csv_row = {key: row[key] for key in columns}
            csv_row["blockers"] = json.dumps(row["blockers"], ensure_ascii=True)
            csv_row["scan_error"] = row["scan_error"]["message"] if row["scan_error"] else None
            writer.writerow({key: _csv_cell(value) for key, value in csv_row.items()})
    return shared["assets"]
