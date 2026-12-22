import io
import json
import os
from xml.etree import ElementTree as ET

import pytest

from alteryx2python.cli import main
from alteryx2python.workflow_generator import WorkflowBuilder


def test_demo_keeps_case_between_commands_and_requires_native_evidence(tmp_path, monkeypatch, capsys, demo_reports_dir):
    from pathlib import Path

    checkout = tmp_path / "OneDrive - Corp" / "checkout" if os.name == "nt" else tmp_path
    checkout.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(checkout)
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Name"], [["sample"]])
    builder.connect(source, builder.add_csv_output("result.csv"))
    workflow = tmp_path / "sample.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")

    assert main(["demo", "inspect", str(workflow)]) == 0
    summary = capsys.readouterr().out
    assert "Graph: 2 nodes, 1 connections" in summary
    assert "Phase 2 compile: compiled" in summary
    assert "demo convert" in summary and "demo designer" in summary

    assert main(["demo", "designer", "--prepare-only"]) == 0
    state = json.loads((demo_reports_dir / "demo/latest.json").read_text(encoding="utf-8"))
    case = Path(state["case"])
    assert case.is_relative_to(demo_reports_dir / "demo-inspect")
    if os.name == "nt":
        assert not (checkout / "reports").exists()
        monkeypatch.chdir(tmp_path)
    assert (case / "source-audit.json").is_file()
    assert (case / "audit.json").is_file()
    assert (case / "native/manifest.json").is_file()
    assert (case / "phase-two-candidate/pipeline.py").is_file()

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert main(["demo", "compare"]) == 2
    captured = capsys.readouterr()
    assert "Observed Designer outcome" not in captured.err
    assert "No Designer run evidence" in captured.out
    assert not (case / "native/manual-review.json").exists()
    assert not (case / "delivery").exists()


def test_demo_rolls_back_failed_case_refresh_and_archives_on_request(tmp_path, monkeypatch, demo_reports_dir, capsys):
    from pathlib import Path
    from stat import S_IREAD

    from alteryx2python.parity import presentation

    monkeypatch.chdir(tmp_path)
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Name"], [["sample"]])
    builder.connect(source, builder.add_csv_output("result.csv"))
    workflow = tmp_path / "sample.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    assert main(["demo", "inspect", str(workflow)]) == 0

    state_file = demo_reports_dir / "demo/latest.json"
    inspected = json.loads(state_file.read_text(encoding="utf-8"))
    snapshot = Path(inspected["inspection"]) / "case/inputs/121/snapshot.csv"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text("partially staged input", encoding="utf-8")
    snapshot.chmod(S_IREAD)
    prepare_migration = presentation.prepare_migration

    def fail_preparation(source, case, **kwargs):
        case.mkdir()
        (case / "partial.json").write_text("{}", encoding="utf-8")
        raise PermissionError("input could not be staged")

    launched = []

    def launch(case, *args):
        result = json.loads((case / "migration.json").read_text(encoding="utf-8"))
        launched.append(Path(result["native_workflow"]))
        return {"status": "outputs_ready"}

    monkeypatch.setattr(presentation, "launch_designer", launch)
    assert main(["demo", "designer", "--prepare-only"]) == 0
    prepared = json.loads(state_file.read_text(encoding="utf-8"))
    case = Path(prepared["case"])
    assert case == Path(inspected["inspection"]) / "case"
    assert not snapshot.exists()
    assert main(["demo", "designer", "--case", str(case)]) == 0

    monkeypatch.setattr(presentation, "prepare_migration", fail_preparation)
    assert main(["demo", "designer"]) == 2
    assert json.loads(state_file.read_text(encoding="utf-8")) == prepared
    assert launched[0].is_file()
    assert not (case / "partial.json").exists()
    assert json.loads((case.parent / "last-designer-failure.json").read_bytes())["previous_case_retained"]
    assert main(["demo", "compare"]) == 2
    assert "latest Designer preparation failed" in capsys.readouterr().out

    monkeypatch.setattr(presentation, "prepare_migration", prepare_migration)
    assert main(["demo", "designer"]) == 0
    assert json.loads(state_file.read_text(encoding="utf-8")) == prepared
    assert launched[0].name != launched[1].name
    assert not launched[0].exists()
    assert not (case.parent / "last-designer-failure.json").exists()
    assert launched[1].is_file()

    assert main(["demo", "designer", "--archive"]) == 0
    latest = json.loads(state_file.read_text(encoding="utf-8"))
    assert Path(latest["case"]).name.startswith("case-")
    assert len(launched) == 3
    assert launched[1].is_file() and launched[2].is_file()


