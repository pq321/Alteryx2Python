"""User acceptance: equal outcomes, and equal successful data, not equal wording."""

from __future__ import annotations

from typing import Any

from .checkpoints import coarse_rules, coarse_snapshot
from .snapshot import compare_snapshots

_ORDER_SENSITIVE_INPUTS = {"MultiRowFormula", "RecordID", "RunningTotal", "Sample"}


def _is_row_order_mismatch(result):
    return result["status"] == "mismatch" and "rows" in result.get("order_differences", ()) and (
        {item["dimension"] for item in result["differences"]} == {"rows"}
    )


def _compare_checkpoint(expected, actual, node_id, tool_type, direction, align, policy, *, unordered=False):
    ordered = tool_type == "Sort" if direction == "outputs" else tool_type in _ORDER_SENSITIVE_INPUTS
    options = {"align_columns": align, "align_rows": align and not ordered, "unordered": unordered}
    exact = compare_snapshots(expected, actual, **options)
    if policy is None:
        return exact
    protected, group_keys = policy
    display = {"preserve_row_order": ordered}
    if _is_row_order_mismatch(exact):
        display["aligned_data_status"] = "match"
    if direction == "outputs" and (keys := group_keys.get(node_id)):
        display["alignment_keys"] = keys
    if exact["status"] != "mismatch" or not (rules := coarse_rules(expected, actual, protected)):
        return {**exact, **display}
    coarse = compare_snapshots(coarse_snapshot(expected, rules), coarse_snapshot(actual, rules), **options)
    display["coarse_rules"] = rules
    if coarse["status"] == "match":
        return {**coarse, **display, "status": "coarse_match", "exact_comparison": exact}
    if coarse.get("order_differences"):
        display["order_differences"] = coarse["order_differences"]
    if _is_row_order_mismatch(coarse):
        display.setdefault("aligned_data_status", "coarse_match")
    return {**exact, **display}


def _mark_repeated_inputs(native, python, comparisons):
    outputs = {
        (item["node_id"], item["anchor"]): item["status"]
        for item in comparisons if item.get("direction") == "outputs"
    }
    for item in comparisons:
        if item.get("direction") != "inputs" or item["status"] not in {"mismatch", "coarse_match"}:
            continue
        owner, anchor = item["node_id"], item["anchor"]
        source = native.get("input_sources", {}).get(owner, {}).get(anchor)
        if not source or outputs.get((source["node_id"], source["anchor"])) != item["status"]:
            continue
        for run in (native, python):
            source_node = run["nodes"].get(source["node_id"], {})
            output = source_node.get("outputs", {}).get(source["anchor"])
            receiving = run["nodes"][owner]["inputs"][anchor]
            if output is None or (output is not receiving and
                                  any(output.get(key) != receiving.get(key) for key in ("columns", "rows"))):
                break
        else:
            item["duplicates_upstream"] = source
AMP_UNORDERED_TOOLS = {"Join", "JoinMultiple", "Union"}


