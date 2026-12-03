from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path

import pytest

from alteryx2python import cli
from alteryx2python.parity import presentation
from alteryx2python.workflow_generator import WorkflowBuilder


@pytest.fixture
def demo_home(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))


@pytest.fixture
def fixed_archive_time(monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 12, 2, 14, 5, 6)

    monkeypatch.setattr(presentation, "datetime", FixedDatetime)
    return "20261202-140506"


@pytest.mark.parametrize(("stem", "expected"), [
    ("EUC-42028-ROB-104434-Confirm_Suppression-PROD", "EUC-42028-ROB-104434-Confirm_Suppression-PROD"),
    ('  Quarter<>:"/\\|?*\x00\x1f\x7f\t -__  End___PROD... ', "Quarter-End_PROD"),
    (" --- .__ ", "workflow"),
    ("", "workflow"),
    ("coN", "_coN"),
    ("NUL.backup", "_NUL.backup"),
    ("COM¹", "_COM¹"),
    ("Lpt9", "_Lpt9"),
    ("COM10", "COM10"),
    ("A" * 59 + ".end", "A" * 59),
    ("A" * 75, "A" * 60),
    ("AUX." + "X" * 70, "_AUX." + "X" * 55),
])
def test_workflow_slug(stem, expected):
    slug = presentation._workflow_slug(stem)
    assert slug == expected
    assert len(slug) <= 60


def test_inspect_refreshes_reports_and_archives_on_request(tmp_path, demo_home, fixed_archive_time):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Name"], [["sample"]])
    builder.connect(source, builder.add_csv_output("result.csv"))
    workflow = tmp_path / "Confirm  Suppression-PROD.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    output = tmp_path / "inspection"
    session = presentation.WorkflowSession(workflow)

    # An archive request on the first inspection still uses the canonical folder.
    assert session.inspect(output_dir=output, archive=True) == 0
    inspection = output / "Confirm-Suppression-PROD"
    report_names = ("inspect.json", "audit.json", "profile.json")
    for name in report_names:
        report = inspection / name
        assert json.loads(report.read_bytes())
        report.write_text("{}", encoding="utf-8")
    sentinel = inspection / "case" / "keep.txt"
    sentinel.parent.mkdir()
    sentinel.write_text("Designer evidence", encoding="utf-8")

    assert session.inspect(output_dir=output) == 0
    assert list(output.iterdir()) == [inspection]
    assert sentinel.read_text(encoding="utf-8") == "Designer evidence"
    assert all(json.loads((inspection / name).read_bytes()) for name in report_names)
    assert Path(json.loads((inspection / "profile.json").read_bytes())["inspection"]) == inspection

    for suffix in ("", "-2"):
        assert session.inspect(output_dir=output, archive=True) == 0
        archived = output / f"{inspection.name}-{fixed_archive_time}{suffix}"
        assert all((archived / name).is_file() for name in report_names)
        assert not (archived / "case").exists()
    assert sentinel.is_file()


def test_inspect_names_the_picked_workflow(tmp_path, monkeypatch, demo_home):
    builder = WorkflowBuilder()
    builder.add_text_input(["Name"], [["sample"]])
    workflow = tmp_path / "Picked Workflow.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    output = tmp_path / "inspection"
    monkeypatch.setattr(cli, "_pick_inspection_workflow", lambda: workflow)
    assert cli.main(["demo", "inspect", "--output-dir", str(output)]) == 0
    assert (output / "Picked-Workflow" / "inspect.json").is_file()


@pytest.fixture
def comparable_case(monkeypatch):
    def stage(case, sinks=()):
        native = case / "native"
        native.mkdir(parents=True)
        (native / "manual-review.json").write_text("{}", encoding="utf-8")
        monkeypatch.setattr(presentation, "verify_manifest", lambda path: {"target_workflow_sha256": "staged"})

        def verify(case_path, destination, **kwargs):
            assert case_path == case
            destination.mkdir()  # The actual target verifier also requires a fresh destination.
            report = destination / "acceptance.json"
            result = {
                "status": "mismatch" if sinks else "match",
                "native_status": "success",
                "targets": {"o0": {"status": "success"}, "o2": {"status": "success"}},
                "sinks": sinks,
                "report": str(report),
            }
            report.write_text(json.dumps(result), encoding="utf-8")
            return result

        monkeypatch.setattr(presentation, "verify_target_delivery", verify)

    return stage


