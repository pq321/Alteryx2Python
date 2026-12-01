"""Tests for Phase 1->Phase 2 runtime facts, Union/io_utils cleanup, fast/skip-AMP modes,
1e-6 workbook roundoff tolerance, and strictly redacted outbound-safe diagnostic briefs."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pandas as pd
import pytest

from alteryx2python.cli import main
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parity import presentation
from alteryx2python.parity.amp_export import AMP_HEADER, native_probe_path
from alteryx2python.parity.delivery import _describe_native_artifacts
from alteryx2python.parity.diagnostic_brief import build_diagnostic_brief
from alteryx2python.parity.migration import prepare_migration
from alteryx2python.parity.runner import capture_python, verify_manifest, write_json
from alteryx2python.parity.runtime_facts import extract_runtime_facts
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


def _run_package(pkg_dir: Path, input_dir: Path, output_dir: Path) -> subprocess.CompletedProcess:
    output_dir.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-X",
            "utf8",
            str(pkg_dir),
            "--input-dir",
            str(input_dir),
            "--output-dir",
            str(output_dir),
        ],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )


def test_phase2_union_numeric_and_text_promotion_sorts_without_type_error(tmp_path):
    """Reproduces the real Union(int + string) -> Sort crash and verifies Phase 2 matches Phase 1."""
    builder = WorkflowBuilder()
    left = builder.add_text_input(["Prod", "Qty"], [["101", "5"], ["102", "8"]])
    right = builder.add_text_input(["Prod", "Qty"], [["FALLBACK", "1"]])
    union_id = builder._node(
        "Union",
        "<ByName_ErrorMode>Warning</ByName_ErrorMode>"
        "<ByName_OutputMode>All</ByName_OutputMode>"
        "<Mode>ByName</Mode>"
        "<SetOutputOrder value=\"False\" />",
        (300, 100),
    )
    sort_id = builder.add_sort([("Prod", "Ascending")])
    sink_id = builder.add_csv_output("sorted_union.csv")
    builder.connect(left, union_id, "Output", "#1")
    builder.connect(right, union_id, "Output", "#2")
    builder.connect(union_id, sort_id)
    builder.connect(sort_id, sink_id)

    wf_path = tmp_path / "union_sort.yxmd"
    wf_path.write_text(builder.render(), encoding="utf-8")
    workflow = XmlWorkflowParser().parse(wf_path)

    p1_out = tmp_path / "p1_out"
    capture = capture_python(wf_path, workflow=workflow, output_directory=p1_out)
    assert capture["status"] == "success"
    facts = extract_runtime_facts(workflow, capture)
    assert str(union_id) in facts["union_mixed_columns"]
    assert str(union_id) not in facts["union_homogeneous_nodes"]

    # Both with and without runtime facts, Phase 2 must promote mixed columns safely.
    for tag, rf in (("no_facts", None), ("with_facts", facts)):
        pkg_dir = tmp_path / f"pkg_{tag}"
        artifact = ModularPackageGenerator().generate(workflow, runtime_facts=rf)
        artifact.write(pkg_dir)
        pipeline_src = (pkg_dir / "pipeline.py").read_text(encoding="utf-8")
        assert "stack_union_rows" in pipeline_src
        p2_out = tmp_path / f"p2_out_{tag}"
        proc = _run_package(pkg_dir, tmp_path, p2_out)
        assert proc.returncode == 0, proc.stderr
        p1_csv = next(p1_out.glob(f"python-sink-*-{sink_id}.csv")).read_bytes()
        p2_csv = (p2_out / "sorted_union.csv").read_bytes()
        assert p2_csv == p1_csv


def test_phase2_runtime_facts_optimizes_homogeneous_union_and_folds_param_table(tmp_path):
    """Phase 1 runtime facts unlock homogeneous pd.concat and 1-row AppendFields folding on DbFileInput."""
    data_csv = tmp_path / "trades.csv"
    data_csv.write_text("TradeId,Amount\nT1,100\nT2,250\n", encoding="utf-8")

    def _add_csv_input(path: Path, pos: tuple[int, int]) -> int:
        return builder._node(
            "DbFileInput",
            f'<File RecordLimit="" SearchSubDirs="False" FileFormat="0" OutputFileName="">{path.name}</File>'
            "<FormatSpecificOptions>"
            "<HeaderRow>True</HeaderRow><Delimeter>,</Delimeter><CodePage>65001</CodePage>"
            "</FormatSpecificOptions>",
            pos,
        )

    builder = WorkflowBuilder()
    src_a = _add_csv_input(data_csv, (50, 100))
    src_b = _add_csv_input(data_csv, (50, 220))
    union_id = builder._node(
        "Union",
        "<ByName_ErrorMode>Warning</ByName_ErrorMode>"
        "<ByName_OutputMode>All</ByName_OutputMode>"
        "<Mode>ByName</Mode>"
        "<SetOutputOrder value=\"False\" />",
        (250, 100),
    )
    params = builder.add_text_input(["DeskCode"], [["EQ_LDN"]])
    append_id = builder._node(
        "AppendFields",
        "<CartesianMode>Error</CartesianMode>"
        "<SelectConfiguration><Configuration outputConnection=\"Output\">"
        "<OrderChanged value=\"False\" /><CommaDecimal value=\"False\" />"
        "<SelectFields><SelectField field=\"*Unknown\" selected=\"True\" /></SelectFields>"
        "</Configuration></SelectConfiguration>",
        (400, 100),
    )
    sink_id = builder.add_csv_output("final.csv")
    builder.connect(src_a, union_id, "Output", "#1")
    builder.connect(src_b, union_id, "Output", "#2")
    builder.connect(union_id, append_id, "Output", "Targets")
    builder.connect(params, append_id, "Output", "Source")
    builder.connect(append_id, sink_id)

    wf_path = tmp_path / "param_union.yxmd"
    wf_path.write_text(builder.render(), encoding="utf-8")
    workflow = XmlWorkflowParser().parse(wf_path)

    p1_out = tmp_path / "p1_out"
    capture = capture_python(wf_path, workflow=workflow, output_directory=p1_out)
    assert capture["status"] == "success"
    facts = extract_runtime_facts(workflow, capture)
    assert str(union_id) in facts["union_homogeneous_nodes"]
    assert str(params) in facts["single_row_nodes"]
    assert facts["node_output_columns"][str(union_id)]["Output"] == ["TradeId", "Amount"]

    pkg_dir = tmp_path / "pkg"
    artifact = ModularPackageGenerator().generate(workflow, runtime_facts=facts)
    artifact.write(pkg_dir)
    assert artifact.manifest["runtime_facts_used"] is True
    pipeline_src = (pkg_dir / "pipeline.py").read_text(encoding="utf-8")
    # Homogeneous Union uses clean pd.concat instead of stack_union_rows.
    assert "pd.concat" in pipeline_src
    assert "stack_union_rows" not in pipeline_src
    # 1-row parameter table was folded into direct column assignment.
    assert "append_fields_tables" not in pipeline_src
    # CSV-only workflow omits YXDB and Excel readers/writers in io_utils.py.
    io_src = (pkg_dir / "io_utils.py").read_text(encoding="utf-8")
    assert "read_yxdb_frame" not in io_src
    assert "write_xlsx" not in io_src

    p2_out = tmp_path / "p2_out"
    proc = _run_package(pkg_dir, tmp_path, p2_out)
    assert proc.returncode == 0, proc.stderr
    p1_csv = next(p1_out.glob(f"python-sink-*-{sink_id}.csv")).read_bytes()
    assert (p2_out / "final.csv").read_bytes() == p1_csv


def test_phase2_io_utils_includes_only_required_format_helpers(tmp_path):
    """io_utils.py should never bundle YXDB readers unless the workflow actually reads YXDB."""
    builder = WorkflowBuilder()
    src = builder.add_text_input(["A"], [["1"]])
    sink = builder._node(
        "DbFileOutput",
        '<File FileFormat="25" MaxRecords="">out.xlsx|||Sheet1</File>'
        "<FormatSpecificOptions><OutputOption>Overwrite</OutputOption></FormatSpecificOptions>"
        '<MultiFile value="False" />',
        (250, 100),
    )
    builder.connect(src, sink)
    wf_path = tmp_path / "xlsx_only.yxmd"
    wf_path.write_text(builder.render(), encoding="utf-8")
    workflow = XmlWorkflowParser().parse(wf_path)
    artifact = ModularPackageGenerator().generate(workflow)
    io_src = artifact.files["io_utils.py"]
    assert "write_xlsx" in io_src
    assert "read_yxdb_frame" not in io_src
    assert "read_delimited_file" not in io_src


def test_workbook_1e6_roundoff_classified_as_coarse_match_with_summary(tmp_path):
    """Numeric diffs <= 1e-6 classify as coarse_match with cell count & max_abs_diff; larger diffs stay different."""
    from openpyxl import Workbook

    native = tmp_path / "native"
    python = tmp_path / "python"
    native.mkdir()
    python.mkdir()
    expected = native / "recon.xlsx"
    actual = python / "python-sink-source-10.xlsx"

    def _write_multi_sheet(path: Path, delta: float):
        wb = Workbook()
        for idx, name in enumerate(("SheetA", "SheetB", "SheetC", "SheetD")):
            ws = wb.active if idx == 0 else wb.create_sheet(name)
            ws.title = name
            ws["A1"] = "Label"
            ws["B1"] = 100.0 + idx + delta
            ws["C1"] = "Stable"
        wb.save(path)

    _write_multi_sheet(expected, 0.0)
    _write_multi_sheet(actual, 0.000001)  # exact 1e-6 diff across 4 sheets
    findings = [{"group": "sink_artifacts", "key": "10", "status": "different"}]
    manifest = {"sink_files": {"10": "recon.xlsx"}}
    _describe_native_artifacts(findings, manifest, native, python, {}, {"10": "recon.xlsx"})
    assert findings[0]["status"] == "coarse_match"
    assert findings[0]["reason"] == "excel_numeric_roundoff"
    assert findings[0]["roundoff_cells"] == 4
    assert findings[0]["max_abs_diff"] == pytest.approx(1e-6, rel=1e-3)

    # Material difference (0.001 > 1e-6) remains different.
    _write_multi_sheet(actual, 0.001)
    findings_mat = [{"group": "sink_artifacts", "key": "10", "status": "different"}]
    _describe_native_artifacts(findings_mat, manifest, native, python, {}, {"10": "recon.xlsx"})
    assert findings_mat[0]["status"] == "different"


@pytest.mark.parametrize("location", ["default", "local", "unc"])
def test_fast_mode_skips_probes_and_verifies_final_outputs_cleanly(
    tmp_path, monkeypatch, capsys, demo_reports_dir, location,
):
    """`demo designer --fast` prepares zero intermediate probes and compares final outputs cleanly."""
    monkeypatch.chdir(tmp_path)
    builder = WorkflowBuilder()
    src = builder.add_text_input(["Name", "Val"], [["alpha", "10"], ["beta", "20"]])
    sink = builder.add_csv_output("fast_out.csv")
    builder.connect(src, sink)
    workflow = tmp_path / "fast.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")

    inspect = ["demo", "inspect", str(workflow)]
    expected_parent = demo_reports_dir / "demo-inspect"
    if location == "local":
        inspect.extend(["--output-dir", "Migration Cases"])
        expected_parent = tmp_path / "Migration Cases"
    elif location == "unc":
        if os.name != "nt" or not tmp_path.drive.endswith(":"):
            pytest.skip("requires Windows loopback SMB")
        share = Path(f"//localhost/{tmp_path.drive[0]}$/", *tmp_path.parts[1:])
        if not share.is_dir():
            pytest.skip("Windows loopback SMB share is unavailable")
        expected_parent = share / "Migration Cases"
        inspect.extend(["--output-dir", str(expected_parent)])
    assert main(inspect) == 0
    capsys.readouterr()
    assert main(["demo", "designer", "--prepare-only", "--fast"]) == 0
    capsys.readouterr()

    state = json.loads((demo_reports_dir / "demo/latest.json").read_text(encoding="utf-8"))
    case = Path(state["case"])
    assert case.parent.parent == expected_parent.resolve()
    manifest = verify_manifest(case / "native")
    assert manifest["probe_mode"] == "outputs_only"
    assert manifest["probes"] == []

    # Simulate Designer writing the exact final CSV sink (and zero probes).
    native_sink = case / "native" / manifest["sink_files"][str(sink)]
    native_sink.write_bytes(b"Name,Val\r\nalpha,10\r\nbeta,20\r\n")
    write_json(case / "designer-run.json", [
        {"status": "outputs_ready", "workflow": str(case / "native" / manifest["instrumented_file"])},
    ])

    assert main(["demo", "compare"]) == 0
    summary = capsys.readouterr().out
    assert len(summary.strip().splitlines()) == 3
    acceptance = json.loads((case / "delivery/acceptance.json").read_text(encoding="utf-8"))
    assert acceptance["status"] == "match"
    assert acceptance["native_vs_phase_one"] == "match"
    assert acceptance["phase_one_vs_phase_two"] == "match"
    assert acceptance["standalone_execution"] == "match"
    assert (case / "delivery/observed-facts.json").is_file()
    brief = (case / "delivery/diagnostic-brief.md").read_text(encoding="utf-8")
    assert "`verified_match`" in brief
    assert main(["demo", "deliver", "--paths-only"]) == 0
    assert (case / "delivery/side-by-side").is_dir()


def test_skip_amp_probes_and_amp_batch_preserves_valid_files_on_not_idle(tmp_path, monkeypatch, capsys):
    """--skip-amp-probes verifies final outputs without AMP export; AMP export keeps valid classic batches."""
    builder = WorkflowBuilder()
    src = builder.add_text_input(["Item"], [["ok"]])
    sink = builder.add_csv_output("out.csv")
    builder.connect(src, sink)
    workflow = tmp_path / "amp_case.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")

    case = tmp_path / "case"
    launch = prepare_migration(workflow, case)
    manifest = verify_manifest(case / "native")
    probe, = manifest["probes"]
    (case / "native" / probe["file"]).write_bytes(AMP_HEADER + b"unexported-amp")
    (case / "native" / manifest["sink_files"][str(sink)]).write_bytes(b"Item\r\nok\r\n")
    write_json(case / "designer-run.json", [
        {"status": "outputs_ready", "workflow": launch["native_workflow"]},
    ])

    # Part A: --skip-amp-probes never invokes Designer AMP export and still matches final output.
    def _must_not_launch(*args, **kwargs):
        raise AssertionError("Designer AMP export should be skipped under --skip-amp-probes")

    monkeypatch.setattr(presentation, "launch_designer_plan", _must_not_launch)
    assert main(["demo", "compare", "--case", str(case), "--skip-amp-probes"]) == 0
    capsys.readouterr()
    acceptance = json.loads((case / "delivery/acceptance.json").read_text(encoding="utf-8"))
    assert acceptance["status"] == "match"
    md = (case / "delivery/comparison-summary.md").read_text(encoding="utf-8")
    assert "Skipped 1 AMP intermediate probes (--skip-amp-probes)" in md

    # Part B: _export_amp_probes registers completed valid classic files even if status == blocked/designer_not_idle.
    unsupported_amp = bytearray((Path(__file__).parents[1] / "test_yxdb_amp/fixtures/amp_out.yxdb").read_bytes())
    unsupported_amp[0x40] = 99
    (case / "native" / probe["file"]).write_bytes(unsupported_amp)

    def _launch_not_idle(plan, report, mode, pid, launcher, *, log, timeout):
        folder = Path(json.loads(plan.read_text())[0]["run_dir"])
        for item in json.loads((folder / "manifest.json").read_text())["probes"]:
            (folder / item["file"]).write_bytes(b"classic-valid-yxdb")
        return {"status": "blocked", "reason": "automation_timeout", "detail": "wait for finish timed out"}

    monkeypatch.setattr(presentation, "launch_designer_plan", _launch_not_idle)
    log_path = presentation._export_amp_probes(case, manifest, {}, set())
    assert log_path is not None
    assert native_probe_path(case / "native" / probe["file"]).is_file()


def test_compare_reads_amp_anchor_and_flags_corrupt_probe(tmp_path, monkeypatch):
    fixtures = Path(__file__).parents[1] / "test_yxdb_amp/fixtures"
    builder = WorkflowBuilder()
    source = builder.add_text_input(["A B C"], [["x\ty\t1"]])
    sink = builder.add_csv_output("out.csv")
    builder.connect(source, sink)
    workflow = tmp_path / "selected.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    assert main(["migrate", str(workflow), "--run-dir", str(case), "--probes"]) == 0
    native = case / "native"
    manifest = verify_manifest(native)
    probe, = manifest["probes"]
    assert (probe["node_id"], probe["anchor"]) == (str(source), "Output")
    path = native / probe["file"]
    path.write_bytes((fixtures / "delim_tsv_out.yxdb").read_bytes())
    (native / manifest["sink_files"][str(sink)]).write_bytes(b"A B C\r\nx\ty\t1\r\n")

    def unexpected_export(*args, **kwargs):
        pytest.fail("Readable and corrupt AMP probes must both bypass Designer export")

    monkeypatch.setattr(presentation, "launch_designer_plan", unexpected_export)
    argv = ["demo", "compare", "--case", str(case), "--archive"]
    assert main([*argv, "--outcome", "success"]) == 0
    report = json.loads((case / "delivery/native-vs-phase-one.json").read_text(encoding="utf-8"))
    assert report["comparisons"] and report["probe_mode"] == "full"
    assert not report["unreadable_native_outputs"]

    (native / "manual-review.json").unlink()
    path.write_bytes(AMP_HEADER + b"truncated")
    write_json(case / "designer-run.json", [
        {"status": "outputs_ready", "workflow": str(native / manifest["instrumented_file"])},
    ])
    assert main(argv) == 1
    report = json.loads((case / "delivery-2/native-vs-phase-one.json").read_text(encoding="utf-8"))
    assert report["status"] == "incomplete"
    assert report["unreadable_native_outputs"][0]["node_id"] == str(source)


def test_diagnostic_brief_reports_real_columns_sheets_and_errors():
    """Diagnostic brief surfaces real column names, sheet names, cell coordinates, and error messages."""
    manifest = {
        "source": r"C:\Work\Topday_vs_ISTAR_Rec-PROD.yxwz",
        "engine_mode": "amp",
        "probe_mode": "full",
        "nodes": [
            {"node_id": "1", "tool_type": "DbFileInput"},
            {"node_id": "8", "tool_type": "Formula"},
            {"node_id": "12", "tool_type": "Union"},
            {"node_id": "14", "tool_type": "Sort"},
        ],
        "edges": [
            {"source": "1", "output": "Output", "target": "8", "input": "Input"},
            {"source": "8", "output": "Output", "target": "12", "input": "#1"},
            {"source": "12", "output": "Output", "target": "14", "input": "Input"},
        ],
    }
    nodes_config = [
        {"id": "1", "tool": "DbFileInput", "configuration": {"file": r"C:\Data\Positions.xlsx|||Compare_F"}},
        {
            "id": "8",
            "tool": "Formula",
            "configuration": {
                "expressions": [
                    {
                        "field": "Prod_Code",
                        "type": "V_WString",
                        "expression": 'IF IsNull([Account_ID]) THEN "FALLBACK" ELSE ToString([Qty]) ENDIF',
                    }
                ]
            },
        },
        {"id": "12", "tool": "Union", "configuration": {"mode": "ByName", "output_mode": "All"}},
        {
            "id": "14",
            "tool": "Sort",
            "configuration": {"locale": 0, "sort_fields": [{"field": "Prod_Code", "order": "Ascending"}]},
        },
    ]
    acceptance = {
        "status": "mismatch",
        "native_vs_phase_one": "coarse_match",
        "phase_one_vs_phase_two": "mismatch",
        "phase_two_generation": "generated",
        "standalone_execution": "mismatch",
        "phase_two_runtime_facts_used": True,
        "phase_two_stage_failure": {
            "function": "sort_prod_code",
            "tool": "Sort",
            "node_id": "14",
            "node_ids": ["14"],
            "line": 182,
            "type": "TypeError",
            "message": "'<' not supported between instances of 'str' and 'int'",
        },
    }
    parity = {
        "native_status": "success",
        "comparisons": [],
        "artifact_differences": [
            {
                "group": "sink_artifacts",
                "key": "20",
                "node_id": "20",
                "filename": "Daily_Recon.xlsx",
                "status": "coarse_match",
                "reason": "excel_numeric_roundoff",
                "roundoff_cells": 4,
                "max_abs_diff": 9.54e-7,
                "roundoff_sheets": ["Compare_F"],
                "sample_cells": ["Compare_F!G35 (Notional)"],
                "detail": {
                    "dimension": "cell",
                    "sheet": "Compare_F",
                    "cell": "G35",
                    "expected": {"type": "n", "value": "100.000001"},
                    "actual": {"type": "n", "value": "100.000000"},
                },
            }
        ],
    }
    runtime_facts = {
        "phase_one_status": "success",
        "node_output_columns": {"12": {"Output": ["Prod_Code", "Account_ID"]}},
        "node_output_kinds": {"12": {"Output": {"Prod_Code": ["int", "string"], "Account_ID": ["int"]}}},
        "node_row_counts": {"12": {"Output": 1500}},
        "single_row_nodes": {},
        "union_mixed_columns": {"12": ["Prod_Code"]},
        "union_homogeneous_nodes": [],
        "failed_nodes": [],
    }

    brief = build_diagnostic_brief(
        manifest=manifest,
        nodes_config=nodes_config,
        acceptance=acceptance,
        parity=parity,
        runtime_facts=runtime_facts,
    )

    assert "`phase_two_compiler`" in brief
    assert "TypeError: '<' not supported between instances of 'str' and 'int'" in brief
    assert "DbFileInput #1 -> Formula #8 -> Union #12 -> Sort #14" in brief
    assert "Prod_Code" in brief
    assert "Compare_F!G35 (Notional)" in brief
    assert "Daily_Recon.xlsx" in brief
    assert "sort_prod_code" in brief
    assert "Minimal Repro Recipe" in brief


def test_profile_reuses_answers_defaults_to_fast_and_migrates_logging_on_enter(tmp_path, monkeypatch, capsys, demo_reports_dir):
    """Profile saves App answers & logging events, defaults to fast mode, and lets --probes opt in."""
    import io
    from xml.etree import ElementTree as ET

    monkeypatch.chdir(tmp_path)
    builder = WorkflowBuilder()
    src = builder.add_text_input(["Label"], [["hello"]])
    sink = builder.add_csv_output("out.csv")
    builder.connect(src, sink)
    root = ET.fromstring(builder.render())
    props = root.find("Properties")
    events = ET.SubElement(props, "Events")
    ev = ET.SubElement(events, "Event", Enabled="True")
    ET.SubElement(ev, "Description").text = "After Run Log"
    ET.SubElement(ev, "When").text = "After"
    ET.SubElement(ev, "SendMail", value="False")
    ET.SubElement(ev, "cmd_Program").text = "log_test.bat"
    ET.SubElement(ev, "cmd_CommandLine")
    ET.SubElement(ev, "cmd_WorkingDir")
    ET.SubElement(ev, "cmd_Timeout").text = "30"
    wf_path = tmp_path / "with_log.yxmd"
    ET.ElementTree(root).write(wf_path, encoding="utf-8", xml_declaration=True)

    session = presentation.WorkflowSession(wf_path)
    assert session.inspect() == 0
    capsys.readouterr()

    # First run: pressing Enter accepts default logging event '0' and defaults to fast outputs_only mode.
    monkeypatch.setattr("sys.stdin", io.StringIO("\n"))
    assert session.designer(prepare_only=True) == 0
    capsys.readouterr()

    state = json.loads((demo_reports_dir / "demo/latest.json").read_text(encoding="utf-8"))
    profile = json.loads(Path(state["profile"]).read_text(encoding="utf-8"))
    case = Path(state["case"])
    assert case.name == "case"
    assert profile["log_event_ids"] == ["0"]
    assert profile["probe_mode"] == "outputs_only"
    manifest = verify_manifest(case / "native")
    assert manifest["probe_mode"] == "outputs_only"
    assert manifest["probes"] == []
    assert manifest["log_event_ids"] == ["0"]

    # Second run with empty stdin proves saved profile is reused without re-prompting, and --probes opts in!
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert session.designer(prepare_only=True, probes=True) == 0
    capsys.readouterr()
    latest = json.loads((demo_reports_dir / "demo/latest.json").read_text(encoding="utf-8"))
    rerun_case = Path(latest["case"])
    assert rerun_case != case
    assert verify_manifest(case / "native")["probe_mode"] == "outputs_only"
    manifest_full = verify_manifest(rerun_case / "native")
    assert manifest_full["probe_mode"] == "full"
    assert len(manifest_full["probes"]) >= 1
    assert manifest_full["log_event_ids"] == ["0"]
