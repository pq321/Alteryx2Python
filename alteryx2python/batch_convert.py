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

from .diagnostics import (
    additional_blockers, blocker_summary, blocker_summary_markdown, compiler_blocker, markdown_cell, missing_macro_references,
)
from .generator.macro_sources import collect_macro_sources, portfolio_macro_roots
from .generator.package_compiler import ModularPackageGenerator
from .ir.validators import validate_workflow_ir
from .parser.xml_parser import XmlWorkflowParser
from .portfolio import (
    PACKAGES,
    WORKFLOWS,
    PackageBudget,
    _archive_definitions,
    _discover,
    _linked,
    _read_definition,
)
from .workflow_audit import collect_workflow_inventory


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


def _reserve_package_dir(base: Path, used: set[str]) -> Path:
    candidate = base
    counter = 2
    while candidate.as_posix().casefold() in used:
        candidate = base.with_name(f"{base.name}-{counter}")
        counter += 1
    used.add(candidate.as_posix().casefold())
    return candidate


def _blocked_entry(source, members, blocker):
    return {
        "source": str(source), "members": list(members), "status": "blocked",
        "native_equivalence": "unverified", "embedded_macros": [], "packages": {},
        "error": {"type": blocker["error_type"], **blocker},
        "blockers": [{**blocker, "primary": True}],
    }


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
    roots = (workflow_path.parent, *macro_roots)
    workflow = None
    stage = "parse"
    try:
        data = _read_definition(workflow_path, members[-1] if members else None)
        workflow = XmlWorkflowParser().parse_xml(data, workflow_path)
        stage = "validate_ir"
        errors = validate_workflow_ir(workflow)
        if errors or not workflow.nodes:
            raise ValueError("; ".join(errors) or "Workflow has no tools")
        entry["node_count"] = len(workflow.nodes)
        entry["tool_types"] = sorted({node.tool_type for node in workflow.nodes})
        stage = "macro_resolve"
        with portfolio_macro_roots(roots):
            macro_sources, missing_macros = collect_macro_sources(workflow)
            if macro_sources:
                entry["embedded_macros"] = sorted(macro_sources.keys())
            if missing_macros:
                entry["missing_macros"] = sorted(set(missing_macros))
            stage = "lower"
            generator = ModularPackageGenerator()
            for level in levels:
                stage = "lower"
                artifact = generator.generate(
                    workflow,
                    optimization_level=level,
                    delivery_profile=delivery_profile,
                    semantics=semantics,
                )
                target_dir = destination / f"o{level}" if len(levels) > 1 else destination
                stage = "emit"
                written = artifact.write(target_dir)
                entry["packages"][f"o{level}"] = {
                    "path": str(target_dir),
                    "entrypoint": str(target_dir / "cli.py"),
                    "files": len(written),
                    "outputs": list(artifact.config_spec.outputs.keys()),
                }
        entry["status"] = "converted"
    except Exception as error:
        blocker = compiler_blocker(error, stage, workflow=workflow)
        entry["error"] = {"type": blocker["error_type"], **blocker}
        entry["blockers"] = [{**blocker, "primary": True}]
        if workflow is not None:
            try:
                with portfolio_macro_roots(roots):
                    inventory, _ = collect_workflow_inventory(
                        workflow, delivery_scan=True, delivery_profile=delivery_profile, prepare=False,
                    )
            except Exception as inventory_error:
                entry["blockers"].append(compiler_blocker(inventory_error, "inventory", workflow=workflow))
            else:
                active = [item for item in inventory if item["active"]]
                entry["blockers"].extend(additional_blockers(blocker, active))
                if missing := missing_macro_references(active):
                    entry["missing_macros"] = missing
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
    records: list[dict[str, Any]] = []
    try:
        entries = _archive_definitions(archive_path, members, work_dir, budget)
    except (OSError, ValueError, BadZipFile, RuntimeError, NotImplementedError, ZipDecompressionError) as error:
        return [], [_blocked_entry(source, members, compiler_blocker(error, "archive_extract"))]
    archive_macro_dirs = _discover_macro_dirs((work_dir,))
    combined_macros = (*archive_macro_dirs, *extra_macro_roots)
    for index, member in enumerate(entries):
        suffix = member.suffix.lower()
        location = (*members, member.as_posix())
        if suffix in PACKAGES:
            sub_targets, sub_records = _collect_archive_targets(
                work_dir / member,
                source,
                root,
                location,
                work_dir.with_name(f"{work_dir.name}-{index}"),
                budget,
                combined_macros,
            )
            targets.extend(sub_targets)
            records.extend(sub_records)
        elif suffix in WORKFLOWS:
            targets.append((work_dir / member, source, root, location, combined_macros))
    if not targets and not any(record["status"] == "blocked" for record in records):
        if members and all(member.suffix.lower() in PACKAGES for member in entries):
            records.append({"source": str(source), "members": list(members), "status": "skipped_asset",
                            "reason": "Nested archive contains no workflow definitions"})
        else:
            blocker = compiler_blocker(ValueError("No workflow or app found in archive"), "archive_extract")
            records.append(_blocked_entry(source, members, {**blocker, "code": "archive_no_workflow"}))
    return targets, records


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
            **_blocked_entry(err["source"], err["members"], err["blockers"][0]),
            "semantics": semantics,
            "optimization_levels": list(levels),
        }
        for err in discovery_errors
    ]

    skipped_assets = []
    with TemporaryDirectory(prefix="a2p-batch-convert-") as temp_root:
        temp_base = Path(temp_root).resolve()
        targets = []

        for idx, (path, root) in enumerate(work):
            if path.suffix.lower() in PACKAGES:
                sub_targets, sub_records = _collect_archive_targets(
                    path,
                    path,
                    root,
                    (),
                    temp_base / f"archive-{idx}",
                    PackageBudget(),
                    indexed_macro_dirs,
                )
                results.extend(record for record in sub_records if record["status"] == "blocked")
                skipped_assets.extend(record for record in sub_records if record["status"] == "skipped_asset")
                targets.extend(sub_targets)
            else:
                targets.append((path, path, root, (), indexed_macro_dirs))

        destinations = [packages_root.joinpath(*_relative_target_parts(src, root, members))
                        for _, src, root, members, _ in targets]
        used_paths: set[str] = set()
        tasks = [(wf_path, src, members, _reserve_package_dir(dest, used_paths), m_roots)
                 for (wf_path, src, _, members, m_roots), dest in zip(targets, destinations)]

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

        # A child package would create a nonempty destination for its parent. Run each
        # related group parent-first while independent destinations remain concurrent.
        groups = {}
        for item in sorted(enumerate(tasks, 1), key=lambda item: len(item[1][3].parts)):
            dest = item[1][3]
            key = next((parent.as_posix().casefold() for parent in reversed(dest.parents)
                        if parent.as_posix().casefold() in groups), dest.as_posix().casefold())
            groups.setdefault(key, []).append(item)

        def run_group(group):
            return [run_task(item) for item in group]

        if jobs == 1 or len(groups) <= 1:
            compiled = [result for group in groups.values() for result in run_group(group)]
        else:
            with ThreadPoolExecutor(max_workers=jobs) as executor:
                compiled = [result for group in executor.map(run_group, groups.values()) for result in group]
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
            "skipped_assets": len(skipped_assets),
            "embedded_macro_links": sum(len(item.get("embedded_macros", ())) for item in results),
            "elapsed_seconds": round(perf_counter() - started, 3),
        },
        "workflows": results,
        "skipped_assets": skipped_assets,
        "blocker_summary": blocker_summary(results),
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
        f"- Nested data archives skipped: {summary['skipped_assets']}",
        "",
        "## Blocker Summary (Pareto by Category & Stage)",
        "",
        *blocker_summary_markdown(report["blocker_summary"]),
        "",
        "| Workflow | Status | Embedded macros | Package(s) / Reason | Stage | Category | Compiler location | Additional blockers |",
        "| --- | --- | ---: | --- | --- | --- | --- | ---: |",
    ]
    for item in report["workflows"]:
        label = Path(item["source"]).name + (f" ({'/'.join(item['members'])})" if item["members"] else "")
        macros = len(item.get("embedded_macros", ()))
        stage = category = location = ""
        additional = 0
        if item["status"] == "converted":
            detail = ", ".join(f"`{lvl}`: `{info['path']}`" for lvl, info in item["packages"].items())
        else:
            err = item.get("error", {})
            detail = f"{err.get('type', 'Error')}: {err.get('message', '')}"
            stage, category, location = err["stage"], err["category"], err["location"] or "—"
            additional = len(item["blockers"]) - 1
        lines.append("| " + " | ".join(map(markdown_cell, (
            label, item["status"], macros, detail, stage, category, location, additional,
        ))) + " |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
