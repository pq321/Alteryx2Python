"""Scan workflow portfolios without executing the workflows or their dependencies."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path, PureWindowsPath
from shutil import copyfileobj
import stat
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from .generator.macro_sources import portfolio_macro_roots
from .ir.validators import validate_workflow_ir
from .parser.xml_parser import XmlWorkflowParser
from .tools.registry import TOOL_REGISTRY
from .workflow_audit import audit_workflow


WORKFLOWS = {".yxmd", ".yxwz"}
PACKAGE = ".yxzp"
SOURCES = WORKFLOWS | {PACKAGE}
DEFINITIONS = SOURCES | {".yxmc"}
MAX_XML_BYTES = 32 * 1024**2
MAX_PACKAGE_BYTES = 512 * 1024**2
MAX_PACKAGE_ENTRIES = 10_000
MAX_DEPTH = 16


@dataclass
class PackageBudget:
    entries: int = 0
    bytes: int = 0


def _error(source, code, error, members=()):
    return {"source": str(source), "members": list(members), "wave": 3, "kind": "scan_error",
            "findings": [{"code": code, "detail": str(error),
                          **({"error_type": type(error).__name__} if isinstance(error, Exception) else {})}]}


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
            limit = MAX_PACKAGE_BYTES if suffix == PACKAGE else MAX_XML_BYTES
            if entry.file_size > limit or budget.bytes > MAX_PACKAGE_BYTES:
                raise ValueError("Archive tree exceeds the workflow definition size limit")
            definitions.append((member, entry))
        for member, entry in definitions:
            path = root / member
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as packed, path.open("xb") as output:
                copyfileobj(packed, output, length=1024**2)
    return sorted(member for member, _ in definitions)


def _scan_workflow(path, source, members, roots):
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_XML_BYTES + 1)
        if len(data) > MAX_XML_BYTES:
            raise ValueError("Workflow definition exceeds the size limit")
        workflow = XmlWorkflowParser().parse_xml(data, path)
        errors = validate_workflow_ir(workflow)
        if errors or not workflow.nodes:
            raise ValueError("; ".join(errors) or "Workflow has no tools")
    except Exception as error:
        return _error(source, "invalid_workflow", error, members)

    try:
        with portfolio_macro_roots(roots):
            audit = audit_workflow(workflow, staged_input_preflight=True, delivery_scan=True)
    except Exception as error:
        return _error(source, "audit_failed", error, members)

    findings = [item for item in audit["inventory"] if item["active"]]
    if audit["phase_two"]["status"] != "compiled":
        for issue in audit["phase_two"]["issues"]:
            code = ("action_replacement_target" if "Action replacement token is empty or absent"
                    in issue.get("reason", "") else "compiler_blocked")
            findings.append({**issue, "code": code})
        wave = 3
    else:
        if not audit["phase_two"]["file_outputs"]:
            findings.append({"code": "no_final_file_output"})
        wave = 2 if findings else 1
    return {"source": str(source), "members": list(members), "wave": wave, "kind": "workflow",
            "tools": sorted({node.tool_type for node in workflow.nodes}), "findings": findings}


def _scan_package(path, source, members, work_dir, budget, macro_roots):
    try:
        if len(members) >= MAX_DEPTH:
            raise ValueError("Archive tree exceeds the nesting limit")
        work_dir.mkdir(exist_ok=False)
        entries = _extract_definitions(path, work_dir, budget)
    except (OSError, ValueError, BadZipFile, RuntimeError, NotImplementedError) as error:
        return [_error(source, "archive_unreadable", error, members)]
    rows = []
    for index, member in enumerate(entries):
        suffix = member.suffix.lower()
        location = (*members, member.as_posix())
        if suffix == PACKAGE:
            rows.extend(_scan_package(work_dir / member, source, location, work_dir.with_name(
                f"{work_dir.name}-{index}"
            ), budget, macro_roots))
        elif suffix in WORKFLOWS:
            rows.append(_scan_workflow(work_dir / member, source, location, (work_dir, *macro_roots)))
    return rows or [_error(source, "archive_no_workflow", "No workflow or app found in archive", members)]


def _linked(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _discover(inputs):
    jobs, errors = {}, []

    def on_error(error):
        errors.append(_error(error.filename or "", "input_unreadable", error))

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
                errors.append(_error(source, "unsupported_source", "Expected a directory, .yxmd, .yxwz, or .yxzp"))
        except OSError as error:
            on_error(error)
    return sorted(jobs.items()), errors


def _scan(job, macro_roots):
    path, root = job
    if path.suffix.lower() != PACKAGE:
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
        waves[f"wave_{row['wave']}"] += 1
        tools.update({tool if tool in known_tools else "UnknownOrCustom" for tool in row.get("tools", ())})
        keys = {
            f"{finding['code']}/{tool if tool in known_tools else 'UnknownOrCustom'}"
            if (tool := finding.get("tool_type")) else finding["code"]
            for finding in row["findings"]
        }
        gaps.update(keys)
        if keys and row["kind"] == "workflow":
            blocked.append(keys)
    return {"schema_version": 1, "source_count": source_count,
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
    return rows, _aggregate(rows, len(work))


def write_portfolio(output, rows, summary):
    output.mkdir(parents=True, exist_ok=False)
    for filename, payload in (
        ("local-details.json", {"schema_version": 1, "rows": rows}),
        ("shareable-summary.json", summary),
    ):
        (output / filename).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
