"""Bounded, disposable diagnostic replay of a comparison case."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from .runner import file_hash, verify_manifest, write_json


def _probe_schemas(native, manifest, hashes):
    from alteryx2python.yxdb_file import read_yxdb_frame

    schemas = {}
    for probe in manifest.get("probes", []):
        name = probe["file"]
        path = native / name
        if name not in hashes or not path.is_file() or file_hash(path) != hashes[name]:
            continue
        try:
            schemas[probe["node_id"], probe["anchor"]] = read_yxdb_frame(path, limit=0).iloc[:0]
        except (ValueError, OSError, NotImplementedError, RuntimeError):
            continue
    return schemas


def _replay(case, semantics, as_of, hashes):
    from alteryx2python.parser.xml_parser import XmlWorkflowParser
    from alteryx2python.runtime.app_config import prepare_workflow
    from alteryx2python.tools.delivery import XLSX_PROFILE
    from alteryx2python.workflow_audit import audit_branches
    from .delivery import _case_runtime

    native = case / "native"
    manifest = verify_manifest(native)
    answers = manifest.get("answers")
    # The staged XML contains the case's path substitutions and App Actions.
    workflow = prepare_workflow(XmlWorkflowParser().parse(Path(manifest["source"])), answers)
    runtime = _case_runtime(manifest)
    runtime.update(input_dir=case, as_of=as_of, semantics=semantics, allowed_commands=(),
                   output_node_owners=manifest.get("sink_owners", {}),
                   output_node_seeds={node: native / name for node, name in manifest.get("sink_seeds", {}).items()})
    order_trace = None
    if manifest.get("trace_order"):
        from functools import partial
        from .order_trace import compare_order

        order_trace = partial(compare_order, workflow, native, manifest["probes"], hashes)
    return audit_branches(workflow, run=True, answers=answers, runtime=runtime, order_trace=order_trace,
                          delivery_profile=XLSX_PROFILE if manifest.get("render_folders") else None,
                          probe_schemas=_probe_schemas(native, manifest, hashes))


def diagnose_case(case, report, evidence, timeout, workflow):
    """Diagnostic failures must not replace the original comparison verdict."""
    from alteryx2python.runtime.executor import _target_ancestor_node_ids

    try:
        with tempfile.TemporaryDirectory(prefix="branch-replay-") as directory:
            path = Path(directory) / "report.json"
            subprocess.run(
                [sys.executable, "-m", "alteryx2python.parity.branch_replay", str(case.resolve()),
                 report["semantics"], report["as_of"], str(path)],
                cwd=Path(__file__).resolve().parents[2],
                input=json.dumps(evidence.get("output_sha256") or {}).encode(),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout, check=True,
            )
            result = json.loads(path.read_bytes())
        # Correlate only columns on the affected output's ancestry. Similar names alone
        # are not proof of where ordering first diverged.
        risks = [item for item in result["diagnostics"].get("findings", []) if item["code"] == "order_sensitive_unique"]
        for row in report["sinks"]:
            diff = row["targets"]["o2"].get("diff") or {}
            if not risks or not diff:
                continue
            columns = {str(c["column"]).casefold() for sheet in diff.get("sheets", [diff])
                       for c in sheet.get("columns_with_diffs", [])}
            if not columns or row["node_id"] not in {node.node_id for node in workflow.nodes}:
                continue
            parents = _target_ancestor_node_ids(workflow, {row["node_id"]})
            for risk in risks:
                if risk["node_id"] in parents and risk["field"].casefold() in columns:
                    risk.setdefault("mismatched_sinks", []).append(row["node_id"])
        return result
    except Exception as error:
        return {"diagnostics": {"mode": "audit", "failure": {"type": type(error).__name__, "message": str(error)}}}


if __name__ == "__main__":
    from alteryx2python.diagnostics import redact_report_values

    case, semantics, as_of, output = sys.argv[1:]
    # The parent cleans up captured files even when the worker times out.
    tempfile.tempdir = str(Path(output).parent)
    try:
        result = _replay(Path(case), semantics, as_of, json.load(sys.stdin))
    except Exception as error:
        result = {"diagnostics": {"mode": "audit", "failure": {"type": type(error).__name__, "message": str(error)}}}
    write_json(Path(output), redact_report_values(result))