def compare_behavior_runs(
    native: dict[str, Any], python: dict[str, Any], current_runtime_hash: str, *, align_checkpoints: bool = False,
    presentation_policy=None,
) -> dict[str, Any]:
    issues: list[str] = []
    incomplete: list[str] = []
    comparisons: list[dict[str, Any]] = []
    artifact_differences = []
    outcome_differences = []
    for key in ("source_sha256", "answers"):
        if native.get(key) != python.get(key):
            issues.append(f"{key}_mismatch")
    if native.get("producer") != "alteryx" or python.get("producer") != "python":
        issues.append("invalid_producer")
    if python.get("runtime_sha256") != current_runtime_hash:
        issues.append("python_runtime_changed_or_unrecorded")
    outcomes = (native.get("status"), python.get("status"))
    for key in ("event_artifacts", "sink_artifacts", "render_digests", "command_artifacts"):
        if key not in native:
            continue
        if native.get(key) is None or python.get(key) is None:
            incomplete.append(f"{key}_unverified")
        elif native[key] != python[key]:
            differences = list(changed_artifacts(native[key], python[key]))
            if outcomes[0] not in {"success", "failed"}:
                if any(status == "unexpected" for _, status in differences):
                    incomplete.append(f"{key}_unverified")
                differences = [(name, status) for name, status in differences if status != "unexpected"]
            if differences:
                issues.append(f"{key}_mismatch")
                artifact_differences.extend(
                    {"group": key, "key": name, "status": status} for name, status in differences
                )
    if all(status in {"success", "failed"} for status in outcomes):
        if outcomes[0] != outcomes[1]:
            issues.append("workflow_outcome_mismatch")
            outcome_differences.append({"expected": outcomes[0], "actual": outcomes[1]})
    else:
        incomplete.append("workflow_outcome_unverified")
    both_failed = outcomes == ("failed", "failed")
    outputs_only = native.get("probe_mode") == "outputs_only"
    targeted = native.get("probe_mode") == "targeted"
    for node_id in sorted(set(native["nodes"]) | set(python["nodes"])):
        left = native["nodes"].get(node_id)
        right = python["nodes"].get(node_id)
        if left is None or right is None:
            incomplete.append(f"node_{node_id}_missing")
            continue
        if left["tool_type"] != right["tool_type"]:
            issues.append(f"node_{node_id}_tool_type_mismatch")
            outcome_differences.append({"node_id": node_id, "dimension": "tool type",
                                        "expected": left["tool_type"], "actual": right["tool_type"]})
        if right.get("baseline"):
            incomplete.append(f"node_{node_id}_placeholder_execution")
        left_status, right_status = left.get("status"), right.get("status")
        if "skipped" in (left_status, right_status):
            if left_status != right_status or left.get("outputs") or right.get("outputs"):
                issues.append(f"node_{node_id}_skip_mismatch")
                outcome_differences.append({"node_id": node_id, "dimension": "skip status",
                                            "expected": left_status, "actual": right_status})
            else:
                comparisons.append({
                    "node_id": node_id,
                    "status": "skipped",
                    "reason": left.get("skip_reason") or right.get("skip_reason"),
                })
            continue
        known = {"success", "failed", "not_run"}
        if left_status in known and right_status in known:
            no_output = {"failed", "not_run"}
            if left_status == "success" and right_status == "success":
                pass  # both produced output: compare the data below
            elif left_status in no_output and right_status in no_output:
                # Both sides agree the node produced no output (an upstream
                # failure propagates as failed or not_run). Matching the
                # absence of output is the behavioural contract; replicating
                # native error wording is explicitly out of scope.
                comparisons.append(
                    {
                        "node_id": node_id,
                        "direction": "outputs",
                        "anchor": "*",
                        "status": "no_output_match",
                        "native_status": left_status,
                        "python_status": right_status,
                    }
                )
                continue
            else:
                issues.append(f"node_{node_id}_outcome_mismatch")
                outcome_differences.append({"node_id": node_id, "expected": left_status, "actual": right_status})
                continue
        else:
            incomplete.append(f"node_{node_id}_outcome_unverified")
        # Successful checkpoints remain comparable before a later failure.
        for direction in ("inputs", "outputs"):
            a, b = left.get(direction, {}), right.get(direction, {})
            if outputs_only and not a:
                continue
            for anchor in sorted(a.keys() if targeted else a.keys() | b.keys()):
                if anchor not in a or anchor not in b:
                    if both_failed and left_status != "success":
                        continue
                    diff = {"status": "incomplete", "reason": "missing_anchor",
                            "missing_from": "Designer" if anchor not in a else "Phase 1"}
                else:
                    amp_unordered = (direction == "outputs" and native.get("engine_mode") == "amp"
                                     and left["tool_type"] in AMP_UNORDERED_TOOLS)
                    diff = _compare_checkpoint(a[anchor], b[anchor], node_id, left["tool_type"], direction,
                                               align_checkpoints, presentation_policy, unordered=amp_unordered)
                comparisons.append(
                    {
                        "node_id": node_id,
                        "direction": direction,
                        "anchor": anchor,
                        **diff,
                    }
                )
    if native.get("unreadable"):
        incomplete.append("unreadable_native_outputs")
    if not both_failed and native.get("missing"):
        incomplete.append("missing_native_outputs")
    has_artifact_evidence = any(
        bool(native.get(key)) and bool(python.get(key))
        for key in ("sink_artifacts", "render_digests", "event_artifacts", "command_artifacts")
    )
    if outcomes == ("success", "success") and not has_artifact_evidence and not any(
        item["status"] in {"match", "coarse_match"} for item in comparisons
    ):
        incomplete.append("no_successful_data_evidence")
    if align_checkpoints:
        _mark_repeated_inputs(native, python, comparisons)
    states = {item["status"] for item in comparisons}
    if "blocked" in outcomes:
        status = "blocked"
    elif issues or "mismatch" in states:
        status = "mismatch"
    elif incomplete or "incomplete" in states:
        status = "incomplete"
    elif "coarse_match" in states:
        status = "coarse_match"
    else:
        status = "match"
    return {
        "profile": "behavioral",
        "status": status,
        "outcomes_match": outcomes[0] == outcomes[1]
        and outcomes[0] in {"success", "failed"},
        "native_status": outcomes[0],
        "python_status": outcomes[1],
        "issues": issues,
        "incomplete_evidence": incomplete,
        "comparisons": comparisons,
        "artifact_differences": artifact_differences,
        "outcome_differences": outcome_differences,
        "exception_text_compared": False,
        "physical_schema_required": False,
        **({"align_checkpoints": True} if align_checkpoints else {}),
        "missing_native_outputs": native.get("missing", []),
        "unreadable_native_outputs": native.get("unreadable", []),
        **({"probe_mode": native["probe_mode"]} if native.get("probe_mode") else {}),
        **({"skipped_amp_probes": native["skipped_amp_probes"]} if native.get("skipped_amp_probes") else {}),
        "universal_equivalence_proven": False,
    }



def changed_artifacts(expected, actual):
    for name in sorted(expected.keys() | actual.keys()):
        if name not in expected:
            yield name, "unexpected"
        elif name not in actual:
            yield name, "missing"
        elif expected[name] != actual[name]:
            yield name, "different"