def test_demo_rejects_changed_workflow_after_inspection(tmp_path, monkeypatch, capsys, demo_reports_dir):
    monkeypatch.chdir(tmp_path)
    builder = WorkflowBuilder()
    builder.add_text_input(["Name"], [["sample"]])
    workflow = tmp_path / "sample.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")

    assert main(["demo", "inspect", str(workflow)]) == 0
    workflow.write_text(builder.render() + "\n", encoding="utf-8")
    assert main(["demo", "designer", "--prepare-only"]) == 2
    assert "Workflow changed since inspection" in capsys.readouterr().out


@pytest.mark.skipif(os.name != "nt", reason="Windows preview associations")
def test_demo_deliver_opens_existing_code_at_saved_node_and_output(tmp_path, monkeypatch, capsys):
    from alteryx2python.parity import presentation

    case = tmp_path / "case"
    delivery = case / "delivery"
    output = delivery / "delivery-output" / "report.xlsx"
    output.parent.mkdir(parents=True)
    output.touch()
    script = delivery / "phase_two.py"
    script.touch()
    report = delivery / "acceptance.json"
    report.write_text('{"status":"match","standalone_execution":"match"}', encoding="utf-8")
    (delivery / "phase_two.manifest.json").write_text('{"nodes":[{"node_id":"138","line":42}]}', encoding="utf-8")
    (case / "presentation-result.json").write_text(json.dumps({"report": str(report), "node": "138"}), encoding="utf-8")
    opened = []
    monkeypatch.setattr(presentation.shutil, "which", lambda name: "code.exe" if name == "code.exe" else None)
    monkeypatch.setattr(presentation.subprocess, "Popen", opened.append)
    monkeypatch.setattr(presentation.os, "startfile", opened.append)

    assert main(["demo", "deliver", "--case", str(case)]) == 0
    assert opened == [["code.exe", "--goto", f"{script}:42"], str(output)]
    assert f"{script}:42 (node 138)" in capsys.readouterr().out


