"""Compare recorded Designer sink outputs with standalone target packages."""

import csv
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime
from functools import lru_cache
import json
from pathlib import Path, PureWindowsPath
import subprocess
import sys
from time import perf_counter
from zipfile import BadZipFile

from openpyxl.utils.exceptions import InvalidFileException

from alteryx2python.expressions.errors import ExpressionError
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import read_phase_one, workflow_from_dict
from alteryx2python.runtime.app_config import prepare_workflow
from alteryx2python.runtime.scheduling import container_guards, detour_exclusions
from alteryx2python.runtime.variables import bind_workflow_variables
from alteryx2python.tools.delivery import XLSX_PROFILE, command_delay_seconds
from alteryx2python.workflow_events import bind_logging_events, workflow_events
from alteryx2python.yxdb_amp import YxdbAmpError

from .delivery import _case_runtime, _delivery_case_config, _run_package_subprocess
from .local_adapters import isolated_workbook_name, workbook_artifacts
from .runner import (
    OFFICE_CONTENT_SUFFIXES,
    check_artifact_integrity,
    content_stable_hash,
    file_hash,
    native_render_artifacts,
    read_yxdb,
    verify_manifest,
    verify_sink_artifacts,
    workbook_folders,
    write_json,
)


TARGET_WORKFLOW_FILE = "target-workflow.json"


def _vprint(verbose: bool, message: str) -> None:
    if verbose:
        print(f"[compare] {message}", file=sys.stderr, flush=True)


