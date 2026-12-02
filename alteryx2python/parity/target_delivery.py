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
from zipfile import BadZipFile, ZipFile

from openpyxl.utils.exceptions import InvalidFileException

from alteryx2python.expressions.errors import ExpressionError
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import read_phase_one, workflow_from_dict
from alteryx2python.tools.delivery import command_delay_seconds
from alteryx2python.yxdb_amp import YxdbAmpError

from .delivery import _case_runtime, _delivery_case_config, _run_package_subprocess
from .runner import (
    OFFICE_CONTENT_SUFFIXES,
    check_artifact_integrity,
    content_stable_hash,
    file_hash,
    read_yxdb,
    verify_manifest,
    verify_sink_artifacts,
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
        expected_raw = evidence.get("sink_artifacts", {})
        expected_content = evidence.get("sink_content_artifacts", {})
        if "sink_artifacts" in evidence:
            sink_files = manifest.get("sink_files", {})
            # Each alias must agree with the owner's attestation before sharing its integrity check.
            aliases = {
                node for node, owner in manifest.get("sink_owners", {}).items()
                if node in expected_raw and owner in expected_raw
                and sink_files.get(node) == sink_files.get(owner)
                and expected_raw[node] == expected_raw[owner]
                and expected_content.get(node) == expected_content.get(owner)
            }
            ok, notes, failures = verify_sink_artifacts(
                directory,
                {**manifest, "sink_files": {node: name for node, name in sink_files.items() if node not in aliases}},
                {node: digest for node, digest in expected_raw.items() if node not in aliases},
                {node: digest for node, digest in expected_content.items() if node not in aliases},
            )
            for note in notes:
                _vprint(verbose, f"Note: {note}")
            if not ok:
                detail = "; ".join(failures)
                raise ValueError(
                    f"Native sink artifacts changed after capture ({detail}). "
                    "Re-run with --verbose for details or re-capture in Designer."
                )
        return evidence.get("status", "incomplete"), expected_raw, expected_content
    raise ValueError("No Designer evidence. Run demo designer or record the observed outcome.")


def _outputs_for_sinks(package, manifest):
    key_by_node = package.config_spec.output_key_by_node
    entries = package.config_spec.outputs
    owners = manifest.get("sink_owners", {})
    filenames = {}
    file_owners = {}
    for node in manifest["sink_files"]:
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


def _has_external_side_effects(workflow, manifest):
    bindings = manifest.get("command_bindings") or {}
    if (bindings and not all(map(_is_pure_delay, bindings.values()))) or (
        not bindings and (manifest.get("tool_commands_sha256") or manifest.get("tool_commands"))
    ):
        return True
    return bool(manifest.get("event_commands_sha256") or manifest.get("render_folders")) or any(
        node.tool_type == "Email" or (
            node.tool_type == "RunCommand" and not _is_pure_delay(node.config.get("normalized", node.config))
        )
        for node in workflow.nodes
    )


def _run_target(workflow, destination, manifest, runtime, *, level, as_of, timeout):
    trial = destination / f"o{level}"
    package_dir = trial / "package"
    outputs = trial / "outputs"
    patterns = {node: value for node, value in manifest.get("staged_input_nodes", {}).items()
                if any(char in value.partition("|||")[0] for char in "*?")}
    log_event_ids = manifest.get("log_event_ids") or ()
    artifact = ModularPackageGenerator().generate(
        workflow, optimization_level=level, portable_staged_inputs=True, input_bindings=patterns,
        log_event_ids=log_event_ids,
    )
    files = _outputs_for_sinks(artifact, manifest)
    artifact.write(package_dir)
    config = trial / "case_config.json"
    bindings = _delivery_case_config(artifact, workflow, manifest, runtime)
    if any(key.startswith("command_") for key in artifact.config_spec.operations):
        bindings.setdefault("runtime", {})["allowed_commands"] = []
    for key, operation in bindings.get("operations", {}).items():
        if key.startswith("dynamic_input_"):
            operation["require_frozen_paths"] = True
    write_json(config, bindings)
    workflow_log = trial / "events" / "workflow.jsonl"
    process = _run_package_subprocess(
        package_dir, config_path=config, input_dir=Path(manifest["source"]).parent,
        output_dir=outputs, events_dir=workflow_log.parent, commands=(),
        log_args=["--workflow-log", str(workflow_log)] if log_event_ids else [],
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
    return {
        "status": "success" if process.returncode == 0 else "failed",
        "returncode": process.returncode,
        "package": str(package_dir),
        "config": str(config),
        "config_sha256": file_hash(config),
        "package_sha256": {name: file_hash(package_dir / name) for name in (*artifact.files, "manifest.json")},
        "files": files,
        "unexpected_files": sorted(output_names - expected_names),
        **({"workflow_log": str(workflow_log)} if workflow_log.is_file() else {}),
    }


def _run_logged_target(workflow, destination, manifest, runtime, *, level, as_of, timeout, verbose):
    started = perf_counter()
    _vprint(verbose, f"[{2 if level == 0 else 3}/4] Compiling and running -O{level}"
                     f" standalone package (timeout={timeout}s)...")
    try:
        target = _run_target(
            workflow, destination, manifest, runtime, level=level, as_of=as_of, timeout=timeout,
        )
    except (ValueError, RuntimeError, OSError, KeyError, ExpressionError, subprocess.TimeoutExpired) as error:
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


def _sink_pairs(manifest, sink_hashes, targets):
    """Pair dynamic blob names with their final workbook or their captured copy."""
    blob_folders = manifest.get("blob_output_folders", {})
    owners = manifest.get("sink_owners", {})
    table_nodes = {node["node_id"] for node in manifest.get("nodes", ()) if node["tool_type"] == "DbFileOutput"}
    workbooks = {}
    for node, filename in manifest["sink_files"].items():
        if node in blob_folders:
            continue
        if node in table_nodes and Path(filename).suffix.lower() in OFFICE_CONTENT_SUFFIXES:
            for target in targets.values():
                if output := target.get("files", {}).get(node):
                    workbooks.setdefault(output.casefold(), owners.get(node, node))
        yield node, None, node
    for node in blob_folders:
        for name in sink_hashes[node] or (None,):
            yield node, name, workbooks.get(name.casefold(), node) if name else node


def verify_target_delivery(case, destination, *, manifest=None, timeout=600, verbose=False):
    """Compare both optimizations with attested native final sinks."""
    started = perf_counter()
    native = case / "native"
    _vprint(verbose, f"[1/4] Validating case manifest and Designer outputs in {case}")
    manifest = verify_manifest(native) if manifest is None else manifest
    native_status, sink_hashes, sink_content_hashes = _load_native_sinks(case, manifest, verbose=verbose)
    for node_id, filename in sorted(manifest.get("sink_files", {}).items()):
        sink_path = native / filename
        _vprint(verbose, f"  native sink Tool {node_id}: {filename} ({_format_size(sink_path)})")
    workflow = load_target_workflow(case, manifest)
    destination.mkdir(parents=True)
    report = {
        "verification": "designer-target",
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
    blockers = []
    if native_status != "success":
        blockers.append("native_success_unverified")
    if not manifest.get("sink_files") or set(sink_hashes) != set(manifest["sink_files"]):
        blockers.append("native_sink_evidence_incomplete")
    if _has_external_side_effects(workflow, manifest):
        blockers.append("non_sink_side_effects_require_separate_verification")
    if log_event_ids := manifest.get("log_event_ids"):
        report["notes"] = {"migrated_log_events": log_event_ids}
        _vprint(verbose, f"  Migrated workflow logging events: {', '.join(log_event_ids)}")
    if blockers:
        report["reasons"] = blockers
        _vprint(verbose, f"  blocked before target run: {', '.join(blockers)}")
    else:
        runtime = _case_runtime(manifest)
        runtime["blob_output_names"] = {node: tuple(sink_hashes[node]) for node in manifest.get("blob_output_folders", {})}
        runtime["output_node_seeds"] = {
            node: native / name for node, name in manifest.get("sink_seeds", {}).items()
        }
        with ThreadPoolExecutor(max_workers=2) as executor:
            runs = {
                f"o{level}": executor.submit(
                    _run_logged_target, workflow, destination, manifest, runtime,
                    level=level, as_of=report["as_of"], timeout=timeout, verbose=verbose,
                )
                for level in (0, 2)
            }
            report["targets"] = {key: run.result() for key, run in runs.items()}
        _vprint(verbose, "[4/4] Comparing target outputs against Designer outputs...")
        from alteryx2python.comparison.fast_xlsx import describe_file_difference

        native_digest_cache: dict[Path, str] = {}
        comparisons: dict[tuple[Path, Path], dict] = {}
        diffs: dict[tuple[Path, str], dict] = {}
        blob_folders = manifest.get("blob_output_folders", {})
        blob_nodes = {node.node_id for node in workflow.nodes if node.tool_type == "BlobOutput"}
        for node, blob_filename, reference in _sink_pairs(manifest, sink_hashes, report["targets"]):
            if node in blob_folders and blob_filename is None:
                report["sinks"].append({
                    "node_id": node,
                    "targets": {key: {"status": "incomplete", "reason": "No captured BlobOutput files"}
                                for key in report["targets"]},
                })
                continue
            native_filename = manifest["sink_files"][reference]
            native_sha256 = sink_hashes[reference]
            native_content = sink_content_hashes.get(reference)
            if blob_filename is not None and node == reference:
                native_filename = (Path(blob_folders[node]) / blob_filename).as_posix()
                native_sha256 = sink_hashes[node][blob_filename]
                native_content = None
            native_path = native / native_filename
            if native_content is not None:
                native_digest_cache[native_path] = native_content
            row = {
                "node_id": node,
                "native": str(native_path),
                "native_sha256": native_sha256,
                **({"native_content_sha256": native_content} if native_content is not None else {}),
                **({"blob_filename": blob_filename} if blob_filename is not None else {}),
                **({"native_reference_node_id": reference} if reference != node else {}),
                "targets": {},
            }
            is_blob = reference in blob_nodes
            suffix = native_path.suffix.lower()
            is_office = suffix in OFFICE_CONTENT_SUFFIXES
            output_paths = {}
            for key, target in report["targets"].items():
                filename = target.get("files", {}).get(node)
                if blob_filename is not None:
                    filename = (filename or {}).get(blob_filename)
                if filename:
                    output_paths[key] = destination / key / "outputs" / filename
            expected_hash = None
            raw_hashes = {}
            content_hashes = {}
            if is_office:
                candidates = [
                    path for key, path in output_paths.items()
                    if report["targets"][key]["status"] == "success" and path.is_file()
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
                    if path and path.is_file():
                        target_entry["path"] = str(path)
                        target_entry["sha256"] = raw_hashes[path].result() if path in raw_hashes else file_hash(path)
                    if target["status"] == "success" and path and path.is_file():
                        if is_office:
                            expected_digest = native_digest_cache.get(native_path)
                            if expected_digest is None:
                                expected_digest = expected_hash.result() if expected_hash else content_stable_hash(native_path)
                                native_digest_cache[native_path] = expected_digest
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
                            diff_key = (native_path, cache_key)
                            diff_info = diffs.get(diff_key)
                            if diff_info is None:
                                diff_t0 = perf_counter()
                                diff_info = (
                                    {"kind": "binary", "primary_reason": "binary content differs"}
                                    if is_blob and not is_office else describe_file_difference(native_path, path)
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
            digests = [entry.get("content_sha256", entry.get("sha256")) for entry in row["targets"].values()
                       if entry["status"] != "incomplete"]
            if len(digests) == 2:
                row["o0_vs_o2_match"] = digests[0] == digests[1]
                _vprint(
                    verbose,
                    f"  Tool {node} -O0 vs -O2 content: {'identical' if row['o0_vs_o2_match'] else 'DIFFERENT'}",
                )
            report["sinks"].append(row)
        statuses = {item["status"] for row in report["sinks"] for item in row["targets"].values()}
        unexpected = any(target.get("unexpected_files") for target in report["targets"].values())
        if "mismatch" in statuses or unexpected:
            report["status"] = "mismatch"
        elif statuses and statuses <= {"match", "coarse_match"}:
            report["status"] = "coarse_match" if "coarse_match" in statuses else "match"
    write_json(destination / "acceptance.json", report)
    verify_manifest(native)
    _load_native_sinks(case, manifest, verbose=verbose)
    _vprint(verbose, f"Done in {perf_counter() - started:.1f}s -> status={report['status']} ({destination / 'acceptance.json'})")
    return report


def verify_target_receipt(case, report, *, verbose: bool = False):
    if report["status"] not in {"match", "coarse_match"}:
        return
    native = case / "native"
    manifest = verify_manifest(native)
    if file_hash(native / "manifest.json") != report.get("native_manifest_sha256"):
        raise ValueError("Designer case manifest changed after comparison. Run demo compare again.")
    _, hashes, content_hashes = _load_native_sinks(case, manifest, verbose=verbose)
    blob_folders = manifest.get("blob_output_folders", {})
    artifact_integrity = lru_cache(maxsize=None)(check_artifact_integrity)
    for row in report["sinks"]:
        node = row["node_id"]
        reference = row.get("native_reference_node_id", node)
        expected_name = manifest["sink_files"][reference]
        expected_hash = hashes[reference]
        expected_content = content_hashes.get(reference)
        if node == reference and (blob_filename := row.get("blob_filename")) is not None:
            expected_name = Path(blob_folders[node]) / blob_filename
            expected_hash = hashes[node].get(blob_filename)
            expected_content = None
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