@pytest.mark.parametrize("native_probe_value", ["sample", "Different"])
def test_demo_compares_without_prompt_and_presents_both_outputs_on_mismatch(
    tmp_path, monkeypatch, capsys, native_probe_value,
):
    import pandas as pd

    from alteryx2python.parity import delivery, migration, presentation, runner
    from alteryx2python.parity.snapshot import frame_snapshot
    from alteryx2python.parity.migration import prepare_migration

    builder = WorkflowBuilder()
    source = builder.add_text_input(["Name"], [["sample"]])
    sink = builder.add_csv_output("result.csv")
    builder.connect(source, sink)
    workflow = tmp_path / "sample.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    launch = prepare_migration(workflow, case)
    manifest = runner.verify_manifest(case / "native")
    probe, = manifest["probes"]
    path = case / "native" / probe["file"]
    path.write_text(json.dumps(frame_snapshot(pd.DataFrame({"Name": [native_probe_value]}))), encoding="utf-8")
    monkeypatch.setattr(runner, "read_yxdb", lambda filename: json.loads(filename.read_text(encoding="utf-8")))
    original = case / "native" / manifest["sink_files"][str(sink)]
    original.write_bytes(b"Name\r\nDifferent\r\n")
    runner.write_json(case / "designer-run.json", [
        {"status": "outputs_ready", "workflow": launch["native_workflow"]},
    ])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    validations = []

    def verify(directory):
        validations.append(directory)
        return runner.verify_manifest(directory)

    for module in (presentation, migration, delivery):
        monkeypatch.setattr(module, "verify_manifest", verify)
    assert main(["demo", "compare", "--case", str(case)]) == 1
    assert validations == [case / "native"]
    acceptance = json.loads((case / "delivery/acceptance.json").read_text(encoding="utf-8"))
    assert acceptance["timings_seconds"].keys() >= {
        "amp_probe_export", "phase_one_capture", "native_collection", "checkpoint_comparison_and_reports",
        "phase_two_compile_run_and_checks", "step_three_total",
    }
    summary = capsys.readouterr().out
    assert len(summary.strip().splitlines()) == 3
    count = int(native_probe_value != "sample")
    assert f"{count} anchor mismatches, 0 incomplete anchors, 1 output differences." in summary
    report = case / "delivery/comparison-summary.md"
    assert f"Comparison report: {report}" in summary
    details = report.read_text(encoding="utf-8")
    header = details.split("## Nodes to review", 1)[0].strip().splitlines()
    assert header[:4] == [
        "# Step 3 comparison", "",
        "| Check | Status | Mismatches | Summary |",
        "| --- | --- | ---: | --- |",
    ]
    assert "| [Designer / Phase 1 (Final outputs)](native-vs-phase-one.json) | mismatch | 1 |" in details
    probe_expected = "mismatch | 1" if count else "match | 0"
    assert f"| [Designer / Phase 1 (Node probes)](native-vs-phase-one.json) | {probe_expected} |" in details
    assert "| [Phase 1 / Phase 2](phase-one-vs-phase-two.json) | match | 0 |" in details
    assert "[Designer run and skipped nodes](../native/designer-evidence.json)" in details
    assert "[Independent Phase 2 run](standalone.json)" in details
    phase_one = next((case / "delivery/phase-one-output").glob(f"python-sink-*-{sink}.csv"))
    row = next(line for line in details.splitlines() if f"| Alteryx Tool ID {sink} (DbFileOutput) |" in line)
    assert "| output file mismatch | result.csv (different) | — |" in row
    assert "Side-by-side comparison (HTML)" in details
    if not count:
        assert "| — | [Input context](tables/" in row
    assert f"| [result.csv](../native/{original.name}) | [result.csv](phase-one-output/{phase_one.name}) |" in row
    findings = json.loads((case / "delivery/native-vs-phase-one.json").read_text(encoding="utf-8"))
    if count:
        input_check = next(item for item in findings["comparisons"] if item["direction"] == "inputs")
        assert input_check["status"] == "mismatch"
        assert input_check["duplicates_upstream"] == {"node_id": str(source), "anchor": "Output"}
        assert f"| Alteryx Tool ID {source} (TextInput) | output mismatch |" in details
        assert "input mismatch" not in details
    assert findings["artifact_differences"] == [{
        "group": "sink_artifacts", "key": str(sink), "node_id": str(sink),
        "status": "different", "filename": "result.csv", "designer_file": original.name,
        "phase_one_file": phase_one.name,
    }]
    assert not (case / "native/manual-review.json").exists()
    assert main(["demo", "deliver", "--case", str(case), "--paths-only"]) == 1
    output = capsys.readouterr().out
    assert "Overall: mismatch" in output
    prepared = case / "delivery/side-by-side"
    assert (prepared / f"Alteryx/node-{sink}/Alteryx - result.csv").read_bytes() == original.read_bytes()
    python = prepared / f"Python/node-{sink}/Python - result.csv"
    assert python.read_bytes() == (case / "delivery/delivery-output/result.csv").read_bytes()


@pytest.mark.parametrize(("disabled", "emitted", "skip"), [
    (True, False, True), (False, False, False), (False, True, False), (True, True, False),
])
def test_container_entry_distinguishes_empty_capture_from_missing_capture(tmp_path, disabled, emitted, skip):
    from alteryx2python.parity.designer_evidence import _skips

    builder = WorkflowBuilder()
    source = str(builder.add_text_input(["Name"], [["sample"]]))
    target = str(builder.add_filter('[Name] = "eligible"'))
    builder.connect(source, target)
    root = ET.fromstring(builder.render())
    nodes = root.find("Nodes")
    first = nodes.find(f"Node[@ToolID='{target}']")
    nodes.remove(first)
    container = ET.SubElement(nodes, "Node", ToolID="100")
    ET.SubElement(container, "GuiSettings", Plugin="AlteryxGuiToolkit.ToolContainer.ToolContainer")
    config = ET.SubElement(ET.SubElement(container, "Properties"), "Configuration")
    ET.SubElement(config, "Disabled", value=str(disabled))
    ET.SubElement(container, "ChildNodes").append(first)
    workflow = tmp_path / "container.yxwz"
    ET.ElementTree(root).write(workflow, encoding="utf-8")
    manifest = {"source": str(workflow), "nodes": [{"node_id": source}, {"node_id": target}]}
    snapshots = {(source, "Output"): {"rows": [[{"kind": "string", "value": "sample"}]]}}
    if emitted:
        snapshots[target, "True"] = {"rows": []}
    skipped, containers = _skips(manifest, snapshots, {source: {"Output"}, target: {"True"}},
                                 {source, target} if emitted else {source}, "success")
    assert (target in skipped) == skip
    if containers:
        assert containers[0]["entry_nodes_with_input"] == [target]


