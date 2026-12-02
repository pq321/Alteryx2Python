from collections import Counter
import json
import os
from pathlib import Path
from xml.etree import ElementTree as ET

from openpyxl import Workbook, load_workbook
import pandas as pd
import pytest

from alteryx2python.audit_contracts import contract_root, node_contract_issues
from alteryx2python.cli import main
from alteryx2python.comparison import fast_xlsx
from alteryx2python.parity import target_delivery
from alteryx2python.parity.migration import prepare_migration
from alteryx2python.parity.runner import verify_manifest, write_json
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.tools import delivery
from alteryx2python.workflow_generator import WorkflowBuilder
from alteryx2python.yxdb_writer import write_yxdb_table


def _designer_receipt(case, manifest, blob, artifacts):
    native = case / "native"
    path_receipt = native / manifest["sink_files"][blob]
    write_yxdb_table(path_receipt, pd.DataFrame({"Path": [str(path) for path in artifacts]}))
    write_json(case / "designer-run.json", [{
        "workflow": str(native / manifest["instrumented_file"]),
        "status": "outputs_ready",
        "output_files": [str(native / filename) for filename in set(manifest["sink_files"].values())],
    }])


def _read_acceptance(case):
    receipt = json.loads((case / "presentation-result.json").read_bytes())
    return json.loads(Path(receipt["report"]).read_bytes())


def _prod_workflow(tmp_path, program):
    template = tmp_path / "template.xlsm"
    book = Workbook()
    book.active.title = "Template"
    book.active.append(["Preserve me"])
    book.save(template)
    book.close()
    filename = "ConfirmSuppressionReport_02122026.xlsm"
    builder = WorkflowBuilder()
    paths = builder.add_text_input(["TemplatePath", "OutputPath", "Code"], [[str(template), filename, "A1"]])
    blob_input = builder._node("BlobInput", "<FileName/><ModifyMethod>Path</ModifyMethod>"
                               "<ModifyFilename_Field>TemplatePath</ModifyFilename_Field>", (150, 100))
    blob = builder._node("BlobOutput", "<FileName/><ModifyMethod>Path</ModifyMethod><BlobField>Blob</BlobField>"
                         "<ModifyFilename_Field>OutputPath</ModifyFilename_Field>", (350, 100))
    copy_gate = builder._node("BlockUntilDone", "", (250, 100))
    select = builder.add_select([("Code", "True")], include_unknown=False)
    gate = builder._node("BlockUntilDone", "", (350, 250))
    builder.connect(paths, blob_input)
    builder.connect(blob_input, copy_gate)
    builder.connect(copy_gate, blob)
    builder.connect(copy_gate, select, "Output2")
    builder.connect(select, gate)
    delays = []
    for seconds, anchor in [(20, "Output"), (40, "Output2")]:
        delay = builder._node("RunCommand", f"""
            <OutputConfiguration><Configuration>
                <File FileFormat="0" MaxRecords="">test.txt</File><MultiFile value="False"/>
            </Configuration></OutputConfiguration>
            <ProgramName>{program}</ProgramName><Arguments>/c timeout /t {seconds} /nobreak</Arguments>
            <WorkingDir/><RunMinimized value="True"/><RunSilent value="False"/>
            <InputConfiguration><Configuration>
                <File FileFormat="0" RecordLimit="" SearchSubDirs="False" OutputFileName=""/>
            </Configuration></InputConfiguration>
        """, (450, 250))
        builder.connect(gate, delay, anchor)
        delays.append(str(delay))
    sheets = ("Suppressions", "Status", "Controls", "Exceptions")
    workbook_sinks = []
    for sheet in sheets:
        sink = builder._node("DbFileOutput", f"""
            <File FileFormat="56">{filename}|||{sheet}</File>
            <FormatSpecificOptions><OutputOption>Overwrite</OutputOption></FormatSpecificOptions>
        """, (550, 250))
        builder.connect(gate, sink, "Output3")
        workbook_sinks.append(str(sink))
    doc = ET.fromstring(builder.render())
    events = ET.SubElement(doc.find("Properties"), "Events")
    event = ET.SubElement(events, "Event", name="RunCommand")
    ET.SubElement(event, "When").text = "AfterRun"
    ET.SubElement(event, "cmd_Program").text = r"_externals\1\AlteryxLogTest.bat"
    workflow = tmp_path / "Confirm Suppression-PROD.yxmd"
    ET.ElementTree(doc).write(workflow, encoding="utf-8", xml_declaration=True)
    return workflow, template, filename, str(blob), delays, workbook_sinks, sheets


