"""Record native Designer outcomes independently of the Python replay."""

import json
from decimal import Decimal, InvalidOperation
from pathlib import Path

from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.app_config import prepare_workflow
from alteryx2python.runtime.scheduling import container_members, detour_exclusions

from .amp_export import _is_amp
from .runner import (
    workbook_folders,
    file_artifacts, file_hash, instrumented_path, native_render_artifacts, native_sink_artifacts,
    native_sink_content_artifacts, read_native_probe, verify_sink_artifacts, write_json,
)


def verified_empty_outputs(directory, manifest, receipt):
    """An absent file is evidence only with a fresh, successful zero-count branch."""
    if receipt.get("status") not in {"outputs_ready", "partial_outputs", "app_failed"}:
        return {}
    captured = {Path(path).resolve() for path in receipt.get("output_files", ())}
    empty = {}
    for node in receipt.get("empty_outputs") or ():
        spec = manifest.get("sink_specs", {}).get(node, {})
        if spec.get("disabled") or not spec.get("omit_when_empty") or not spec.get("count_file"):
            raise ValueError(f"Unexpected zero-file receipt for Output Data {node}")
        count = directory / spec["count_file"]
        if count.resolve() not in captured or not count.is_file():
            raise ValueError(f"Missing row count for Output Data {node}")
        rows = count.read_text(encoding="utf-8-sig").splitlines()
        if len(rows) != 2 or rows[1].strip() != "0":
            raise ValueError(f"Output Data {node} did not receive zero rows")
        if spec.get("multi_file"):
            folder = directory / manifest["multi_file_folders"][node]
            if not folder.is_dir() or any(folder.iterdir()):
                raise ValueError(f"Expected an empty capture folder for Output Data {node}")
        else:
            target = directory / manifest["sink_files"][node]
            seed = manifest.get("sink_seeds", {}).get(node)
            if target.exists() and (not seed or file_hash(target) != file_hash(directory / seed)):
                raise ValueError(f"Unexpected native file for empty Output Data {node}")
        empty[node] = file_hash(count)
    return empty