def test_grouped_render_pair_uses_names_even_when_workbooks_differ(tmp_path):
    from openpyxl import Workbook
    from test_migration import dynamic_render_fixture

    from alteryx2python.parity.migration import prepare_migration
    from alteryx2python.parity.output_comparison import build_output_comparison
    from alteryx2python.parity.runner import write_json

    case = tmp_path / "case"
    prepare_migration(dynamic_render_fixture(tmp_path, missing=False), case)
    native = case / "native"
    delivery = case / "delivery"
    output = delivery / "delivery-output"
    output.mkdir(parents=True)
    pairs = {"report-first.xlsx": "Desk A.xlsx", "report-second.xlsx": "Desk B.xlsx"}
    for filename, basename in pairs.items():
        for target, cell in ((native / "render-6" / filename, filename), (output / basename, basename)):
            workbook = Workbook()
            workbook.active["A1"] = cell
            workbook.save(target)
    write_json(delivery / "phase-one-capture.json", {"render_output_names": pairs})

    observed = build_output_comparison(native, delivery)
    assert [row["name"] for row in observed] == list(pairs.values())
    for row, original in zip(observed, pairs):
        assert row["alteryx"].read_bytes() == (native / "render-6" / original).read_bytes()
        assert row["python"].read_bytes() == (output / row["name"]).read_bytes()


@pytest.mark.parametrize(("columns", "rows", "dimension"), [
    (["Qty", "Prod"], [[1, "00123"]] * 99 + [[2, "ABC"]], "columns"),
    (["Prod", "Qty"], [["00123", 1]], "row_count"),
    (["Prod", "Qty"], [[123, 1]] * 99 + [["ABC", 2]], "cell"),
])
def test_demo_compare_keeps_row_details_in_json(tmp_path, monkeypatch, capsys, columns, rows, dimension):
    import re

    import pandas as pd
    from alteryx2python.parity import runner
    from alteryx2python.parity.migration import prepare_migration
    from alteryx2python.parity.snapshot import frame_snapshot

    builder = WorkflowBuilder(next_tool_id=234)
    node = builder.add_text_input(["Prod", "Qty"], [["00123", 1]] * 99 + [["ABC", 2]])
    workflow = tmp_path / "sample.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    launch = prepare_migration(workflow, case)
    manifest = runner.verify_manifest(case / "native")
    probe, = manifest["probes"]
    runner.write_json(case / "native" / probe["file"], frame_snapshot(pd.DataFrame(rows, columns=columns, dtype=object)))
    monkeypatch.setattr(runner, "read_yxdb", lambda path: json.loads(path.read_text(encoding="utf-8")))
    runner.write_json(case / "designer-run.json", [
        {"status": "outputs_ready", "workflow": launch["native_workflow"]},
    ])

    assert main(["demo", "compare", str(node), "--anchor", "Output", "--case", str(case)]) == 1

    summary = capsys.readouterr().out
    assert len(summary.strip().splitlines()) == 3
    assert ("0 anchor mismatches" if dimension == "columns" else "1 anchor mismatches") in summary
    report = case / "delivery/comparison-summary.md"
    assert f"Comparison report: {report}" in summary
    details = report.read_text(encoding="utf-8")
    assert "| Alteryx Tool ID |" in details or dimension == "columns"
    node_lines = [line for line in details.splitlines() if f"Alteryx Tool ID {node} (TextInput)" in line]
    if dimension == "columns":
        assert not node_lines
        assert "Output / Output" not in details
    else:
        row, = node_lines
        assert row.startswith(f"| **Alteryx Tool ID {node} (TextInput)** | output mismatch |")
        view = re.search(r"\| \*\*Output / Output\*\* \| \[Output / Output\]\(tables/(node234-anchor1\.html)\)", row)
        assert view and (report.parent / "tables" / view[1]).is_file()
        assert f"Alteryx Tool ID {node} (TextInput)" in (report.parent / "tables" / view[1]).read_text(encoding="utf-8")
        assert f"[Output / Output](../native/{probe['file']})" in row
        assert probe["file"] == "node234-anchor1.yxdb"
        link = re.search(r"\[Output / Output\]\(phase-one-capture\.json#L(\d+)\)", row)
        assert link
        capture = (report.parent / "phase-one-capture.json").read_text(encoding="utf-8").splitlines()
        assert capture[int(link[1]) - 1] == '        "Output": {'
    assert all(value not in details for value in ("00123", "row 1"))
    if dimension == "cell":
        assert "Cols: Prod (int vs string)" in details
    elif dimension == "row_count":
        assert "Rows: 1 vs 100" in details
    assert "[Designer / Phase 1 (Final outputs)](native-vs-phase-one.json)" in details
    findings = json.loads((case / "delivery/native-vs-phase-one.json").read_text(encoding="utf-8"))
    comparison, = findings["comparisons"]
    if dimension == "columns":
        assert comparison["status"] == "match"
        assert comparison["order_differences"] == ["columns"]
    elif dimension == "row_count":
        assert (comparison["expected_row_count"], comparison["actual_row_count"]) == (1, 100)
    else:
        assert len(comparison["value_differences"]) == 20
        assert comparison["value_differences"][0] == {
            "row": 0, "column": "Prod", "expected": {"kind": "int", "value": "123"},
            "actual": {"kind": "string", "value": "00123"},
        }


