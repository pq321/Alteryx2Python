import json

from alteryx2python.parity import browse_everywhere
from alteryx2python.parity.runner import prepare
from alteryx2python.workflow_generator import WorkflowBuilder


def _workflow(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["value"], [["keep"], ["drop"]])
    filter_id = builder.add_filter('[value] = "keep"')
    builder.connect(source, filter_id)
    path = tmp_path / "sample.yxmd"
    path.write_text(builder.render(), encoding="utf-8")
    return path, filter_id


def test_targeted_capture_keeps_stable_anchor_number(tmp_path):
    workflow, filter_id = _workflow(tmp_path)
    result = prepare(workflow, tmp_path / "native", capture_reference=False,
                     include_probes=False, probe_targets=(f"{filter_id}:True",))
    assert result["probe_mode"] == "targeted"
    probe, = result["probes"]
    assert (probe["node_id"], probe["anchor"], probe["anchor_number"]) == (str(filter_id), "True", 2)


def test_missing_browse_cache_marks_every_requested_anchor_incomplete(tmp_path):
    workflow, filter_id = _workflow(tmp_path)
    output = tmp_path / "result.json"
    anchors = [f"{filter_id}:True", f"{filter_id}:False"]
    result = browse_everywhere.compare_browse(workflow, tmp_path / "missing.yxbe", tmp_path, anchors, output)
    assert result["status"] == "incomplete"
    assert result["cache_sha256"] is None
    assert [item["status"] for item in result["anchors"]] == ["incomplete", "incomplete"]
    assert json.loads(output.read_text(encoding="utf-8")) == result


def test_partial_reader_response_cannot_match(tmp_path, monkeypatch):
    from pathlib import Path
    from subprocess import CompletedProcess

    workflow, filter_id = _workflow(tmp_path)
    cache = tmp_path / "sample.yxbe"
    cache.write_bytes(b"mock cache")

    def partial_result(args, **kwargs):
        Path(args[-1]).write_text(json.dumps([
            {"node_id": str(filter_id), "anchor": "True", "status": "readable", "rows": [], "schema": []},
        ]), encoding="utf-8")
        return CompletedProcess(args, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(browse_everywhere.shutil, "which", lambda name: "mock-powershell")
    monkeypatch.setattr(browse_everywhere.subprocess, "run", partial_result)
    result = browse_everywhere.compare_browse(workflow, cache, tmp_path,
                                               [f"{filter_id}:True", f"{filter_id}:False"], tmp_path / "result.json")
    assert result["status"] == "incomplete"
    assert len(result["anchors"]) == 2