def record_designer_evidence(directory, manifest, receipt, *, receipt_path=None, skip_amp_probes=False):
    evidence_path = directory / "designer-evidence.json"
    receipt_hash = file_hash(receipt_path) if receipt_path else None
    previous = {}
    if evidence_path.exists():
        previous = json.loads(evidence_path.read_text(encoding="utf-8"))
        if previous.get("designer_receipt_sha256") != receipt_hash:
            if previous.get("designer_status") != "blocked" or previous["output_sha256"]:
                raise ValueError("Designer run receipt changed after evidence was recorded")
            previous = {}
        for filename, digest in previous.get("output_sha256", {}).items():
            if file_hash(directory / filename) != digest:
                raise ValueError("Native output changed after Designer evidence was recorded")
    instrumented = instrumented_path(directory, manifest)
    if not receipt.get("workflow") or Path(receipt["workflow"]).resolve() != instrumented.resolve():
        raise ValueError("Designer run receipt belongs to another workflow")
    status = designer_outcome(instrumented, manifest, receipt)
    if status == "blocked":
        evidence = {
            "method": "designer_automation", "status": status, "designer_status": receipt["status"],
            "source_sha256": manifest["source_sha256"], "instrumented_sha256": manifest["instrumented_sha256"],
            "answers": manifest.get("answers"), "output_sha256": {}, "node_outcomes": {}, "skipped_nodes": [],
            "designer_receipt_sha256": receipt_hash,
            **{key: receipt[key] for key in ("reason", "stage", "detail", "screenshot") if key in receipt},
        }
        write_json(evidence_path, evidence)
        return evidence
    capture_manifest = manifest
    app_failed = status == "failed" and instrumented.suffix.lower() == ".yxwz"
    output_paths = None
    empty = verified_empty_outputs(directory, manifest, receipt) if app_failed or status in {"success", "partial"} else {}
    if app_failed or status == "partial" or empty:
        output_paths = {Path(path).resolve() for path in receipt.get("output_files", ())}
        # Older receipts listed files by existence, including unchanged workbook seeds.
        seeds = manifest.get("sink_seeds", {})
        sink_files = {}
        for node, filename in manifest.get("sink_files", {}).items():
            path = directory / filename
            allow_blank = manifest.get("sink_specs", {}).get(node, {}).get("allow_zero_bytes")
            if node in empty or path.resolve() not in output_paths or not path.is_file() or (not path.stat().st_size and not allow_blank):
                continue
            seed = seeds.get(manifest.get("sink_owners", {}).get(node, node))
            if seed and not receipt.get("run_started_utc") and file_hash(path) == file_hash(directory / seed):
                continue
            sink_files[node] = filename
        capture_manifest = {**manifest, "sink_files": sink_files}
    hashes, snapshots, emitted = {}, {}, set()
    expected = {node["node_id"]: set() for node in manifest["nodes"]}
    for probe in manifest["probes"]:
        node_id, anchor = probe["node_id"], probe["anchor"]
        expected[node_id].add(anchor)
        path = directory / probe["file"]
        if not path.is_file() or (output_paths is not None and path.resolve() not in output_paths):
            continue
        emitted.add(node_id)
        hashes[path.name] = file_hash(path)
        try:
            if skip_amp_probes and _is_amp(path):
                continue
            readable, snapshot = read_native_probe(path)
            if readable != path:
                hashes[readable.relative_to(directory).as_posix()] = file_hash(readable)
            snapshots[node_id, anchor] = snapshot
        except Exception:
            # The collector reports the unreadable anchor and still compares readable evidence.
            continue
    sinks = native_sink_artifacts(directory, capture_manifest)
    sink_contents = native_sink_content_artifacts(directory, capture_manifest)
    renders = native_render_artifacts(directory, manifest, captured_paths=output_paths)
    if "sink_artifacts" in previous:
        ok, _, failures = verify_sink_artifacts(
            directory, capture_manifest, previous["sink_artifacts"], previous.get("sink_content_artifacts")
        )
        if not ok:
            raise ValueError(
                f"Native delivery artifacts changed after Designer evidence was recorded ({'; '.join(failures)})"
            )
    if "render_artifacts" in previous:
        previous_renders = renders
        if app_failed and not previous.get("app_outcome"):
            previous_renders = native_render_artifacts(directory, manifest)
        if previous["render_artifacts"] != previous_renders:
            raise ValueError("Native delivery artifacts changed after Designer evidence was recorded")
    emitted.update(sinks)
    emitted.update(node for node, folder in workbook_folders(manifest).items() if renders[folder])
    skipped, containers = _skips(manifest, snapshots, expected, emitted, status)
    outcomes = {}
    for node in manifest["nodes"]:
        node_id = node["node_id"]
        if node_id in empty:
            outcomes[node_id] = "empty"
        elif node_id in skipped or manifest.get("sink_specs", {}).get(node_id, {}).get("disabled"):
            outcomes[node_id] = "skipped"
        elif expected[node_id]:
            outcomes[node_id] = ("success" if all((node_id, anchor) in snapshots for anchor in expected[node_id])
                                 else "unknown")
        else:
            artifact_node = node_id in manifest.get("sink_files", {}) or node_id in workbook_folders(manifest)
            outcomes[node_id] = "success" if node_id in emitted or (status == "success" and not artifact_node) else "unknown"
    evidence = {
        "method": "designer_automation", "status": status, "designer_status": receipt["status"],
        "source_sha256": manifest["source_sha256"], "instrumented_sha256": manifest["instrumented_sha256"],
        "answers": manifest.get("answers"), "output_sha256": hashes,
        "skipped_nodes": sorted(skipped), "node_outcomes": outcomes, "containers": containers,
        **({"empty_outputs": empty} if empty else {}),
        **({"detail": receipt.get("detail"), "missing_outputs": receipt.get("missing_outputs")} if status == "partial" else {}),
        **({"app_outcome": "failed", "detail": receipt.get("detail")} if app_failed else {}),
        **({"debug_retry": receipt["debug_retry"]} if app_failed and receipt.get("debug_retry") else {}),
        **({"designer_receipt_sha256": receipt_hash} if receipt_hash else {}),
        **({"sink_artifacts": sinks} if manifest.get("sink_files") else {}),
        **({"sink_content_artifacts": sink_contents} if sink_contents else {}),
        **({"render_artifacts": renders} if workbook_folders(manifest) else {}),
        **({"event_artifacts": file_artifacts(directory / "native-events")} if manifest.get("event_commands_sha256") else {}),
        **({"command_artifacts": file_artifacts(directory / "commands")} if manifest.get("command_bindings") else {}),
    }
    write_json(evidence_path, evidence)
    return evidence


