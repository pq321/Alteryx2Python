"""Exercise runtime file choices through a standalone compiled workflow package."""
import json
import os
import subprocess
import sys
from xml.etree import ElementTree as ET

import pytest
from openpyxl import Workbook, load_workbook

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.workflow_generator import WorkflowBuilder, escape
from test_app_binding_contract import _action, _app, _node, _question


@pytest.mark.parametrize("saved_excel", [False, True])
def test_file_actions_switch_both_ends_between_csv_and_excel(tmp_path, saved_excel):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "input.csv").write_text("Value\n17\n", encoding="utf-8")
    book = Workbook()
    book.active.title = "Source"
    book.active.append(["Value"])
    book.active.append([38])
    book.save(inputs / "input.xlsx")
    book.close()

    saved_format = "25" if saved_excel else "0"
    saved_input = "input.xlsx|||Source$" if saved_excel else "input.csv"
    saved_output = "output.xlsx|||Results" if saved_excel else "output.csv"
    workflow = _app(
        _node(1, "DbFileInput", f'<File FileFormat="{saved_format}">{saved_input}</File>')
        + _node(2, "DbFileOutput", f'<File FileFormat="{saved_format}">{saved_output}</File>'
                '<FormatSpecificOptions><OutputOption>Append</OutputOption></FormatSpecificOptions>'),
        _question("SourceFile", default=saved_input) + _question("TargetFile", default=saved_output)
        + _question("FormatId", default=saved_format),
        _action("UpdateValue", "1/File", "<Variable>SourceFile</Variable>")
        + _action("UpdateValue", "2/File", "<Variable>TargetFile</Variable>")
        + _action("UpdateValue", "1/File/@FileFormat", "<Variable>FormatId</Variable>")
        + _action("UpdateValue", "2/File/@FileFormat", "<Variable>FormatId</Variable>"),
        '<Connection><Origin ToolID="1" Connection="Output"/>'
        '<Destination ToolID="2" Connection="Input"/></Connection>',
    )
    source = tmp_path / "format_switch.yxwz"
    ET.ElementTree(workflow).write(source, encoding="utf-8")
    workflow_ir = XmlWorkflowParser().parse(source)
    package = tmp_path / "converted"
    ModularPackageGenerator().generate(workflow_ir).write(package)

    def execute(name, source_ref, target_ref, format_id):
        output = tmp_path / name
        config = tmp_path / f"{name}.json"
        config.write_text(json.dumps({"parameters": {
            "sourcefile": source_ref, "targetfile": target_ref, "formatid": format_id,
        }}), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-I", str(package), "--input-dir", str(inputs), "--output-dir", str(output),
             "--config", str(config)], cwd=tmp_path, text=True, capture_output=True,
        )
        return result, output

    result, output = execute("csv", "input.csv", "output.csv", "0")
    assert result.returncode == 0, result.stderr
    assert (output / "output.csv").read_bytes() == b"Value\r\n17\r\n"
    (tmp_path / "excel").mkdir()
    previous = Workbook()
    previous.active.title = "Existing"
    previous.active["A1"] = "Keep this worksheet"
    previous.save(tmp_path / "excel" / "output.xlsx")
    previous.close()
    result, output = execute("excel", "input.xlsx|||Source$A1:A", "output.xlsx|||Results$B2:B", "25")
    assert result.returncode == 0, result.stderr
    book = load_workbook(output / "output.xlsx")
    try:
        assert book.sheetnames == ["Existing", "Results"]
        assert book["Existing"]["A1"].value == "Keep this worksheet"
        assert [book["Results"][cell].value for cell in ("B2", "B3")] == ["Value", 38]
    finally:
        book.close()
    result, output = execute("wrong", "input.csv", "output.xlsx", "0")
    assert result.returncode != 0
    assert "does not match the file extension" in result.stderr
    assert not (output / "output.xlsx").exists()