@pytest.mark.parametrize("native_value,expected_status", [("A1", "match"), ("different", "mismatch")])
def test_prod_step3_with_dynamic_copy_shared_xlsm_and_migrated_log(tmp_path, monkeypatch, native_value, expected_status):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.chdir(tmp_path)
    system_root = Path(os.environ["SystemRoot"]) if os.name == "nt" else tmp_path / "Windows"
    program = system_root / "System32" / "cmd.exe"
    if os.name != "nt":
        program.parent.mkdir(parents=True)
        program.write_bytes(b"System cmd path fixture")
        monkeypatch.setenv("SystemRoot", str(system_root))
    workflow, template, filename, blob, delays, workbook_sinks, sheets = _prod_workflow(tmp_path, program)

    assert main(["demo", "inspect", str(workflow), "--output-dir", str(tmp_path / "inspection")]) == 0
    inspection = tmp_path / "inspection" / "Confirm-Suppression-PROD"
    audit = json.loads((inspection / "audit.json").read_bytes())
    assert audit["phase_two"]["status"] == "compiled"
    assert not [issue for issue in audit["inventory"] if issue.get("node_id") in delays
                and issue["code"] == "unverified_configuration_path"]
    assert main(["demo", "designer", "--prepare-only", "--log-event", "0"]) == 0
    case = inspection / "case"
    native = case / "native"
    manifest = verify_manifest(native)
    assert manifest["log_event_ids"] == ["0"]
    assert manifest["tool_commands_sha256"] and set(manifest["command_bindings"]) == set(delays)
    shared, = {manifest["sink_files"][node] for node in workbook_sinks}
    assert shared.endswith(".xlsm")
    assert manifest["sink_files"][blob] == f"native-blob-paths-{blob}.yxdb"
    native_copy = native / manifest["blob_output_folders"][blob] / filename
    native_copy.write_bytes(template.read_bytes())
    # Model the independently captured Designer workbook with the template and sheet writes.
    book = load_workbook(template)
    for sheet in sheets:
        page = book.create_sheet(sheet)
        page.append(["Code"])
        page.append([native_value])
    book.save(native / shared)
    book.close()
    _designer_receipt(case, manifest, blob, [native_copy])

    hashes = Counter()
    diffs = []
    file_hash = target_delivery.file_hash
    describe_diff = fast_xlsx.describe_file_difference

    def count_hash(path):
        if path.name == filename:
            hashes[path] += 1
        return file_hash(path)

    def count_diff(expected, actual):
        diffs.append((expected, actual))
        return describe_diff(expected, actual)

    monkeypatch.setattr(target_delivery, "file_hash", count_hash)
    monkeypatch.setattr(fast_xlsx, "describe_file_difference", count_diff)
    rc = main(["demo", "compare", "--case", str(case), "--timeout", "15"])
    report = _read_acceptance(case)
    assert report["status"] == expected_status, report
    assert rc == (0 if expected_status == "match" else 1)
    summary = (case / "compare" / "comparison-summary.md").read_text(encoding="utf-8")
    if expected_status == "mismatch":
        assert summary.count("### Sample differing cells") == 1
        assert summary.count(f"Same shared workbook diff as Tool {workbook_sinks[0]}") == len(workbook_sinks)
    assert report["notes"]["migrated_log_events"] == ["0"]
    assert len(hashes) == 2 and set(hashes.values()) == {1}
    assert len(diffs) == (1 if expected_status == "mismatch" else 0)
    by_node = {row["node_id"]: row for row in report["sinks"]}
    blob_row = by_node[blob]
    owner_row = by_node[workbook_sinks[0]]
    assert blob_row["blob_filename"] == filename
    assert blob_row["native_reference_node_id"] == workbook_sinks[0]
    for key, target in report["targets"].items():
        assert target["status"] == "success", target
        assert target["unexpected_files"] == []
        assert target["files"][blob] == {filename: filename}
        assert all(row["targets"][key] == owner_row["targets"][key] for row in by_node.values())
        assert owner_row["targets"][key]["status"] == expected_status
        event = json.loads(Path(target["workflow_log"]).read_bytes())
        assert (event["event_id"], event["status"]) == ("0", "success")
        for delay in delays:
            trial = Path(target["package"]).parent
            written = trial / "commands" / manifest["command_bindings"][delay]["input_file"]
            assert written.read_text(encoding="utf-8-sig").splitlines() == ["Code", "A1"]
    if expected_status == "match":
        assert main(["demo", "deliver", "--case", str(case), "--paths-only"]) == 0