def designer_outcome(instrumented, manifest, receipt):
    native_status = receipt["status"]
    if native_status == "blocked":
        return "blocked"
    if native_status == "output_timeout":
        return "incomplete"
    if instrumented.suffix.lower() != ".yxwz":
        if native_status == "partial_outputs":
            return "partial"
        return "success" if native_status == "outputs_ready" else "incomplete"
    answers = manifest.get("answers") or {}
    if answers and (not receipt.get("finish_clicked") or not _answers_match(answers, receipt)):
        return "incomplete"
    if native_status == "partial_outputs" and receipt.get("app_outcome") == "success":
        return "partial"
    if native_status in {"outputs_ready", "app_failed"}:
        outcome = receipt.get("app_outcome")
        if outcome in {"success", "failed"}:
            return outcome
        return {"outputs_ready": "success", "app_failed": "failed"}.get(native_status, "incomplete")
    return "incomplete"


def _answers_match(answers, receipt):
    verified = receipt.get("verified_answers") or {}
    if {name: str(value) for name, value in answers.items()} == verified:
        return True
    if receipt.get("answer_review") == "numeric_readback" and len(answers) == 1:
        try:
            return Decimal(next(iter(answers.values()))) == Decimal(receipt.get("app_answer"))
        except (InvalidOperation, TypeError, ValueError):
            return False
    return False


def _skips(manifest, snapshots, expected, emitted, status):
    skipped = {node["node_id"] for node in manifest["nodes"] if node.get("skip_reason")}
    source = Path(manifest["source"])
    if status == "incomplete" and source.suffix.lower() == ".yxwz":
        return skipped - emitted, []
    workflow = prepare_workflow(XmlWorkflowParser().parse(source), manifest.get("answers"))
    nodes = {node.node_id: node for node in workflow.nodes}
    _, detours = detour_exclusions(workflow.nodes, workflow.edges)
    skipped.update(detours - emitted)
    containers = []
    for container in workflow.nodes:
        if container.tool_type not in {"ToolContainer", "ControlContainer"}:
            continue
        members = container_members(container, nodes) & expected.keys()
        if not members:
            continue
        arrivals = sorted({
            edge.target_node_id for edge in workflow.edges
            if edge.target_node_id in members and edge.source_node_id not in members
            and snapshots.get((edge.source_node_id, edge.source_anchor), {}).get("rows")
        })
        disabled = container.config.get("normalized", {}).get("disabled", False)
        observed = sorted(members & emitted)
        if disabled and not observed:
            skipped.update(members)
            status = "disabled"
        elif disabled and observed:
            status = "disabled_but_output_observed"
        elif arrivals and any(expected[node] and node not in emitted for node in arrivals):
            status = "entry_output_unverified"
        else:
            continue
        containers.append({"node_id": container.node_id, "status": status,
                           "entry_nodes_with_input": arrivals, "nodes_with_artifacts": observed})
    return skipped - emitted, containers
