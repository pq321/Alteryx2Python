import json
import subprocess
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from openpyxl import Workbook

from alteryx2python.cli import main
from alteryx2python.parity import migration, runner, target_delivery
from alteryx2python.parity.designer_evidence import record_designer_evidence
from alteryx2python.parity.local_adapters import isolated_workbook_name, workbook_artifacts
from alteryx2python.parity.migration import prepare_migration
from alteryx2python.parity.runner import verify_manifest, write_json
from alteryx2python.parser.xml_parser import XmlWorkflowParser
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


def test_engine_command_receipt_is_accepted_by_target_delivery(tmp_path, monkeypatch):
    case, output = _prepare_target_case(tmp_path)
    native = case / "native"
    manifest = verify_manifest(native)
    engine = tmp_path / "engine.exe"
    engine.write_bytes(b"fixture executable")
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, b"done", b""))

    run = runner.execute_native(native, engine)

    assert run["status"] == "success"
    assert {key: run[key] for key in ("source_sha256", "instrumented_sha256", "answers")} == {
        key: manifest[key] for key in ("source_sha256", "instrumented_sha256", "answers")
    }
    assert run["engine_sha256"] == runner.file_hash(engine)
    evidence, sinks, _, _ = target_delivery._load_native_sinks(case, manifest)
    assert evidence == run
    assert list(sinks.values()) == [runner.file_hash(output)]


def _designer_outputs(case, manifest):
    answers = manifest.get("answers") or {}
    write_json(case / "designer-run.json", [{
        "workflow": str(case / "native" / manifest["instrumented_file"]),
        "status": "outputs_ready",
        "finish_clicked": True,
        "verified_answers": {key: str(value) for key, value in answers.items()},
    }])