def test_demo_coarse_matches_are_available_outside_unmatched_anchors(tmp_path, monkeypatch, capsys):
    from datetime import date

    import pandas as pd
    from alteryx2python.parity import runner
    from alteryx2python.parity.migration import prepare_migration
    from alteryx2python.parity.snapshot import frame_snapshot

    builder = WorkflowBuilder(next_tool_id=37)
    builder.add_text_input(["Dt"], [["2026-10-13"]])
    workflow = tmp_path / "sample.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    launch = prepare_migration(workflow, case)
    manifest = runner.verify_manifest(case / "native")
    probe, = manifest["probes"]
    frame = pd.DataFrame({"Dt": [date(2026, 10, 13)]}, dtype=object)
    frame.attrs["alteryx_schema"] = [{"name": "Dt", "type": "Date", "size": 10, "scale": None}]
    runner.write_json(case / "native" / probe["file"], frame_snapshot(frame))
    monkeypatch.setattr(runner, "read_yxdb", lambda path: json.loads(path.read_text(encoding="utf-8")))
    runner.write_json(case / "designer-run.json", [{"status": "outputs_ready", "workflow": launch["native_workflow"]}])

    assert main(["demo", "compare", "--case", str(case)]) == 1
    summary = capsys.readouterr().out
    assert "0 anchor mismatches" in summary and "1 coarse match." in summary
    report = case / "delivery" / "comparison-summary.md"
    details = report.read_text(encoding="utf-8")
    assert "| coarse_match | 0 |" in details
    assert "No node-level findings." in details
    assert "<details><summary>Coarse matches (1 anchor)</summary>" in details
    assert "| Alteryx Tool ID 37 (TextInput) | Output / Output | [Open](tables/node37-anchor1.html) |" in details
    assert (report.parent / "tables" / "node37-anchor1.html").is_file()


def test_workbook_detail_locates_first_different_cell(tmp_path):
    from openpyxl import Workbook
    from alteryx2python.parity.delivery import _workbook_detail

    paths = [tmp_path / name for name in ("designer.xlsx", "python.xlsx")]
    for path, quantity in zip(paths, [25, 27]):
        workbook = Workbook()
        workbook.active.title = "Compare_F"
        workbook.active["C2"] = quantity
        workbook.save(path)

    assert _workbook_detail(*paths) == {
        "dimension": "cell", "sheet": "Compare_F", "cell": "C2",
        "expected": {"type": "n", "value": "25"}, "actual": {"type": "n", "value": "27"},
    }


