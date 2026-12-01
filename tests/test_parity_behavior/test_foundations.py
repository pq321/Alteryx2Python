import json
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pandas as pd
import pytest
from openpyxl import Workbook, load_workbook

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
    delimiter = "<FormatSpecificOptions><Delimeter>\\t</Delimeter></FormatSpecificOptions>" if suffix == ".tsv" else ""
    input_id = builder._node("DbFileInput", f'<File FileFormat="{code}">{source.name}</File>{delimiter}', (30, 100))
    sink_id = builder._node("DbFileOutput", f'<File FileFormat="{code}">out{suffix}</File>{delimiter}', (150, 100))
    builder.connect(input_id, sink_id)
    workflow = tmp_path / "roundtrip.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(workflow, case)
    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result
    if suffix == ".tsv":
        pd.testing.assert_frame_equal(pd.read_csv(case / "delivery/delivery-output/out.tsv", sep="\t"), data)


def test_tsv_without_configured_delimiter_uses_csv_default(tmp_path):
    # First record of the Designer 2025.1.2 AMP delim_tsv_out.yxdb probe.
    # Its one field was named "A B C" and the cell retained both tabs.
    (tmp_path / "source.tsv").write_bytes(b"A\tB\tC\nx\ty\t1\n")
    builder = WorkflowBuilder()
    source = builder._node("DbFileInput", '<File FileFormat="0">source.tsv</File>', (30, 100))
    sink = builder._node("DbFileOutput", '<File FileFormat="0">out.tsv</File>', (150, 100))
    builder.connect(source, sink)
    workflow = tmp_path / "delimiter.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(workflow, case)
    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result
    frame = pd.read_csv(case / "delivery/delivery-output/out.tsv", dtype=str)
    assert frame.columns.tolist() == ["A B C"]
    assert frame.values.tolist() == [["x\ty\t1"]]


@pytest.mark.parametrize(("option", "expected"), [
    ("", b"name,desk\r\nalpha,client\r\n"),
    (r"<Delimeter>\t</Delimeter>", b"name\tdesk\r\nalpha\tclient\r\n"),
])
def test_tsv_output_delimiter_uses_format_options_not_suffix(tmp_path, option, expected):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["name", "desk"], [["alpha", "client"]])
    sink = builder._node(
        "DbFileOutput",
        f'<File FileFormat="0">out.tsv</File><FormatSpecificOptions>{option}</FormatSpecificOptions>',
        (200, 100),
    )
    builder.connect(source, sink)
    workflow = tmp_path / "delimiter.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(workflow, case)
    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result
    assert (case / "delivery/delivery-output/out.tsv").read_bytes() == expected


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


def test_workbook_comparison_ignores_only_trailing_empty_rows(tmp_path):
    from alteryx2python.comparison.workbook import first_workbook_difference

    expected = tmp_path / "expected.xlsx"
    padded = tmp_path / "padded.xlsx"
    shifted = tmp_path / "shifted.xlsx"
    for path, second_row, padding in ((expected, 3, False), (padded, 3, True), (shifted, 2, False)):
        book = Workbook()
        book.active["A1"] = "Amount"
        book.active.cell(second_row, 1, 20)
        if padding:
            book.active["A4"].number_format = "0.00"
        book.save(path)
        book.close()

    assert first_workbook_difference(expected, padded) is None
    assert first_workbook_difference(expected, shifted)["dimension"] == "sheet_rows"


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
    with pytest.raises(ValueError, match=rf"Run Command {command} .*outside the configured list"):
        prepare_migration(workflow, tmp_path / "restricted", tool_commands=())

    case = tmp_path / "case"
    prepare_migration(workflow, case)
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
        executable = str(script.relative_to(tmp_path))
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
    prepare_migration(workflow, case)
    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result
    assert pd.read_csv(case / "delivery/delivery-output/final.csv")["Trade"].tolist() == ["T1", "T2"]


