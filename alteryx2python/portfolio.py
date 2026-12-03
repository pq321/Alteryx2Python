"""Scan workflow portfolios without executing the workflows or their dependencies."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import csv
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
from shutil import copyfileobj
import stat
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile
from zlib import error as ZipDecompressionError

from .diagnostics import (
    additional_blockers, blocker_summary, blocker_summary_markdown, compiler_blocker, markdown_cell,
    missing_macro_references,
)
from .generator.macro_sources import portfolio_macro_roots, fingerprint_macro_sources
from .ir.validators import validate_workflow_ir
from .parser.xml_parser import XmlWorkflowParser
from .tools.registry import TOOL_REGISTRY
from .workflow_audit import audit_workflow, collect_workflow_inventory


WORKFLOWS = {".yxmd", ".yxwz"}
PACKAGES = {".yxzp", ".zip"}
SOURCES = WORKFLOWS | PACKAGES
DEFINITIONS = SOURCES | {".yxmc"}
MAX_XML_BYTES = 32 * 1024**2
MAX_PACKAGE_BYTES = 512 * 1024**2
MAX_PACKAGE_ENTRIES = 10_000
MAX_DEPTH = 16
PUBLIC_FINDINGS = {
    "action_replacement_target", "app_configuration_failed", "app_dynamic_input_preflight",
    "archive_no_workflow", "archive_unreadable", "audit_failed", "compiler_blocked",
    "contract_audit_unavailable", "database_connection_binding", "delivery_profile_required", "dynamic_input_configuration",
    "event_not_run",
    "expression_contract_boundary", "expression_engine_difference", "expression_needs_review",
    "external_path_binding", "input_unreadable", "invalid_workflow", "macro_workflow_event",
    "missing_file_configuration", "no_final_file_output",
    "python_tool", "recursive_macro", "side_effect_delivery",
    "target_contract_boundary", "unimplemented_format_option", "unreadable_macro",
    "unregistered_expression_functions", "unresolved_macro", "unsupported_action_mode",
    "unsupported_configuration_value", "unsupported_engine_configuration", "unsupported_file_format",
    "unsupported_format_option_value", "unsupported_runtime_setting", "unsupported_source",
    "unsupported_tool", "unsupported_workflow_event", "unverified_configuration_path",
}


@dataclass
class PackageBudget:
    entries: int = 0
    bytes: int = 0


def _error(source, code, error, members=(), *, stage):
    blocker = compiler_blocker(error, stage)
    finding = {**blocker, "code": code, "detail": blocker["message"], "primary": True}
    return {"source": str(source), "members": list(members), "wave": 3, "kind": "scan_error",
            "findings": [finding], "blockers": [finding]}


def _check_size(label, name, size, limit, kind):
    if size > limit:
        subject = f"{label} {name!r}" if name is not None else label
        raise ValueError(
            f"{subject} is {size:,} bytes, exceeding the "
            f"{limit:,}-byte ({limit // 1024**2} MiB) {kind} limit"
        )


def _read_definition(path, name):
    size = path.stat().st_size
    label = "Archive member" if name else "Workflow definition"
    _check_size(label, name or path.name, size, MAX_XML_BYTES, "workflow definition")
    with path.open("rb") as stream:
        data = stream.read(MAX_XML_BYTES + 1)
        if len(data) > MAX_XML_BYTES:
            _check_size(label, name or path.name, max(len(data), os.fstat(stream.fileno()).st_size),
                        MAX_XML_BYTES, "workflow definition")
    return data


def _member_path(name):
    # Apply Windows path rules even when the company portfolio is scanned on Linux.
    parts = name.replace("\\", "/").rstrip("/").split("/")
    if any(
        part in {"", ".", ".."} or part.rstrip(" .") != part or PureWindowsPath(part).is_reserved()
        or any(char in '<>:"|?*' or ord(char) < 32 for char in part)
        for part in parts
    ):
        raise ValueError(f"Invalid archive member path: {name!r}")
    return Path(*parts)


def _extract_definitions(source, root, budget):
    definitions = []
    with ZipFile(source) as archive:
        entries = archive.infolist()
        budget.entries += len(entries)
        if budget.entries > MAX_PACKAGE_ENTRIES:
            raise ValueError("Archive tree exceeds the member limit")
        seen = set()
        for entry in entries:
            member = _member_path(entry.filename)
            key = member.as_posix().casefold()
            if key in seen or stat.S_ISLNK(entry.external_attr >> 16):
                raise ValueError(f"Duplicate or linked archive member: {entry.filename!r}")
            seen.add(key)
            suffix = member.suffix.lower()
            if entry.is_dir() or entry.filename.endswith("\\") or suffix not in DEFINITIONS:
                continue
            budget.bytes += entry.file_size
            if suffix in PACKAGES:
                _check_size("Archive member", entry.filename, entry.file_size, MAX_PACKAGE_BYTES, "package size")
            else:
                _check_size("Archive member", entry.filename, entry.file_size, MAX_XML_BYTES, "workflow definition")
            _check_size(f"Archive tree size after member {entry.filename!r} (member size {entry.file_size:,} bytes)",
                        None, budget.bytes, MAX_PACKAGE_BYTES, "package size")
            definitions.append((member, entry))
        for member, entry in definitions:
            path = root / member
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as packed, path.open("xb") as output:
                copyfileobj(packed, output, length=1024**2)
    return sorted(member for member, _ in definitions)


def _archive_definitions(path, members, work_dir, budget):
    if len(members) >= MAX_DEPTH:
        raise ValueError("Archive tree exceeds the nesting limit")
    _check_size("Archive member" if members else "Archive", members[-1] if members else path.name,
                path.stat().st_size, MAX_PACKAGE_BYTES, "package size")
    work_dir.mkdir(exist_ok=False)
    return _extract_definitions(path, work_dir, budget)


def _scan_workflow(path, source, members, roots):
    stage = "parse"
    workflow = None
    try:
        data = _read_definition(path, members[-1] if members else None)
        workflow = XmlWorkflowParser().parse_xml(data, path)
        stage = "validate_ir"
        errors = validate_workflow_ir(workflow)
        if errors or not workflow.nodes:
            raise ValueError("; ".join(errors) or "Workflow has no tools")
    except Exception as error:
        row = _error(source, "invalid_workflow", error, members, stage=stage)
        if workflow is not None:
            try:
                with portfolio_macro_roots(roots):
                    inventory, _ = collect_workflow_inventory(workflow, delivery_scan=True, prepare=False)
            except Exception as inventory_error:
                blocker = compiler_blocker(inventory_error, "inventory", workflow=workflow)
                inventory = [{**blocker, "code": "audit_failed", "detail": blocker["message"], "active": True}]
            findings = [item for item in inventory if item["active"]]
            row["findings"].extend(findings)
            row["blockers"].extend(additional_blockers(row["blockers"][0], findings))
            row["missing_macros"] = missing_macro_references(findings)
        return row

    dependencies = None
    try:
        with portfolio_macro_roots(roots):
            audit = audit_workflow(workflow, staged_input_preflight=True, delivery_scan=True)
            try:
                dependencies = fingerprint_macro_sources(workflow)
            except Exception as error:
                blocker = compiler_blocker(error, "macro_resolve", workflow=workflow)
                audit["inventory"].append({**blocker, "code": "audit_failed", "detail": blocker["message"],
                                           "active": True})
    except Exception as error:
        return _error(source, "audit_failed", error, members, stage="inventory")

    findings = [item for item in audit["inventory"] if item["active"]]
    blockers = [item for item in findings if item["category"] is not None]
    if audit["phase_two"]["status"] != "compiled":
        compile_findings = []
        for issue in audit["phase_two"]["issues"]:
            code = ("action_replacement_target" if "Action replacement token is empty or absent"
                    in issue.get("reason", "") else "compiler_blocked")
            compile_findings.append({**issue, "code": code, "detail": issue["message"], "primary": not compile_findings})
        findings.extend(compile_findings)
        blockers = compile_findings + additional_blockers(compile_findings[0], blockers)
        wave = 3
    else:
        if not audit["phase_two"]["file_outputs"]:
            findings.append({"code": "no_final_file_output"})
        wave = 2 if findings else 1
    return {"source": str(source), "members": list(members), "wave": wave, "kind": "workflow",
            "tools": sorted({node.tool_type for node in workflow.nodes}), "findings": findings,
            "blockers": blockers, "missing_macros": missing_macro_references(findings),
            "_identity": (path.name.casefold(), hashlib.sha256(data).hexdigest(), dependencies, wave)
            if dependencies is not None else None}


def _scan_package(path, source, members, work_dir, budget, macro_roots):
    try:
        entries = _archive_definitions(path, members, work_dir, budget)
    except (OSError, ValueError, BadZipFile, RuntimeError, NotImplementedError, ZipDecompressionError) as error:
        return [_error(source, "archive_unreadable", error, members, stage="archive_extract")]
    rows = []
    for index, member in enumerate(entries):
        suffix = member.suffix.lower()
        location = (*members, member.as_posix())
        if suffix in PACKAGES:
            rows.extend(_scan_package(work_dir / member, source, location, work_dir.with_name(
                f"{work_dir.name}-{index}"
            ), budget, macro_roots))
        elif suffix in WORKFLOWS:
            rows.append(_scan_workflow(work_dir / member, source, location, (work_dir, *macro_roots)))
    if not any(row["kind"] != "skipped_asset" for row in rows):
        if members and all(member.suffix.lower() in PACKAGES for member in entries):
            rows.append({"source": str(source), "members": list(members), "kind": "skipped_asset",
                         "reason": "Nested archive contains no workflow definitions"})
        else:
            rows.append(_error(source, "archive_no_workflow", ValueError("No workflow or app found in archive"),
                               members, stage="archive_extract"))
    return rows


def _linked(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _discover(inputs):
    jobs, errors = {}, []

    def on_error(error):
        errors.append(_error(error.filename or "", "input_unreadable", error, stage="discover"))

    for source in inputs:
        try:
            path = source.resolve(strict=True)
            if path.is_file() and path.suffix.lower() in SOURCES:
                jobs.setdefault(path, path.parent)
            elif path.is_dir():
                for folder, children, files in os.walk(path, onerror=on_error):
                    base = Path(folder)
                    # A junction could leave the selected portfolio or create a loop.
                    children[:] = sorted(name for name in children if not _linked(base / name))
                    for name in files:
                        candidate = base / name
                        if candidate.suffix.lower() in SOURCES and not _linked(candidate):
                            previous = jobs.get(candidate, base)
                            if path == previous or path in previous.parents:
                                jobs[candidate] = path
            else:
                error = ValueError("Expected a directory, .yxmd, .yxwz, .yxzp, or .zip")
                errors.append(_error(source, "unsupported_source", error, stage="discover"))
        except OSError as error:
            on_error(error)
    return sorted(jobs.items()), errors


def _scan(job, macro_roots):
    path, root = job
    if path.suffix.lower() not in PACKAGES:
        return [_scan_workflow(path, path, (), (root, *macro_roots))]
    with TemporaryDirectory(prefix="a2p-portfolio-") as work:
        return _scan_package(path, path, (), Path(work).resolve() / "package", PackageBudget(), macro_roots)


def _unlock_curve(blocked, ready):
    """Greedily select the gap with greatest progress across the remaining workflows."""
    pending = [set(gaps) for gaps in blocked]
    curve = []
    while pending:
        scores = Counter()
        completions = Counter()
        for gaps in pending:
            for gap in gaps:
                scores[gap] += 1 / len(gaps)
                completions[gap] += len(gaps) == 1
        gap = min(scores, key=lambda key: (-completions[key], -scores[key], key))
        for gaps in pending:
            gaps.discard(gap)
        pending = [gaps for gaps in pending if gaps]
        ready += completions[gap]
        curve.append({"gap": gap, "additional_candidates": completions[gap], "cumulative_candidates": ready})
    return curve


def _aggregate(rows, source_count):
    known_tools = set(TOOL_REGISTRY.list_tool_types())
    waves, gaps, tools = Counter(), Counter(), Counter()
    blocked = []
    for row in rows:
        if row["kind"] == "skipped_asset":
            continue
        waves[f"wave_{row['wave']}"] += 1
        tools.update({tool if tool in known_tools else "UnknownOrCustom" for tool in row.get("tools", ())})
        keys = set()
        for finding in row["findings"]:
            code = finding["code"] if finding["code"] in PUBLIC_FINDINGS else "other_review"
            if tool := finding.get("tool_type"):
                code += "/" + (tool if tool in known_tools else "UnknownOrCustom")
            keys.add(code)
        gaps.update(keys)
        if keys and row["kind"] == "workflow":
            blocked.append(keys)
    return {"schema_version": 1, "source_count": source_count,
            "skipped_asset_count": sum(row["kind"] == "skipped_asset" for row in rows),
            "workflow_count": sum(row["kind"] == "workflow" for row in rows),
            "scan_errors": sum(row["kind"] == "scan_error" for row in rows),
            "waves": {f"wave_{index}": waves[f"wave_{index}"] for index in (1, 2, 3)},
            "workflows_by_tool": dict(sorted(tools.items())),
            "affected_by_gap": dict(sorted(gaps.items(), key=lambda item: (-item[1], item[0]))),
            "unlock_curve": _unlock_curve(blocked, waves["wave_1"])}


def scan_portfolio(inputs, *, jobs, macro_roots=()):
    work, rows = _discover(inputs)
    macro_roots = tuple(path.resolve(strict=True) for path in macro_roots)
    if any(not path.is_dir() for path in macro_roots):
        raise ValueError("Every macro root must be a directory")
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        for result in executor.map(lambda job: _scan(job, macro_roots), work):
            rows.extend(result)
    rows.sort(key=lambda row: (row["source"], row["members"]))
    unique = []
    by_identity = {}
    for row in rows:
        identity = row.pop("_identity", None)
        source = {"source": row["source"], "members": row["members"],
                  "kind": "archive" if row["members"] else "unpacked"}
        if identity is not None and identity in by_identity:
            by_identity[identity]["occurrences"].append(source)
            continue
        row["occurrences"] = [source]
        unique.append(row)
        if identity is not None:
            by_identity[identity] = row
    summary = _aggregate(unique, len(work))
    summary["blocker_summary"] = blocker_summary(unique)
    macro_counts = Counter(reference for row in unique for reference in row.get("missing_macros", ()))
    summary["missing_macros"] = dict(sorted(macro_counts.items(), key=lambda item: (-item[1], item[0].casefold(), item[0])))
    return unique, summary


def _write_summary_markdown(path, summary):
    lines = ["# Portfolio aggregate summary", "",
             f"- Workflows {summary['workflow_count']}",
             f"- Scan errors {summary['scan_errors']}", "",
             "| Wave | Count |", "| --- | ---: |"]
    lines.extend(f"| {wave} | {count} |" for wave, count in summary["waves"].items())
    lines.extend(["", "| Gap | Additional candidates | Cumulative candidates |", "| --- | ---: | ---: |"])
    lines.extend(
        f"| {entry['gap']} | {entry['additional_candidates']} | {entry['cumulative_candidates']} |"
        for entry in summary["unlock_curve"]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_portfolio(output, rows, summary):
    output.mkdir(parents=True, exist_ok=False)
    details = {"schema_version": 1, "rows": rows}
    shareable = shareable_summary(summary)
    for filename, payload in (
        ("local-details.json", details),
        ("portfolio-scan.json", details),
        ("shareable-summary.json", shareable),
        ("portfolio-aggregate-summary.json", shareable),
        ("summary.json", summary),
    ):
        (output / filename).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    _write_summary_markdown(output / "portfolio-aggregate-summary.md", summary)
    blocker_lines = ["# Portfolio blocker summary", "", *blocker_summary_markdown(summary["blocker_summary"])]
    if summary["missing_macros"]:
        blocker_lines.extend(["", "## Missing macros", "", "| Reference | Workflows |", "| --- | ---: |"])
        blocker_lines.extend(f"| {markdown_cell(name)} | {count} |" for name, count in summary["missing_macros"].items())
    (output / "blocker-summary.md").write_text("\n".join(blocker_lines) + "\n", encoding="utf-8")
    lines = ["# Portfolio scan", "", "| Source | Archive member | Wave | Findings |", "| --- | --- | ---: | --- |"]
    with (output / "workflows.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("source", "members", "source_kind", "wave", "kind", "findings"))
        for row in rows:
            codes = ", ".join(sorted({finding["code"] for finding in row.get("findings", ())}))
            wave = row.get("wave", "")
            if row["kind"] == "skipped_asset":
                codes = "skipped_asset"
            for occurrence in row["occurrences"]:
                member = " / ".join(occurrence["members"])
                source = occurrence["source"]
                writer.writerow((source, member, occurrence["kind"], wave, row["kind"], codes))
                cells = (source, member, str(wave), codes)
                lines.append("| " + " | ".join(cell.replace("|", r"\|").replace("\n", " ") for cell in cells) + " |")
    (output / "portfolio-scan.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def shareable_summary(summary):
    return {key: value for key, value in summary.items() if key not in {"blocker_summary", "missing_macros"}}