@pytest.mark.parametrize("false_probe_present", [True, False])
def test_demo_lists_only_unmatched_output_anchors(tmp_path, monkeypatch, capsys, false_probe_present):
    import pandas as pd

    from alteryx2python.parity import runner
    from alteryx2python.parity.migration import prepare_migration
    from alteryx2python.parity.snapshot import frame_snapshot

    builder = WorkflowBuilder()
    source = builder.add_text_input(["Name"], [["keep"], ["drop"]])
    node = builder.add_filter('[Name] = "keep"')
    builder.connect(source, node)
    workflow = tmp_path / "branch.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    launch = prepare_migration(workflow, case)
    manifest = runner.verify_manifest(case / "native")
    captures = {"Output": ["keep", "drop"], "True": ["different"], "False": ["drop"]}
    assert {probe["anchor"] for probe in manifest["probes"] if probe["node_id"] == str(node)} == {"True", "False"}
    for probe in manifest["probes"]:
        anchor = probe["anchor"]
        if false_probe_present or anchor != "False":
            runner.write_json(case / "native" / probe["file"], frame_snapshot(pd.DataFrame({"Name": captures[anchor]})))
    monkeypatch.setattr(runner, "read_yxdb", lambda path: json.loads(path.read_text(encoding="utf-8")))
    runner.write_json(case / "designer-run.json", [{"status": "outputs_ready", "workflow": launch["native_workflow"]}])

    assert main(["demo", "compare", "--case", str(case)]) == 1
    lines = (case / "delivery/comparison-summary.md").read_text(encoding="utf-8").splitlines()
    row, = [line for line in lines if f"| Alteryx Tool ID {node} (Filter) |" in line]
    assert f"| Output / True | [Output / True](tables/node{node}-anchor2.html)" in row
    assert "Output / False" not in row
    assert "incomplete evidence" not in row
    summary_text = "\n".join(lines)
    assert ("Intermediate probe evidence incomplete:" in summary_text) == (not false_probe_present)
    parity = json.loads((case / "delivery/native-vs-phase-one.json").read_text(encoding="utf-8"))
    sibling, = [item for item in parity["comparisons"] if item["node_id"] == str(node)
                and item["direction"] == "outputs" and item["anchor"] == "False"]
    expected = "match" if false_probe_present else "incomplete"
    assert sibling["status"] == expected
    assert "1 anchor mismatches" in capsys.readouterr().out


def test_comparison_report_links_encode_paths_and_omit_missing_side(tmp_path):
    from alteryx2python.parity.presentation import _comparison_links

    native = tmp_path / "native"
    delivery = tmp_path / "delivery"
    output = delivery / "phase-one-output/render"
    native.mkdir()
    output.mkdir(parents=True)
    name = "Quarter #1 [Asia] | Results.xlsx"
    (output / "Quarter #1 [Asia].xlsx").touch()

    designer, python = _comparison_links(native, delivery, [], [{
        "node_id": "82", "filename": name, "designer_file": "missing.xlsx",
        "phase_one_file": "render/Quarter #1 [Asia].xlsx",
    }])

    assert designer == {}
    assert python["82"] == [
        r"[Quarter #1 \[Asia\] \| Results.xlsx](phase-one-output/render/Quarter%20%231%20%5BAsia%5D.xlsx)",
    ]


def test_summary_counts_distinct_failures_and_marks_missing_evidence():
    from alteryx2python.parity.presentation import _mismatch_total

    assert _mismatch_total("mismatch", [{"node_id": "9"}], [{"node_id": "9", "filename": "out.csv"}]) == 1
    assert _mismatch_total("mismatch", [], [{"filename": "a.csv"}, {"filename": "b.csv"}]) == 2
    assert _mismatch_total("mismatch", []) == 1
    assert _mismatch_total("incomplete", []) == "—"
    assert _mismatch_total("match", []) == 0


def test_designer_workbook_reports_binary_roundoff_and_preserves_material_differences(tmp_path):
    from openpyxl import Workbook

    from alteryx2python.parity.delivery import _describe_native_artifacts

    native = tmp_path / "native"
    python = tmp_path / "python"
    native.mkdir()
    python.mkdir()
    expected, actual = native / "result.xlsx", python / "python-sink-source-82.xlsx"

    def write_workbook(path, amount, text):
        book = Workbook()
        book.active.title = "Compare_F-02"
        book.active["G35"] = amount
        book.active["G36"] = text
        book.save(path)

    write_workbook(expected, 623700000, "original")
    write_workbook(actual, 623699999.9999999, "original")
    findings = [{"group": "sink_artifacts", "key": "82", "status": "different"}]
    manifest = {"sink_files": {"82": "result.xlsx"}}
    _describe_native_artifacts(findings, manifest, native, python, {}, {"82": "result.xlsx"})
    assert findings[0]["status"] == "coarse_match"
    assert findings[0]["detail"]["cell"] == "G35"
    assert findings[0]["detail"]["actual"]["value"] == "623699999.9999999"

    write_workbook(actual, 623699999.9999999, "changed")
    findings = [{"group": "sink_artifacts", "key": "82", "status": "different"}]
    _describe_native_artifacts(findings, manifest, native, python, {}, {"82": "result.xlsx"})
    assert findings[0]["status"] == "different"
    assert findings[0]["detail"]["cell"] == "G36"
    assert findings[0]["first_exact_difference"]["cell"] == "G35"