@pytest.mark.parametrize(("arguments", "result_file"), [
    ('/d /c type "source.csv" > "result&ready.csv"', "result&ready.csv"),
    ('/d /s /c "type "source.csv" > "result file.csv" && echo complete>nul"', "result file.csv"),
    ('/d /c type "source.csv" | findstr . > "result.csv"', "result.csv"),
], ids=["quoted-metacharacter", "nested-quotes-and-chain", "pipe"])
def test_run_command_preserves_windows_shell_syntax_in_standalone(tmp_path, monkeypatch, arguments, result_file, demo_reports_dir):
    import os
    import subprocess
    import sys
    from xml.sax.saxutils import escape

    from alteryx2python.cli import main

    if os.name != "nt":
        pytest.skip("requires Windows CMD")
    executable = str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe")
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Trade"], [["T1"], ["T2"]])
    command = builder._node(
        "RunCommand",
        f"<ProgramName>cmd</ProgramName><Arguments>{escape(arguments)}</Arguments>"
        '<OutputConfiguration><Configuration><File FileFormat="0">source.csv</File></Configuration></OutputConfiguration>'
        f'<InputConfiguration><Configuration><File FileFormat="0">{escape(result_file)}</File>'
        "</Configuration></InputConfiguration>", (170, 100),
    )
    builder.connect(source, command)
    builder.connect(command, builder.add_csv_output("final.csv"))
    workflow = tmp_path / "shell_command.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    assert main(["demo", "inspect", str(workflow)]) == 0
    assert main(["demo", "designer", "--prepare-only"]) == 0
    state = json.loads((demo_reports_dir / "demo/latest.json").read_text(encoding="utf-8"))
    case = Path(state["case"])
    manifest = verify_manifest(case / "native")
    assert Path(manifest["tool_commands"][str(command)]) == Path(executable)
    assert not (case / "native/commands" / result_file).exists()

    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result
    delivery = case / "delivery"
    expected = pd.read_csv(delivery / "delivery-output/final.csv")
    assert expected["Trade"].tolist() == ["T1", "T2"]
    replay = tmp_path / "replay"
    subprocess.run(
        [sys.executable, "-I", str(delivery / "package"), "--config", str(delivery / "case_config.json"),
         "--input-dir", str(case), "--output-dir", str(replay), "--command-working-dir", str(replay / "commands")],
        check=True, capture_output=True,
    )
    pd.testing.assert_frame_equal(pd.read_csv(replay / "final.csv"), expected)


@pytest.mark.parametrize("program", ["cmd", r"C:\Windows\System32\cmd.exe"])
def test_command_delay_classification(program, monkeypatch):
    from alteryx2python.tools.delivery import command_delay_seconds

    monkeypatch.setenv("SystemRoot", r"c:\WINDOWS")
    assert command_delay_seconds(program, "/c timeout /t 20 /nobreak") == 20
    assert command_delay_seconds(program, "/c timeout /t 20 /nobreak & echo extra") is None
    assert command_delay_seconds(program, "/c timeout /t 20 /nobreak\n") is None
    assert command_delay_seconds(r"C:\Other\cmd.exe", "/c timeout /t 20 /nobreak") is None


def test_run_command_long_delay_isolates_absolute_write_source(tmp_path, monkeypatch):
    import os
    from xml.sax.saxutils import escape

    from alteryx2python.tools import delivery

    if os.name != "nt":
        pytest.skip("Designer timeout command preparation requires Windows")
    original = tmp_path / "Static" / "test.txt"
    original.parent.mkdir()
    original.write_text("original", encoding="utf-8")
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Trade"], [["T1"]])
    command = builder._node(
        "RunCommand", "<ProgramName>cmd</ProgramName><Arguments>/c timeout /t 40 /nobreak</Arguments>"
        f'<OutputConfiguration><Configuration><File FileFormat="0">{escape(str(original))}</File>'
        "</Configuration></OutputConfiguration>", (250, 120),
    )
    builder.connect(source, command)
    workflow = tmp_path / "delay.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"

    prepare_migration(workflow, case)

    native = case / "native"
    manifest = verify_manifest(native)
    binding = manifest["command_bindings"][str(command)]
    assert binding["input_file"] == f"node-{command}/test.txt"
    staged = ET.parse(native / manifest["instrumented_file"])
    config = staged.find(f"./Nodes/Node[@ToolID='{command}']/Properties/Configuration")
    assert config.findtext("Arguments") == "/c timeout /t 40 /nobreak"
    assert Path(config.findtext("OutputConfiguration/Configuration/File")) == native / "commands" / binding["input_file"]

    waits = []
    monkeypatch.setattr(delivery.time, "sleep", waits.append)
    output = tmp_path / "python-commands"
    frame = pd.DataFrame({"Trade": ["T1"]})
    delivery.run_checked_command(
        binding["program_name"], binding["arguments"], output, frame, binding["input_file"], "", (),
    )
    assert waits == [40]
    pd.testing.assert_frame_equal(pd.read_csv(output / binding["input_file"]), frame)
    assert original.read_text(encoding="utf-8") == "original"