@pytest.mark.parametrize("inspection_name", ["Confirm-Suppression-PROD", "inspect-f385910fc44c"])
def test_compare_refreshes_named_folder_and_archives(
    tmp_path, demo_home, fixed_archive_time, comparable_case, inspection_name,
):
    case = tmp_path / inspection_name / "case"
    comparable_case(case)
    compare = ["demo", "compare", "--case", str(case)]
    assert cli.main(compare) == 0
    destination = case / "compare"
    stale = destination / "stale.log"
    stale.touch()

    assert cli.main(compare) == 0
    assert not stale.exists()
    assert (destination / "comparison-summary.md").is_file()
    receipt = json.loads((case / "presentation-result.json").read_bytes())
    assert Path(receipt["report"]) == destination / "acceptance.json"

    for suffix in ("", "-2"):
        assert cli.main([*compare, "--archive"]) == 0
        archived = case / f"compare-{fixed_archive_time}{suffix}"
        assert (archived / "comparison-summary.md").is_file()
    assert (destination / "acceptance.json").is_file()
    assert (case / "native" / "manual-review.json").is_file()


def test_comparison_summary_preserves_quotes_and_deduplicates_shared_workbooks(
    tmp_path, demo_home, comparable_case, capsys,
):
    case = tmp_path / "case"
    workbook = case / "native" / "native-sink-154.xlsm"
    diff = {
        "kind": "workbook",
        "primary_reason": "Cells differ",
        "sheets": [{
            "sheet": "Report", "rows_alteryx": 1, "rows_python": 1, "headers_match": True,
            "column_count_alteryx": 1, "column_count_python": 1, "diff_cells": 1,
            "columns_with_diffs": [{
                "column": "Account", "diff_rows": 1, "first_row": 2, "categories": {"value": 1},
            }],
        }],
        "samples": [{
            "sheet": "Report", "row": 2, "cell": "A2", "column": "Account", "category": "value",
            "alteryx": "('s', '4995365210')", "python": '"A|B`C"\r\n&D',
        }],
    }

    def sink(tool, native, diff_o0=diff):
        return {
            "node_id": tool, "native": str(native), "o0_vs_o2_match": True,
            "targets": {
                "o0": {"status": "mismatch", "diff": deepcopy(diff_o0)},
                "o2": {"status": "mismatch", "diff": deepcopy(diff)},
            },
        }

    comparable_case(case, [
        *(sink(tool, workbook) for tool in ("154", "155", "156", "158")),
        sink("160", workbook.with_name("native-sink-160.xlsm")),
        sink("161", workbook, {**diff, "primary_reason": "Different -O0 finding"}),
    ])
    assert cli.main(["demo", "compare", "--case", str(case), "--verbose"]) == 1
    summary = (case / "compare" / "comparison-summary.md").read_text(encoding="utf-8")
    display = capsys.readouterr().out
    note = "Same shared workbook diff as Tool 154 (native-sink-154.xlsm)"
    assert summary.count(note) == display.count(note) == 3
    assert summary.count("| Column | Diff rows | First row | Categories |") == 3
    assert display.count("Affected columns:") == 3
    assert all(f"## Tool {tool} differences" in summary for tool in (154, 160, 161))
    assert "`('s', '4995365210')`" in summary
    assert '``"A\\|B`C" &D``' in summary
    assert "&#x27;" not in summary and "&quot;" not in summary
    for tool in (155, 156, 158):
        assert f"## Tool {tool} differences" not in summary
        assert f"Tool {tool}: {note}" in display