def test_compare_reports_designer_open_blocker_and_can_recheck_same_case(tmp_path, capsys):
    from alteryx2python.parity.migration import prepare_migration
    from alteryx2python.parity.runner import write_json

    builder = WorkflowBuilder()
    source = builder.add_text_input(["Name"], [["sample"]])
    builder.connect(source, builder.add_csv_output("result.csv"))
    workflow = tmp_path / "sample.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    launch = prepare_migration(workflow, case)
    receipt = case / "designer-run.json"
    write_json(receipt, [{
        "status": "blocked", "workflow": launch["native_workflow"],
        "stage": "select and load sample.yxmd in Designer", "detail": "Designer modal dialog",
    }])
    command = ["demo", "compare", "--case", str(case)]
    assert main(command) == 1
    display = capsys.readouterr().out
    assert "Designer / Phase 1: blocked" in display
    assert "Designer blocked: Designer modal dialog" in display
    result = json.loads((case / "delivery/acceptance.json").read_text())
    assert result["status"] == "blocked"
    assert result["phase_one_vs_phase_two"] == "match"
    assert result["designer_blocker"]["detail"] == "Designer modal dialog"
    evidence = json.loads((case / "delivery/native-vs-phase-one.json").read_text())
    assert not evidence["artifact_differences"]
    assert evidence["incomplete_evidence"]

    write_json(receipt, [{"status": "outputs_ready", "workflow": launch["native_workflow"]}])
    assert main(command) == 1
    assert not (case / "delivery-2").exists()
    result = json.loads((case / "delivery/acceptance.json").read_text())
    assert result["native_vs_phase_one"] != "blocked"
    assert result["phase_one_vs_phase_two"] == "match"

    assert main([*command, "--archive"]) == 1
    archived = json.loads((case / "delivery-2/acceptance.json").read_text())
    assert archived["phase_one_vs_phase_two"] == "match"


def test_cli_reports_checkout_conflict_without_editing_source(monkeypatch, capsys):
    from alteryx2python import cli

    def parser_with_conflict(*, include_demo):
        assert include_demo
        compile("<<<<<<< Updated upstream", "package_compiler.py", "exec")

    monkeypatch.setattr(cli, "_build_parser", parser_with_conflict)
    assert cli.main(["demo", "inspect"]) == 2
    assert "Unresolved Git conflict in package_compiler.py:1" in capsys.readouterr().err


def test_demo_includes_python_tools_by_default(tmp_path, capsys, demo_reports_dir, monkeypatch):
    from alteryx2python.parity import presentation

    builder = WorkflowBuilder()
    sources = [builder.add_text_input(["value"], [[str(i)]]) for i in (1, 2)]
    script = """from ayx import Package, Alteryx
raise AssertionError('inspect and preparation must never execute the script')
in1 = Alteryx.read("#1")
in2 = Alteryx.read("#2")
Alteryx.write(in1 + in2, 1)
"""
    tool = builder._node("JupyterCode", f"<productionModeScript><![CDATA[{script}]]></productionModeScript>", (0, 0))
    for source in sources:
        builder.connect(source, tool)
    builder.connect(tool, builder.add_csv_output("result.csv"))
    path = tmp_path / "two-inputs.yxmd"
    xml = builder.render()
    path.write_text(xml, encoding="utf-8")
    assert main(["demo", "inspect", str(path)]) == 0
    assert "demo designer" in capsys.readouterr().out
    assert main(["demo", "designer", "--prepare-only"]) == 0
    assert "PREPARED" in capsys.readouterr().out

    def launch(case, *args, **kwargs):
        migration = json.loads((case / "migration.json").read_text(encoding="utf-8"))
        staged = ET.parse(migration["native_workflow"])
        assert staged.findtext(".//productionModeScript").strip() == script.strip()
        return {"status": "outputs_ready"}

    monkeypatch.setattr(presentation, "launch_designer", launch)
    assert main(["demo", "designer"]) == 0
    assert "[2/4 DESIGNER] OK" in capsys.readouterr().out

    path.write_text(xml.replace('read("#2")', 'read("#2", mode="test")'), encoding="utf-8")
    assert main(["demo", "inspect", str(path)]) == 2
    summary = capsys.readouterr().out
    assert f"Tool {tool}, line 4" in summary and "mode" in summary