def test_xlsm_preserve_format_and_delay_with_user_path(tmp_path):
    import os
    from openpyxl.styles import PatternFill

    if os.name != "nt":
        pytest.skip("Designer timeout command preparation requires Windows")
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Trade", "Amount"], [["T1", 17]])
    settings = []
    for label, selector, preserve in (
        ("whole", "Trades", True),
        ("range-on", "Trades$A1:B3", True),
        ("range-off", "Trades$A1:B3", False),
    ):
        workbook = tmp_path / f"{label}.xlsm"
        write_xlsx(workbook, pd.DataFrame({"Trade": ["old"], "Amount": [99]}), "Trades")
        with workbook.open("rb") as stream:
            book = load_workbook(stream)
            page = book["Trades"]
            page["B2"].fill = PatternFill("solid", fgColor="FFFF0000")
            page["D1"] = "keep outside range"
            book.save(workbook.with_suffix(".xlsx"))
            book.close()
        # Retain the macro-enabled package content type while preserving the
        # workbook styles generated by Excel's file writer.
        styled = workbook.with_suffix(".xlsx")
        with ZipFile(styled) as data, ZipFile(workbook, "w") as output:
            for item in data.infolist():
                payload = data.read(item)
                if item.filename == "[Content_Types].xml":
                    payload = payload.replace(
                        b"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
                        b"application/vnd.ms-excel.sheet.macroEnabled.main+xml",
                    )
                output.writestr(item, payload)
        sink = builder._node(
            "DbFileOutput", f'<File FileFormat="56">%User.Base%{workbook.name}|||{selector}</File>'
            f'<FormatSpecificOptions><OutputOption>Overwrite</OutputOption><PreserveFormat>{preserve}</PreserveFormat>'
            '</FormatSpecificOptions>', (250, 120),
        )
        builder.connect(source, sink)
        settings.append((workbook.name, "$" in selector, preserve))
    delay = builder._node(
        "RunCommand", f'<ProgramName>{Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"}</ProgramName>'
        '<Arguments>/c timeout /t 0 /nobreak</Arguments>'
        '<OutputConfiguration><Configuration><File FileFormat="0">%User.Base%Static/test.txt</File>'
        '</Configuration></OutputConfiguration>', (250, 370),
    )
    builder.connect(source, delay)
    doc = ET.fromstring(builder.render())
    constant = ET.SubElement(ET.SubElement(doc.find("Properties"), "Constants"), "Constant")
    for key, value in {"Namespace": "User", "Name": "Base", "Value": str(tmp_path) + "/"}.items():
        ET.SubElement(constant, key).text = value
    source_path = tmp_path / "preserve_and_delay.yxmd"
    ET.ElementTree(doc).write(source_path, encoding="utf-8", xml_declaration=True)
    case = tmp_path / "case"
    prepare_migration(source_path, case)
    manifest = verify_manifest(case / "native")
    assert manifest["command_bindings"][str(delay)]["program_name"] == "cmd"
    assert manifest["command_bindings"][str(delay)]["input_file"] == f"node-{delay}/test.txt"
    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result
    capture = json.loads((case / "delivery/phase-one-capture.json").read_text(encoding="utf-8"))
    assert capture["nodes"][str(delay)]["outputs"] == {}
    for filename, is_range, preserve in settings:
        book = load_workbook(case / "delivery/delivery-output" / filename)
        try:
            page = book["Trades"]
            assert page["B2"].value == 17
            assert (page["B2"].fill.fgColor.value == "FFFF0000") == (is_range and preserve)
            assert (page["D1"].value == "keep outside range") == is_range
        finally:
            book.close()
    assert not (tmp_path / "Static").exists()