def test_choose_logging_events_auto_migrates_without_prompt(tmp_path, monkeypatch, capsys):
    workflow = tmp_path / "events.yxmd"
    workflow.write_text(
        '<?xml version="1.0"?><AlteryxDocument yxmdVer="2025.1"><Nodes/><Connections/>'
        '<Properties><Events><Enabled value="True"/>'
        '<Event><Description>Log</Description><When>After</When><SendMail value="False"/>'
        '<cmd_Program>_externals\\1\\AlteryxLogTest.bat</cmd_Program></Event>'
        '</Events></Properties></AlteryxDocument>',
        encoding="utf-8",
    )

    def fail_prompt(_label):
        raise AssertionError("Should not prompt interactively by default")

    monkeypatch.setattr(presentation, "_prompt", fail_prompt)
    assert presentation._choose_logging_events(workflow) == ["0"]
    assert "Auto-migrating After Run command(s)" in capsys.readouterr().err

    monkeypatch.setattr(presentation, "_prompt", lambda _label: "none")
    assert presentation._choose_logging_events(workflow, interactive=True) == []


def test_compare_terminal_is_concise_for_coarse_match_and_row_count_mismatch(
    tmp_path, demo_home, comparable_case, capsys,
):
    case = tmp_path / "case"
    coarse_diff = {
        "kind": "workbook",
        "coarse_match_eligible": True,
        "coarse_match_reason": "row order differs and floating-point precision roundoff",
        "primary_reason": "row order differs and floating-point precision roundoff",
        "sheets": [{
            "sheet": "EMEA Data", "rows_alteryx": 100, "rows_python": 100, "headers_match": True,
            "column_count_alteryx": 2, "column_count_python": 2, "diff_cells": 2, "row_order_diff": True,
            "columns_with_diffs": [{"column": "Price", "diff_rows": 2, "first_row": 5, "categories": {"numeric_roundoff": 2}}],
        }],
        "samples": [{"sheet": "EMEA Data", "row": 5, "cell": "B5", "column": "Price", "category": "numeric_roundoff", "alteryx": "1.0", "python": "1.0"}],
    }
    row_count_diff = {
        "kind": "workbook",
        "coarse_match_eligible": False,
        "primary_reason": "worksheet row counts differ",
        "sheets": [{
            "sheet": "EMEA Data", "rows_alteryx": 38405, "rows_python": 42868, "headers_match": True,
            "column_count_alteryx": 18, "column_count_python": 18, "diff_cells": 42868,
            "columns_with_diffs": [{"column": "Booking System Reference", "diff_rows": 42868, "first_row": 2, "categories": {"value_mismatch": 42868}}],
        }],
        "samples": [{"sheet": "EMEA Data", "row": 2, "cell": "A2", "column": "Booking System Reference", "category": "value_mismatch", "alteryx": "1", "python": "2"}],
    }
    comparable_case(case, [
        {
            "node_id": "154", "native": str(case / "native" / "native-sink-154.xlsm"), "o0_vs_o2_match": True,
            "targets": {
                "o0": {"status": "coarse_match", "diff": deepcopy(coarse_diff)},
                "o2": {"status": "coarse_match", "diff": deepcopy(coarse_diff)},
            },
        },
        {
            "node_id": "230", "native": str(case / "native" / "blob-output-230" / "out.xlsm"), "o0_vs_o2_match": True,
            "targets": {
                "o0": {"status": "mismatch", "diff": deepcopy(row_count_diff)},
                "o2": {"status": "mismatch", "diff": deepcopy(row_count_diff)},
            },
        },
    ])
    assert cli.main(["demo", "compare", "--case", str(case)]) == 1
    display = capsys.readouterr().out
    assert "Tool 154: coarse_match (-O0 vs -O2 identical)" in display
    assert "Tool 154 diff" not in display
    assert "Row count mismatch: EMEA Data (Alteryx=38405 vs Python=42868)" in display
    assert "Affected columns:" not in display
    assert "value_mismatch" not in display
    summary = (case / "compare" / "comparison-summary.md").read_text(encoding="utf-8")
    assert "## Tool 154 differences" in summary and "## Tool 230 differences" in summary


