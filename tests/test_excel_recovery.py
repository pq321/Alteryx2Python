import json
import subprocess
import sys

import pandas as pd
import pytest
from openpyxl import Workbook, load_workbook

from alteryx2python.cli import main
from alteryx2python.parity.branch_replay import _replay
from alteryx2python.parity.migration import prepare_migration
from alteryx2python.tools import dbfileoutput
from alteryx2python.workflow_generator import WorkflowBuilder


def test_emitted_excel_package_handles_dynamic_create_and_missing_sheet(tmp_path):
    builder = WorkflowBuilder()
    source = builder._node("DbFileInput", """
        <File FileFormat="25">book.xlsx|||&#96;Sheet1$&#96;</File>
        <FormatSpecificOptions><FirstRowData>False</FirstRowData></FormatSpecificOptions>
    """, (70, 90))
    sink = builder._node("DbFileOutput", """
        <File FileFormat="25">template.xlsx|||Sheet1</File>
        <MultiFile value="True"/><MultiFileType>Path</MultiFileType>
        <MultiFileField>Path</MultiFileField><KeepField value="False"/>
        <FormatSpecificOptions><OutputOption>Create</OutputOption></FormatSpecificOptions>
    """, (300, 100))
    builder.connect(source, sink)
    workflow = tmp_path / "report.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    package = tmp_path / "package"
    assert main(["readable", str(workflow), "--output", str(package)]) == 0

    book = Workbook()
    book.active.title = "Other"
    book.active.append(["Path", "Value"])
    book.active.append(["result.xlsx|||Sheet1", "first"])
    book.save(tmp_path / "book.xlsx")
    case = tmp_path / "case"
    prepare_migration(workflow, case, include_probes=False, target_backend=True)
    manifest = json.loads((case / "native/manifest.json").read_bytes())
    note, = manifest["excel_input_warnings"]
    assert "book.xlsx" in note and "Other" in note and "Sheet1" in note
    with pytest.warns(RuntimeWarning, match="only worksheet"):
        replay = _replay(case, "modern", "2026-01-01", {})
    assert replay["execution"]["nodes"][0]["output_rows"] == {"Output": 1}
    assert not replay["diagnostics"]["blocked"]
    strict = _replay(case, "strict", "2026-01-01", {})
    assert strict["diagnostics"]["by_code"]["execution_error"] == 1
    assert len(strict["diagnostics"]["blocked"]) == 1

    def run():
        book.save(package / "book.xlsx")
        return subprocess.run([sys.executable, "-I", "cli.py"], cwd=package, capture_output=True, text=True)

    first = run()
    assert first.returncode == 0 and "only worksheet" in first.stderr, first.stderr
    book.active["B2"] = "second"
    book.active.title = "SHEET1"
    second = run()
    assert second.returncode == 0, second.stderr
    assert "case difference" in second.stderr and "result.xlsx|||Sheet1 (2)" in second.stderr
    output = load_workbook(package / "output/result.xlsx")
    assert [sheet["A2"].value for sheet in output] == ["first", "second"]
    book.active.title = "Other"
    book.create_sheet("More")
    book.save(tmp_path / "book.xlsx")
    ambiguous = tmp_path / "ambiguous"
    prepare_migration(workflow, ambiguous, include_probes=False, target_backend=True)
    replay = _replay(ambiguous, "modern", "2026-01-01", {})
    assert replay["diagnostics"]["by_code"]["execution_error"] == 1
    failure = run()
    assert failure.returncode != 0
    assert all(token in failure.stderr.splitlines()[-1] for token in
               ("DbFileInput #1", "book.xlsx", "Sheet1", "Other", "More", "inputs."))


def test_locked_and_corrupt_workbooks_are_preserved(tmp_path, monkeypatch):
    path = tmp_path / "report.xlsx"
    Workbook().save(path)
    original = path.read_bytes()
    write = dbfileoutput._stage_excel_write

    def locked(file, writer):
        if file == path:
            raise PermissionError(file)
        write(file, writer)

    monkeypatch.setattr(dbfileoutput, "_stage_excel_write", locked)
    rows = pd.DataFrame({"Name": ["item"]})
    with pytest.warns(RuntimeWarning, match="destination locked"):
        actual, _ = dbfileoutput.publish_workbook(path, rows, "Data", mode="create", recover=True)
    assert path.read_bytes() == original
    assert actual.name == "report (2).xlsx" and load_workbook(actual).sheetnames == ["Sheet", "Data"]
    path.write_bytes(b"invalid")
    with pytest.warns(RuntimeWarning, match="data only"):
        other, _ = dbfileoutput.publish_workbook(path, rows, "Data", mode="create", recover=True)
    assert other.name == "report (3).xlsx" and load_workbook(other)["Data"]["A2"].value == "item"
    assert path.read_bytes() == b"invalid"
