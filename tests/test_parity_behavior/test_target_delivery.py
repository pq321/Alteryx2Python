import json
from pathlib import Path

import pytest

from alteryx2python.cli import main
from alteryx2python.parity import migration, target_delivery
from alteryx2python.parity.migration import prepare_migration
from alteryx2python.parity.runner import verify_manifest, write_json
from alteryx2python.workflow_generator import WorkflowBuilder


def _prepare_target_case(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Code"], [["sample"]])
    stamp = builder.add_formula([("CapturedAt", "DateTime", "19", "DateTimeNow()")])
    sink = builder.add_csv_output("result.csv")
    builder.connect(source, stamp)
    builder.connect(stamp, sink)
    workflow = tmp_path / "workflow.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "inspect-f385910fc44c" / "case"
    prepare_migration(workflow, case, include_probes=False, target_backend=True)
    native = case / "native"
    manifest = verify_manifest(native)
    staged_workflow = (native / manifest["instrumented_file"]).read_text(encoding="utf-8")
    assert manifest["as_of"] in staged_workflow
    output = native / manifest["sink_files"][str(sink)]
    output.write_bytes(f"Code,CapturedAt\r\nsample,{manifest['as_of']}\r\n".encode())
    write_json(case / "designer-run.json", [{
        "workflow": str(native / manifest["instrumented_file"]),
        "status": "outputs_ready", "output_files": [str(output)],
    }])
    return case, output


def test_target_demo_compares_and_delivers_without_phase_one(tmp_path, monkeypatch, capsys):
    case, native = _prepare_target_case(tmp_path)

    def reject_phase_one(*args, **kwargs):
        pytest.fail("A target case attempted to read legacy Phase 1")

    monkeypatch.setattr(target_delivery, "read_phase_one", reject_phase_one)
    assert (case / "target-workflow.json").is_file()
    assert (case / "phase-two-candidate" / "pipeline.py").is_file()
    assert not (case / "phase_one.py").exists()
    assert main(["demo", "compare", "--case", str(case)]) == 0
    report_ref = json.loads((case / "presentation-result.json").read_bytes())["report"]
    report_path = case / report_ref
    assert report_path == case / "compare" / "acceptance.json"
    report = json.loads(report_path.read_bytes())
    assert report["status"] == "match"
    assert {target["status"] for target in report["targets"].values()} == {"success"}
    for result in report["sinks"][0]["targets"].values():
        assert result["status"] == "match"
    assert "Phase 1" not in (report_path.parent / "comparison-summary.md").read_text(encoding="utf-8")
    assert main(["demo", "deliver", "--case", str(case), "--paths-only"]) == 0
    captured = capsys.readouterr().out
    assert "-O0 package:" in captured and "-O2 package:" in captured
    module = Path(report["targets"]["o2"]["package"]) / "transforms.py"
    original = module.read_bytes()
    module.write_bytes(original + b"\n# changed\n")
    assert main(["demo", "deliver", "--case", str(case), "--paths-only"]) == 2
    assert "Target package changed after comparison" in capsys.readouterr().out
    module.write_bytes(original)
    native.write_bytes(b"Code\r\nchanged\r\n")
    assert main(["demo", "deliver", "--case", str(case), "--paths-only"]) == 2
    assert main(["demo", "compare", "--case", str(case)]) == 2
    assert "Native sink artifacts changed after capture" in capsys.readouterr().out
    assert json.loads(report_path.read_bytes()) == report


def test_target_dynamic_input_uses_the_same_frozen_files(tmp_path, monkeypatch):
    (tmp_path / "template.csv").write_bytes(b"Code\r\nunused\r\n")
    data = tmp_path / "source.csv"
    expected = b"Code\r\n0012345\r\n"
    data.write_bytes(expected)
    builder = WorkflowBuilder()
    paths = builder.add_text_input(["Path"], [[data.name]])
    reader = builder._node("DynamicInput", """
        <Mode>ReadList</Mode><ReadList_Field>Path</ReadList_Field><ReadList_Type>Path</ReadList_Type>
        <InputConfiguration><Configuration><File FileFormat="0">template.csv</File>
        </Configuration></InputConfiguration>
    """, (200, 100))
    sink = builder.add_csv_output("result.csv")
    builder.connect(paths, reader)
    builder.connect(reader, sink)
    workflow = tmp_path / "dynamic.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    monkeypatch.setattr(migration, "run_workflow_graph", lambda *a, **k: pytest.fail("Legacy preflight"))
    prepare_migration(workflow, case, include_probes=False, target_backend=True)
    data.write_bytes(b"Code\r\nchanged\r\n")
    native = case / "native"
    manifest = verify_manifest(native)
    assert manifest["dynamic_inputs"][str(reader)]["file_count"] == 1
    (native / manifest["sink_files"][str(sink)]).write_bytes(expected)
    assert main(["demo", "compare", "--case", str(case), "--outcome", "success"]) == 0


def test_target_does_not_coalesce_independent_same_named_sinks(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Code"], [["same"]])
    for output in ("a/report.csv", "b/report.csv"):
        builder.connect(source, builder.add_csv_output(output))
    workflow = tmp_path / "separate.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(workflow, case, include_probes=False, target_backend=True)
    native = case / "native"
    manifest = verify_manifest(native)
    assert len(manifest["sink_files"]) == 2
    for filename in manifest["sink_files"].values():
        (native / filename).write_bytes(b"Code\r\nsame\r\n")
    assert main(["demo", "compare", "--case", str(case), "--outcome", "success"]) == 1
    receipt = json.loads((case / "presentation-result.json").read_bytes())
    report = json.loads(Path(receipt["report"]).read_bytes())
    assert report["status"] == "incomplete"
    assert all("same delivery filename" in target["failure"]["message"] for target in report["targets"].values())