def test_deliver_writes_delivery_summary_markdown_with_paths_and_commands(
    tmp_path, demo_home, monkeypatch, capsys,
):
    workflow_dir = tmp_path / "EUC-42028-Confirm_Suppression"
    case = workflow_dir / "case"
    compare_dir = case / "compare"
    o2_pkg = compare_dir / "o2" / "package"
    o0_pkg = compare_dir / "o0" / "package"
    o2_pkg.mkdir(parents=True)
    o0_pkg.mkdir(parents=True)
    (o2_pkg / "manifest.json").write_text('{"workflow_name": "EUC-42028 Confirm Suppression"}', encoding="utf-8")
    o2_out = compare_dir / "o2" / "outputs" / "ConfirmSuppressionReport.xlsm"
    o0_out = compare_dir / "o0" / "outputs" / "ConfirmSuppressionReport.xlsm"
    native_out = case / "native" / "native-sink-154.xlsm"
    for path in (o2_out, o0_out, native_out):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"ok")
    report_path = compare_dir / "acceptance.json"
    report = {
        "verification": "designer-target",
        "status": "coarse_match",
        "native_status": "success",
        "report": str(report_path),
        "input_dir": str(case),
        "as_of": "2026-12-02 16:52:11",
        "targets": {
            "o0": {"status": "success", "package": str(o0_pkg), "config": str(compare_dir / "o0" / "case_config.json")},
            "o2": {"status": "success", "package": str(o2_pkg), "config": str(compare_dir / "o2" / "case_config.json")},
        },
        "sinks": [{
            "node_id": "154",
            "native": str(native_out),
            "targets": {
                "o0": {"status": "coarse_match", "path": str(o0_out)},
                "o2": {"status": "coarse_match", "path": str(o2_out)},
            },
        }],
    }
    presentation.write_json(report_path, report)
    presentation.write_json(case / "presentation-result.json", {"report": str(report_path), "node": None})
    monkeypatch.setattr(presentation, "verify_target_receipt", lambda *_a, **_kw: None)

    assert cli.main(["demo", "deliver", "--case", str(case), "--paths-only"]) == 0
    stdout = capsys.readouterr().out
    guide = compare_dir / "delivery-summary.md"
    assert guide.is_file()
    assert f"Delivery summary: {guide}" in stdout
    md = guide.read_text(encoding="utf-8")
    assert "# Delivery Summary — EUC-42028 Confirm Suppression" in md
    assert str(native_out) in md
    assert str(o2_out) in md
    assert str(o2_pkg) in md
    assert "--use-workflow-output-paths" in md
    assert "--config" in md and "--as-of '2026-12-02 16:52:11'" in md
    assert "python -m alteryx2python onboard" in md
    assert "--platform fabric" in md
    assert "--platform databricks" in md


@pytest.mark.parametrize("has_candidate", [True, False])
def test_deliver_shows_compare_blockers_and_unverified_candidate(tmp_path, has_candidate, capsys):
    case = tmp_path / "Topday Rec" / "case"
    comparison = case / "compare"
    comparison.mkdir(parents=True)
    candidate = case / "phase-two-candidate"
    if has_candidate:
        candidate.mkdir()
        (candidate / "config.toml").touch()
    report = comparison / "acceptance.json"
    reason = "native_sink_evidence_incomplete"
    detail = "Tool 42 PortfolioComposerRender has no attested XLSX workbooks in render-42."
    presentation.write_json(report, {
        "verification": "designer-target",
        "status": "incomplete",
        "native_status": "success",
        "report": str(report),
        "targets": {},
        "sinks": [],
        "reasons": [reason],
        "blocker_details": {reason: [detail]},
    })
    presentation.write_json(case / "presentation-result.json", {"report": str(report), "node": None})

    assert cli.main(["demo", "deliver", "--case", str(case), "--paths-only"]) == 1
    guide = comparison / "delivery-summary.md"
    assert str(guide) in capsys.readouterr().out
    md = guide.read_text(encoding="utf-8")
    assert md.index(detail) < md.index("## Outputs")
    assert reason in md and "No sink outputs were compared." in md
    assert "| Tool ID |" not in md
    assert "Target comparison stopped before standalone packages could be built." in md
    if has_candidate:
        assert "(unverified candidate)" in md and str(candidate) in md
        assert f"python -I -X utf8 '{candidate}' --config '{candidate / 'config.toml'}'" in md
    else:
        assert "phase-two-candidate" not in md and "```powershell" not in md