@pytest.mark.parametrize("mode", ["render", "combined", "app-batched", "app-batched-error", "engine-run"])
def test_target_compares_and_delivers_render_workbooks(tmp_path, mode, capsys):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Code"], [["one"], ["two"], ["one"]])
    formula = builder.add_formula([
        ("Amount", "Double", "8", 'IF [Code] = "one" THEN 1.2 ELSE 3.4 ENDIF'),
        ("GroupPath", "V_WString", "128", '"reports/" + "Default" + "-" + [Code] + ".xlsx"'),
    ])
    app_error = mode == "app-batched-error"
    if app_error:
        message = builder._node("Message", '<When>All</When><Type>Error</Type>'
                                '<MessageExpression>"error after workbooks"</MessageExpression>', (150, 100))
        builder.connect(source, message)
        source = message
    builder.connect(source, formula)
    table = builder._node("PortfolioComposerTable", """
        <TableMode>Basic</TableMode><GroupingFields><Field name="GroupPath" /></GroupingFields>
        <ShowHeader value="True" /><TableFields><Field name="Code" selected="True" />
        <Field name="Amount" selected="True" /></TableFields>
    """, (300, 100))
    grouped = mode in {"app-batched", "app-batched-error"}
    batch = ('<BatchMode value="True" /><GroupField>GroupPath</GroupField>'
             '<FilenameModifier>ReplacePath</FilenameModifier>') if grouped else ""
    render = str(builder._node("PortfolioComposerRender", f"""
        <OutputFile>summary.xlsx</OutputFile>{batch}<DataField>Table</DataField>
    """, (400, 100)))
    builder.connect(formula, table)
    builder.connect(table, int(render))
    sink = builder.add_csv_output("result.csv") if mode == "combined" else None
    if sink is not None:
        builder.connect(source, sink)

    document = ET.fromstring(builder.render())
    answers = None
    if grouped:
        properties = document.find("Properties")
        ET.SubElement(properties, "RunWithE2", value="True")
        runtime = properties.find("RuntimeProperties")
        runtime.clear()
        runtime.append(ET.fromstring("<ModuleType>Wizard</ModuleType>"))
        runtime.append(ET.fromstring(
            "<Questions><Question><Type>TextBox</Type><Name>Prefix</Name>"
            "<Default>Default</Default></Question></Questions>"
        ))
        runtime.append(ET.fromstring(
            "<Actions><NoCondition><True><Action><Type>UpdateValue</Type><Variable>Prefix</Variable>"
            "<Replace value='True'/><ReplaceText>Default</ReplaceText>"
            f"<Destination>{formula}/FormulaFields/FormulaField[@field='GroupPath']/@expression</Destination>"
            "</Action></True></NoCondition></Actions>"
        ))
        events = ET.SubElement(properties, "Events")
        ET.SubElement(events, "Event", name="RunCommand", When="AfterRun", cmd_Program="native-logger.bat")
        answers = {"Prefix": "Frozen"}
    workflow = tmp_path / ("render.yxwz" if grouped else "render.yxmd")
    workflow.write_text(ET.tostring(document, encoding="unicode"), encoding="utf-8")
    case = tmp_path / "case"
    result = prepare_migration(workflow, case, supplied=answers, include_probes=False,
                               target_backend=True, log_event_ids=("0",) if grouped else ())
    assert result["phase_two_generation"] == "generated", result
    native = case / "native"
    manifest = verify_manifest(native)
    assert manifest["answers"] == answers
    folder = native / manifest["render_folders"][render]
    workbooks = (
        [(isolated_workbook_name(f"reports/Frozen-{code}.xlsx"), [(code, amount)] * count)
         for code, amount, count in [("one", 1.2, 2), ("two", 3.4, 1)]]
        if grouped else [("summary.xlsx", [("one", 1.2), ("one", 1.2), ("two", 3.4)])]
    )
    if mode == "render":
        workbooks[0][1][:] = [("two", 3.400000000000001), ("one", 1.2), ("one", 1.2)]
    for filename, rows in workbooks:
        book = Workbook()
        book.active.title = "sheet1"
        book.active.append(["Code", "Amount"])
        for row in rows:
            book.active.append(row)
        book.save(folder / filename)
    if sink is not None:
        (native / manifest["sink_files"][str(sink)]).write_bytes(b"Code\r\none\r\ntwo\r\none\r\n")
    if mode == "engine-run":
        write_json(native / "native-run.json", {
            "status": "success",
            "source_sha256": manifest["source_sha256"],
            "render_workbooks": {render: workbook_artifacts(folder)},
        })
    else:
        _designer_outputs(case, manifest)
        if app_error:
            receipt_path = case / "designer-run.json"
            receipt, = json.loads(receipt_path.read_bytes())
            receipt.update(app_outcome="failed", output_files=[str(folder / name) for name, _ in workbooks])
            write_json(receipt_path, [receipt])

    compare_args = ["demo", "compare", "--case", str(case), "--verbose"]
    if mode == "combined":
        compare_args += ["--outcome", "success"]
    expected = "coarse_match" if mode == "render" else "match"
    assert main(compare_args) == int(app_error)
    report = json.loads((case / "compare" / "acceptance.json").read_bytes())
    assert report["status"] == expected, report
    assert report["business_pass"] == (not app_error)
    if app_error:
        assert report["native_status"] == report["targets"]["o2"]["status"] == "failed"
    workbook_rows = [row for row in report["sinks"] if row.get("render_filename")]
    assert {row["render_filename"] for row in workbook_rows} == {name for name, _ in workbooks}
    assert len(report["sinks"]) == len(workbooks) + (sink is not None)
    for row in workbook_rows:
        assert set(row["targets"]) == {"o2"}
        assert {target["status"] for target in row["targets"].values()} == {expected}
        if mode == "render":
            assert row["targets"]["o2"]["diff"]["coarse_match_eligible"]
    if grouped:
        assert report["notes"]["migrated_log_events"] == ["0"]
        assert manifest["engine_mode"] == "amp"
        for target in report["targets"].values():
            assert set(target["files"][render].values()) == {"Frozen-one.xlsx", "Frozen-two.xlsx"}
            assert json.loads(Path(target["workflow_log"]).read_bytes())["event_id"] == "0"
    summaries = case / "compare"
    assert "xlsx" in (summaries / "comparison-summary.md").read_text(encoding="utf-8")
    assert main(["demo", "deliver", "--case", str(case), "--paths-only"]) == int(app_error)
    delivery = (summaries / "delivery-summary.md").read_text(encoding="utf-8")
    for row in workbook_rows:
        assert row["native"] in delivery and row["targets"]["o2"]["path"] in delivery

    # Native collector receipts can also supply logical workbook hashes.
    if grouped:
        path = native / "designer-evidence.json"
        evidence = json.loads(path.read_bytes())
        evidence.pop("render_artifacts")
        evidence["render_workbooks"] = {render: workbook_artifacts(folder)}
        write_json(path, evidence)
        assert main(["demo", "deliver", "--case", str(case), "--paths-only"]) == int(app_error)
    (folder / workbooks[0][0]).unlink()
    assert main(["demo", "deliver", "--case", str(case), "--paths-only"]) == 2
    assert "Native Render" in capsys.readouterr().out


