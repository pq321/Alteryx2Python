"""Batch-convert Alteryx workflows/folders/YXZP packages directly into standalone Python packages.

Macros (`.yxmc`) are never converted as standalone top-level targets: every macro found in the
scanned directories, archives, or `--macro-root` paths is indexed and lowered directly inside
each workflow's own generated Python package.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any
from zipfile import BadZipFile
from zlib import error as ZipDecompressionError

from .generator.macro_sources import collect_macro_sources, portfolio_macro_roots
from .generator.package_compiler import ModularPackageGenerator
from .ir.validators import validate_workflow_ir
from .parser.xml_parser import XmlWorkflowParser
from .portfolio import (
    MAX_DEPTH,
    MAX_XML_BYTES,
    PACKAGES,
    WORKFLOWS,
    PackageBudget,
    _discover,
    _extract_definitions,
    _linked,
)


def _slug_part(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip()).strip("._")
    return cleaned or "workflow"


def _discover_macro_dirs(roots: tuple[Path, ...]) -> tuple[Path, ...]:
    dirs: list[Path] = []
    seen: set[Path] = set()

    def add(folder: Path) -> None:
        resolved = folder.resolve()
        if resolved not in seen and resolved.is_dir():
            seen.add(resolved)
            dirs.append(resolved)

    for root in roots:
        add(root)
        if not root.is_dir():
            continue
        for folder, children, files in os.walk(root):
            base = Path(folder)
            children[:] = sorted(name for name in children if not _linked(base / name))
            if any(name.lower().endswith(".yxmc") for name in files):
                add(base)
    return tuple(dirs)


def _relative_target_parts(source: Path, root: Path, members: tuple[str, ...]) -> list[str]:
    try:
        rel = source.relative_to(root)
    except ValueError:
        rel = Path(source.name)
    parts = [_slug_part(part) for part in rel.parent.parts]
    stem = _slug_part(rel.stem)
    if members:
        member_path = Path(*members)
        member_parts = [_slug_part(part) for part in member_path.parent.parts]
        member_stem = _slug_part(member_path.stem)
        parts.append(stem)
        parts.extend(member_parts)
        if member_stem.casefold() != stem.casefold() or member_parts:
            parts.append(member_stem)
    else:
        parts.append(stem)
    return parts or ["workflow"]


def _reserve_package_dir(packages_root: Path, parts: list[str], used: set[str]) -> Path:
    base_rel = Path(*parts)
    candidate = base_rel
    counter = 2
    while candidate.as_posix().casefold() in used:
        candidate = base_rel.with_name(f"{base_rel.name}-{counter}")
        counter += 1
    used.add(candidate.as_posix().casefold())
    return packages_root / candidate


def _compile_one(
    workflow_path: Path,
    *,
    source: Path,
    members: tuple[str, ...],
    destination: Path,
    macro_roots: tuple[Path, ...],
    levels: tuple[int, ...],
    semantics: str,
    delivery_profile: str | None,
) -> dict[str, Any]:
    started = perf_counter()
    entry: dict[str, Any] = {
        "source": str(source),
        "members": list(members),
        "status": "blocked",
        "semantics": semantics,
        "optimization_levels": list(levels),
        "native_equivalence": "unverified",
        "embedded_macros": [],
        "packages": {},
    }
    try:
        with workflow_path.open("rb") as stream:
            data = stream.read(MAX_XML_BYTES + 1)
        if len(data) > MAX_XML_BYTES:
            raise ValueError("Workflow definition exceeds the size limit")
        workflow = XmlWorkflowParser().parse_xml(data, workflow_path)
        errors = validate_workflow_ir(workflow)
        if errors or not workflow.nodes:
            raise ValueError("; ".join(errors) or "Workflow has no tools")
        entry["node_count"] = len(workflow.nodes)
        entry["tool_types"] = sorted({node.tool_type for node in workflow.nodes})
    except Exception as error:
        entry["error"] = {"type": type(error).__name__, "message": str(error)}
        entry["elapsed_seconds"] = round(perf_counter() - started, 3)
        return entry

    generator = ModularPackageGenerator()
    try:
        with portfolio_macro_roots((workflow_path.parent, *macro_roots)):
            macro_sources, missing_macros = collect_macro_sources(workflow)
            if macro_sources:
                entry["embedded_macros"] = sorted(macro_sources.keys())
            if missing_macros:
                entry["missing_macros"] = sorted(missing_macros)
            for level in levels:
                artifact = generator.generate(
                    workflow,
                    optimization_level=level,
                    delivery_profile=delivery_profile,
                    semantics=semantics,
                )
                target_dir = destination / f"o{level}" if len(levels) > 1 else destination
                written = artifact.write(target_dir)
                entry["packages"][f"o{level}"] = {
                    "path": str(target_dir),
                    "entrypoint": str(target_dir / "cli.py"),
                    "files": len(written),
                    "outputs": list(artifact.config_spec.outputs.keys()),
                }
        entry["status"] = "converted"
    except Exception as error:
        entry["error"] = {"type": type(error).__name__, "message": str(error)}
    entry["elapsed_seconds"] = round(perf_counter() - started, 3)
    return entry


def _collect_archive_targets(
    archive_path: Path,
    source: Path,
    root: Path,
    members: tuple[str, ...],
    work_dir: Path,
    budget: PackageBudget,
    extra_macro_roots: tuple[Path, ...],
) -> tuple[list[tuple[Path, Path, Path, tuple[str, ...], tuple[Path, ...]]], list[dict[str, Any]]]:
    targets: list[tuple[Path, Path, Path, tuple[str, ...], tuple[Path, ...]]] = []
    errors: list[dict[str, Any]] = []
    try:
        if len(members) >= MAX_DEPTH:
            raise ValueError("Archive tree exceeds the nesting limit")
        work_dir.mkdir(exist_ok=False)
        entries = _extract_definitions(archive_path, work_dir, budget)
    except (OSError, ValueError, BadZipFile, RuntimeError, NotImplementedError, ZipDecompressionError) as error:
        return [], [{
            "source": str(source),
            "members": list(members),
            "status": "blocked",
            "native_equivalence": "unverified",
            "embedded_macros": [],
            "packages": {},
            "error": {"type": type(error).__name__, "message": str(error)},
        }]
    archive_macro_dirs = _discover_macro_dirs((work_dir,))
    combined_macros = (*archive_macro_dirs, *extra_macro_roots)
    for index, member in enumerate(entries):
        suffix = member.suffix.lower()
        location = (*members, member.as_posix())
        if suffix in PACKAGES:
            sub_targets, sub_errors = _collect_archive_targets(
                work_dir / member,
                source,
                root,
                location,
                work_dir.with_name(f"{work_dir.name}-{index}"),
                budget,
                combined_macros,
            )
            targets.extend(sub_targets)
            errors.extend(sub_errors)
        elif suffix in WORKFLOWS:
            targets.append((work_dir / member, source, root, location, combined_macros))
    if not targets and not errors:
        errors.append({
            "source": str(source),
            "members": list(members),
            "status": "blocked",
            "native_equivalence": "unverified",
            "embedded_macros": [],
            "packages": {},
            "error": {"type": "ValueError", "message": "No workflow or app found in archive"},
        })
    return targets, errors


def batch_convert(
    sources: list[Path],
    output_dir: Path,
    *,
    optimization_level: str = "2",
    semantics: str = "strict",
    delivery_profile: str | None = None,
    macro_roots: tuple[Path, ...] = (),
    jobs: int = 4,
    verbose: bool = False,
    platform: str | None = None,
) -> dict[str, Any]:
    """Convert workflows into standalone packages and optionally onboard those packages."""
    if platform is not None:
        from .platform_onboard import PLATFORMS

        if platform not in PLATFORMS:
            raise ValueError("platform must be 'fabric' or 'databricks'")
    if optimization_level == "both":
        levels = (0, 2)
    elif optimization_level in {"0", "2"}:
        levels = (int(optimization_level),)
    else:
        raise ValueError("optimization_level must be '0', '2', or 'both'")
    if semantics not in {"strict", "modern"}:
        raise ValueError("semantics must be 'strict' or 'modern'")
    if jobs < 1:
        raise ValueError("jobs must be at least 1")

    resolved_macro_roots = tuple(path.resolve(strict=True) for path in macro_roots)
    if any(not path.is_dir() for path in resolved_macro_roots):
        raise ValueError("Every --macro-root must be a directory")

    output_dir = output_dir.resolve()
    if output_dir.exists() and any(output_dir.iterdir() if output_dir.is_dir() else [output_dir]):
        raise FileExistsError(f"Use a fresh --output-dir; target already exists: {output_dir}")

    started = perf_counter()
    work, discovery_errors = _discover(sources)
    discovered_roots = tuple(dict.fromkeys(root for _, root in work))
    indexed_macro_dirs = _discover_macro_dirs((*discovered_roots, *resolved_macro_roots))

    output_dir.mkdir(parents=True, exist_ok=True)
    packages_root = output_dir / "packages"
    packages_root.mkdir(parents=True, exist_ok=True)

    results: list[dict[str, Any]] = [
        {
            "source": err["source"],
            "members": err["members"],
            "status": "blocked",
            "semantics": semantics,
            "optimization_levels": list(levels),
            "native_equivalence": "unverified",
            "embedded_macros": [],
            "packages": {},
            "error": {"type": "DiscoveryError", "message": err["findings"][0]["detail"]},
        }
        for err in discovery_errors
    ]

    with TemporaryDirectory(prefix="a2p-batch-convert-") as temp_root:
        temp_base = Path(temp_root).resolve()
        tasks: list[tuple[Path, Path, tuple[str, ...], Path, tuple[Path, ...]]] = []
        used_paths: set[str] = set()

        for idx, (path, root) in enumerate(work):
            if path.suffix.lower() in PACKAGES:
                sub_targets, sub_errors = _collect_archive_targets(
                    path,
                    path,
                    root,
                    (),
                    temp_base / f"archive-{idx}",
                    PackageBudget(),
                    indexed_macro_dirs,
                )
                results.extend(sub_errors)
                for wf_path, src, src_root, members, m_roots in sub_targets:
                    dest = _reserve_package_dir(packages_root, _relative_target_parts(src, src_root, members), used_paths)
                    tasks.append((wf_path, src, members, dest, m_roots))
            else:
                dest = _reserve_package_dir(packages_root, _relative_target_parts(path, root, ()), used_paths)
                tasks.append((path, path, (), dest, indexed_macro_dirs))

        total = len(tasks)
        if verbose:
            print(
                f"[batch-convert] Discovered {total} workflow(s) (macros indexed from {len(indexed_macro_dirs)} dir(s), "
                f"semantics={semantics}, optimization={optimization_level})",
                file=sys.stderr,
                flush=True,
            )

        def run_task(item: tuple[int, tuple[Path, Path, tuple[str, ...], Path, tuple[Path, ...]]]) -> dict[str, Any]:
            index, (wf_path, src, members, dest, m_roots) = item
            res = _compile_one(
                wf_path,
                source=src,
                members=members,
                destination=dest,
                macro_roots=m_roots,
                levels=levels,
                semantics=semantics,
                delivery_profile=delivery_profile,
            )
            if verbose:
                label = f"{src.name}" + (f" [{'/'.join(members)}]" if members else "")
                macro_note = f", {len(res['embedded_macros'])} macro(s) embedded" if res["embedded_macros"] else ""
                if res["status"] == "converted":
                    print(
                        f"[batch-convert] [{index}/{total}] OK      {label} ({res['elapsed_seconds']:.1f}s{macro_note}) -> {dest}",
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    err = res.get("error", {})
                    print(
                        f"[batch-convert] [{index}/{total}] BLOCKED {label} ({err.get('type', 'Error')}: {err.get('message', '')})",
                        file=sys.stderr,
                        flush=True,
                    )
            return res

        if jobs == 1 or total <= 1:
            compiled = [run_task((i, task)) for i, task in enumerate(tasks, 1)]
        else:
            with ThreadPoolExecutor(max_workers=jobs) as executor:
                compiled = list(executor.map(run_task, enumerate(tasks, 1)))
        results.extend(compiled)

    results.sort(key=lambda item: (item["source"], item["members"]))
    converted_count = sum(1 for item in results if item["status"] == "converted")
    blocked_count = len(results) - converted_count
    report: dict[str, Any] = {
        "command": "batch-convert",
        "status": "completed" if blocked_count == 0 else "completed_with_blockers",
        "output_dir": str(output_dir),
        "semantics": semantics,
        "optimization_levels": list(levels),
        "delivery_profile": delivery_profile,
        "native_equivalence": "unverified",
        "summary": {
            "total": len(results),
            "converted": converted_count,
            "blocked": blocked_count,
            "embedded_macro_links": sum(len(item.get("embedded_macros", ())) for item in results),
            "elapsed_seconds": round(perf_counter() - started, 3),
        },
        "workflows": results,
    }
    if platform is not None:
        from .platform_onboard import onboard_batch

        deployment = onboard_batch(packages_root, output_dir / f"deploy_{platform}", platform=platform)
        report["platform_deployment"] = deployment
        if deployment["status"] != "completed":
            report["status"] = "completed_with_blockers"
        manifest_path = output_dir / "batch-manifest.json"
        report["batch_manifest"] = str(manifest_path)
        manifest_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    report_json = output_dir / "batch-report.json"
    report_md = output_dir / "batch-report.md"
    report_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    _write_markdown_report(report_md, report)
    report["report_json"] = str(report_json)
    report["report_markdown"] = str(report_md)
    return report


def _write_markdown_report(path: Path, report: dict[str, Any]) -> None:
    summary = report["summary"]
    lines = [
        "# Batch conversion report",
        "",
        f"- Converted: **{summary['converted']} / {summary['total']}** (blocked: {summary['blocked']})",
        f"- Semantics: `{report['semantics']}` | Optimization levels: `{report['optimization_levels']}` | Native Designer parity: `{report['native_equivalence']}`",
        f"- Embedded macro references folded into workflow packages: {summary['embedded_macro_links']}",
        "",
        "| Workflow | Status | Embedded macros | Package(s) / Reason |",
        "| --- | --- | ---: | --- |",
    ]
    for item in report["workflows"]:
        label = Path(item["source"]).name + (f" ({'/'.join(item['members'])})" if item["members"] else "")
        macros = len(item.get("embedded_macros", ()))
        if item["status"] == "converted":
            detail = ", ".join(f"`{lvl}`: `{info['path']}`" for lvl, info in item["packages"].items())
        else:
            err = item.get("error", {})
            detail = f"{err.get('type', 'Error')}: {err.get('message', '')}"
        lines.append(
            f"| {label.replace('|', r'\|')} | {item['status']} | {macros} | {detail.replace('|', r'\|')} |"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