def test_designer_step_supports_timeout_flag_and_timeout_retry_hint(tmp_path, monkeypatch, capsys):
    case = tmp_path / "Confirm Suppression" / "case"
    (case / "native").mkdir(parents=True)
    presentation.write_json(case / "migration.json", {
        "native_workflow": str(case / "native" / "instrumented.yxmd"),
    })
    monkeypatch.setattr(presentation, "verify_manifest", lambda _p: {"engine_mode": "amp", "probe_mode": "outputs_only"})

    recorded = []

    def fake_launch(directory, mode, pid, launcher=None, timeout=600):
        recorded.append(timeout)
        return {
            "status": "blocked",
            "stage": "wait for instrumented.yxmd outputs",
            "detail": "Designer automation timed out during 'wait for instrumented.yxmd outputs'.",
        }

    monkeypatch.setattr(presentation, "launch_designer", fake_launch)
    assert cli.main(["demo", "designer", "--case", str(case)]) == 1
    out1 = capsys.readouterr().out
    assert recorded[-1] == 600
    assert "--timeout 900" in out1

    assert cli.main(["demo", "designer", "--case", str(case), "--timeout", "900"]) == 1
    out2 = capsys.readouterr().out
    assert recorded[-1] == 900
    assert "--timeout 1200" in out2


def test_deliver_summary_lists_cli_py_and_interactive_flag_for_app_parameters(tmp_path, monkeypatch):
    case = tmp_path / "Topday Rec" / "case"
    compare_dir = case / "compare"
    o2_pkg = compare_dir / "o2" / "package"
    o2_pkg.mkdir(parents=True)
    presentation.write_json(o2_pkg / "manifest.json", {
        "workflow_name": "EUC-37970 Topday Rec",
        "parameters": [{"name": "Date (121)", "python_name": "date_121"}],
    })
    report_path = compare_dir / "acceptance.json"
    presentation.write_json(report_path, {
        "verification": "designer-target",
        "status": "coarse_match",
        "native_status": "success",
        "as_of": "2026-12-03 00:41:22",
        "input_dir": str(case),
        "report": str(report_path),
        "targets": {
            "o2": {"status": "success", "package": str(o2_pkg), "config": str(compare_dir / "o2" / "case_config.json")},
        },
        "sinks": [],
    })
    presentation.write_json(case / "presentation-result.json", {"report": str(report_path), "node": None})
    monkeypatch.setattr(presentation, "verify_target_receipt", lambda *_a, **_kw: None)

    assert cli.main(["demo", "deliver", "--case", str(case), "--paths-only"]) == 0
    md = (compare_dir / "delivery-summary.md").read_text(encoding="utf-8")
    assert str(o2_pkg / "cli.py") in md
    assert "--interactive --use-workflow-output-paths" in md
    assert "--help" in md


def test_refresh_directory_permission_error_gives_actionable_hint(tmp_path, monkeypatch):
    target = tmp_path / "case"
    target.mkdir()
    orig_rename = Path.rename

    def locked_rename(self, dest):
        if self == target:
            raise PermissionError(13, "Access is denied", str(self), 5, str(dest))
        return orig_rename(self, dest)

    monkeypatch.setattr(Path, "rename", locked_rename)
    with pytest.raises(PermissionError, match=r"open in another program.*--archive"):
        with presentation._refresh_directory(target):
            pass
    assert not (tmp_path / ".case-refresh").exists()