def _format_size(path: Path) -> str:
    try:
        size = path.stat().st_size
    except OSError:
        return "unknown size"
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def _stderr_tail(path: Path, max_lines: int = 8) -> str:
    if not path.is_file():
        return ""
    lines = [line for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
    return "\n".join(lines[-max_lines:])


def save_target_workflow(path, workflow):
    write_json(path, asdict(workflow))
    return file_hash(path)


def load_target_workflow(case, manifest):
    if "target_workflow_sha256" in manifest:
        path = case / TARGET_WORKFLOW_FILE
        if file_hash(path) != manifest["target_workflow_sha256"]:
            raise ValueError("Frozen target workflow changed after preparation")
        workflow = workflow_from_dict(json.loads(path.read_text(encoding="utf-8")))
    else:
        path = case / "phase_one.py"
        if file_hash(path) != manifest.get("phase_one_sha256"):
            raise ValueError("Frozen workflow changed after preparation")
        workflow = read_phase_one(path)
    if workflow.source_hash != manifest.get("original_source_sha256"):
        raise ValueError("Frozen workflow does not match the original source receipt")
    return workflow


def _load_native_sinks(case, manifest, *, verbose: bool = False):
    directory = case / "native"
    for filename in ("manual-review.json", "designer-evidence.json", "native-run.json"):
        path = directory / filename
        if not path.is_file():
            continue
        evidence = json.loads(path.read_text(encoding="utf-8"))
        if evidence.get("source_sha256") != manifest["source_sha256"]:
            raise ValueError("Native evidence belongs to another workflow")
        if filename != "native-run.json" and (
            evidence.get("instrumented_sha256") != manifest["instrumented_sha256"]
            or evidence.get("answers") != manifest.get("answers")
        ):
            raise ValueError("Native evidence belongs to another prepared case")
        if receipt_hash := evidence.get("designer_receipt_sha256"):
            if file_hash(case / "designer-run.json") != receipt_hash:
                raise ValueError("Designer run receipt changed after capture")
        if evidence.get("empty_outputs"):
            from .designer_evidence import verified_empty_outputs
            receipt, = json.loads((case / "designer-run.json").read_text(encoding="utf-8-sig"))
            if not receipt_hash or verified_empty_outputs(directory, manifest, receipt) != evidence["empty_outputs"]:
                raise ValueError("Native empty-output evidence changed after capture")
        expected_raw = evidence.get("sink_artifacts") or {}
        expected_content = evidence.get("sink_content_artifacts") or {}
        if evidence.get("sink_artifacts") is not None:
            sink_files = manifest.get("sink_files", {})
            recorded = {
                node for node, digest in expected_raw.items()
                if sink_files.get(node) and (digest or isinstance(digest, dict))
            }
            # Each alias must agree with the owner's attestation before sharing its integrity check.
            aliases = {
                node for node, owner in manifest.get("sink_owners", {}).items()
                if node in recorded and owner in recorded
                and sink_files.get(node) == sink_files.get(owner)
                and expected_raw[node] == expected_raw[owner]
                and expected_content.get(node) == expected_content.get(owner)
            }
            checked = recorded - aliases
            ok, notes, failures = verify_sink_artifacts(
                directory,
                {**manifest, "sink_files": {node: sink_files[node] for node in checked}},
                {node: expected_raw[node] for node in checked},
                {node: digest for node, digest in expected_content.items() if node in checked},
            )
            for note in notes:
                _vprint(verbose, f"Note: {note}")
            if not ok:
                detail = "; ".join(failures)
                raise ValueError(
                    f"Native sink artifacts changed after capture ({detail}). "
                    "Re-run with --verbose for details or re-capture in Designer."
                )
        rendered = _load_native_renders(directory, manifest, evidence)
        return evidence, expected_raw, expected_content, rendered
    raise ValueError("No Designer evidence. Run demo designer or record the observed outcome.")


def _load_native_renders(directory, manifest, evidence):
    folders = workbook_folders(manifest)
    raw = evidence.get("render_artifacts")
    content = evidence.get("render_workbooks") or {}
    if raw:
        captured_paths = None
        if evidence.get("app_outcome") == "failed" or evidence.get("status") == "partial":
            captured_paths = {(directory / folder / name).resolve() for folder, files in raw.items() for name in files}
        actual = native_render_artifacts(directory, manifest, captured_paths=captured_paths)
        changed = [folder for folder, files in raw.items() if actual.get(folder) != files]
        if changed:
            labels = {folder: f"Tool {node} ({folder})" for node, folder in folders.items()}
            raise ValueError(f"Native Render or Output Data artifacts changed after capture ({', '.join(labels.get(f, f) for f in changed)})")
    receipts = {}
    for node, folder in folders.items():
        files = {name: digest for name, digest in (raw or {}).get(folder, {}).items()
                 if Path(name).suffix.lower() == ".xlsx" and Path(name).name == name}
        logical = content.get(node)
        if logical is not None:
            if logical != workbook_artifacts(directory / folder):
                raise ValueError(f"Native Render workbooks changed after capture (Tool {node}, {folder})")
            if raw is None:
                files = {name: file_hash(directory / folder / name) for name in logical}
        receipts[node] = files
    return receipts


def _outputs_for_sinks(package, manifest):
    key_by_node = package.config_spec.output_key_by_node
    entries = package.config_spec.outputs
    owners = manifest.get("sink_owners", {})
    filenames = {}
    file_owners = {}
    for node in manifest.get("sink_files", {}):
        if node in manifest.get("blob_output_folders", {}):
            continue
        owner = owners.get(node, node)
        entry = entries.get(key_by_node.get(owner), {})
        filename = entry.get("filename")
        if entry.get("format") == "blob":
            filename = PureWindowsPath(entry["path"]).name
        if filename and Path(filename).name == filename:
            if file_owners.setdefault(filename.casefold(), owner) != owner:
                raise ValueError(f"Independent output sinks have the same delivery filename: {filename}")
            filenames[node] = filename
    return filenames


def _is_pure_delay(config):
    return not config.get("output_file") and (
        command_delay_seconds(config.get("program_name", ""), config.get("arguments", "")) is not None
    )


def _active_workflow(workflow, manifest):
    if manifest.get("answers") is not None:
        workflow = prepare_workflow(workflow, manifest["answers"])
    workflow = bind_workflow_variables(workflow)
    by_id = {node.node_id: node for node in workflow.nodes}
    _, detour_skips = detour_exclusions(workflow.nodes, workflow.edges)
    return {
        node_id: node for node_id, node in by_id.items()
        if node_id not in detour_skips and None not in container_guards(node, by_id, ())
    }


def _external_side_effect_details(workflow, manifest, active):
    """Return reasons why this case needs verification beyond the isolated sinks."""
    details = []
    bindings = manifest.get("command_bindings") or {}
    legacy_paths = manifest.get("tool_commands") or {}
    for node_id, node in active.items():
        config = node.config.get("normalized", node.config)
        if node.tool_type == "Email":
            if node_id in manifest.get("excluded_email", {}).get("tools", ()):
                continue
            # The HTML draft profile is standalone. Designer's SMTP delivery has its own evidence.
            details.append(f"Tool {node_id} Email sends SMTP and requires separate native and target evidence.")
        elif node.tool_type == "RunCommand":
            binding = {**config, **bindings.get(node_id, {})}
            if not bindings and node_id in legacy_paths:
                binding["program_name"] = legacy_paths[node_id]
            if not _is_pure_delay(binding):
                program = binding.get("program_name") or "(no executable recorded)"
                if reads := binding.get("output_file"):
                    details.append(f"Tool {node_id} RunCommand uses {program} and reads command results from {reads}.")
                else:
                    details.append(f"Tool {node_id} RunCommand uses {program} outside the isolated delay adapter.")
            elif not bindings and not legacy_paths and manifest.get("tool_commands_sha256"):
                details.append(f"Tool {node_id} RunCommand has recorded command hashes without a node binding.")
    events = bind_logging_events(workflow_events(workflow.source_xml), manifest.get("log_event_ids") or ())
    for event in events:
        if event.get("kind") == "email":
            if str(event["id"]) in manifest.get("excluded_email", {}).get("events", ()):
                continue
            details.append(f"Workflow event {event['id']} ({event['when']}) sends SMTP email.")
        elif event.get("kind") != "logging":
            details.append(f"Workflow event {event['id']} ({event['when']}) runs external command {event['program']}.")
    if manifest.get("event_commands_sha256") and not any("program" in event for event in events):
        paths = ", ".join(manifest["event_commands_sha256"])
        details.append(f"Native event command evidence ({paths}) has no corresponding enabled command event.")
    return details


def _has_external_side_effects(workflow, manifest):
    return bool(_external_side_effect_details(workflow, manifest, _active_workflow(workflow, manifest)))


def _native_evidence_gaps(native, active, manifest, sink_hashes, rendered, empty=()):
    details = []
    active_sinks = {node_id: node.tool_type for node_id, node in active.items()
                    if node.tool_type in {"DbFileOutput", "BlobOutput", "PortfolioComposerRender"}}
    if not active_sinks:
        return ["The workflow has no active DbFileOutput, BlobOutput or PortfolioComposerRender sinks."]
    for node, tool in active_sinks.items():
        spec = manifest.get("sink_specs", {}).get(node, {})
        if spec.get("disabled"):
            if spec.get("disabled_probe") and (native / spec["disabled_probe"]).exists():
                details.append(f"Tool {node} wrote a file despite Disable=True. Check the Designer feature setting.")
            continue
        if node in empty:
            continue
        label = f"Tool {node} {tool}"
        if tool == "PortfolioComposerRender" or node in manifest.get("multi_file_folders", {}):
            folder = workbook_folders(manifest).get(node)
            if not folder:
                details.append(f"{label} has no folder recorded in manifest render_folders.")
            elif not rendered.get(node):
                details.append(f"{label} has no attested XLSX workbooks in {folder}.")
        else:
            filename = manifest.get("sink_files", {}).get(node)
            if not filename:
                details.append(f"{label} has no filename recorded in manifest sink_files.")
            elif node not in sink_hashes:
                if (seed := manifest.get("sink_seeds", {}).get(node)) and (native / filename).is_file():
                    if file_hash(native / filename) == file_hash(native / seed):
                        details.append(f"{label} left the starting workbook unchanged. No fresh output was captured.")
                        continue
                file_status = "present" if (native / filename).is_file() else "missing"
                details.append(f"{label} has no native sink_artifacts receipt for {filename} (file {file_status}).")
            elif not sink_hashes[node]:
                details.append(f"{label} has an empty native sink_artifacts receipt for {filename}.")
    recorded_sinks = sink_hashes.keys() | {node for node, files in rendered.items() if files or node in empty}
    for node in sorted(recorded_sinks - active_sinks.keys()):
        details.append(f"Tool {node} has native artifacts and is inactive in the prepared case.")
    return details


def _target_workbook_files(artifact, audit_log, render_names, by_name):
    output_groups = {}
    if audit_log.is_file():
        with audit_log.open(encoding="utf-8") as stream:
            for line in stream:
                record = json.loads(line)
                if record.get("kind") == "pipeline_end" and not record.get("scope"):
                    output_groups = record.get("output_groups", {})
    files = {}
    for node, expected in render_names.items():
        key = artifact.config_spec.output_key_by_node.get(node)
        workbooks = {}
        for name, group in output_groups.get(key, {}).items():
            if (actual := by_name.get(name.casefold())) is None:
                continue
            logical = isolated_workbook_name(group) if group is not None else name
            workbooks[expected.get(logical.casefold(), logical)] = actual
        files[node] = workbooks
    return files


def _run_target(workflow, destination, manifest, runtime, *, level, as_of, timeout, package_target, semantics):
    trial = destination / f"o{level}"
    package_dir = trial / "package"
    outputs = trial / "outputs"
    patterns = {node: value for node, value in manifest.get("staged_input_nodes", {}).items()
                if any(char in value.partition("|||")[0] for char in "*?")}
    log_event_ids = manifest.get("log_event_ids") or ()
    artifact = ModularPackageGenerator().generate(
        workflow, optimization_level=level, portable_staged_inputs=True, input_bindings=patterns, target=package_target,
        semantics=semantics,
        log_event_ids=log_event_ids, delivery_profile=XLSX_PROFILE if manifest.get("render_folders") else None,
    )
    files = _outputs_for_sinks(artifact, manifest)
    artifact.write(package_dir)
    config = trial / "case_config.json"
    bindings = _delivery_case_config(artifact, workflow, manifest, runtime)
    # Only compare the shared file outputs. Keep the exported package's
    # default draft behavior intact for subsequent standalone use.
    if excluded := manifest.get("excluded_email"):
        for node_id in excluded["tools"]:
            key = artifact.config_spec.output_key_by_node.get(node_id)
            if key:
                bindings.setdefault("outputs", {}).setdefault(key, {})["enabled"] = False
        if excluded["events"]:
            bindings["events"] = {"hooks": [event for event in artifact.config_spec.events
                                            if str(event["id"]) not in excluded["events"]]}
    if any(key.startswith("command_") for key in artifact.config_spec.operations):
        bindings.setdefault("runtime", {})["allowed_commands"] = []
    for key, operation in bindings.get("operations", {}).items():
        if key.startswith("dynamic_input_"):
            operation["require_frozen_paths"] = True
    write_json(config, bindings)
    workflow_log = trial / "events" / "workflow.jsonl"
    audit_log = trial / "render-audit.jsonl"
    log_args = ["--workflow-log", str(workflow_log)] if log_event_ids else []
    optional = {node for node, spec in manifest.get("sink_specs", {}).items() if spec.get("omit_when_empty")}
    if workbook_folders(manifest) or optional or semantics == "modern":
        log_args.extend(["--audit-log", str(audit_log), "--log-level", "INFO"])
    process = _run_package_subprocess(
        package_dir, config_path=config, input_dir=Path(manifest["source"]).parent,
        output_dir=outputs, events_dir=workflow_log.parent, commands=(),
        log_args=log_args,
        as_of=as_of, timeout=timeout, command_dir=trial / "commands",
    )
    (trial / "stdout.log").write_bytes(process.stdout)
    (trial / "stderr.log").write_bytes(process.stderr)
    output_names = {path.relative_to(outputs).as_posix() for path in outputs.rglob("*") if path.is_file()}
    by_name = {name.casefold(): name for name in sorted(output_names)}
    expected_names = set(files.values())
    for node, names in runtime.get("blob_output_names", {}).items():
        files[node] = {name: by_name[name.casefold()] for name in names if name.casefold() in by_name}
        expected_names.update(files[node].values())
    render_names = runtime.get("render_names", {})
    render_files = _target_workbook_files(artifact, audit_log, render_names, by_name)
    claimed = {name.casefold() for name in expected_names}
    for node, workbooks in render_files.items():
        for name in workbooks.values():
            if name.casefold() in claimed:
                raise ValueError(f"Tool {node} shares delivery filename: {name}")
            claimed.add(name.casefold())
            expected_names.add(name)
    unexpected = output_names - expected_names
    for node, workbooks in render_files.items():
        unexpected.update(name for key, name in workbooks.items() if key.casefold() not in render_names[node])
    files.update(render_files)
    absence = {}
    skipped = set()
    widths = {}
    if audit_log.is_file():
        with audit_log.open(encoding="utf-8") as events:
            for line in events:
                event = json.loads(line)
                if event.get("kind") != "output" or event.get("scope"):
                    continue
                if event.get("rows") == 0 and event.get("skipped") == 1 and event.get("matched") == 0:
                    skipped.add(event["step"])
                if semantics == "modern" and event.get("artifact_path") and event.get("string_widths"):
                    widths[str(Path(event["artifact_path"]).resolve())] = event["string_widths"]
    if optional:
        for node in runtime.get("empty_outputs", {}):
            key = artifact.config_spec.output_key_by_node.get(node)
            name = files.get(node)
            present = bool(name) if isinstance(name, dict) else name in output_names
            absence[node] = "mismatch" if present else "match" if key in skipped else "incomplete"
    return {
        **({"empty_outputs": absence, "audit_sha256": file_hash(audit_log) if audit_log.is_file() else None}
           if absence else {}),
        "status": "success" if process.returncode == 0 else "failed",
        "returncode": process.returncode,
        "excel_notices": [
            line.partition("RuntimeWarning: ")[2] for line in process.stderr.decode("utf-8", "replace").splitlines()
            if "RuntimeWarning: " in line and "Excel " in line
        ],
        "package": str(package_dir),
        "config": str(config),
        "config_sha256": file_hash(config),
        "package_sha256": {name: file_hash(package_dir / name) for name in (*artifact.files, "manifest.json")},
        "files": files,
        "zero_row_skips": sorted(node for node in optional if artifact.config_spec.output_key_by_node.get(node) in skipped),
        "unexpected_files": sorted(unexpected),
        "string_widths": widths,
        **({"workflow_log": str(workflow_log)} if workflow_log.is_file() else {}),
    }


def _run_logged_target(workflow, destination, manifest, runtime, *, level, as_of, timeout, verbose, package_target, semantics):
    started = perf_counter()
    _vprint(verbose, f"[2/4] Compiling and running -O{level}"
                     f" standalone package (timeout={timeout}s)...")
    try:
        target = _run_target(
            workflow, destination, manifest, runtime, level=level, as_of=as_of, timeout=timeout,
            package_target=package_target, semantics=semantics,
        )
    except (ValueError, RuntimeError, OSError, KeyError, SyntaxError, ExpressionError, subprocess.TimeoutExpired) as error:
        _vprint(verbose, f"  -O{level} failed after {perf_counter() - started:.1f}s: {type(error).__name__}: {error}")
        return {"status": "blocked", "failure": {"type": type(error).__name__, "message": str(error)}}

    _vprint(verbose, f"  -O{level} finished in {perf_counter() - started:.1f}s"
                     f" (status={target['status']}, rc={target['returncode']})")
    if verbose and target["status"] != "success":
        stderr_path = destination / f"o{level}" / "stderr.log"
        _vprint(verbose, f"  -O{level} stderr log: {stderr_path}")
        if tail := _stderr_tail(stderr_path):
            _vprint(verbose, tail)
    return target


def _office_digest_batch(native, paths, cached_native):
    """Keep each file's failure attached to its receipt and share byte-identical digests."""
    with ThreadPoolExecutor(max_workers=3) as executor:
        expected = executor.submit(content_stable_hash, native) if cached_native is None else None
        raw = {path: executor.submit(file_hash, path) for path in paths}
        by_bytes = {}
        content = {}
        for path, result in raw.items():
            if result.exception() is None:
                key = (path.suffix.lower(), result.result())
                if key not in by_bytes:
                    by_bytes[key] = executor.submit(content_stable_hash, path)
                content[path] = by_bytes[key]
    return expected, raw, content


def _sink_pairs(manifest, sink_hashes, targets, rendered):
    """Pair each output with its native reference, including shared BlobOutput workbooks."""
    blob_folders = manifest.get("blob_output_folders", {})
    owners = manifest.get("sink_owners", {})
    table_nodes = {node["node_id"] for node in manifest.get("nodes", ()) if node["tool_type"] == "DbFileOutput"}
    workbooks = {}
    for node, filename in manifest.get("sink_files", {}).items():
        if node in blob_folders:
            continue
        if node in table_nodes and Path(filename).suffix.lower() in OFFICE_CONTENT_SUFFIXES:
            for target in targets.values():
                if output := target.get("files", {}).get(node):
                    workbooks.setdefault(output.casefold(), owners.get(node, node))
        yield node, None, node, None
    for node in blob_folders:
        for name in sink_hashes[node]:
            yield node, name, workbooks.get(name.casefold(), node), "blob_filename"
    for node, files in rendered.items():
        for name in files:
            yield node, name, node, "multi_file_name" if node in manifest.get("multi_file_folders", {}) else "render_filename"


def business_pass(report):
    """A failed App can still supply a complete set of attested business outputs."""
    scope = report.get("comparison_scope")
    native_ok = (report.get("native_status") == "success" and not scope) or (
        scope == "outputs_from_failed_app" and report.get("native_status") == "failed"
        and bool(report.get("sinks") or report.get("empty_outputs"))
    )
    return (report.get("status") in {"match", "coarse_match"}
            and native_ok
            and not report.get("unverified_native_sinks")
            and report.get("targets", {}).get("o2", {}).get("status") == "success"
            and not any(t.get("unexpected_files") for t in report["targets"].values()))


def verify_target_delivery(case, destination, *, manifest=None, timeout=600, verbose=False, package_target="local",
                           semantics="modern"):
    """Compare the standalone target with attested native final sinks."""
    started = perf_counter()
    native = case / "native"
    _vprint(verbose, f"[1/4] Validating case manifest and Designer outputs in {case}")
    manifest = verify_manifest(native) if manifest is None else manifest
    evidence, sink_hashes, sink_content_hashes, rendered = _load_native_sinks(case, manifest, verbose=verbose)
    native_status = evidence.get("status", "incomplete")
    partial = native_status == "partial"
    empty = evidence.get("empty_outputs", {})
    app_failed = native_status == "failed" and evidence.get("app_outcome") == "failed"
    for node_id, filename in sorted(manifest.get("sink_files", {}).items()):
        sink_path = native / filename
        _vprint(verbose, f"  native sink Tool {node_id}: {filename} ({_format_size(sink_path)})")
    for node_id, workbooks in rendered.items():
        for filename in workbooks:
            path = native / workbook_folders(manifest)[node_id] / filename
            _vprint(verbose, f"  native workbook Tool {node_id}: {path.name} ({_format_size(path)})")
    workflow = load_target_workflow(case, manifest)
    active = _active_workflow(workflow, manifest)
    destination.mkdir(parents=True)
    report = {
        "verification": "designer-target",
        "semantics": semantics,
        "status": "incomplete",
        "native_status": native_status,
        "report": str(destination / "acceptance.json"),
        "workflow_sha256": workflow.source_hash,
        "native_manifest_sha256": file_hash(native / "manifest.json"),
        "input_dir": str(Path(manifest["source"]).parent),
        "as_of": manifest.get("as_of") or datetime.now().isoformat(sep=" ", timespec="seconds"),
        "targets": {},
        "sinks": [],
    }
    if app_failed:
        report.update(comparison_scope="outputs_from_failed_app", native_error=evidence.get("detail"))
        if evidence.get("debug_retry"):
            report["debug_retry"] = evidence["debug_retry"]
    blockers = {}
    if partial:
        report.update(comparison_scope="available_outputs", native_error=evidence.get("detail"))
    if native_status != "success" and not (app_failed or partial):
        detail = evidence.get("detail") or evidence.get("reason")
        blockers["native_success_unverified"] = [
            f"Designer outcome is {native_status}." + (f" {detail}" if detail else "")
        ]
    gaps = _native_evidence_gaps(native, active, manifest, sink_hashes, rendered, empty)
    if gaps and not (app_failed or partial):
        blockers["native_sink_evidence_incomplete"] = gaps
    elif gaps:
        report["unverified_native_sinks"] = gaps
    if effects := _external_side_effect_details(workflow, manifest, active):
        blockers["non_sink_side_effects_require_separate_verification"] = effects
    if log_event_ids := manifest.get("log_event_ids"):
        report["notes"] = {"migrated_log_events": log_event_ids}
        _vprint(verbose, f"  Migrated workflow logging events: {', '.join(log_event_ids)}")
    if excluded := manifest.get("excluded_email"):
        report.setdefault("notes", {})["excluded_email"] = excluded
    if blockers:
        report["reasons"] = list(blockers)
        report["blocker_details"] = blockers
        _vprint(verbose, f"  blocked before target run: {', '.join(blockers)}")
        for details in blockers.values():
            for detail in details:
                _vprint(verbose, f"    {detail}")
    else:
        comparison_manifest = {
            **manifest,
            "sink_files": {node: name for node, name in manifest.get("sink_files", {}).items() if node in sink_hashes},
            "blob_output_folders": {node: name for node, name in manifest.get("blob_output_folders", {}).items()
                                    if node in sink_hashes},
            "render_folders": {node: folder for node, folder in manifest.get("render_folders", {}).items()
                               if rendered[node]},
        }
        runtime = _case_runtime(manifest)
        runtime["blob_output_names"] = {node: tuple(sink_hashes[node]) for node in comparison_manifest["blob_output_folders"]}
        runtime["render_names"] = {node: {name.casefold(): name for name in files}
                                   for node, files in rendered.items() if files or node in empty or app_failed or partial}
        runtime["empty_outputs"] = empty
        runtime["output_node_seeds"] = {
            node: native / name for node, name in manifest.get("sink_seeds", {}).items()
        }
        report["targets"] = {"o2": _run_logged_target(
            workflow, destination, manifest if app_failed or partial or empty else comparison_manifest, runtime,
            level=2, as_of=report["as_of"], timeout=timeout, verbose=verbose, package_target=package_target,
            semantics=semantics,
        )}
        _vprint(verbose, "[3/4] Comparing target outputs against Designer outputs...")
        from alteryx2python.comparison.fast_xlsx import describe_file_difference

        native_digest_cache: dict[Path, str] = {}
        comparisons: dict[tuple[Path, Path], dict] = {}
        diffs = {}
        blob_folders = comparison_manifest["blob_output_folders"]
        blob_nodes = {node.node_id for node in workflow.nodes if node.tool_type == "BlobOutput"}
        for node, filename, reference, name_key in _sink_pairs(
            comparison_manifest, sink_hashes, report["targets"], rendered
        ):
            grouped_workbook = name_key in {"render_filename", "multi_file_name"}
            native_content = None
            if grouped_workbook:
                native_filename = (Path(workbook_folders(manifest)[node]) / filename).as_posix()
                native_sha256 = rendered[node][filename]
            elif filename is not None and node == reference:
                native_filename = (Path(blob_folders[node]) / filename).as_posix()
                native_sha256 = sink_hashes[node][filename]
            else:
                native_filename = manifest["sink_files"][reference]
                native_sha256 = sink_hashes[reference]
                native_content = sink_content_hashes.get(reference)
            native_path = native / native_filename
            if native_content is not None:
                native_digest_cache[native_path] = native_content
            row = {
                "node_id": node,
                "native": str(native_path),
                "native_sha256": native_sha256,
                **({"native_content_sha256": native_content} if native_content is not None else {}),
                **({name_key: filename} if name_key else {}),
                **({"native_reference_node_id": reference} if reference != node else {}),
                "targets": {},
            }
            is_blob = reference in blob_nodes
            suffix = native_path.suffix.lower()
            is_office = suffix in OFFICE_CONTENT_SUFFIXES
            output_paths = {}
            for key, target in report["targets"].items():
                target_file = target.get("files", {}).get(node)
                if filename is not None:
                    target_file = (target_file or {}).get(filename)
                if target_file:
                    output_paths[key] = destination / key / "outputs" / target_file
            expected_hash = None
            raw_hashes = {}
            content_hashes = {}
            if is_office:
                candidates = [
                    path for key, path in output_paths.items()
                    if report["targets"][key]["status"] in {"success", "failed"} and path.is_file()
                    and (native_path, path) not in comparisons
                ]
                if candidates:
                    hash_start = perf_counter()
                    expected_hash, raw_hashes, content_hashes = _office_digest_batch(
                        native_path, candidates, native_digest_cache.get(native_path),
                    )
                    _vprint(verbose, f"  Tool {node} workbook digests ({perf_counter() - hash_start:.1f}s)")
            for key, target in report["targets"].items():
                path = output_paths.get(key)
                pair = (native_path, path) if path else None
                if pair in comparisons:
                    row["targets"][key] = comparisons[pair]
                    continue
                status = "incomplete"
                cmp_t0 = perf_counter()
                try:
                    target_entry: dict[str, object] = {"status": status}
                    compare_output = target["status"] in {"success", "failed"}
                    if not compare_output:
                        target_entry["reason"] = f"-O{key[1:]} target execution {target['status']}."
                    elif not path or not path.is_file():
                        target_entry["reason"] = f"No target output for {native_filename}."
                        if node in target.get("zero_row_skips", ()):
                            status = "mismatch"
                            target_entry["status"] = status
                            target_entry["reason"] = "Python received zero rows but Designer produced a file."
                    if path and path.is_file():
                        target_entry["path"] = str(path)
                        target_entry["sha256"] = raw_hashes[path].result() if path in raw_hashes else file_hash(path)
                    if compare_output and path and path.is_file():
                        if is_office:
                            expected_digest = native_digest_cache.get(native_path)
                            if expected_digest is None:
                                expected_digest = expected_hash.result() if expected_hash else content_stable_hash(native_path)
                                native_digest_cache[native_path] = expected_digest
                            if grouped_workbook:
                                row["native_content_sha256"] = expected_digest
                            actual_digest = content_hashes[path].result() if path in content_hashes else content_stable_hash(path)
                            target_entry["content_sha256"] = actual_digest
                            matched = expected_digest == actual_digest
                            cache_key = actual_digest
                        else:
                            cache_key = target_entry["sha256"]
                            if not is_blob and suffix == ".yxdb":
                                matched = read_yxdb(native_path) == read_yxdb(path)
                            else:
                                matched = native_sha256 == cache_key
                        status = "match" if matched else "mismatch"
                        if status == "mismatch":
                            widths = target.get("string_widths", {}).get(str(path.resolve()), {})
                            diff_key = (native_path, cache_key, tuple(sorted(widths.items())))
                            diff_info = diffs.get(diff_key)
                            if diff_info is None:
                                diff_t0 = perf_counter()
                                diff_info = (
                                    {"kind": "binary", "primary_reason": "binary content differs"}
                                    if is_blob and not is_office else describe_file_difference(
                                        native_path, path, legacy_widths=widths,
                                    )
                                )
                                diffs[diff_key] = diff_info
                                is_coarse = diff_info.get("coarse_match_eligible") is True
                                label = "coarse_match" if is_coarse else "diff summary"
                                _vprint(
                                    verbose,
                                    f"  Tool {node} {label} ({perf_counter() - diff_t0:.1f}s): {diff_info.get('primary_reason')}",
                                )
                                if not is_coarse:
                                    row_mismatches = (
                                        [
                                            f"{sh['sheet']} (Alteryx={sh['rows_alteryx']} vs Python={sh['rows_python']})"
                                            for sh in diff_info.get("sheets", [])
                                            if sh.get("rows_alteryx") != sh.get("rows_python")
                                        ]
                                        if diff_info.get("kind") == "workbook" else (
                                            [f"Alteryx={diff_info.get('rows_alteryx')} vs Python={diff_info.get('rows_python')}"]
                                            if diff_info.get("kind") == "delimited"
                                            and diff_info.get("rows_alteryx") != diff_info.get("rows_python")
                                            else []
                                        )
                                    )
                                    if row_mismatches:
                                        _vprint(verbose, "    Row count mismatch: " + "; ".join(row_mismatches))
                                    else:
                                        for sample in diff_info.get("samples", [])[:5]:
                                            _vprint(
                                                verbose,
                                                f"    Row {sample.get('row')} [{sample.get('column')}] ({sample.get('category')}): "
                                                f"Alteryx={sample.get('alteryx')} | Python={sample.get('python')}",
                                            )
                            target_entry["diff"] = diff_info
                            if diff_info.get("coarse_match_eligible") is True:
                                status = "coarse_match"
                                target_entry["reason"] = diff_info.get("coarse_match_reason")
                        target_entry["status"] = status
                        _vprint(
                            verbose,
                            f"  Tool {node} ({native_filename}) vs {key} ({_format_size(path)}): {status} in {perf_counter() - cmp_t0:.1f}s",
                        )
                    row["targets"][key] = target_entry
                except (ValueError, RuntimeError, OSError, BadZipFile, InvalidFileException, YxdbAmpError, csv.Error) as error:
                    row["targets"][key] = {"status": "incomplete", "reason": str(error)}
                    _vprint(verbose, f"  Tool {node} vs {key}: incomplete ({type(error).__name__}: {error})")
                if pair is not None:
                    comparisons[pair] = row["targets"][key]
            report["sinks"].append(row)
        statuses = {item["status"] for row in report["sinks"] for item in row["targets"].values()}
        if empty:
            report["empty_outputs"] = report["targets"]["o2"].get("empty_outputs", {})
            statuses.update(report["empty_outputs"].get(node, "incomplete") for node in empty)
        unexpected = any(target.get("unexpected_files") for target in report["targets"].values())
        if "mismatch" in statuses or (unexpected and not report.get("unverified_native_sinks")):
            report["status"] = "mismatch"
        elif (not gaps and not partial and statuses and statuses <= {"match", "coarse_match"}
              and (report["targets"]["o2"]["status"] == "success" or app_failed)):
            report["status"] = "coarse_match" if "coarse_match" in statuses else "match"
    report["business_pass"] = business_pass(report)
    if report["targets"] and (manifest.get("trace_order") or not report["business_pass"]
                              or report["targets"]["o2"]["status"] != "success"):
        from .branch_replay import diagnose_case

        _vprint(verbose, "Checking independent branches and downstream schemas in isolation...")
        replay = diagnose_case(case, report, evidence, timeout, workflow)
        write_json(destination / "branch-diagnostics.json", replay)
        report["diagnostics"] = replay["diagnostics"]
        if trace := report["diagnostics"].get("order_trace"):
            write_json(destination / "order-trace.json", trace)
    write_json(destination / "acceptance.json", report)
    verify_manifest(native)
    _load_native_sinks(case, manifest, verbose=verbose)
    _vprint(verbose, f"[4/4] Saved {report['status']} in {perf_counter() - started:.1f}s ({destination / 'acceptance.json'})")
    return report


def verify_target_receipt(case, report, *, verbose: bool = False):
    if report["status"] not in {"match", "coarse_match"}:
        return
    native = case / "native"
    manifest = verify_manifest(native)
    if file_hash(native / "manifest.json") != report.get("native_manifest_sha256"):
        raise ValueError("Designer case manifest changed after comparison. Run demo compare again.")
    evidence, hashes, content_hashes, rendered = _load_native_sinks(case, manifest, verbose=verbose)
    if empty := evidence.get("empty_outputs"):
        target = report["targets"]["o2"]
        outputs = Path(target["package"]).parent / "outputs"
        if (report.get("empty_outputs") != {node: "match" for node in empty}
                or file_hash(outputs.parent / "render-audit.jsonl") != target["audit_sha256"]):
            raise ValueError("Empty-output comparison evidence changed")
        expected_files = {Path(t["path"]).resolve() for row in report["sinks"] for t in row["targets"].values()}
        if any(file.resolve() not in expected_files for file in outputs.rglob("*") if file.is_file()):
            raise ValueError("Unexpected target file after empty-output comparison")
    blob_folders = manifest.get("blob_output_folders", {})
    artifact_integrity = lru_cache(maxsize=None)(check_artifact_integrity)
    for row in report["sinks"]:
        node = row["node_id"]
        reference = row.get("native_reference_node_id", node)
        expected_content = None
        if (render_filename := row.get("render_filename") or row.get("multi_file_name")) is not None:
            expected_name = Path(workbook_folders(manifest)[node]) / render_filename
            expected_hash = rendered[node].get(render_filename)
        elif node == reference and (blob_filename := row.get("blob_filename")) is not None:
            expected_name = Path(blob_folders[node]) / blob_filename
            expected_hash = hashes[node].get(blob_filename)
        else:
            expected_name = manifest["sink_files"][reference]
            expected_hash = hashes[reference]
            expected_content = content_hashes.get(reference)
        native_path = Path(row["native"])
        if native_path.resolve() != (native / expected_name).resolve():
            raise ValueError(f"Designer sink changed after comparison ({native_path.name}). Run demo compare again.")
        ok, metadata_only, detail = artifact_integrity(
            native_path, row["native_sha256"], row.get("native_content_sha256") or expected_content
        )
        if metadata_only and detail:
            _vprint(verbose, f"Note: {detail}")
        if not ok or (expected_hash != row["native_sha256"] and not metadata_only):
            raise ValueError(f"Designer sink changed after comparison ({detail or native_path.name}). Run demo compare again.")
        for target in row["targets"].values():
            target_path = Path(target["path"])
            ok, metadata_only, detail = artifact_integrity(
                target_path, target["sha256"], target.get("content_sha256")
            )
            if metadata_only and detail:
                _vprint(verbose, f"Note: {detail}")
            if not ok:
                raise ValueError(f"Target output changed after comparison ({detail or target_path.name}). Run demo compare again.")
    for target in report["targets"].values():
        if file_hash(Path(target["config"])) != target["config_sha256"]:
            raise ValueError("Target case configuration changed after comparison. Run demo compare again.")
        package = Path(target["package"])
        for name, digest in target["package_sha256"].items():
            if file_hash(package / name) != digest:
                raise ValueError("Target package changed after comparison. Run demo compare again.")
