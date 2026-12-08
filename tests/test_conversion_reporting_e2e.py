import json
import re
import subprocess
import sys
from email import policy
from email.parser import BytesParser
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.cli import main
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
    context = WorkflowContext({"delivery_profile": profile, "output_dir": first})
    phase_one = run_workflow_graph(workflow, context)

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

def test_shared_table_and_layout_feed_html_and_xlsx_and_draft(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    records = builder.add_text_input(["Value"], [["<sample>"], ["two"]])
    table = builder._node("PortfolioComposerTable", "<TableFields><Field name='Value'/></TableFields>", (200, 100))
    layout = builder._node("PortfolioComposerLayout", "<Orientation>Vertical</Orientation>", (300, 100))
    html = builder._node("PortfolioComposerRender", "<OutputFile>report.html</OutputFile><DataField>Layout</DataField>", (400, 100))
    xlsx = builder._node("PortfolioComposerRender", "<OutputFile>report.xlsx</OutputFile><DataField>Layout</DataField>", (400, 200))
    builder.connect(records, table)
    builder.connect(table, layout)
    builder.connect(layout, html)
    builder.connect(layout, xlsx)
    email = builder._node("Email", """
      <From>sender@example.test</From><To>first@example.test; second@example.test</To>
      <SMTPServerName>relay.example.test:25</SMTPServerName><Port>25</Port><Encryption>None</Encryption>
      <Subject>Report ready</Subject><Body>Layout</Body><BodyIsField value="True"/>
      <Attachments><Attachment>report.xlsx</Attachment><Attachment>report.html</Attachment></Attachments>
    """, (400, 300))
    builder.connect(layout, email)
    source = tmp_path / "mixed.yxmd"
    source.write_text(builder.render(), encoding="utf-8")
    workflow = XmlWorkflowParser().parse(source)

    def reject_smtp(*args, **kwargs):
        pytest.fail("Preflight and draft delivery must not open SMTP")

    monkeypatch.setattr("smtplib.SMTP", reject_smtp)
    monkeypatch.setattr("smtplib.SMTP_SSL", reject_smtp)
    scan = tmp_path / "scan"
    assert main(["scan-portfolio", str(source), "--output-dir", str(scan)]) == 0
    row, = json.loads((scan / "local-details.json").read_bytes())["rows"]
    assert row["compilation"]["status"] == "compiled"
    assert not row["blockers"]
    finding, = [finding for finding in row["findings"] if finding["category"] == "delivery_policy"]
    assert finding["node_id"] == str(email)
    assert "Email delivery setup" in (scan / "blocker-summary.md").read_text(encoding="utf-8")
    assert not list(scan.rglob("*.eml"))
    phase_one, destinations = _deliver(workflow, tmp_path, "html-draft-v1")
    assert list(phase_one.node_results[str(layout)].outputs) == ["Output"]
    for destination in destinations:
        assert "&lt;sample&gt;" in (destination / "report.html").read_text(encoding="utf-8")
        assert pd.read_excel(destination / "report.xlsx")["Value"].tolist() == ["<sample>", "two"]
        draft = BytesParser(policy=policy.default).parsebytes((destination / f"email-{email}.eml").read_bytes())
        assert draft["X-Unsent"] == "1"
        assert [mailbox.addr_spec for mailbox in draft["To"].addresses] == ["first@example.test", "second@example.test"]
        assert draft.get_body().get_content_type() == "text/html"
        assert "&lt;sample&gt;" in draft.get_body().get_content()
        assert [part.get_filename() for part in draft.iter_attachments()] == ["report.xlsx", "report.html"]
        for part in draft.iter_attachments():
            assert part.get_payload(decode=True) == (destination / part.get_filename()).read_bytes()


def test_rich_text_wraps_a_table_and_reports_unsupported_structure(tmp_path):
    builder = WorkflowBuilder()
    records = builder.add_text_input(["Value"], [["<table value>"]])
    table = builder._node("PortfolioComposerTable", "", (200, 100))
    rich = builder._node("PortfolioComposerText", r"""
      <HeaderMode value="True"/><HeaderField>Table</HeaderField><Position>Below</Position>
      <RichTextMode value="True"/><RichTextString><![CDATA[{\rtf1\ansi\ansicpg1252
      {\fonttbl{\f0\fnil\fcharset0 Microsoft Sans Serif;}}\viewkind4\uc1\pard\qc\b\f0\fs29
      \u38144?\u21806?\b0\par\ql\i\fs23 Quarter 1\i0\par}]]></RichTextString>
    """, (300, 100))
    render = builder._node("PortfolioComposerRender", """
      <OutputFile>wrapped.html</OutputFile><DataField>Table</DataField>
    """, (400, 100))
    builder.connect(records, table)
    builder.connect(table, rich)
    builder.connect(rich, render)
    source = tmp_path / "wrap.yxmd"
    workflow = XmlWorkflowParser().parse_xml(builder.render(), source)
    _, destinations = _deliver(workflow, tmp_path, None)
    for directory in destinations:
        report = (directory / "wrapped.html").read_text(encoding="utf-8")
        assert report.index("&lt;table value&gt;") < report.index("销售") < report.index("Quarter 1")
        assert '<p style="text-align:center">' in report and "<strong>" in report
        assert "font-size:11.5pt" in report and "<em>" in report

    source.write_text(builder.render().replace(r"\viewkind4", r"\pict"), encoding="utf-8")
    scan = tmp_path / "scan"
    assert main(["scan-portfolio", str(source), "--output-dir", str(scan)]) in {0, 1, 2}
    row, = json.loads((scan / "local-details.json").read_bytes())["rows"]
    assert row["compilation"]["status"] == "blocked"
    assert any(finding.get("node_id") == str(rich) and r"\pict" in finding["message"]
               and "RichTextString" in finding.get("xml_snippet", "") for finding in row["blockers"])


@pytest.mark.parametrize(("modifier", "label", "relative_target"), [
    ("ReplaceFile", "North", "configured/North.xlsx"),
    ("ReplacePath", "other/North.xlsx", "other/North.xlsx"),
])
def test_render_filename_modes_preserve_or_replace_saved_directory(tmp_path, modifier, label, relative_target):
    for engine in ("phase-one", "package", "single-file"):
        location = tmp_path / engine
        location.mkdir()
        workflow, _ = _report_workflow(location, f"""
          <OutputFile>configured/report.xlsx</OutputFile><BatchMode value="True"/>
          <GroupField>Region</GroupField><FilenameModifier>{modifier}</FilenameModifier><DataField>Table</DataField>
        """, [[label, 17], [label, 29]])
        if engine == "phase-one":
            run_workflow_graph(workflow, WorkflowContext({"input_dir": location, "use_workflow_output_paths": True}))
        else:
            if engine == "package":
                package = location / "package"
                ModularPackageGenerator().generate(workflow).write(package)
                executable = package / "cli.py"
            else:
                executable = location / "standalone.py"
                ReadablePythonGenerator().generate(workflow).write(executable)
            completed = subprocess.run([sys.executable, "-I", str(executable), "--input-dir", str(location),
                                        "--use-workflow-output-paths"], capture_output=True, text=True, timeout=40)
            assert completed.returncode == 0, completed.stderr
        assert [path.relative_to(location).as_posix() for path in location.rglob("*.xlsx")] == [relative_target]
        assert pd.read_excel(location / relative_target)["Value"].tolist() == [17, 29]


@pytest.mark.parametrize("error_count", [0, 1, 2])
def test_ordinary_email_and_events_have_separate_triggers(tmp_path, error_count):
    failure = bool(error_count)
    builder = WorkflowBuilder()
    records = builder.add_text_input(["Report"], [["<p>ordinary body</p>"]])
    ordinary = builder._node("Email", """
       <From>sender@example.test</From><To>recipient@example.test</To>
       <Subject>ordinary</Subject><Body>Report</Body>
    """, (200, 100))
    builder.connect(records, ordinary)
    for index in range(error_count):
        error_type = "Error" if error_count > 1 else "ErrorStop"
        error = builder._node("Message", f"""
          <When>First</When><Type>{error_type}</Type><MessageExpression>"expected failure {index + 1}"</MessageExpression>
        """, (400, 100 + index * 40))
        builder.connect(records, error)
    document = ET.fromstring(builder.render())
    if error_count > 1:
        ET.SubElement(document.find("Properties"), "CancelOnError", value="False")
    events = ET.SubElement(document.find("Properties"), "Events")
    for when, enabled, title in [("AfterNoErrors", True, "success event"),
                                 ("AfterError", True, "failure event"), ("AfterRun", False, "disabled event")]:
        event = ET.SubElement(events, "Event", Enabled=str(enabled))
        ET.SubElement(event, "When").text = when
        ET.SubElement(event, "SendMail", value="True")
        ET.SubElement(event, "email_SMTPServer").text = "relay.example.test:25"
        ET.SubElement(event, "email_From").text = "sender@example.test"
        ET.SubElement(event, "email_To").text = "recipient@example.test"
        ET.SubElement(event, "email_Subject").text = "%AppName%: %Module% - %NumErrors% Errors" if when == "AfterError" else title
        ET.SubElement(event, "email_Body").text = "Errors: %NumErrors%\nConversion errors: %NumConvErrors%\nWarnings: %Warnings%\n%OutputLog%"
    source = tmp_path / "email-timing.yxmd"
    workflow = XmlWorkflowParser().parse_xml(ET.tostring(document, encoding="unicode"), source)
    profile = "html-draft-v1"
    phase_one = tmp_path / "phase-one"
    context = WorkflowContext({"delivery_profile": profile, "output_dir": phase_one})
    if failure:
        with pytest.raises(Exception, match="expected failure"):
            run_workflow_graph(workflow, context)
    else:
        run_workflow_graph(workflow, context)
    package = tmp_path / "package"
    ModularPackageGenerator().generate(workflow, delivery_profile=profile).write(package)
    script = tmp_path / "standalone.py"
    ReadablePythonGenerator().generate(workflow, delivery_profile=profile).write(script)
    destinations = (phase_one, tmp_path / "package-output", tmp_path / "standalone-output")
    for executable, directory in zip((package / "cli.py", script), destinations[1:], strict=True):
        result = subprocess.run([sys.executable, "-I", str(executable), "--output-dir", str(directory)],
                                capture_output=True, text=True, timeout=40)
        assert (result.returncode != 0) == failure, result.stderr
    names = {"event-1.eml": f"email-timing: email-timing - {error_count} Errors"} if failure else {
        f"email-{ordinary}.eml": "ordinary", "event-0.eml": "success event",
    }
    for directory in destinations:
        drafts = {file.name: BytesParser(policy=policy.default).parsebytes(file.read_bytes())["Subject"]
                  for file in directory.glob("*.eml")}
        assert drafts == names
        if failure:
            message = BytesParser(policy=policy.default).parsebytes((directory / "event-1.eml").read_bytes())
            body = message.get_body().get_content()
            assert f"Errors: {error_count}" in body and "Conversion errors: 0" in body and "Warnings: 0" in body
            assert all(f"expected failure {index + 1}" in body for index in range(error_count))
            assert "%OutputLog%" not in body

def test_shared_report_fragment_crosses_macro_boundary_in_phase_one(tmp_path):
    from openpyxl import load_workbook
    from test_sink_macro_effects import macro_call, macro_input, write_macro

    child = WorkflowBuilder()
    source = macro_input(child)
    sink = child._node("PortfolioComposerRender", "<OutputFile>nested.xlsx</OutputFile>", (200, 100))
    child.connect(source, sink)
    name = write_macro(tmp_path, child, "NestedRender")

    parent = WorkflowBuilder()
    records = parent.add_text_input(["Value"], [[17]])
    table = parent._node("PortfolioComposerTable",
                         '<TableMode>Basic</TableMode><TableFields><Field name="Value"/></TableFields>',
                         (200, 100))
    parent.connect(records, table)
    parent.connect(table, macro_call(parent, name))
    workflow = XmlWorkflowParser().parse_xml(parent.render(), tmp_path / "nested.yxmd")
    _, destinations = _deliver(workflow, tmp_path, None)
    for directory in destinations:
        workbook = load_workbook(directory / "nested.xlsx", read_only=True)
        try:
            assert list(workbook.active.values) == [("Value",), (17,)]
        finally:
            workbook.close()
