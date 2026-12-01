"""Compare Designer Browse Everywhere snapshots with a generated debug package."""

from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from alteryx2python.parser.xml_parser import XmlWorkflowParser

from .behavior import AMP_UNORDERED_TOOLS
from .browse_records import read_scalar_anchors
from .capture_providers import BrowseEverywhereCapture, TargetedProbeCapture
from .runner import capture_python, file_hash, write_json
from .snapshot import compare_snapshots, encode_value


def compare_browse(workflow: Path, cache: Path, install_bin: Path, anchors, output: Path, *,
                   phase_one=False, probe_directory: Path | None = None, designer_receipt: Path | None = None) -> dict:
    if output.exists():
        raise ValueError(f"Browse comparison report already exists: {output}")
    ir = XmlWorkflowParser().parse(workflow.resolve())
    tool_types = {node.node_id: node.tool_type for node in ir.nodes}
    checkpoints = []
    for selection in dict.fromkeys(anchors):
        node_id, separator, anchor = selection.partition(":")
        if not separator or node_id not in tool_types or not anchor or "|" in anchor:
            raise ValueError(f"Expected an original workflow node and anchor in ID:ANCHOR format: {selection}")
        checkpoints.append({"node_id": node_id, "anchor": anchor})
    if not checkpoints:
        raise ValueError("Select at least one output anchor")
    attribution = "caller_supplied"
    cache_hash = file_hash(cache) if cache.is_file() else None
    if designer_receipt is not None:
        _verify_browse_receipt(designer_receipt, workflow, cache, ir.source_hash, cache_hash)
        attribution = "designer_captured"
    try:
        if cache_hash is None:
            raise ValueError("Designer did not provide a cache. This includes disk-space skips.")
        captures = _read_cache(cache, install_bin, checkpoints)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        captures = [{**item, "status": "incomplete", "reason_code": "cache_unavailable",
                     "reason": str(error)} for item in checkpoints]
    if cache_hash is not None and file_hash(cache) != cache_hash:
        raise ValueError("Browse cache changed while it was being read")
    missing = tuple((item["node_id"], item["anchor"]) for item in captures if item["status"] != "readable")
    if probe_directory is not None and missing:
        probes = TargetedProbeCapture(probe_directory, missing, source_sha256=ir.source_hash).capture()
        by_anchor = {(item["node_id"], item["anchor"]): item for item in probes.anchors}
        for item in captures:
            if item["status"] == "readable":
                continue
            probe = by_anchor[item["node_id"], item["anchor"]]
            if probe["status"] == "readable" and len(probe["native_snapshot"]["rows"]) == item.get(
                "total_rows", len(probe["native_snapshot"]["rows"])
            ):
                item["browse_reason"] = item.pop("reason", "Unreadable cache anchor")
                item.update(status="readable", native_snapshot=probe["native_snapshot"], provider="targeted_probe")
            else:
                item["probe_reason"] = probe.get("reason", "Targeted probe row count differs from the original run")
    try:
        replay = capture_python(workflow, workflow=ir) if phase_one else _capture_debug_package(workflow, ir, checkpoints)
    except (OSError, ValueError, RuntimeError, NotImplementedError, subprocess.TimeoutExpired) as error:
        replay = {"status": "incomplete", "nodes": {}, "reason": str(error)}
    amp = cache.suffix.casefold() == ".yxbe2"
    for item in captures:
        if item["status"] != "readable":
            continue
        expected = item.get("native_snapshot")
        if expected is None:
            fields = item["schema"]
            expected = {"columns": [field["name"] for field in fields], "schema": fields,
                        "rows": [[encode_value(cell) for cell in row] for row in item.pop("rows")]}
        item["native_snapshot"] = expected
        actual = replay["nodes"].get(item["node_id"], {}).get("outputs", {}).get(item["anchor"])
        if actual is None:
            item.update(status="incomplete", reason=replay.get("reason", "The selected output anchor was absent from the target trace"))
            continue
        unordered = amp and tool_types[item["node_id"]] in AMP_UNORDERED_TOOLS
        comparison_native = _canonical_temporals(expected) if not phase_one else expected
        item["comparison"] = compare_snapshots(comparison_native, actual, unordered=unordered,
                                               profile="behavioral" if phase_one else "exact_values")
        item["status"] = item["comparison"]["status"]
    states = {item["status"] for item in captures}
    status = "mismatch" if "mismatch" in states else "incomplete"
    if states == {"match"} and replay["status"] == "success":
        status = "match"
    report = {"status": status, "scope": "selected_output_anchors", "cache_attribution": attribution,
              "workflow_sha256": ir.source_hash, "cache_sha256": cache_hash,
              "backend": "phase_one" if phase_one else "python_o0",
              "target_status": replay["status"], "anchors": captures,
              "probe_targets": [f"{item['node_id']}:{item['anchor']}" for item in captures
                                if item["status"] == "incomplete"
                                and (item["node_id"], item["anchor"]) in missing]}
    if "reason" in replay:
        report["target_reason"] = replay["reason"]
    output.parent.mkdir(parents=True, exist_ok=True)
    write_json(output, report)
    return report


