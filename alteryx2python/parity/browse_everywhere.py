"""Compare attributed Designer Browse Everywhere snapshots with Phase 1."""

import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from alteryx2python.parser.xml_parser import XmlWorkflowParser

from .behavior import AMP_UNORDERED_TOOLS
from .runner import capture_python, file_hash, write_json
from .snapshot import compare_snapshots, encode_value


def compare_browse(workflow: Path, cache: Path, install_bin: Path, anchors, output: Path) -> dict:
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
    if not cache.is_file():
        return _write_incomplete(output, ir.source_hash, None, checkpoints, "Designer cache is missing")
    powershell = shutil.which("powershell.exe")
    converter = Path(__file__).resolve().parents[2] / "scripts" / "read_browse_everywhere.ps1"
    if not powershell or not converter.is_file():
        raise ValueError("Browse cache reading requires Windows PowerShell and the repository scripts directory")
    cache_hash = file_hash(cache)
    with TemporaryDirectory(prefix="a2p-browse-") as folder:
        request = Path(folder) / "request.json"
        response = Path(folder) / "response.json"
        write_json(request, checkpoints)
        try:
            run = subprocess.run(
                [powershell, "-NoProfile", "-NonInteractive", "-File", str(converter),
                 "-InstallBin", str(install_bin.resolve()), "-Cache", str(cache.resolve()),
                 "-RequestFile", str(request), "-OutputFile", str(response)],
                capture_output=True, timeout=180,
            )
            if run.returncode:
                reason = run.stderr.decode(errors="replace").strip() or "Designer cache reader failed"
                return _write_incomplete(output, ir.source_hash, cache_hash, checkpoints, reason)
            captures = json.loads(response.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            return _write_incomplete(output, ir.source_hash, cache_hash, checkpoints, str(error))
    expected_anchors = [(item["node_id"], item["anchor"]) for item in checkpoints]
    actual_anchors = ([(item.get("node_id"), item.get("anchor")) for item in captures if isinstance(item, dict)]
                      if isinstance(captures, list) else [])
    if actual_anchors != expected_anchors:
        return _write_incomplete(output, ir.source_hash, cache_hash, checkpoints,
                                 "Designer cache reader did not return exactly the requested anchors")
    if file_hash(cache) != cache_hash:
        raise ValueError("Browse cache changed while it was being read")
    replay = capture_python(workflow, workflow=ir)
    amp = cache.suffix.casefold() == ".yxbe2"
    for item in captures:
        if item["status"] != "readable":
            continue
        actual = replay["nodes"].get(item["node_id"], {}).get("outputs", {}).get(item["anchor"])
        if actual is None:
            item.update(status="incomplete", reason="Phase 1 did not produce the selected output anchor")
            continue
        fields = item["schema"]
        expected = {"columns": [field["name"] for field in fields], "schema": fields,
                    "rows": [[encode_value(cell) for cell in row] for row in item.pop("rows")]}
        unordered = amp and tool_types[item["node_id"]] in AMP_UNORDERED_TOOLS
        item["comparison"] = compare_snapshots(expected, actual, unordered=unordered)
        item["status"] = item["comparison"]["status"]
        item["native_snapshot"] = expected
    states = {item["status"] for item in captures}
    status = "mismatch" if "mismatch" in states else "incomplete"
    if states == {"match"} and replay["status"] == "success":
        status = "match"
    report = {"status": status, "scope": "selected_output_anchors", "cache_attribution": "caller_supplied",
              "workflow_sha256": ir.source_hash, "cache_sha256": cache_hash,
              "phase_one_status": replay["status"], "anchors": captures}
    output.parent.mkdir(parents=True, exist_ok=True)
    write_json(output, report)
    return report


def _write_incomplete(output, workflow_hash, cache_hash, checkpoints, reason):
    report = {"status": "incomplete", "scope": "selected_output_anchors", "cache_attribution": "caller_supplied",
              "workflow_sha256": workflow_hash, "cache_sha256": cache_hash,
              "anchors": [{**item, "status": "incomplete", "reason": reason} for item in checkpoints]}
    output.parent.mkdir(parents=True, exist_ok=True)
    write_json(output, report)
    return report