@pytest.mark.parametrize("region", ["container", "detour"])
@pytest.mark.parametrize("tool_type", ["Email", "RunCommand"])
def test_target_ignores_inactive_side_effects(tmp_path, region, tool_type):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Code"], [["sample"]])
    sink = str(builder.add_csv_output("result.csv"))
    builder.connect(source, int(sink))
    side_effect = builder._node(
        tool_type,
        "<To>test@example.invalid</To>" if tool_type == "Email" else "<ProgramName>not-present.exe</ProgramName>",
        (300, 200),
    )
    if region != "container":
        detour = builder._node("Detour", '<DetourRight value="False" />', (150, 200))
        builder.connect(source, detour)
        builder.connect(detour, side_effect, "Right")
    else:
        builder.connect(source, side_effect)
    root = ET.fromstring(builder.render())
    if region == "container":
        nodes = root.find("Nodes")
        child = nodes.find(f"Node[@ToolID='{side_effect}']")
        nodes.remove(child)
        container = ET.fromstring(
            '<Node ToolID="90"><GuiSettings Plugin="AlteryxGuiToolkit.ToolContainer.ToolContainer"/>'
            '<Properties><Configuration><Disabled value="True"/></Configuration></Properties>'
            '<ChildNodes/></Node>'
        )
        container.find("ChildNodes").append(child)
        nodes.append(container)
    source_path = tmp_path / "inactive.yxmd"
    source_path.write_text(ET.tostring(root, encoding="unicode"), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(source_path, case, target_backend=True, include_probes=False)
    manifest = verify_manifest(case / "native")
    (case / "native" / manifest["sink_files"][sink]).write_bytes(b"Code\r\nsample\r\n")
    _designer_outputs(case, manifest)
    code = main(["demo", "compare", "--case", str(case)])
    report = json.loads((case / "compare" / "acceptance.json").read_bytes())
    assert code == 0, report
    assert report["status"] == "match"


def test_target_side_effect_audit_applies_app_answers(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Code"], [["sample"]])
    detour = builder._node("Detour", '<DetourRight value="True" />', (150, 100))
    command = builder._node("RunCommand", "<ProgramName>external.cmd</ProgramName>", (300, 100))
    builder.connect(source, detour)
    builder.connect(detour, command, "Right")
    root = ET.fromstring(builder.render())
    properties = root.find("Properties")
    properties.remove(properties.find("RuntimeProperties"))
    properties.append(ET.fromstring(
        "<RuntimeProperties><ModuleType>Wizard</ModuleType>"
        "<Questions><Question><Type>TextBox</Type><Name>RouteRight</Name><Default>True</Default></Question></Questions>"
        "<Actions><NoCondition><True><Action><Type>UpdateValue</Type>"
        f"<Variable>RouteRight</Variable><Destination>{detour}/DetourRight/@value</Destination>"
        "</Action></True></NoCondition></Actions></RuntimeProperties>"
    ))
    workflow = XmlWorkflowParser().parse_xml(ET.tostring(root), tmp_path / "routing.yxwz")
    for value, active in [("False", False), ("True", True)]:
        manifest = {"answers": {"RouteRight": value},
                    "command_bindings": {str(command): {"program_name": "external.cmd"}}}
        assert target_delivery._has_external_side_effects(workflow, manifest) is active


def test_target_reports_active_email_and_command_before_execution(tmp_path, monkeypatch, capsys):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Code"], [["sample"]])
    sink = str(builder.add_csv_output("result.csv"))
    email = builder._node("Email", "<To>test@example.invalid</To>", (300, 200))
    program = tmp_path / "standalone-command.cmd"
    program.write_text("@exit /b 0\n", encoding="utf-8")
    command = builder._node("RunCommand", f"<ProgramName>{program.name}</ProgramName>", (300, 300))
    for node in (int(sink), email, command):
        builder.connect(source, node)
    workflow = tmp_path / "side-effects.yxmd"
    document = ET.fromstring(builder.render())
    events = ET.SubElement(document.find("Properties"), "Events")
    ET.SubElement(events, "Event", name="RunCommand", When="AfterRun", cmd_Program=program.name)
    workflow.write_text(ET.tostring(document, encoding="unicode"), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(workflow, case, event_commands=(str(program),), target_backend=True, include_probes=False)
    manifest = verify_manifest(case / "native")
    (case / "native" / manifest["sink_files"][sink]).write_bytes(b"Code\r\nsample\r\n")
    _designer_outputs(case, manifest)
    monkeypatch.setattr(target_delivery, "_run_target", lambda *a, **k: pytest.fail("Ran a blocked target"))
    assert main(["demo", "compare", "--case", str(case), "--verbose"]) == 1
    terminal = capsys.readouterr().err
    comparison = case / "compare"
    report = json.loads((comparison / "acceptance.json").read_bytes())
    reason = "non_sink_side_effects_require_separate_verification"
    assert report["reasons"] == [reason]
    assert not report["targets"] and not report["sinks"]
    assert main(["demo", "deliver", "--case", str(case), "--paths-only"]) == 1
    for name in ("comparison-summary.md", "delivery-summary.md"):
        summary = (comparison / name).read_text(encoding="utf-8")
        assert reason in summary
        assert "No sink outputs were compared." in summary
        assert "| Tool ID |" not in summary
        for detail in report["blocker_details"][reason]:
            assert detail in terminal
            assert detail in summary
    command_detail, event_detail = report["blocker_details"][reason]
    assert report["notes"]["excluded_email"]["tools"] == [str(email)]
    assert f"Tool {command} RunCommand" in command_detail and program.name in command_detail
    assert "Workflow event 0 (after)" in event_detail and program.name in event_detail
    assert "stopped before standalone packages could be built" in summary


@pytest.mark.parametrize("missing", ["receipt", "empty-receipt", "manifest"])
def test_target_reports_missing_active_sink_receipt(tmp_path, missing, capsys):
    case, output = _prepare_target_case(tmp_path)
    native = case / "native"
    manifest_path = native / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    node = next(iter(manifest["sink_files"]))
    if missing == "receipt":
        output.unlink()
    else:
        receipt_path = case / "designer-run.json"
        receipt, = json.loads(receipt_path.read_bytes())
        evidence = record_designer_evidence(native, manifest, receipt, receipt_path=receipt_path)
        if missing == "empty-receipt":
            evidence["sink_artifacts"][node] = ""
            write_json(native / "designer-evidence.json", evidence)
    if missing == "manifest":
        manifest["sink_files"].clear()
        write_json(manifest_path, manifest)
    assert main(["demo", "compare", "--case", str(case), "--verbose"]) == 1
    report = json.loads((case / "compare" / "acceptance.json").read_bytes())
    detail, = report["blocker_details"]["native_sink_evidence_incomplete"]
    assert f"Tool {node} DbFileOutput" in detail
    assert ("manifest sink_files" if missing == "manifest" else output.name) in detail
    if missing == "empty-receipt":
        assert "empty native sink_artifacts receipt" in detail
    assert detail in capsys.readouterr().err


def test_target_demo_compares_and_delivers_without_phase_one(tmp_path, monkeypatch, capsys):
    case, native = _prepare_target_case(tmp_path)

    def reject_phase_one(*args, **kwargs):
        pytest.fail("A target case attempted to read legacy Phase 1")

    monkeypatch.setattr(target_delivery, "read_phase_one", reject_phase_one)
    assert (case / "target-workflow.json").is_file()
    assert (case / "phase-two-candidate" / "pipeline.py").is_file()
    assert not (case / "phase_one.py").exists()
    assert main(["demo", "compare", "--case", str(case), "--package-target", "fabric"]) == 0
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
    assert "-O0" not in captured and "-O2 package:" in captured
    package = Path(report["targets"]["o2"]["package"])
    assert json.loads((package / "manifest.json").read_bytes())["target"] == "fabric"
    assert (package / "adapters/fabric_onelake.py").exists()
    module = package / "transforms.py"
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


@pytest.mark.parametrize("capture", ["complete", "partial", "legacy", "unverified_answers", "missing", "debug"])
def test_target_compares_only_outputs_captured_from_an_app_error(tmp_path, capsys, capture):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Code"], [["sample"]])
    if capture != "debug":
        message = builder._node("Message", '<When>All</When><Type>Error</Type>'
                                '<MessageExpression>"error after output"</MessageExpression>', (200, 100))
        builder.connect(source, message)
        source = message
    sink = builder.add_csv_output("result.csv")
    builder.connect(source, sink)
    if capture == "partial":
        second = builder.add_csv_output("second.csv")
        builder.connect(source, second)
    workflow = ET.fromstring(builder.render())
    runtime = workflow.find("./Properties/RuntimeProperties")
    ET.SubElement(runtime, "ModuleType").text = "Wizard"
    if capture == "unverified_answers":
        question = ET.SubElement(runtime.find("Questions"), "Question")
        ET.SubElement(question, "Type").text = "NumericUpDown"
        ET.SubElement(question, "Name").text = "threshold"
        ET.SubElement(question, "ToolId", value="99")
        ET.SubElement(question, "Default", value="1")
    app = tmp_path / "app.yxwz"
    ET.ElementTree(workflow).write(app, encoding="utf-8")
    case = tmp_path / "case"
    supplied = {"threshold": 1} if capture == "unverified_answers" else None
    prepare_migration(app, case, supplied=supplied, include_probes=False, target_backend=True)
    directory = case / "native"
    manifest = verify_manifest(directory)
    output = directory / manifest["sink_files"][str(sink)]
    output.write_bytes(b"Code\r\nsample\r\n")
    receipt = {
        "workflow": str(directory / manifest["instrumented_file"]),
        "status": "outputs_ready" if capture in {"complete", "unverified_answers"} else "app_failed",
        "detail": "Designer error after output", "app_outcome": "failed",
        "output_files": [] if capture == "missing" else [str(output)],
        "finish_clicked": True,
    }
    receipt_path = case / "designer-run.json"
    write_json(receipt_path, [receipt])
    if capture == "legacy":
        evidence = record_designer_evidence(directory, manifest, receipt, receipt_path=receipt_path)
        evidence.pop("app_outcome")
        write_json(directory / "designer-evidence.json", evidence)

    if capture == "debug":
        receipt.update(status="outputs_ready", debug_retry={"selected": True, "status": "outputs_ready"})
        write_json(receipt_path, [receipt])
        assert main(["demo", "compare", "--case", str(case)]) == 0
        assert "PASSED WITH APP WARNING" in capsys.readouterr().out
        return
    # A Python error still matters even if the files matched.
    assert main(["demo", "compare", "--case", str(case)]) == 1
    report = json.loads((case / "compare" / "acceptance.json").read_bytes())
    assert report["business_pass"] is False
    evidence = json.loads((directory / "designer-evidence.json").read_bytes())
    if capture == "unverified_answers":
        assert report["native_status"] == "incomplete"
        assert not report["targets"]
        return
    assert report["native_status"] == "failed"
    assert report["native_error"] == "Designer error after output"
    assert report["comparison_scope"] == "outputs_from_failed_app"
    if capture == "missing":
        assert report["status"] == "incomplete"
        assert report["targets"]["o2"]["status"] == "failed" and not evidence["sink_artifacts"]
        assert report["unverified_native_sinks"]
        return
    assert report["targets"]["o2"]["status"] == "failed"
    result, = report["sinks"]
    assert result["targets"]["o2"]["status"] == "match"
    assert report["status"] == ("incomplete" if capture == "partial" else "match")
    assert "Designer error after output" in capsys.readouterr().out
    if capture == "partial":
        assert f"Tool {second}" in report["unverified_native_sinks"][0]


def test_target_isolates_and_pairs_dynamic_excel_outputs(tmp_path, capsys):
    builder = WorkflowBuilder()
    business = tmp_path / "business"
    source = builder.add_text_input(["Path", "Value"], [
        [f"{business}/one.xlsx|||First", "A"], [f"{business}/two.xlsx|||Second", "B"],
    ])
    sink = str(builder._node("DbFileOutput", f"""
        <File FileFormat="25">{business}/Book1.xlsx|||Sheet1</File>
        <MultiFile value="True"/><MultiFileType>Path</MultiFileType>
        <MultiFileField>Path</MultiFileField><KeepField value="False"/>
    """, (300, 100)))
    builder.connect(source, int(sink))
    workflow = tmp_path / "report.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(workflow, case, include_probes=False, target_backend=True)
    native = case / "native"
    manifest = verify_manifest(native)
    folder = native / manifest["multi_file_folders"][sink]
    root = ET.parse(native / manifest["instrumented_file"])
    config = root.find(f".//Node[@ToolID='{sink}']/Properties/Configuration")
    assert Path(config.findtext("File").split("|||")[0]).parent == folder
    field = config.findtext("MultiFileField")
    assert field != "Path"
    assert folder.as_posix() in root.find(f".//FormulaField[@field='{field}']").get("expression")
    assert root.find(".//SelectField[@field='Path']").get("selected") == "False"

    for name, sheet, value in [("one.xlsx", "First", "A"), ("two.xlsx", "Second", "B")]:
        book = Workbook()
        book.active.title = sheet
        book.active.append(["Value"])
        book.active.append([value])
        book.save(folder / name)
        book.close()
    _designer_outputs(case, manifest)
    assert main(["demo", "compare", "--case", str(case)]) == 0
    assert "[3/4 COMPARE] OK" in capsys.readouterr().out
    report = json.loads((case / "compare/acceptance.json").read_bytes())
    assert {row["multi_file_name"] for row in report["sinks"]} == {"one.xlsx", "two.xlsx"}
    assert not business.exists()
    (folder / "one.xlsx").unlink()
    assert main(["demo", "deliver", "--case", str(case), "--paths-only"]) == 2
    assert "[4/4 DELIVER] FAILED" in capsys.readouterr().out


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
        "analysis_mode": "dynamic",
        "blockers": [],
        "runtime_checks": [],
        "delivery_policy": [],
        "notices": [{
            "node_id": "1",
            "tool_type": "DynamicInput",
            "code": "unverified_configuration_path",
            "field": "Configuration/InputConfiguration/Configuration/FormatSpecificOptions/ForceSqlWcharSupport",
        }],
        "phase_two": {"status": "compiled"},
        "inspect_report": "inspect.json",
        "audit_report": "audit.json",
        "blocker_details_report": "blocker-details.md",
    })
    assert "Conversion blockers: 0" in summary
    assert "Non-blocking notices: 1" in summary
    assert "Node 1 DynamicInput: unverified_configuration_path (Configuration/InputConfiguration/Configuration/FormatSpecificOptions/ForceSqlWcharSupport)" in summary


def test_compare_file_outputs_excludes_smtp_without_discarding_package_drafts(tmp_path, capsys):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Code"], [["sample"]])
    sink = str(builder.add_csv_output("result.csv"))
    email = builder._node("Email", "<From>from@example.test</From><To>to@example.test</To>", (300, 200))
    for node in (int(sink), email):
        builder.connect(source, node)
    workflow = tmp_path / "mail.yxmd"
    xml = ET.fromstring(builder.render())
    events = ET.SubElement(xml.find("Properties"), "Events")
    event = ET.SubElement(events, "Event", EventType="Email", When="AfterRun")
    ET.SubElement(event, "email_From").text = "from@example.test"
    ET.SubElement(event, "email_To").text = "to@example.test"
    workflow.write_text(ET.tostring(xml, encoding="unicode"), encoding="utf-8")

    case = tmp_path / "case"
    prepare_migration(workflow, case, target_backend=True, include_probes=False)
    manifest = verify_manifest(case / "native")
    isolated = ET.parse(case / "native" / manifest["instrumented_file"])
    assert isolated.find(f".//Node[@ToolID='{email}']") is None
    assert isolated.find("./Properties/Events/Event") is None
    (case / "native" / manifest["sink_files"][sink]).write_bytes(b"Code\r\nsample\r\n")
    _designer_outputs(case, manifest)
    assert main(["demo", "compare", "--case", str(case)]) == 0
    assert "Email delivery was excluded" in capsys.readouterr().out
    result = json.loads((case / "compare/acceptance.json").read_bytes())
    assert set(result["targets"]) == {"o2"}
    assert result["notes"]["excluded_email"] == {"tools": [str(email)], "events": ["0"]}
    assert not (case / "compare/o0").exists()
    assert (case / "compare/o2/package/config.toml").read_text(encoding="utf-8").count('mode = "draft"') == 2

@pytest.mark.parametrize("kind", ["fixed", "dynamic", "partial"])
def test_empty_output_requires_independent_counts_and_rechecks_evidence(tmp_path, kind):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["X", "Path"], [["yes", "one.xlsx|||Data"]])
    branch = builder.add_filter('[X] = "no"')
    builder.connect(source, branch)
    config = ('<File FileFormat="25">template.xlsx|||Data</File><MultiFile value="True"/>'
              '<MultiFileType>Path</MultiFileType><MultiFileField>Path</MultiFileField>' if kind == "dynamic"
              else '<File FileFormat="0">out.csv</File><FormatSpecificOptions>'
                   '<SuppressBlankFile>True</SuppressBlankFile></FormatSpecificOptions>')
    sink = builder._node("DbFileOutput", config, (500, 100))
    builder.connect(branch, sink, source_anchor="True")
    if kind == "partial":
        builder.connect(source, builder.add_csv_output("missing.csv"))
    workflow = tmp_path / "empty.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(workflow, case, include_probes=False, target_backend=True)
    native = case / "native"
    manifest = verify_manifest(native)
    node = str(sink)
    count = native / manifest["sink_specs"][node]["count_file"]
    receipt = {"workflow": str(native / manifest["instrumented_file"]), "status": "outputs_ready",
               "empty_outputs": [node], "output_files": [str(count)]}
    if kind == "partial":
        receipt["status"] = "partial_outputs"
    path = case / "designer-run.json"
    write_json(path, [receipt])
    with pytest.raises(ValueError, match="Missing row count"):
        record_designer_evidence(native, manifest, receipt, receipt_path=path)
    count.write_bytes(b"Count\r\n0\r\n")
    record_designer_evidence(native, manifest, receipt, receipt_path=path)
    result = target_delivery.verify_target_delivery(case, case / "compare")
    assert result["empty_outputs"] == {node: "match"}
    if kind == "partial":
        assert result["status"] == "incomplete" and result["unverified_native_sinks"]
        return
    assert result["status"] == "match"
    target_delivery.verify_target_receipt(case, result)
    count.write_bytes(b"Count\r\n1\r\n")
    with pytest.raises(ValueError, match="zero rows"):
        target_delivery.verify_target_receipt(case, result)


def test_partial_designer_run_compares_surviving_branch(tmp_path):
    from alteryx2python.parity.output_matrix import build_canvas

    workflow = build_canvas(tmp_path / "source", empty=False, amp=False, collision=True)
    case = tmp_path / "case"
    prepare_migration(workflow, case, include_probes=False, target_backend=True)
    native = case / "native"
    manifest = verify_manifest(native)
    csv = next(native / file for file in manifest["sink_files"].values() if file.endswith(".csv"))
    csv.write_bytes(b"Name,Path\r\nsample,dynamic.xlsx|||Data\r\n")
    receipt = {"workflow": str(native / manifest["instrumented_file"]), "status": "partial_outputs",
               "output_files": [str(csv)]}
    record_designer_evidence(native, manifest, receipt)
    result = target_delivery.verify_target_delivery(case, case / "compare")
    assert result["status"] == "incomplete"
    assert result["comparison_scope"] == "available_outputs"
    assert result["targets"]["o2"]["status"] == "success"
    assert "sheet already exists" in result["targets"]["o2"]["excel_notices"][0]
    assert result["sinks"][0]["targets"]["o2"]["status"] == "match"
    assert result["unverified_native_sinks"]