@pytest.mark.parametrize("captured,expected_status", [(b"\x00copy\xff", "match"), (b"different", "mismatch"), (None, "mismatch")])
def test_target_compares_standalone_dynamic_blobs(tmp_path, captured, expected_status):
    (tmp_path / "template.bin").write_bytes(b"\x00copy\xff")
    builder = WorkflowBuilder()
    paths = builder.add_text_input(["Name"], [["one.bin"], ["two.bin"]])
    reader = builder._node("BlobInput", "<FileName>template.bin</FileName>", (150, 100))
    builder.connect(paths, reader)
    blob = builder._node("BlobOutput", "<FileName/><ModifyMethod>Path</ModifyMethod>"
                         "<ModifyFilename_Field>Name</ModifyFilename_Field><BlobField>Blob</BlobField>", (250, 100))
    builder.connect(reader, blob)
    workflow = tmp_path / "blob.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(workflow, case, target_backend=True, include_probes=False)
    manifest = verify_manifest(case / "native")
    blob = str(blob)
    folder = case / "native" / manifest["blob_output_folders"][blob]
    (folder / "one.bin").write_bytes(b"\x00copy\xff")
    if captured is not None:
        (folder / "two.bin").write_bytes(captured)
    _designer_receipt(case, manifest, blob, sorted(folder.iterdir()))

    main(["demo", "compare", "--case", str(case)])
    report = _read_acceptance(case)
    assert report["status"] == expected_status, report
    rows = {row["blob_filename"]: row for row in report["sinks"]}
    assert Path(rows["one.bin"]["native"]) == folder / "one.bin"
    for key, target in report["targets"].items():
        assert rows["one.bin"]["targets"][key]["status"] == "match"
        if captured is None:
            assert target["unexpected_files"] == ["two.bin"]
        else:
            assert rows["two.bin"]["targets"][key]["status"] == expected_status
            assert target["unexpected_files"] == []
    if expected_status == "match":
        target_delivery.verify_target_receipt(case, report)
        (folder / "one.bin").write_bytes(b"tampered")
        with pytest.raises(ValueError, match="Blob Output file names or contents changed"):
            target_delivery.verify_target_receipt(case, report)


@pytest.mark.parametrize("tool,config,manifest,blocked", [
    ("RunCommand", {"program_name": "python.exe"}, {}, True),
    ("RunCommand", {"output_file": "result.csv"}, {}, True),
    ("Email", {}, {}, True),
    ("RunCommand", {}, {"event_commands_sha256": {"logger.bat": "digest"}}, True),
    ("RunCommand", {}, {"render_folders": {"2": "render-2"}}, False),
    ("RunCommand", {}, {"tool_commands_sha256": {"cmd.exe": "digest"}}, True),
    ("RunCommand", {}, {"command_bindings": {"1": {"program_name": "python.exe"}}}, True),
])
def test_unverified_external_side_effects_still_block(tool, config, manifest, blocked, tmp_path):
    builder = WorkflowBuilder()
    builder._node(tool, "", (150, 100))
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "effects.yxmd")
    workflow.nodes[0].config["normalized"].update(
        {"program_name": "cmd.exe", "arguments": "/c timeout /t 20 /nobreak", **config}
    )
    assert target_delivery._has_external_side_effects(workflow, manifest) is blocked


def test_run_command_audit_recognizes_standard_paths_and_flags_unknown_fields(tmp_path):
    builder = WorkflowBuilder()
    builder._node("RunCommand", """
        <Output/><WriteSource/><Command/><Arguments>/c timeout /t 20 /nobreak</Arguments>
        <WorkingDir/><RunMinimized value="False"/><RunSilent value="True"/>
        <Input/><ReadResults/><UnexpectedSetting/>
    """, (150, 100))
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "delay.yxmd")
    issues = list(node_contract_issues(workflow.nodes[0], "classic", contract_root()))
    assert [issue["field"] for issue in issues if issue["code"] == "unverified_configuration_path"] == [
        "Configuration/UnexpectedSetting",
    ]


def test_delay_without_isolated_command_directory_retains_wait(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr(delivery.time, "sleep", waits.append)
    frame = pd.DataFrame({"Code": ["A1"]})
    for isolated in [False, True]:
        written = tmp_path / str(isolated)
        delivery.run_checked_command("cmd.exe", "/c timeout /t 20 /nobreak", written,
                                     frame, "test.txt", "", (), isolate_write_source=isolated)
        assert (written / "test.txt").read_text().splitlines() == ["Code", "A1"]
    assert waits == [20]
