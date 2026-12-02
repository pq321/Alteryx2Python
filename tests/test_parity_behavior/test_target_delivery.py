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


def test_target_dynamic_input_preflight_supports_app_answers_and_containers(tmp_path, monkeypatch):
    from xml.etree import ElementTree as ET

    (tmp_path / "template.csv").write_bytes(b"Code\r\nunused\r\n")
    data_dir = tmp_path / "20261013"
    data_dir.mkdir()
    data = data_dir / "Trade1013.csv"
    expected = b"Code\r\n0012345\r\n"
    data.write_bytes(expected)

    builder = WorkflowBuilder()
    paths = builder.add_text_input(["BaseDir"], [[str(tmp_path)]])
    formula = builder.add_formula([
        ("Path", "V_WString", "512", '[BaseDir] + "/" + Replace("2026-01-01", "-", "") + "/" + "DEFAULT.csv"'),
    ])
    reader = builder._node("DynamicInput", """
        <Mode>ReadList</Mode><ReadList_Field>Path</ReadList_Field><ReadList_Type>Path</ReadList_Type>
        <InputConfiguration><Configuration><File FileFormat="0">template.csv</File>
        </Configuration></InputConfiguration>
    """, (300, 100))
    sink = builder.add_csv_output("result.csv")
    builder.connect(paths, formula)
    builder.connect(formula, reader)
    builder.connect(reader, sink)

    root = ET.fromstring(builder.render())
    # Wrap upstream input & formula inside an enabled ToolContainer to verify container preservation on slicing.
    nodes_el = root.find("Nodes")
    container = ET.Element("Node", ToolID="90")
    ET.SubElement(container, "GuiSettings", Plugin="AlteryxGuiToolkit.ToolContainer.ToolContainer")
    props = ET.SubElement(container, "Properties")
    cfg = ET.SubElement(props, "Configuration")
    ET.SubElement(cfg, "Caption").text = "Inputs"
    ET.SubElement(cfg, "Disabled", value="False")
    children = ET.SubElement(container, "ChildNodes")
    for tid in (str(paths), str(formula)):
        node_el = next(n for n in nodes_el.findall("Node") if n.get("ToolID") == tid)
        nodes_el.remove(node_el)
        children.append(node_el)
    nodes_el.insert(0, container)

    runtime = root.find("Properties/RuntimeProperties")
    if runtime is None:
        runtime = ET.SubElement(root.find("Properties"), "RuntimeProperties")
    for item in list(runtime):
        if item.tag in {"ModuleType", "Questions", "Actions"}:
            runtime.remove(item)
    ET.SubElement(runtime, "ModuleType").text = "Wizard"
    runtime.append(ET.fromstring(
        "<Questions>"
        "<Question><Type>Date</Type><Name>ReportDate</Name><Default></Default></Question>"
        "<Question><Type>TextBox</Type><Name>TradeFile</Name><Default></Default></Question>"
        "</Questions>"
    ))
    runtime.append(ET.fromstring(
        "<Actions><NoCondition><True>"
        f"<Action><Type>UpdateValue</Type><Variable>ReportDate</Variable>"
        f"<Replace value=\"True\"/><ReplaceText>2026-01-01</ReplaceText>"
        f"<Destination>{formula}/FormulaFields/FormulaField[@field='Path']/@expression</Destination></Action>"
        f"<Action><Type>UpdateValue</Type><Variable>TradeFile</Variable>"
        f"<Replace value=\"True\"/><ReplaceText>DEFAULT.csv</ReplaceText>"
        f"<Destination>{formula}/FormulaFields/FormulaField[@field='Path']/@expression</Destination></Action>"
        "</True></NoCondition></Actions>"
    ))

    workflow = tmp_path / "app-dynamic.yxwz"
    workflow.write_text(ET.tostring(root, encoding="unicode"), encoding="utf-8")
    case = tmp_path / "case"
    monkeypatch.setattr(migration, "run_workflow_graph", lambda *a, **k: pytest.fail("Legacy preflight"))
    prepare_migration(
        workflow, case, supplied={"ReportDate": "2026-10-13", "TradeFile": "Trade1013.csv"},
        include_probes=False, target_backend=True,
    )
    data.write_bytes(b"Code\r\nchanged\r\n")
    native = case / "native"
    manifest = verify_manifest(native)
    assert manifest["dynamic_inputs"][str(reader)]["file_count"] == 1
    (native / manifest["sink_files"][str(sink)]).write_bytes(expected)
    assert main(["demo", "compare", "--case", str(case), "--outcome", "success"]) == 0


def test_target_dynamic_input_inaccessible_template_falls_back_to_staged_runtime_file(tmp_path, monkeypatch):
    data = tmp_path / "runtime_source.csv"
    expected = b"Code\r\n99999\r\n"
    data.write_bytes(expected)
    stale_template = tmp_path / "stale_share_template.csv"

    builder = WorkflowBuilder()
    paths = builder.add_text_input(["Path"], [[str(data)]])
    reader = builder._node("DynamicInput", f"""
        <Mode>ReadList</Mode><ReadList_Field>Path</ReadList_Field><ReadList_Type>Path</ReadList_Type>
        <InputConfiguration><Configuration><File FileFormat="0">{stale_template}</File>
        </Configuration></InputConfiguration>
    """, (200, 100))
    sink = builder.add_csv_output("result.csv")
    builder.connect(paths, reader)
    builder.connect(reader, sink)
    workflow = tmp_path / "stale-template.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")

    orig_is_file = Path.is_file

    def guarded_is_file(self):
        if self.name == "stale_share_template.csv":
            raise PermissionError("Access denied to stale share")
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_file", guarded_is_file)
    case = tmp_path / "case"
    prepare_migration(workflow, case, include_probes=False, target_backend=True)
    native = case / "native"
    manifest = verify_manifest(native)
    assert manifest["dynamic_inputs"][str(reader)]["file_count"] == 1
    assert manifest["dynamic_inputs"][str(reader)]["template"]["source"] == str(data.resolve())
    assert not (case / "path-issues.json").exists()


def test_inspect_summary_includes_configuration_field_for_unverified_path():
    from alteryx2python.cli import _format_inspect_summary

    summary = _format_inspect_summary({
        "status": "needs_review",
        "workflow": {"source_file": "sample.yxwz", "node_count": 3, "edge_count": 2},
        "tool_type_count": 2,
        "questions": [],
        "question_error": None,
        "answers_file": None,
        "external_dependencies": [],
        "input_paths": [],
        "dynamic_inputs": [],
        "warnings": [],
        "active_issues": [{
            "node_id": "1",
            "code": "unverified_configuration_path",
            "field": "Configuration/InputConfiguration/Configuration/FormatSpecificOptions/ForceSqlWcharSupport",
        }],
        "phase_two": {"status": "compiled"},
        "inspect_report": "inspect.json",
        "audit_report": "audit.json",
    })
    assert "Node 1: unverified_configuration_path (Configuration/InputConfiguration/Configuration/FormatSpecificOptions/ForceSqlWcharSupport)" in summary