def _canonical_temporals(snapshot):
    """Use the target compiler's ISO text representation for typed temporal fields."""
    types = [(field or {}).get("type") for field in snapshot.get("schema") or []]
    if not {"Date", "Time", "DateTime"}.intersection(types):
        return snapshot
    rows = []
    for source in snapshot["rows"]:
        row = list(source)
        for index, field_type in enumerate(types):
            cell = row[index]
            if field_type == "Date" and cell["kind"] == "datetime" and cell["value"].endswith("T00:00:00"):
                row[index] = encode_value(cell["value"][:-9])
            elif field_type == "DateTime" and cell["kind"] == "datetime":
                row[index] = encode_value(cell["value"].replace("T", " ", 1))
            elif field_type in {"Date", "Time"} and cell["kind"].casefold() == field_type.casefold():
                row[index] = encode_value(cell["value"])
        rows.append(row)
    return {**snapshot, "rows": rows}


def _read_cache(cache, install_bin, checkpoints):
    powershell = shutil.which("powershell.exe")
    converter = Path(__file__).resolve().parents[2] / "scripts" / "read_browse_everywhere.ps1"
    if not powershell or not converter.is_file():
        raise ValueError("Browse cache reading requires Windows PowerShell and the repository scripts directory")
    with TemporaryDirectory(prefix="a2p-browse-") as folder:
        request = Path(folder) / "request.json"
        response = Path(folder) / "response.json"
        write_json(request, checkpoints)
        run = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-File", str(converter),
             "-InstallBin", str(install_bin.resolve()), "-Cache", str(cache.resolve()),
             "-RequestFile", str(request), "-OutputFile", str(response)],
            capture_output=True, timeout=180,
        )
        if run.returncode:
            raise ValueError(run.stderr.decode(errors="replace").strip() or "Designer cache reader failed")
        wanted = tuple((item["node_id"], item["anchor"]) for item in checkpoints)
        captures = list(BrowseEverywhereCapture(response, wanted).capture().anchors)
    raw = [item for item in captures if item.get("reason_code") == "raw_scalar_payload_required"]
    if raw:
        try:
            for item, rows in read_scalar_anchors(cache, install_bin, raw):
                if isinstance(rows, Exception):
                    item.update(reason_code="unverified_scalar_payload", reason=str(rows))
                elif any(isinstance(value, str) and len(value) >= 254 and value.endswith("...")
                         for row in rows for value in row):
                    item.update(reason_code="field_truncated_in_cache",
                                reason="The cache contains text with the Designer truncation marker.")
                else:
                    item.pop("reason")
                    item.pop("reason_code")
                    item.update(status="readable", rows=rows, provider="browse_raw_scalar")
        except (OSError, ValueError, ImportError) as error:
            for item in raw:
                if item["status"] != "readable":
                    item.update(reason_code="unverified_scalar_payload", reason=str(error))
    return captures


