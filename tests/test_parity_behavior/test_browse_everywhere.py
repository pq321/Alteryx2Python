import json
from decimal import Decimal
from datetime import datetime, time
import struct

import pytest

from alteryx2python.parity import browse_everywhere, browse_records
from alteryx2python.parity.browse_records import _read_amp, _read_classic
from alteryx2python.parity.capture_providers import BrowseEverywhereCapture
from alteryx2python.parity.runner import file_hash, prepare
from alteryx2python.parity.snapshot import compare_snapshots, encode_value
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


def test_browse_capture_checks_native_row_count_independently(tmp_path):
    response = tmp_path / "response.json"
    response.write_text(json.dumps([{
        "node_id": "1", "anchor": "Output", "status": "readable",
        "schema": [{"name": "value"}], "rows": [[1]], "stored_rows": 1, "total_rows": 2,
    }]), encoding="utf-8")
    capture = BrowseEverywhereCapture(response, (("1", "Output"),)).capture()
    assert capture.status == capture.anchors[0]["status"] == "incomplete"


def test_designer_receipt_binds_original_workflow_and_cache(tmp_path):
    workflow, _ = _workflow(tmp_path)
    cache = tmp_path / "browse.yxbe"
    cache.write_bytes(b"native cache")
    receipt = tmp_path / "designer.json"
    receipt.write_text(json.dumps([{
        "status": "outputs_ready", "designer_pid": 10, "workflow": str(workflow),
        "browse_cache": {
            "status": "designer_captured", "designer_pid": 10, "path": cache.name,
            "workflow_sha256": file_hash(workflow), "cache_sha256": file_hash(cache),
            "run_started_utc": "2026-12-01T01:00:00+00:00",
            "cache_created_utc": "2026-12-01T01:00:01+00:00",
        },
    }]), encoding="utf-8")
    browse_everywhere._verify_browse_receipt(receipt, workflow, cache, file_hash(workflow), file_hash(cache))
    cache.write_bytes(b"another cache")
    with pytest.raises(ValueError, match="cache, process, or time"):
        browse_everywhere._verify_browse_receipt(receipt, workflow, cache, file_hash(workflow), file_hash(cache))


def test_generated_debug_package_traces_unconnected_filter_outputs(tmp_path):
    workflow, filter_id = _workflow(tmp_path)
    ir = browse_everywhere.XmlWorkflowParser().parse(workflow)
    checkpoints = [{"node_id": str(filter_id), "anchor": anchor} for anchor in ("True", "False")]
    trace = browse_everywhere._capture_debug_package(workflow, ir, checkpoints)
    anchors = trace["nodes"][str(filter_id)]["outputs"]
    assert anchors["True"]["rows"] == [[{"kind": "string", "value": "keep"}]]
    assert anchors["False"]["rows"] == [[{"kind": "string", "value": "drop"}]]


@pytest.mark.parametrize("amp", [False, True])
def test_scalar_payload_keeps_binary_float_and_null(amp):
    value = 1.2345678901234567
    schema = [{"name": "value", "type": "Double", "size": "8", "scale": None}]
    if amp:
        payload = struct.pack("<IBdIB", 9, 12, value, 1, 0x4C)
        assert _read_amp(payload, schema, 2) == [[value], [None]]
    else:
        payload = struct.pack("<dBdB", value, 0, 0, 1)
        assert _read_classic(payload, schema, 2) == [[value], [None]]


def test_classic_scalar_cache_allows_reserved_empty_slots(tmp_path, monkeypatch):
    meta = '<RecordInfo><Field name="value" type="Double" size="8" /></RecordInfo>'.encode("utf-16-le")
    payload = meta + struct.pack("<dB", 3.25, 0)
    block = struct.pack("<QQQIQ", 1, len(payload), 1, 0, len(meta)) + payload
    cache = tmp_path / "engine.yxbe"
    cache.write_bytes(struct.pack("<QQQQQ", len(payload), 3, 0, 27, 0) + bytes(len(block)) + block + bytes(len(block)))
    monkeypatch.setattr(browse_records, "_anchor_hash_function", lambda *_: {"4Output": 27}.__getitem__)
    anchor = {
        "node_id": "4",
        "anchor": "Output",
        "stored_rows": 1,
        "total_rows": 1,
        "schema": [{"name": "value", "type": "Double"}],
    }
    assert list(browse_records.read_scalar_anchors(cache, tmp_path, [anchor])) == [(anchor, [[3.25]])]


def test_exact_values_preserve_float_difference_and_temporal_representation():
    fields = [
        {"name": "day", "type": "Date"},
        {"name": "clock", "type": "Time"},
        {"name": "stamp", "type": "DateTime"},
        {"name": "accounting", "type": "FixedDecimal"},
        {"name": "numeric", "type": "Double"},
    ]
    values = [datetime(1900, 1, 1), time(0), datetime(2100, 1, 1, 23, 59, 59),
              Decimal("-1234.125000000000"), 1.0]
    native = {"schema": fields, "columns": [field["name"] for field in fields],
              "rows": [[encode_value(value) for value in values]]}
    canonical = browse_everywhere._canonical_temporals(native)
    assert [cell["value"] for cell in canonical["rows"][0][:3]] == [
        "1900-01-01", "00:00:00", "2100-01-01 23:59:59",
    ]
    assert canonical["rows"][0][3] == native["rows"][0][3]
    actual = {**canonical, "rows": [[*canonical["rows"][0][:-1], encode_value(1 + 2**-52)]]}
    assert compare_snapshots(canonical, actual, profile="exact_values")["status"] == "mismatch"
    assert compare_snapshots(canonical, actual)["status"] == "match"
