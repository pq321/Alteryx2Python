import csv
import subprocess
import sys

from alteryx2python.cli import main
from alteryx2python.workflow_generator import WorkflowBuilder


def test_editable_export_runs_after_local_fix_without_converter(tmp_path, capsys):
    workflow = WorkflowBuilder()
    first = workflow.add_text_input(["Key"], [["A"], ["B"]])
    missing = workflow.add_formula([("Name", "V_WString", "5", "UnknownFnXYZ([Key])")])
    calculated = workflow.add_formula([
        ("Label", "V_WString", "1", '[Name]+"!"'),
        ("Short", "V_WString", "1", "Left([Name],1)"),
    ])
    workflow.connect(first, missing)
    workflow.connect(missing, calculated)
    workflow.connect(calculated, workflow.add_csv_output("output.csv"))
    source = tmp_path / "sample.yxmd"
    source.write_text(workflow.render(), encoding="utf-8")
    package = tmp_path / "package"
    assert main(["readable", str(source), "--output", str(package), "--target", "fabric"]) == 0
    message = capsys.readouterr().out
    assert "NEEDS EDIT" in message and "manual_steps.py" in message

    def run():
        return subprocess.run([sys.executable, "-I", str(package / "cli.py")], cwd=package,
                              capture_output=True, text=True, encoding="utf-8", errors="replace")

    failed = run()
    assert failed.returncode and "NotImplementedError" in failed.stderr
    assert not list(package.rglob("output.csv"))
    manual = package / "manual_steps.py"
    definition = manual.read_text(encoding="utf-8")
    body, marker, _ = definition.partition("raise NotImplementedError")
    assert marker
    manual.write_text(body + 'return frame_1.assign(Name=frame_1["Key"] + "long")\n', encoding="utf-8")
    result = run()
    assert result.returncode == 0, result.stderr
    output, = package.rglob("output.csv")
    with output.open(encoding="utf-8-sig", newline="") as stream:
        assert [(r["Label"], r["Short"]) for r in csv.DictReader(stream)] == [("Along!", "A"), ("Blong!", "B")]
