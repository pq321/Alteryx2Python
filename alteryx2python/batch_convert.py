"""Batch-convert Alteryx workflows/folders/YXZP packages directly into standalone Python packages.

Macro files are indexed in scanned directories, archives, and `--macro-root` paths
and lowered inside each workflow's own generated Python package.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
import json
from pathlib import Path
import re
from shutil import rmtree
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock
from time import perf_counter
from typing import Any
from uuid import uuid4
from zipfile import BadZipFile
from zlib import error as ZipDecompressionError

from ._source_checkpoint import SourceCheckpoint, atomic_json, atomic_text
from .diagnostics import (
    additional_blockers, attach_blocker_xml, blocker_summary, blocker_summary_markdown, compiler_blocker,
    markdown_cell, missing_macro_references, workflow_identity, workflow_label,
)
from .generator.macro_sources import (
    collect_macro_sources, explicit_macro_roots, local_macro_sources, package_macro_roots, portfolio_macro_roots,
)
from .generator.business_layout import TARGETS
from .generator.package_compiler import ModularPackageGenerator, PACKAGE_TEMPLATE_VERSION
from .ir.validators import validate_workflow_ir
from .parser.xml_parser import XmlWorkflowParser
from .portfolio import (
    ARCHIVE_ERRORS,
    PACKAGES,
    WORKFLOWS,
    PackageBudget,
    _ExtractionCache,
    _archive_definitions,
    _cached_definitions,
    _discover,
    _read_definition,
    _remote,
    stage_remote_source,
)
from .workflow_audit import collect_workflow_inventory, recover_inventory_workflow


def _slug_part(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip()).strip("._")
    return cleaned or "workflow"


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


def _package_parts(parts) -> tuple[str, ...]:
    # A reservation such as Desk-2 can collide with a source named Desk-2.
    return tuple(re.sub(r"(?:-\d+)+$", "", part.casefold()) for part in parts)


def _package_group(parts, bases):
    return next((parts[:depth] for depth in range(1, len(parts) + 1) if parts[:depth] in bases), None)


def _publish_packages(pending: Path, packages: Path, source: str, files: list[Path]) -> None:
    if not files:
        return
    for relative in files:
        if (packages / relative).exists():
            raise FileExistsError(packages / relative)
    # Keep enough information to undo a publish interrupted before the checkpoint.
    atomic_json(pending / "publish.json", {"source": source, "files": [path.as_posix() for path in files]})
    for relative in files:
        target = packages / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        (pending / "build" / relative).replace(target)


def _recover_publications(pending_root: Path, packages: Path, completed) -> None:
    if not pending_root.is_dir():
        return
    for pending in pending_root.iterdir():
        if not pending.is_dir() or pending.resolve().parent != pending_root:
            raise ValueError(f"Unexpected package staging path {pending}")
        journal = pending / "publish.json"
        if journal.is_file():
            publication = json.loads(journal.read_bytes())
            if publication["source"] not in completed:
                for name in publication["files"]:
                    target = (packages / name).resolve()
                    if not target.is_relative_to(packages):
                        raise ValueError(f"Unexpected package path {target}")
                    target.unlink(missing_ok=True)
        rmtree(pending)


def _blocked_entry(source, members, blocker):
    return {
        "source": str(source), "members": list(members), "status": "blocked",
        **workflow_identity(source, members),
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
    target: str,
    delivery_profile: str | None,
    write_package,
    cached: bool = False,
) -> dict[str, Any]:
    started = perf_counter()
    entry: dict[str, Any] = {
        "source": str(source),
        "members": list(members),
        "target": target,
        **workflow_identity(source, members, workflow_path if cached else None),
        "status": "blocked",
        "semantics": semantics,
        "optimization_levels": list(levels),
        "native_equivalence": "unverified",
        "embedded_macros": [],
        "packages": {},
    }
    definition_path = workflow_path if members or cached else source
    roots = (definition_path.parent, *macro_roots)
    owners = macro_roots[:1] if members else ()
    workflow = None
    data = None
    stage = "parse"
    try:
        data = _read_definition(workflow_path, members[-1] if members else None)
        workflow = XmlWorkflowParser().parse_xml(data, definition_path)
        stage = "validate_ir"
        errors = validate_workflow_ir(workflow)
        if errors or not workflow.nodes:
            raise ValueError("; ".join(errors) or "Workflow has no tools")
        entry["node_count"] = len(workflow.nodes)
        entry["tool_types"] = sorted({node.tool_type for node in workflow.nodes})
        stage = "macro_resolve"
        with package_macro_roots(owners), portfolio_macro_roots(roots):
            bindings = {}
            macro_sources, missing_macros = collect_macro_sources(workflow, snapshot_bindings=bindings)
            if macro_sources:
                entry["embedded_macros"] = sorted(macro_sources.keys())
                workflow.metadata.update(embedded_macros=macro_sources, embedded_macro_bindings=bindings)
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
                    semantics=semantics, target=target,
                    editable=semantics == "modern" and level == 2,
                )
                target_dir = destination / f"o{level}" if len(levels) > 1 else destination
                stage = "emit"
                written = write_package(artifact, target_dir)
                if manual := artifact.manifest.get("manual_steps"):
                    entry["manual_steps"] = manual
                entry["packages"][f"o{level}"] = {
                    "path": str(target_dir),
                    "entrypoint": str(target_dir / "cli.py"),
                    "files": len(written),
                    "outputs": list(artifact.config_spec.outputs.keys()),
                }
        entry["status"] = "needs_edit" if entry.get("manual_steps") else "converted"
    except Exception as error:
        blocker = compiler_blocker(error, stage, workflow=workflow)
        recovered = []
        if workflow is None:
            workflow, recovered = recover_inventory_workflow(data, definition_path, error)
        if recovered:
            blocker = recovered.pop(0)
        entry["error"] = {"type": blocker["error_type"], **blocker}
        entry["blockers"] = [{**blocker, "primary": True}, *recovered]
        if workflow is not None:
            try:
                with package_macro_roots(owners), portfolio_macro_roots(roots):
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
            attach_blocker_xml([entry['error'], *entry['blockers']], data, source=workflow.source_file)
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
    combined_macros = (work_dir, *extra_macro_roots)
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
    semantics: str = "modern",
    target: str | None = None,
    delivery_profile: str | None = None,
    macro_roots: tuple[Path, ...] = (),
    jobs: int = 4,
    verbose: bool = False,
    platform: str | None = None,
    resume: bool = False,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Convert workflows into standalone packages and optionally onboard those packages."""
    if platform is not None:
        from .platform_onboard import PLATFORMS

        if platform not in PLATFORMS:
            raise ValueError("platform must be 'fabric' or 'databricks'")
    target = target or platform or "local"
    if target not in TARGETS or (platform and target not in ("portable", platform)):
        raise ValueError("Package target must include the requested deployment platform")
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
    checkpoint = SourceCheckpoint(output_dir, resume=resume)
    packages_root = output_dir / "packages"
    packages_root.mkdir(exist_ok=True)
    pending_root = output_dir / ".pending-packages"
    if resume and checkpoint.records:
        try:
            previous = json.loads((output_dir / "batch-report.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError("Cannot verify batch compiler settings. Use a fresh output directory.") from error
        if not isinstance(previous, dict) or any(previous.get(key) != value for key, value in {
            "target": target, "template_version": PACKAGE_TEMPLATE_VERSION, "semantics": semantics,
            "optimization_levels": list(levels), "delivery_profile": delivery_profile,
        }.items()):
            raise ValueError("Batch compiler settings changed. Use a fresh output directory.")
    if resume:
        _recover_publications(pending_root, packages_root, checkpoint.records)

    started = perf_counter()
    report_lock = Lock()
    stop = Event()
    initial_count = len(checkpoint.records)
    total = initial_count
    discovery_records = []
    cached_paths = {}
    cache = _ExtractionCache(cache_dir) if cache_dir is not None else None

    def report(status):
        rows = [*discovery_records, *(row for record in checkpoint.records.values() for row in record["rows"])]
        rows = [{**workflow_identity(row['source'], row['members']), **row} for row in rows]
        rows.sort(key=lambda row: (row["source"], row["members"]))
        skipped_assets = [row for row in rows if row["status"] == "skipped_asset"]
        results = [row for row in rows if row["status"] != "skipped_asset"]
        converted = sum(row["status"] == "converted" for row in results)
        needs_edit = sum(row["status"] == "needs_edit" for row in results)
        blocked = len(results) - converted - needs_edit
        if status == "completed" and (blocked or needs_edit):
            status = "completed_with_blockers" if blocked else "completed_with_edits"
        return {
            "command": "batch-convert",
            "target": target, "template_version": PACKAGE_TEMPLATE_VERSION,
            "status": status,
            "output_dir": str(output_dir),
            "semantics": semantics,
            "optimization_levels": list(levels),
            "delivery_profile": delivery_profile,
            "native_equivalence": "unverified",
            "summary": {
                "completed_sources": len(checkpoint.records),
                "total_sources": total,
                "total": len(results),
                "converted": converted,
                "needs_edit": needs_edit,
                "blocked": blocked,
                "skipped_assets": len(skipped_assets),
                "embedded_macro_links": sum(len(item.get("embedded_macros", ())) for item in results),
                "elapsed_seconds": round(perf_counter() - started, 3),
            },
            "workflows": results,
            "skipped_assets": skipped_assets,
            "blocker_summary": blocker_summary(results),
        }

    def refresh(current):
        report_json = output_dir / "batch-report.json"
        report_md = output_dir / "batch-report.md"
        atomic_json(report_json, current)
        _write_markdown_report(report_md, current)
        return {**current, "report_json": str(report_json), "report_markdown": str(report_md)}

    def run_group(group, used, indexed_macro_dirs):
        for source, root in group:
            if stop.is_set():
                break
            pending = pending_root / uuid4().hex
            discovered = source
            archive = source.suffix.lower() in PACKAGES
            cached = source in cached_paths or cache is not None and (archive or _remote(source))
            # Cached inputs are already local. A temporary scope still isolates staged external macros.
            temporary = TemporaryDirectory(prefix="a2p-batch-convert-") if (
                not cached or any(_remote(path) for path in indexed_macro_dirs)
            ) else nullcontext()
            with temporary as temp:
                work_dir = Path(temp).resolve() if temp is not None else pending / 'sources'
                if source in cached_paths:
                    source, members, roots = cached_paths[source]
                    external_roots = resolved_macro_roots if members else indexed_macro_dirs
                    targets, records = [(discovered, source, root, members, (*roots, *external_roots))], []
                elif cached:
                    try:
                        entry = cache.get(source)
                    except ARCHIVE_ERRORS as error:
                        stage = "archive_extract" if archive else "parse"
                        targets, records = [], [_blocked_entry(source, (), compiler_blocker(error, stage))]
                    else:
                        external_roots = resolved_macro_roots if archive else indexed_macro_dirs
                        targets = [(local, source, root, members, (*roots, *external_roots))
                                   for local, members, roots in _cached_definitions(entry)]
                        records = [
                            {**row, 'status': 'skipped_asset'} if row['kind'] == 'skipped_asset' else
                            _blocked_entry(source, row['members'], row['blockers'][0])
                            for row in entry['errors']
                        ]
                else:
                    try:
                        staged = stage_remote_source(source, work_dir / "source")
                    except (OSError, ValueError) as error:
                        stage = "archive_extract" if archive else "parse"
                        targets, records = [], [_blocked_entry(source, (), compiler_blocker(error, stage))]
                    else:
                        if archive:
                            targets, records = _collect_archive_targets(
                                staged, source, root, (), work_dir / "archive", PackageBudget(), resolved_macro_roots,
                            )
                        else:
                            targets, records = [(staged, source, root, (), indexed_macro_dirs)], []

                tasks = []
                for path, _, _, members, roots in targets:
                    relative = Path(*_relative_target_parts(source, root, members))
                    destination = _reserve_package_dir(packages_root / relative, used)
                    tasks.append((path, members, destination, roots))

                build = pending / "build"
                emitted = []

                def write_package(artifact, destination):
                    for parent in (destination, *destination.parents):
                        if parent == packages_root:
                            break
                        if parent.exists() and not parent.is_dir():
                            raise FileExistsError(parent)
                    written = artifact.write(build / destination.relative_to(packages_root))
                    relative_files = [path.relative_to(build) for path in written]
                    for relative in relative_files:
                        if (packages_root / relative).exists():
                            raise FileExistsError(packages_root / relative)
                    emitted.extend(relative_files)
                    return written

                with local_macro_sources(work_dir / "macros", stage_remote_source), explicit_macro_roots(resolved_macro_roots):
                    for path, members, destination, roots in sorted(tasks, key=lambda task: len(task[2].parts)):
                        records.append(_compile_one(
                            path, source=source, members=members, destination=destination, macro_roots=roots,
                            levels=levels, semantics=semantics, target=target, delivery_profile=delivery_profile,
                            write_package=write_package, **({'cached': True} if cached else {}),
                        ))

                _publish_packages(pending, packages_root, str(discovered), emitted)
                with report_lock:
                    checkpoint.append(str(discovered), records, destinations=[str(task[2]) for task in tasks])
                    count = len(checkpoint.records)
                    if verbose:
                        print(f"[batch-convert] {count}/{total} sources completed {source}", file=sys.stderr, flush=True)
                    if (count - initial_count) % 10 == 0:
                        refresh(report("interrupted" if stop.is_set() else "running"))
            if pending.exists():
                rmtree(pending)

    try:
        macro_dirs = {}
        work, discovery_errors = _discover(
            sources, completed=checkpoint.records, macro_dirs=macro_dirs, macro_roots=resolved_macro_roots,
            cached_paths=cached_paths, cache_directory=cache.directory if cache is not None else None,
        )
        for err in discovery_errors:
            discovery_records.append({
                **_blocked_entry(err["source"], err["members"], err["blockers"][0]),
                "semantics": semantics, "optimization_levels": list(levels),
            })
        total += len(work)
        if verbose:
            print(f"[batch-convert] {total} sources discovered ({initial_count} checkpointed)",
                  file=sys.stderr, flush=True)
        refresh(report("running"))

        # An archive can emit at its base or below it. Only bases that can
        # overlap need to share a worker and run in parent-first order.
        bases = {job: _package_parts(_relative_target_parts(*job, ())) for job in work}
        base_paths = set(bases.values())
        groups = {}
        for job in sorted(work, key=lambda job: (len(bases[job]), job[0].suffix.lower() in PACKAGES, job[0])):
            groups.setdefault(_package_group(bases[job], base_paths), []).append(job)
        used_by_group = {key: set() for key in groups}
        for record in checkpoint.records.values():
            for destination in record["destinations"]:
                path = Path(destination)
                key = _package_group(_package_parts(path.relative_to(packages_root).parts), groups)
                if key in used_by_group:
                    used_by_group[key].add(path.as_posix().casefold())

        indexed_macro_dirs = tuple(macro_dirs)
        with ThreadPoolExecutor(max_workers=jobs) as executor:
            futures = []
            try:
                for key, group in groups.items():
                    futures.append(executor.submit(run_group, group, used_by_group[key], indexed_macro_dirs))
                for future in as_completed(futures):
                    future.result()
            except BaseException as error:
                stop.set()
                for future in futures:
                    future.cancel()
                if isinstance(error, KeyboardInterrupt):
                    with report_lock:
                        refresh(report("interrupted"))
                raise
        if pending_root.exists():
            pending_root.rmdir()

        current = report("completed")
        if platform is not None:
            from .platform_onboard import onboard_batch

            manifest_path = output_dir / "batch-manifest.json"
            previous = None
            if resume and not work and manifest_path.is_file():
                previous = json.loads(manifest_path.read_bytes()).get("platform_deployment")
            if (previous and previous["platform"] == platform
                    and (Path(previous["output_dir"]) / previous["manifest"]).is_file()):
                deployment = previous
            else:
                deploy_dir = output_dir / f"deploy_{platform}"
                suffix = 2
                while resume and deploy_dir.exists():
                    deploy_dir = output_dir / f"deploy_{platform}-{suffix}"
                    suffix += 1
                deployment = onboard_batch(packages_root, deploy_dir, platform=platform)
            current["platform_deployment"] = deployment
            if deployment["status"] != "completed":
                current["status"] = "completed_with_blockers"
            current["batch_manifest"] = str(manifest_path)
            atomic_json(manifest_path, current)
        return refresh(current)
    except KeyboardInterrupt:
        refresh(report("interrupted"))
        raise


def _write_markdown_report(path: Path, report: dict[str, Any]) -> None:
    summary = report["summary"]
    lines = [
        "# Batch conversion report",
        "",
        f"- Sources completed: **{summary['completed_sources']} / {summary['total_sources']}** ({report['status']})",
        f"- Converted: **{summary['converted']} / {summary['total']}** "
        f"(needs edit: {summary['needs_edit']}, blocked: {summary['blocked']})",
        f"- Semantics: `{report['semantics']}` | Optimization levels: `{report['optimization_levels']}` | Native Designer parity: `{report['native_equivalence']}`",
        f"- Embedded macro references folded into workflow packages: {summary['embedded_macro_links']}",
        f"- Nested data archives skipped: {summary['skipped_assets']}",
        "",
        "## Blocker Summary (Pareto by Category & Stage)",
        "",
        *blocker_summary_markdown(report["blocker_summary"]),
        "",
        "| Workflow | Status | Embedded macros | Package(s) / Reason | Stage | Category | Compiler location | Additional blocked sites |",
        "| --- | --- | ---: | --- | --- | --- | --- | ---: |",
    ]
    for item in report["workflows"]:
        label = workflow_label(item)
        if item['local_cached_path']:
            label += f" ({item['local_cached_path']})"
        macros = len(item.get("embedded_macros", ()))
        stage = category = location = ""
        additional = 0
        if item["status"] in {"converted", "needs_edit"}:
            detail = ", ".join(f"`{lvl}`: `{info['path']}`" for lvl, info in item["packages"].items())
            if item.get("manual_steps"):
                detail += " — edit manual_steps.py (" + ", ".join(s["function"] for s in item["manual_steps"]) + ")"
        else:
            err = item.get("error", {})
            detail = f"{err.get('type', 'Error')}: {err.get('message', '')}"
            stage, category, location = err["stage"], err["category"], err["location"] or "—"
            additional = len({
                (blocker.get('macro_call_path') or [blocker.get('node_id')])[0] or blocker['message']
                for blocker in item['blockers'][1:]
            })
        lines.append("| " + " | ".join(map(markdown_cell, (
            label, item["status"], macros, detail, stage, category, location, additional,
        ))) + " |")
    atomic_text(path, "\n".join(lines) + "\n")
