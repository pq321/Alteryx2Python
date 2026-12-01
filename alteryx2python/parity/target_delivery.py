"""Compare recorded Designer sink outputs with standalone target packages."""

from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
import subprocess
from zipfile import BadZipFile, ZipFile

from openpyxl.utils.exceptions import InvalidFileException

from alteryx2python.expressions.errors import ExpressionError
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import read_phase_one, workflow_from_dict
from alteryx2python.yxdb_amp import YxdbAmpError

from .delivery import _case_runtime, _delivery_case_config, _run_package_subprocess
from .runner import file_artifacts, file_hash, native_sink_artifacts, read_yxdb, sink_digest, verify_manifest, write_json


TARGET_WORKFLOW_FILE = "target-workflow.json"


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


def _load_native_sinks(case, manifest):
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
        sinks = native_sink_artifacts(directory, manifest)
        if "sink_artifacts" in evidence and evidence["sink_artifacts"] != sinks:
            raise ValueError("Native sink artifacts changed after capture")
        return evidence.get("status", "incomplete"), evidence.get("sink_artifacts", {})
    raise ValueError("No Designer evidence. Run demo designer or record the observed outcome.")


def _outputs_for_sinks(package, manifest):
    key_by_node = package.config_spec.output_key_by_node
    entries = package.config_spec.outputs
    owners = manifest.get("sink_owners", {})
    filenames = {}
    file_owners = {}
    for node in manifest["sink_files"]:
        owner = owners.get(node, node)
        entry = entries.get(key_by_node.get(owner), {})
        filename = entry.get("filename")
        if filename and Path(filename).name == filename:
            if file_owners.setdefault(filename.casefold(), owner) != owner:
                raise ValueError(f"Independent output sinks have the same delivery filename: {filename}")
            filenames[node] = filename
    return filenames


def _compare_file(native, target):
    suffix = native.suffix.lower()
    if suffix == ".yxdb":
        return read_yxdb(native) == read_yxdb(target)
    if suffix == ".xlsm":
        def macro(path):
            with ZipFile(path) as workbook:
                key = "xl/vbaProject.bin"
                return workbook.read(key) if key in workbook.namelist() else None

        if macro(native) != macro(target):
            return False
    return sink_digest(native) == sink_digest(target)


def _run_target(workflow, destination, manifest, runtime, *, level, as_of, timeout):
    trial = destination / f"o{level}"
    package_dir = trial / "package"
    outputs = trial / "outputs"
    patterns = {node: value for node, value in manifest.get("staged_input_nodes", {}).items()
                if any(char in value.partition("|||")[0] for char in "*?")}
    artifact = ModularPackageGenerator().generate(
        workflow, optimization_level=level, portable_staged_inputs=True, input_bindings=patterns,
    )
    files = _outputs_for_sinks(artifact, manifest)
    artifact.write(package_dir)
    config = trial / "case_config.json"
    bindings = _delivery_case_config(artifact, workflow, manifest, runtime)
    for key, operation in bindings.get("operations", {}).items():
        if key.startswith("dynamic_input_"):
            operation["require_frozen_paths"] = True
    write_json(config, bindings)
    process = _run_package_subprocess(
        package_dir, config_path=config, input_dir=Path(manifest["source"]).parent,
        output_dir=outputs, events_dir=trial / "events", commands=(), log_args=[],
        as_of=as_of, timeout=timeout, command_dir=trial / "commands",
    )
    (trial / "stdout.log").write_bytes(process.stdout)
    (trial / "stderr.log").write_bytes(process.stderr)
    return {
        "status": "success" if process.returncode == 0 else "failed",
        "returncode": process.returncode,
        "package": str(package_dir),
        "config": str(config),
        "config_sha256": file_hash(config),
        "package_sha256": {name: file_hash(package_dir / name) for name in (*artifact.files, "manifest.json")},
        "files": files,
        "unexpected_files": sorted(set(file_artifacts(outputs)) - set(files.values())),
    }


def verify_target_delivery(case, destination, *, manifest=None, timeout=120):
    """Compare both optimizations with attested native final sinks."""
    native = case / "native"
    manifest = verify_manifest(native) if manifest is None else manifest
    native_status, sink_hashes = _load_native_sinks(case, manifest)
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
    if any(node.tool_type in {"RunCommand", "Email"} for node in workflow.nodes) or any(manifest.get(key) for key in (
        "event_commands_sha256", "tool_commands_sha256", "log_event_ids", "render_folders",
    )):
        blockers.append("non_sink_side_effects_require_separate_verification")
    if blockers:
        report["reasons"] = blockers
    else:
        runtime = _case_runtime(manifest)
        runtime["output_node_seeds"] = {
            node: native / name for node, name in manifest.get("sink_seeds", {}).items()
        }
        for level in (0, 2):
            try:
                report["targets"][f"o{level}"] = _run_target(
                    workflow, destination, manifest, runtime, level=level, as_of=report["as_of"], timeout=timeout,
                )
            except (ValueError, RuntimeError, OSError, KeyError, ExpressionError, subprocess.TimeoutExpired) as error:
                report["targets"][f"o{level}"] = {
                    "status": "blocked", "failure": {"type": type(error).__name__, "message": str(error)},
                }
        for node, native_filename in manifest["sink_files"].items():
            row = {"node_id": node, "native": str(native / native_filename), "native_sha256": sink_hashes[node],
                   "targets": {}}
            for key, target in report["targets"].items():
                filename = target.get("files", {}).get(node)
                path = destination / key / "outputs" / filename if filename else None
                status = "incomplete"
                try:
                    if target["status"] == "success" and path and path.is_file():
                        status = "match" if _compare_file(native / native_filename, path) else "mismatch"
                    row["targets"][key] = {
                        "status": status,
                        **({"path": str(path), "sha256": file_hash(path)} if path and path.is_file() else {}),
                    }
                except (ValueError, RuntimeError, OSError, BadZipFile, InvalidFileException, YxdbAmpError) as error:
                    row["targets"][key] = {"status": "incomplete", "reason": str(error)}
            report["sinks"].append(row)
        statuses = {item["status"] for row in report["sinks"] for item in row["targets"].values()}
        unexpected = any(target.get("unexpected_files") for target in report["targets"].values())
        if statuses == {"match"} and not unexpected:
            report["status"] = "match"
        elif "mismatch" in statuses or unexpected:
            report["status"] = "mismatch"
    verify_manifest(native)
    _load_native_sinks(case, manifest)
    write_json(destination / "acceptance.json", report)
    return report


def verify_target_receipt(case, report):
    if report["status"] != "match":
        return
    native = case / "native"
    manifest = verify_manifest(native)
    if file_hash(native / "manifest.json") != report.get("native_manifest_sha256"):
        raise ValueError("Designer case manifest changed after comparison. Run demo compare again.")
    _, hashes = _load_native_sinks(case, manifest)
    for row in report["sinks"]:
        if hashes.get(row["node_id"]) != row["native_sha256"]:
            raise ValueError("Designer sink changed after comparison. Run demo compare again.")
        for target in row["targets"].values():
            if file_hash(Path(target["path"])) != target["sha256"]:
                raise ValueError("Target output changed after comparison. Run demo compare again.")
    for target in report["targets"].values():
        if file_hash(Path(target["config"])) != target["config_sha256"]:
            raise ValueError("Target case configuration changed after comparison. Run demo compare again.")
        package = Path(target["package"])
        for name, digest in target["package_sha256"].items():
            if file_hash(package / name) != digest:
                raise ValueError("Target package changed after comparison. Run demo compare again.")
