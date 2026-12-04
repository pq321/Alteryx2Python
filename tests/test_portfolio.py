from io import BytesIO
import json
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from alteryx2python.cli import main
from alteryx2python.parity.samples import generate_container_macro_samples
from alteryx2python.portfolio import _unlock_curve, scan_portfolio
from alteryx2python.workflow_generator import WorkflowBuilder


def _workflow():
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Code"], [["CONFIDENTIAL_CELL"]])
    builder.connect(source, builder.add_csv_output("CONFIDENTIAL_OUTPUT.csv"))
    return builder.render()


def _zip(target, entries):
    with ZipFile(target, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)


def test_cli_scans_nested_archives_and_emits_shareable_counts(tmp_path, capsys):
    inputs = tmp_path / "CONFIDENTIAL_ROOT"
    inputs.mkdir()
    valid = _workflow()
    (inputs / "ready.yxmd").write_text(valid, encoding="utf-8")
    nested = BytesIO()
    _zip(nested, {"folder/CONFIDENTIAL_INNER.yxmd": valid, "data.xlsx": b"CONFIDENTIAL_PAYLOAD"})
    _zip(inputs / "CONFIDENTIAL_PACKAGE.yxzp", {"nested/inner.yxzp": nested.getvalue()})
    _zip(inputs / "bad.yxzp", {"../outside.yxmd": valid})
    output = tmp_path / "reports"
    assert main(["scan-portfolio", str(inputs), "--jobs", "2", "--output-dir", str(output)]) == 1
    stdout = capsys.readouterr().out
    assert "CONFIDENTIAL" not in stdout
    aggregate = (output / "shareable-summary.json").read_text(encoding="utf-8")
    assert "CONFIDENTIAL" not in aggregate
    assert "outside" not in aggregate
    summary = json.loads(aggregate)
    assert summary["waves"] == {"wave_1": 2, "wave_2": 0, "wave_3": 0}
    assert summary["workflow_count"] == 2
    assert summary["scan_errors"] == 1
    details = json.loads((output / "local-details.json").read_bytes())["rows"]
    assert any(row["members"] == ["nested/inner.yxzp", "folder/CONFIDENTIAL_INNER.yxmd"] for row in details)
    assert any(row["findings"][0]["code"] == "archive_unreadable" for row in details if row["kind"] == "scan_error")
    assert not (tmp_path / "outside.yxmd").exists()


def test_portfolio_flags_side_effects_and_never_runs_the_command(tmp_path, monkeypatch):
    from alteryx2python.runtime import executor

    def reject_execution(*args, **kwargs):
        raise AssertionError("Portfolio scan must be static")

    monkeypatch.setattr(executor, "run_workflow_graph", reject_execution)
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Code"], [["001"]])
    command = builder._node("RunCommand", "<ProgramName>cmd</ProgramName><Arguments>private</Arguments>", (200, 100))
    builder.connect(source, builder.add_csv_output("ready.csv"))
    builder.connect(source, command)
    path = tmp_path / "command.yxmd"
    path.write_text(builder.render(), encoding="utf-8")
    rows, summary = scan_portfolio([path], jobs=1)
    assert rows[0]["wave"] in {2, 3}
    assert summary["affected_by_gap"]["side_effect_delivery/RunCommand"] == 1


def test_unlock_curve_counts_workflows_after_all_their_gaps_are_addressed():
    result = _unlock_curve([{"first"}, {"first", "second"}, {"second", "third"}], ready=5)
    assert result == [
        {"gap": "first", "additional_candidates": 1, "cumulative_candidates": 6},
        {"gap": "second", "additional_candidates": 1, "cumulative_candidates": 7},
        {"gap": "third", "additional_candidates": 1, "cumulative_candidates": 8},
    ]


def test_archive_preserves_relative_nested_macro_dependencies(tmp_path):
    fixtures = tmp_path / "fixtures"
    source = generate_container_macro_samples(fixtures)[0]
    workflow = ET.parse(source)
    for settings in workflow.iter("EngineSettings"):
        if settings.get("Macro") == "NestedMultiply.yxmc":
            settings.set("Macro", r"Supporting_Macros\NestedMultiply.yxmc")
    archive = tmp_path / "macros.yxzp"
    files = {"Project/example.yxmd": ET.tostring(workflow.getroot(), encoding="utf-8")}
    files.update({f"Project/Supporting_Macros/{path.name}": path.read_bytes() for path in fixtures.glob("*.yxmc")})
    _zip(archive, files)
    rows, _ = scan_portfolio([archive], jobs=1)
    assert rows[0]["wave"] == 2  # This sample has no file sink.
    codes = {issue["code"] for issue in rows[0]["findings"]}
    assert "no_final_file_output" in codes
    assert not codes & {"unresolved_macro", "unreadable_macro", "compiler_blocked"}
