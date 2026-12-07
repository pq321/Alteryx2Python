import re
import subprocess
import sys

import pandas as pd

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.workflow_generator import WorkflowBuilder


def _report_workflow(tmp_path, render_configuration, values):
    builder = WorkflowBuilder()
    records = builder.add_text_input(["Region", "Value"], values)
    table = builder._node("PortfolioComposerTable", """
      <TableMode>Basic</TableMode><GroupingFields><Field name="Region"/></GroupingFields>
      <TableFields><Field name="Value"/></TableFields>
    """, (200, 100))
    render = builder._node("PortfolioComposerRender", render_configuration, (400, 100))
    builder.connect(records, table)
    builder.connect(table, render)
    return XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "report.yxmd"), str(table)


def _deliver(workflow, tmp_path, profile):
    first = tmp_path / "phase-one"
    phase_one = run_workflow_graph(workflow, WorkflowContext({"delivery_profile": profile, "output_dir": first}))

    package_dir = tmp_path / "package"
    ModularPackageGenerator().generate(workflow, delivery_profile=profile).write(package_dir)
    script = tmp_path / "readable.py"
    ReadablePythonGenerator().generate(workflow, delivery_profile=profile).write(script)
    package_output = tmp_path / "package-output"
    script_output = tmp_path / "script-output"
    for executable, directory in ((package_dir / "cli.py", package_output), (script, script_output)):
        result = subprocess.run([sys.executable, "-I", str(executable), "--output-dir", str(directory)],
                                capture_output=True, text=True, timeout=40)
        assert result.returncode == 0, result.stderr
    return phase_one, (first, package_output, script_output)


def test_xlsx_render_append_places_group_before_extension(tmp_path):
    workflow, _ = _report_workflow(tmp_path, """
      <OutputFile>nested/report.daily.xlsx</OutputFile><BatchMode value="True"/>
      <GroupField>Region</GroupField><FilenameModifier>Append</FilenameModifier><DataField>Table</DataField>
    """, [["West", 9], ["East", 3], ["West", 7]])

    _, destinations = _deliver(workflow, tmp_path, "xlsx-table-v1")
    for directory in destinations:
        expected = {"report.dailyEast.xlsx": [3], "report.dailyWest.xlsx": [9, 7]}
        assert {file.name for file in directory.glob("*.xlsx")} == expected.keys()
        for name, values in expected.items():
            assert pd.read_excel(directory / name)["Value"].tolist() == values


def test_grouped_basic_html_renders_each_table_in_group_order(tmp_path):
    workflow, table = _report_workflow(tmp_path, """
      <OutputFile>report.html</OutputFile><DataField>Table</DataField>
    """, [["West", "later"], ["East", "<first>"], ["West", "last"]])

    phase_one, destinations = _deliver(workflow, tmp_path, "html-draft-v1")
    snippets = phase_one.node_results[table].outputs["Output"]
    assert snippets["Region"].tolist() == ["East", "West"]
    html = (destinations[0] / "report.html").read_text(encoding="utf-8")
    tables = re.findall(r"<table\b.*?</table>", html, re.S)
    assert len(tables) == 2
    assert html.index("&lt;first&gt;") < html.index("later") < html.index("last")
    for output in destinations[1:]:
        generated = (output / "report.html").read_text(encoding="utf-8")
        assert re.findall(r"<table\b.*?</table>", generated, re.S) == tables
