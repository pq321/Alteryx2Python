import json
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pandas as pd
import pytest
from openpyxl import load_workbook

from alteryx2python.parity.migration import prepare_migration, resume_migration
from alteryx2python.parity.runner import verify_manifest
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.tools.dbfileoutput import write_xlsx
from alteryx2python.workflow_audit import audit_workflow
from alteryx2python.workflow_generator import WorkflowBuilder


def test_shared_expression_grammar_and_standalone_linking(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Name", "Amount"], [["ALPHA", 7], ["", ""], ["other", 9]])
    formula = builder.add_formula([
        ("Selected", "Bool", "1", 'NOT ([Name] NOT IN ("alpha", "unused")) /* a quote: " */'),
        ("Score", "Int64", "8", "2 ^ 3 + 7 % 3 // trailing comment"),
        ("Kind", "Bool", "1", "IsNumber([Amount]) AND IsString([Name])"),
        ("Identical", "Bool", "1", "Null() = Null()"),
        ("Date", "V_WString", "40", 'ToString(DateTimeAdd(#2024-01-31#, 1, "months"))'),
        ("Label", "V_WString", "40", 'TrimLeft(ReverseString("abc "))'),
        ("Different", "Bool", "1", '[Name] <> "alpha"'),
        ("NPV", "Double", "8", "FinanceNPV(0, 10, 20)"),
    ])
    builder.connect(source, formula)
    builder.connect(formula, builder.add_csv_output("result.csv"))
    workflow = tmp_path / "expressions.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    audit = audit_workflow(XmlWorkflowParser().parse(workflow))
    assert audit["phase_two"]["status"] == "compiled", audit
    case = tmp_path / "case"
    prepare_migration(workflow, case)
    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result
    rows = pd.read_csv(case / "delivery/delivery-output/result.csv")
    assert rows["Score"].tolist() == [9] * 3
    assert rows["Kind"].tolist() == [True] * 3
    assert rows["Identical"].tolist() == [True] * 3
    assert rows["Date"].tolist() == ["2024-02-29 00:00:00"] * 3
    assert rows["Label"].tolist() == ["cba"] * 3
    assert rows["Selected"].tolist() == [True, False, False]
    assert rows["Different"].tolist() == [False, True, True]
    assert rows["NPV"].tolist() == [30.0] * 3


def test_recursive_user_wildcard_snapshots_membership(tmp_path):
    data = tmp_path / "raw"
    (data / "branch").mkdir(parents=True)
    (data / "part-b.csv").write_text("Label\ntrade-b\n", encoding="utf-8")
    (data / "branch/part-a.csv").write_text("Label\ntrade-a\n", encoding="utf-8")
    (data / "part-too-long.csv").write_text("Label\nignored\n", encoding="utf-8")
    builder = WorkflowBuilder(next_tool_id=121)
    source = builder._node(
        "DbFileInput", '<File FileFormat="0" SearchSubDirs="True" OutputFileName="FileName">'
        '%User.Folder%part-?.csv</File>', (30, 100),
    )
    builder.connect(source, builder.add_csv_output("result.csv"))
    document = ET.fromstring(builder.render())
    constant = ET.SubElement(ET.SubElement(document.find("Properties"), "Constants"), "Constant")
    for key, value in {"Namespace": "User", "Name": "Folder", "Value": str(data) + "/"}.items():
        ET.SubElement(constant, key).text = value
    ET.SubElement(constant, "IsNumeric", value="False")
    workflow = tmp_path / "input.yxmd"
    ET.ElementTree(document).write(workflow, encoding="utf-8")
    case = tmp_path / "case"
    prepared = prepare_migration(workflow, case)
    assert prepared["phase_two_generation"] == "generated"
    audit = json.loads((case / "source-audit.json").read_text())
    assert audit["phase_two"]["status"] == "compiled"
    native = case / "native"
    manifest = verify_manifest(native)
    assert manifest["staged_input_nodes"][str(source)] == "inputs/121/part-?.csv"
    assert "inputs/121/part-?.csv" in (case / "phase-two-candidate/config.toml").read_text()
    assert len(manifest["input_patterns"][str(source)]["files"]) == 2
    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == "match", result
    rows = pd.read_csv(case / "delivery/delivery-output/result.csv")
    assert rows.to_dict("records") == [
        {"Label": "trade-a", "FileName": "part-a"}, {"Label": "trade-b", "FileName": "part-b"},
    ]
    (case / "inputs/121/part-c.csv").write_text("Label\nnew\n", encoding="utf-8")
    with pytest.raises(ValueError, match="wildcard membership changed"):
        verify_manifest(native)


@pytest.mark.parametrize("suffix, code", [(".tsv", 0), (".json", 54), (".parquet", 59)])
def test_file_family_round_trip_standalone(tmp_path, suffix, code):
    if suffix == ".parquet":
        pytest.importorskip("pyarrow")
    source = tmp_path / f"source{suffix}"
    data = pd.DataFrame({"Trade": ["T1", "T2"], "Amount": [10, 20]})
    if suffix == ".json":
        data.to_json(source, orient="records")
    elif suffix == ".parquet":
        data.to_parquet(source, index=False)
    else:
        data.to_csv(source, sep="\t", index=False)
    builder = WorkflowBuilder()
    input_id = builder._node("DbFileInput", f'<File FileFormat="{code}">{source.name}</File>', (30, 100))
    delimiter = "<FormatSpecificOptions><Delimeter>\\t</Delimeter></FormatSpecificOptions>" if suffix == ".tsv" else ""
    sink_id = builder._node("DbFileOutput", f'<File FileFormat="{code}">out{suffix}</File>{delimiter}', (150, 100))
    builder.connect(input_id, sink_id)
    workflow = tmp_path / "roundtrip.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(workflow, case)
    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result


def test_xlsm_sheet_and_range_modes_preserve_vba_part(tmp_path):
    output = tmp_path / "report.xlsm"
    data = pd.DataFrame({"Trade": ["T1"], "Amount": [10]})
    write_xlsx(output, data, "Keep")
    write_xlsx(output, data, "Trades", mode="create")
    marker = b"test VBA payload"
    # The binary is opaque to the writer. Exercise the same archive parts as an Excel template.
    with ZipFile(output, "a") as archive:
        archive.writestr("xl/vbaProject.bin", marker)
    write_xlsx(output, data, "Trades", mode="append")
    write_xlsx(output, pd.DataFrame({"Value": [42]}), "Trades", header=False,
               mode="overwrite_sheet", cell_range="E2:E3")
    book = load_workbook(output)
    assert book.sheetnames == ["Keep", "Trades"]
    assert list(book["Keep"].values) == [("Trade", "Amount"), ("T1", 10)]
    assert book["Trades"]["A3"].value == "T1"
    assert book["Trades"]["E2"].value == 42
    with ZipFile(output) as archive:
        assert archive.read("xl/vbaProject.bin") == marker
    with pytest.raises(ValueError, match="already exists"):
        write_xlsx(output, data, "Trades", mode="create")


def test_shared_xlsm_inspect_capture_and_unseeded_replay(tmp_path):
    import subprocess
    import sys

    from alteryx2python.comparison.workbook import first_workbook_difference
    from alteryx2python.parity.runner import file_hash

    file = tmp_path / "Report.xlsm"
    data = pd.DataFrame({"Trade": ["old"], "Amount": [-1]})
    for sheet in ("Keep", "Colt Data", "Totals"):
        write_xlsx(file, data, sheet, mode="create")
    before = file_hash(file)

    builder = WorkflowBuilder()
    sinks = []
    for idx, tab in enumerate(("Colt Data", "Totals"), 1):
        source = builder.add_text_input(["Trade", "Amount"], [[f"T{idx}", idx]])
        sinks.append(builder._node(
            "DbFileOutput", f'<File FileFormat="56">Report.xlsm|||{tab}</File>'
            '<FormatSpecificOptions><OutputOption>Overwrite</OutputOption></FormatSpecificOptions>',
            (240, 100 * idx),
        ))
        builder.connect(source, sinks[-1])
    workflow = tmp_path / "xlsm.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    inspection = audit_workflow(XmlWorkflowParser().parse(workflow))
    assert inspection["phase_two"]["status"] == "compiled", inspection
    case = tmp_path / "case"
    prepare_migration(workflow, case)
    manifest = verify_manifest(case / "native")
    assert manifest["sink_owners"] == {str(sinks[1]): str(sinks[0])}
    assert len(set(manifest["sink_files"].values())) == len(manifest["sink_seeds"]) == 1
    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result

    delivery = case / "delivery"
    replay = tmp_path / "replay"
    subprocess.run(
        [sys.executable, "-I", str(delivery / "package"), "--config", str(delivery / "case_config.json"),
         "--input-dir", str(case), "--output-dir", str(replay)],
        check=True, capture_output=True,
    )
    replay_book = replay / file.name
    assert first_workbook_difference(delivery / "delivery-output" / file.name, replay_book) is None
    book = load_workbook(replay_book)
    try:
        assert book.sheetnames == ["Keep", "Colt Data", "Totals"]
        assert [book[tab]["A2"].value for tab in book.sheetnames] == ["old", "T1", "T2"]
    finally:
        book.close()
    assert file_hash(file) == before


def test_xlsm_comparison_reads_past_stale_sheet_dimension(tmp_path):
    from alteryx2python.comparison.workbook import first_workbook_difference

    correct = tmp_path / "correct.xlsm"
    stale = tmp_path / "stale.xlsm"
    write_xlsx(correct, pd.DataFrame({"Amount": [10, 20]}), "Colt Data")
    with ZipFile(correct) as source, ZipFile(stale, "w") as target:
        for member in source.infolist():
            data = source.read(member)
            if member.filename == "xl/worksheets/sheet1.xml":
                assert b'<dimension ref="A1:A3"' in data
                data = data.replace(b'<dimension ref="A1:A3"', b'<dimension ref="A1:A2"')
            target.writestr(member, data)
    assert first_workbook_difference(correct, stale) is None


def test_blob_and_run_command_migration_reaches_standalone(tmp_path):
    import sys
    from xml.sax.saxutils import escape

    payload = bytes(range(256)) * 5
    (tmp_path / "payload.bin").write_bytes(payload)
    helper = tmp_path / "copy_table.py"
    helper.write_text(
        "from pathlib import Path\n"
        "Path('result.csv').write_bytes(Path('source.csv').read_bytes())\n",
        encoding="utf-8",
    )

    builder = WorkflowBuilder()
    blob = builder._node(
        "BlobInput", "<FileName>payload.bin</FileName><ModifyMethod>None</ModifyMethod>",
        (30, 100),
    )
    binary_sink = builder._node(
        "BlobOutput", "<FileName>copied.bin</FileName><BlobField>Blob</BlobField>",
        (180, 100),
    )
    builder.connect(blob, binary_sink)
    source = builder.add_text_input(["Trade"], [["T1"], ["T2"]])
    command = builder._node(
        "RunCommand",
        f'<ProgramName>{escape(sys.executable)}</ProgramName><Arguments>"{escape(str(helper))}"</Arguments>'
        "<WorkingDir/><OutputConfiguration><Configuration>"
        '<File FileFormat="0">source.csv</File></Configuration></OutputConfiguration>'
        '<InputConfiguration><Configuration><File FileFormat="0">result.csv</File>'
        "</Configuration></InputConfiguration>",
        (180, 230),
    )
    builder.connect(source, command)
    builder.connect(command, builder.add_csv_output("final.csv"))
    workflow = tmp_path / "blob_command.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    assert audit_workflow(XmlWorkflowParser().parse(workflow))["phase_two"]["status"] == "compiled"
    with pytest.raises(ValueError, match="executable is not explicitly allowed"):
        prepare_migration(workflow, tmp_path / "unapproved")

    case = tmp_path / "case"
    prepare_migration(workflow, case, tool_commands=(sys.executable,))
    manifest = verify_manifest(case / "native")
    assert manifest["sink_files"][str(binary_sink)].endswith(".bin")
    assert manifest["tool_commands"][str(command)].lower() == sys.executable.lower()

    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result
    out = case / "delivery/delivery-output"
    assert (out / "copied.bin").read_bytes() == payload
    assert pd.read_csv(out / "final.csv")["Trade"].tolist() == ["T1", "T2"]
    assert not (tmp_path / "copied.bin").exists()
    assert not (tmp_path / "source.csv").exists()


def test_blob_output_filename_modes_reach_standalone(tmp_path):
    import subprocess
    import sys

    from alteryx2python.generator.package_compiler import ModularPackageGenerator
    from alteryx2python.runtime.context import WorkflowContext
    from alteryx2python.runtime.executor import run_workflow_graph

    builder = WorkflowBuilder()
    payloads = {"one.bin": b"first\x00", "two.bin": b"second\xff"}
    for name, data in payloads.items():
        (tmp_path / name).write_bytes(data)
    cases = {
        "Suffix": (("_A", "_B"), ("report.v1_A.bin", "report.v1_B.bin")),
        "Prefix": (("A_", "B_"), ("A_report.v1.bin", "B_report.v1.bin")),
        "FileName": (("A.alt", "B.bin"), ("A.alt.bin", "B.bin.bin")),
        "Path": (("nested/A.dat", "nested/B.dat"), ("nested/A.dat", "nested/B.dat")),
    }
    expected = {}
    for mode, (values, filenames) in cases.items():
        source = builder.add_text_input(["NamePart", "BlobSource"], list(zip(values, payloads)))
        blob = builder._node(
            "BlobInput", "<FileName>one.bin</FileName><ModifyMethod>Path</ModifyMethod>"
            "<ModifyFilename_Field>BlobSource</ModifyFilename_Field>", (150, 100),
        )
        output = builder._node(
            "BlobOutput", f"<FileName>report.v1.bin</FileName><ModifyMethod>{mode}</ModifyMethod>"
            "<ModifyFilename_Field>NamePart</ModifyFilename_Field><BlobField>Blob</BlobField>", (250, 100),
        )
        builder.connect(source, blob)
        builder.connect(blob, output)
        expected.update(zip(filenames, payloads.values()))

    source_file = tmp_path / "blob_modes.yxmd"
    source_file.write_text(builder.render(), encoding="utf-8")
    workflow = XmlWorkflowParser().parse(source_file)
    phase_one, phase_two = tmp_path / "phase-one", tmp_path / "phase-two"
    run_workflow_graph(workflow, WorkflowContext({"output_dir": phase_one}))
    package = tmp_path / "package"
    ModularPackageGenerator().generate(workflow).write(package)
    subprocess.run(
        [sys.executable, "-I", str(package), "--input-dir", str(tmp_path), "--output-dir", str(phase_two)],
        check=True, capture_output=True,
    )
    for output_dir in (phase_one, phase_two):
        assert {path.relative_to(output_dir).as_posix(): path.read_bytes()
                for path in output_dir.rglob("*") if path.is_file()} == expected


@pytest.mark.parametrize("extension", [".bat", ".ps1"])
def test_run_command_windows_scripts_reach_standalone(tmp_path, extension):
    import os
    import shutil
    from xml.sax.saxutils import escape

    if os.name != "nt":
        pytest.skip("requires Windows command handling")
    folder = tmp_path / "command scripts"
    folder.mkdir()
    script = folder / f"copy table{extension}"
    if extension == ".bat":
        script.write_bytes(
            b'@echo off\r\nif not "%~3"=="desk A" exit /b 9\r\n'
            b'copy /b "%~1" "%~2" >nul\r\nexit /b %errorlevel%\r\n'
        )
        executable = str(script)
        arguments = '"source.csv" "result.csv" "desk A"'
    else:
        executable = shutil.which("powershell.exe")
        if not executable:
            pytest.skip("requires Windows PowerShell")
        script.write_text(
            'param($Source, $Destination, $Desk)\n'
            '$ErrorActionPreference = "Stop"\n'
            'if ($Desk -ne "desk A") { exit 9 }\n'
            'Copy-Item -LiteralPath $Source -Destination $Destination\n',
            encoding="utf-8",
        )
        arguments = f'-NoProfile -NonInteractive -File "{script}" "source.csv" "result.csv" "desk A"'

    builder = WorkflowBuilder()
    source = builder.add_text_input(["Trade"], [["T1"], ["T2"]])
    command = builder._node(
        "RunCommand",
        f"<ProgramName>{escape(executable)}</ProgramName><Arguments>{escape(arguments)}</Arguments>"
        '<OutputConfiguration><Configuration><File FileFormat="0">source.csv</File></Configuration></OutputConfiguration>'
        '<InputConfiguration><Configuration><File FileFormat="0">result.csv</File></Configuration></InputConfiguration>',
        (170, 100),
    )
    builder.connect(source, command)
    builder.connect(command, builder.add_csv_output("final.csv"))
    workflow = tmp_path / "windows_command.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(workflow, case, tool_commands=(executable,))
    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result
    assert pd.read_csv(case / "delivery/delivery-output/final.csv")["Trade"].tolist() == ["T1", "T2"]