def _verify_browse_receipt(path, workflow, cache, workflow_hash, cache_hash):
    receipts = json.loads(path.read_text(encoding="utf-8-sig"))
    matching = [
        (row, entry) for row in receipts
        if row.get("status") == "outputs_ready" and Path(row["workflow"]).resolve() == workflow.resolve()
        for capture in [row.get("browse_cache") or {}]
        for entry in capture.get("files", [capture])
        if entry.get("path") == cache.name
    ]
    if len(matching) != 1 or cache.parent.resolve() != path.parent.resolve():
        raise ValueError("Designer receipt does not uniquely identify the workflow and cache")
    receipt, evidence = matching[0]
    capture = receipt["browse_cache"]
    created = datetime.fromisoformat(evidence["cache_created_utc"])
    started = datetime.fromisoformat(evidence["run_started_utc"])
    finished = datetime.fromisoformat(evidence.get("run_finished_utc", evidence["cache_created_utc"]))
    if (evidence.get("status") != "designer_captured"
            or evidence.get("workflow_sha256") != workflow_hash
            or not cache_hash or evidence.get("cache_sha256") != cache_hash
            or not receipt.get("designer_pid") or evidence.get("designer_pid") != receipt["designer_pid"]
            or not started <= created <= finished
            or evidence.get("cache_pid", receipt["designer_pid"]) not in
            capture.get("process_tree_pids", [receipt["designer_pid"]])):
        raise ValueError("Designer receipt failed workflow, cache, process, or time validation")


def _capture_debug_package(workflow, ir, checkpoints, *, as_of=None):
    from alteryx2python.generator.package_compiler import ModularPackageGenerator

    with TemporaryDirectory(prefix="a2p-browse-target-") as folder:
        root = Path(folder)
        artifact = ModularPackageGenerator().generate(ir, optimization_level=0)
        artifact.write(root / "compiled_target")
        request = root / "anchors.json"
        response = root / "trace.json"
        clock_key = artifact.config_spec.python_param_names.get("__as_of__")
        write_json(request, {"anchors": checkpoints, "as_of": as_of, "clock_key": clock_key})
        worker = """
import json
from pathlib import Path
import sys

folder, source, repository = map(Path, sys.argv[1:])
sys.path[:0] = [str(folder), str(repository)]
from alteryx2python.parity.snapshot import frame_snapshot
from compiled_target.io_utils import load_config
from compiled_target.runner import run_pipeline

request = json.loads((folder / "anchors.json").read_text(encoding="utf-8"))
requested = {(item["node_id"], item["anchor"]) for item in request["anchors"]}
captured = {}

def trace(node_id, anchor, frame):
    if (node_id, anchor) in requested:
        captured.setdefault(node_id, {"outputs": {}})["outputs"][anchor] = frame_snapshot(frame)

runtime = {"allowed_commands": [], "use_workflow_output_paths": False}
overrides = {"runtime": runtime}
if request["as_of"]:
    runtime["as_of"] = request["as_of"]
    if request["clock_key"]:
        overrides["parameters"] = {request["clock_key"]: request["as_of"]}
config = load_config(input_dir=source.parent, output_dir=folder / "outputs", overrides=overrides)
run_pipeline(config, trace_hook=trace)
(folder / "trace.json").write_text(json.dumps({"status": "success", "nodes": captured}), encoding="utf-8")
"""
        run = subprocess.run(
            [sys.executable, "-I", "-c", worker, str(root), str(workflow.resolve()),
             str(Path(__file__).resolve().parents[2])],
            cwd=root, capture_output=True, text=True, timeout=180,
        )
        if run.returncode:
            raise RuntimeError(run.stderr.strip() or "Generated debug package failed")
        return json.loads(response.read_text(encoding="utf-8"))