def test_convert_offline_then_run_with_relocated_input_and_draft(tmp_path, capsys, demo_reports_dir):
    from email import policy
    from email.parser import BytesParser
    import subprocess
    import sys
    import tomllib

    from openpyxl import Workbook

    builder = WorkflowBuilder()
    data = builder._node("DbFileInput", r'<File FileFormat="25">Q:\offline\config.xlsx|||`Sheet1$`</File>', (0, 0))
    email = builder._node("Email", """<From>from@example.test</From><To>recipient</To>
        <ToIsField value="True"/><Subject>Offline</Subject><Body>Body</Body>
        <SMTPAuth value="True"/><Password>do-not-copy</Password>""", (100, 0))
    builder.connect(data, email)
    builder.connect(data, builder.add_csv_output("result.csv"))
    source = tmp_path / "Mail.yxmd"
    source.write_text(builder.render(), encoding="utf-8")

    assert main(["demo", "convert", str(source), "--output-dir", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert "[CONVERT] SUCCESS" in output and "SMTP is off" in output
    package = tmp_path / "Mail"
    config = package / "config.toml"
    text = config.read_text(encoding="utf-8")
    spec = tomllib.loads(text)
    assert "do-not-copy" not in text
    assert spec["outputs"]["email"]["mode"] == "draft"
    assert json.loads((package / "reports/conversion.json").read_bytes())["native_equivalence"] == "unverified"
    old = next(iter(spec["inputs"].values()))["path"]
    config.write_text(text.replace(json.dumps(old), '"local.xlsx"'), encoding="utf-8")
    book = Workbook()
    book.active.title = "Sheet1"
    book.active.append(["recipient"])
    book.active.append(["to@example.test"])
    book.save(package / "local.xlsx")
    subprocess.run([sys.executable, "-I", str(package / "cli.py")], check=True, cwd=tmp_path)
    assert "to@example.test" in (package / "output/result.csv").read_text()
    draft = next((package / "output").glob("*.eml"))
    msg = BytesParser(policy=policy.default).parsebytes(draft.read_bytes())
    assert msg["X-Unsent"] == "1" and msg["To"] == "to@example.test"
    assert main(["convert", str(source), "--output-dir", str(tmp_path)]) == 0
    assert '"local.xlsx"' in config.read_text()


def test_convert_after_inspect_and_reuse_only_matching_snapshots(tmp_path, capsys, demo_reports_dir, monkeypatch):
    from pathlib import Path
    import tomllib
    monkeypatch.chdir(tmp_path)
    builder = WorkflowBuilder()
    data = builder._node("DbFileInput", '<File FileFormat="0">data.csv</File>', (0, 0))
    builder.connect(data, builder.add_csv_output("result.csv"))
    source = tmp_path / "Snapshot.yxmd"
    source.write_text(builder.render(), encoding="utf-8")
    (tmp_path / "data.csv").write_text("X\n42\n", encoding="utf-8")
    assert main(["demo", "inspect", str(source)]) == 0
    assert main(["demo", "designer", "--prepare-only"]) == 0
    case = Path(json.loads((demo_reports_dir / "demo/latest.json").read_bytes())["case"])
    (tmp_path / "data.csv").unlink()
    args = ["demo", "convert", "--output-dir", str(tmp_path), "--case", str(case)]
    assert main(args) == 0
    cfg = tomllib.loads((tmp_path / "Snapshot/config.toml").read_text(encoding="utf-8"))
    snapshot = Path(next(iter(cfg["inputs"].values()))["path"])
    assert snapshot.is_relative_to(case) and snapshot.is_file()
    snapshot.write_text("X\nchanged\n", encoding="utf-8")
    assert main(args) == 2
    assert "snapshot changed" in capsys.readouterr().out


def test_unverified_output_setting_warns_without_blocking_export(tmp_path, capsys, demo_reports_dir):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Name"], [["sample"]])
    output = builder.add_csv_output("sample.csv")
    builder.connect(source, output)
    workflow = tmp_path / "Options.yxmd"
    workflow.write_text(builder.render().replace(
        "</FormatSpecificOptions>", "<FutureOption>private-value</FutureOption></FormatSpecificOptions>"
    ), encoding="utf-8")
    assert main(["demo", "inspect", str(workflow)]) == 0
    assert "FutureOption" in capsys.readouterr().out
    assert main(["demo", "convert", str(workflow), "--output-dir", str(tmp_path)]) == 0
    display = capsys.readouterr().out
    assert f"Output Data {output}" in display and "FutureOption" in display and "private-value" not in display
    report = json.loads((tmp_path / "Options/reports/conversion.json").read_bytes())
    assert "FutureOption" in report["output_configuration_warnings"][0]