def test_row_driven_xlsm_partitions_with_extensionless_template(tmp_path):
    source = tmp_path / "grouped.yxmd"
    source.write_text("""<AlteryxDocument>
        <Nodes>
          <Node ToolID="1"><GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput"/>
            <Properties><Configuration><Fields><Field name="Dest"/><Field name="Value"/></Fields>
              <Data><r><c>a.xlsm|||East</c><c>10</c></r>
                <r><c>b.xlsm|||West</c><c>20</c></r>
                <r><c>a.xlsm|||East</c><c>30</c></r></Data>
            </Configuration></Properties>
          </Node>
          <Node ToolID="2"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
            <Properties><Configuration><File FileFormat="56">template|||Default</File>
              <FormatSpecificOptions><OutputOption>OverwriteFile</OutputOption></FormatSpecificOptions>
              <MultiFile value="True"/><MultiFileType>Path</MultiFileType>
              <MultiFileField>Dest</MultiFileField><KeepField value="False"/>
            </Configuration></Properties>
          </Node>
        </Nodes>
        <Connections><Connection><Origin ToolID="1" Connection="Output"/>
          <Destination ToolID="2" Connection="Input"/></Connection></Connections>
        </AlteryxDocument>""", encoding="utf-8")
    workflow = XmlWorkflowParser().parse(source)
    run_workflow_graph(workflow, WorkflowContext())

    package = tmp_path / "converted"
    ModularPackageGenerator().generate(workflow).write(package)
    output = tmp_path / "output"
    result = subprocess.run(
        [sys.executable, "-I", str(package), "--output-dir", str(output)],
        cwd=tmp_path, text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    single = tmp_path / "grouped.py"
    single_output = tmp_path / "single-output"
    ReadablePythonGenerator().generate(workflow).write(single)
    result = subprocess.run(
        [sys.executable, "-I", str(single), "--output-dir", str(single_output)],
        cwd=tmp_path, text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    for root in (tmp_path, output, single_output):
        for file, sheet, values in [("a.xlsm", "East", [10, 30]), ("b.xlsm", "West", [20])]:
            book = load_workbook(root / file)
            try:
                assert book.sheetnames == [sheet]
                assert list(book[sheet].values) == [("Value",), *((value,) for value in values)]
            finally:
                book.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows batch command fixture")
def test_flat_run_command_writes_exact_bytes_before_allowlisted_execution(tmp_path):
    script = tmp_path / "write-marker.cmd"
    script_lines = ["@echo off", ">marker.txt echo finished", "exit /b 0"]
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Command"], [[line] for line in script_lines])
    command = builder._node(
        "RunCommand",
        f"<ProgramName>{escape(str(script))}</ProgramName><WorkingDir>.</WorkingDir>"
        f'<OutputConfiguration><Configuration><File FileFormat="21">{escape(str(script))}</File>'
        "<FormatSpecificOptions><CodePage>28591</CodePage><LineEndStyle>CRLF</LineEndStyle>"
        "</FormatSpecificOptions></Configuration></OutputConfiguration>",
        (200, 100),
    )
    builder.connect(source, command)
    workflow = tmp_path / "write_then_run.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    package = tmp_path / "converted"
    ModularPackageGenerator().generate(XmlWorkflowParser().parse(workflow)).write(package)
    argv = [sys.executable, "-I", str(package), "--input-dir", str(tmp_path)]
    rejected = subprocess.run(argv, cwd=tmp_path, text=True, capture_output=True)
    assert rejected.returncode != 0
    assert "not explicitly allowed" in rejected.stderr
    assert not script.exists()

    allowed = subprocess.run([*argv, "--allow-command", str(script)], cwd=tmp_path, text=True, capture_output=True)
    assert allowed.returncode == 0, allowed.stderr
    assert script.read_bytes() == ("\r\n".join(script_lines) + "\r\n").encode("latin-1")
    assert (tmp_path / "marker.txt").read_text().strip() == "finished"
