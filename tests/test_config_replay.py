"""Regression cases for discovery-driven, synthetic Designer comparisons."""
import json
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pandas as pd
import pytest

from alteryx2python.cli import main
from alteryx2python.config_evidence import _probe_keys
from alteryx2python.parity.__main__ import main as parity
from alteryx2python.parity.config_replay import classify
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.formula import formula_tool
from alteryx2python.tools.join import join_records
from alteryx2python.tools.union import union_tool
from alteryx2python.workflow_generator import WorkflowBuilder


def test_replay_zip_uses_only_synthetic_literals_and_rechecks_context(tmp_path):
    builder = WorkflowBuilder()
    src = builder.add_text_input(["Hidden"], [["Sensitive"]])
    calc = builder.add_formula([("Out", "V_WString", "100", '"Confidential"')])
    builder.connect(src, calc)
    builder.connect(calc, builder.add_csv_output("private.csv"))
    wf = tmp_path / "example.yxmd"
    wf.write_text(builder.render())
    scan = tmp_path / "scan"
    assert main(["discover-configs", str(wf), "--output-dir", str(scan)]) == 0
    archive = tmp_path / "aggregate.zip"
    with ZipFile(archive, "w") as z:
        for name in ("configuration-patterns.json", "topology-patterns.json"):
            z.write(scan / "aggregate" / name, "aggregate/" + name)
        z.writestr("unrelated.yxmd", "ignored")
    run = tmp_path / "run"
    assert parity(["check-configs", "--profile", str(archive), "--work-dir", str(run), "--observed-context"]) == 0
    folder = run / "classic-data-001"
    source = folder / "probe.yxmd"
    cases = json.loads((folder / "cases.json").read_text())
    assert {c["tool"] for c in cases} == {"Formula", "TextInput"}
    assert all(c["status"] == "prepared" for c in cases)
    assert all(word not in source.read_text() for word in ("Sensitive", "Confidential", "Hidden", "private.csv"))
    assert not list(_probe_keys(source, cases, set()))
    matched = {sink for c in cases for sink in c["sinks"]}
    assert set(_probe_keys(source, cases, matched)) == {(c["id"], c["topology"]) for c in cases}
    root = ET.parse(source)
    root.find(".//Data/r/c").text = "modified"
    root.write(source)
    with pytest.raises(ValueError):
        list(_probe_keys(source, cases, matched))


def test_multibranch_probe_needs_every_sink_and_complete_capture():
    cases = [{"sinks": {"1": "True", "2": "False"}}]
    success = {"status": "success"}
    report = {"native_status": "success", "targets": {"o2": success}, "status": "match",
              "sinks": [{"node_id": "1", "targets": {"o2": {"status": "match"}}}]}
    classify(cases, report)
    assert cases[0]["status"] == "incomplete"
    report["sinks"].append({"node_id": "2", "targets": {"o2": {"status": "coarse_match"}}})
    report["status"] = "coarse_match"
    classify(cases, report)
    assert cases[0]["status"] == "coarse_match"
    classify(cases, {**report, "targets": {"o2": {**success, "unexpected_files": ["extra.csv"]}}})
    assert cases[0]["status"] == "incomplete"
    report["native_status"] = "partial"
    classify(cases, report)
    assert cases[0]["status"] == "incomplete"


@pytest.mark.parametrize("mode,columns", [("ByName", ["A", "B"]), ("ByPos", ["A"])])
def test_union_record_order_does_not_change_layout(mode, columns):
    inputs = {"Input": pd.DataFrame({"A": [1]}), "Input_2": pd.DataFrame({"B": [2]})}
    cfg = {"mode": mode, "output_order": ["#2", "#1"],
           "input_connection_names": {"Input": "#1", "Input_2": "#2"}}
    result = union_tool(inputs, cfg, WorkflowContext())["Output"]
    assert list(result) == columns
    assert result.iloc[0][columns[-1]] == 2


def test_formula_overwrite_respects_engine_and_source_width():
    data = pd.DataFrame({"Key": ["A"]})
    data.attrs["alteryx_schema"] = [{"name": "Key", "type": "V_String", "size": 1}]
    cfg = {"formula_fields": [{"field": "Key", "expression": '[Key]+"!"', "type": "V_WString", "size": 100}]}
    with pytest.warns(RuntimeWarning, match="truncated"):
        classic = formula_tool({"Input": data}, cfg, WorkflowContext())["Output"]
    amp = formula_tool({"Input": data}, cfg, WorkflowContext(runtime_config={"_amp_engine": True}))["Output"]
    assert classic.Key.tolist() == ["A"]
    assert amp.Key.tolist() == ["A!"]


def test_classic_join_sorts_unmatched_keys_and_amp_pairs_left_first():
    left = pd.DataFrame({"K": ["Z", "B", None, "B", "A"], "L": range(5)})
    right = pd.DataFrame({"K": ["D", "B", "C", "B"], "R": range(4)})
    args = (left, right, ["K"], ["K"], False)
    joined, l, r = join_records(*args)
    assert l.L.tolist() == [2, 4, 0] and r.R.tolist() == [2, 0]
    assert joined.Left_L.tolist() == [1, 3, 1, 3]
    assert join_records(*args, amp=True)[0].Left_L.tolist() == [1, 1, 3, 3]
