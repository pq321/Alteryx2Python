"""Regression cases for the reviewed conversion and analysis contracts."""
import base64
from argparse import Namespace
import ast
import inspect
import io
import json
import subprocess
import sys

import pandas as pd
import pytest

from alteryx2python.cli import _inspect_command, _format_inspect_summary
from alteryx2python._source_checkpoint import CheckpointCompatibilityError
from alteryx2python.diagnostics import deduplicate_blockers, compiler_blocker
from alteryx2python.generator.config_extractor import validate_event_email
from alteryx2python.generator.macro_sources import _package_definition_key
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.python_tool import lower_python_script, saved_python_script
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.generator.source_linker import RemoveTracing, SourceLinker, UnsupportedLowering
from alteryx2python.ir.models import EdgeIR, NodeIR
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.portfolio import ANALYSIS_CONTRACT_VERSION, scan_portfolio
from alteryx2python.runtime.scheduling import SchedulingConflictError, _barrier_component, scheduling_dependencies
from alteryx2python.tools.crosstab import _cross_aggregate, crosstab_methods, pivot_crosstab
from alteryx2python.tools.delivery import PROFILE, render_options, render_report, smtp_endpoint
from alteryx2python.tools.report_fragments import report_fragment, report_html, report_operation, rich_text_block
from alteryx2python.workflow_audit import _event_checks
from alteryx2python.workflow_generator import WorkflowBuilder

from test_conversion_reporting_e2e import _deliver
from test_sink_macro_effects import macro_call, macro_input, node, render, write_macro


def _dependencies(nodes, connections):
    tools = [NodeIR(name, name, kind, kind, config) for name, kind, config in nodes]
    edges = [EdgeIR(str(index), before, port, after, inlet)
             for index, (before, port, after, inlet) in enumerate(connections)]
    return scheduling_dependencies(tools, edges)


def _precedes(pairs, start, stop):
    seen, pending = {start}, [start]
    while pending:
        before = pending.pop()
        upcoming = {after for a, after in pairs if a == before} - seen
        seen |= upcoming
        pending.extend(upcoming)
    return stop in seen


@pytest.mark.parametrize("controlled", [False, True])
def test_bot1_nested_barrier_waives_only_the_unreleased_join(controlled):
    nodes = [
        ("319", "CReWParallelBlockUntilDone", {}), ("322", "CReWLabelledBlockUntilDone", {}),
        ("321", "CReWLabelledBlockUntilDone", {}), ("control", "ControlContainer", {}),
        ("upper_formula", "Formula", {"container_id": "control"} if controlled else {}),
        ("266", "Formula", {}), ("265", "Filter", {}), ("274", "Formula", {}),
        ("271", "Formula", {}), ("275", "Union", {}), ("294", "Formula", {}),
        ("310", "Formula", {}), ("269", "Formula", {}), ("lower_count", "CountRecords", {}),
    ]
    connections = [
        ("319", "Output1", "322", "Input"), ("319", "Output2", "321", "Input"),
        ("322", "Output1", "control" if controlled else "upper_formula", "Control" if controlled else "Input"),
        ("upper_formula", "Output", "275", "Input"),
        ("322", "Output2", "266", "Input"), ("266", "Output", "265", "Input"),
        ("321", "Output1", "274", "Input"), ("274", "Output", "271", "Input"),
        ("271", "Output", "275", "Input"), ("275", "Output", "294", "Input"),
        ("294", "Output", "310", "Input"), ("310", "Output", "269", "Input"),
        ("321", "Output2", "lower_count", "Input"),
    ]
    pairs = _dependencies(nodes, connections)
    assert ("269", "266") not in pairs
    assert _precedes(pairs, "upper_formula", "266")
    assert _precedes(pairs, "265", "321")
    assert _precedes(pairs, "269", "lower_count")
    assert pairs == _dependencies(nodes[::-1], connections[::-1])


def test_nested_barrier_keeps_order_after_shared_late_release():
    nodes = [("A", "BlockUntilDone", {}), ("B", "BlockUntilDone", {})]
    nodes += [(name, "Formula", {}) for name in ("a2", "x", "y")]
    connections = [
        ("A", "Output", "B", "Input"), ("A", "Output2", "a2", "Input"),
        ("B", "Output", "x", "Input"), ("B", "Output2", "y", "Input"),
        ("a2", "Output", "x", "Input"), ("a2", "Output", "y", "Input"),
    ]
    pairs = _dependencies(nodes, connections)
    assert _precedes(pairs, "a2", "x")
    assert _precedes(pairs, "x", "y")


def test_peer_barrier_cycle_cannot_use_a_non_enclosing_witness():
    nodes = [("A", "BlockUntilDone", {}), ("B", "BlockUntilDone", {})]
    nodes += [(name, "Formula", {}) for name in ("a", "b", "c")]
    connections = [
        ("A", "Output", "a", "Input"), ("A", "Output2", "b", "Input"),
        ("B", "Output", "c", "Input"), ("B", "Output2", "a", "Input"),
        ("b", "Output", "c", "Input"),
    ]
    with pytest.raises(SchedulingConflictError) as failure:
        _dependencies(nodes, connections)
    assert set(failure.value.cycle) == {"a", "b", "c"}


def test_barrier_component_rejects_two_witnessed_but_conflicting_orders():
    inner_a, inner_b = ("inner_a", "Output2"), ("inner_b", "Output2")
    outer_a, outer_b = ("outer_a", "Output2"), ("outer_b", "Output2")
    hard = {("b", "c"), ("d", "a")}
    obligations = {("a", "b", inner_a), ("c", "d", inner_b), ("b", "c", outer_a), ("d", "a", outer_b)}
    enclosing = {inner_a: {outer_a}, inner_b: {outer_b}, outer_a: set(), outer_b: set()}
    assert _barrier_component(hard, obligations, enclosing) == (None, True)


def _python_result(script):
    linker = SourceLinker()
    lines, _ = lower_python_script(script, {"Input": "source"}, linker=linker)
    namespace = {}
    exec(linker.render() + "\n\ndef run(source):\n" + "\n".join("    " + line for line in lines), namespace)
    return namespace["run"](pd.DataFrame({"value": [42]}))


def test_python_named_read_and_metadata_overloads():
    result = _python_result("""
from ayx import Alteryx, Package
conn: str = '#1'
df = Alteryx.read(incoming_connection_name=conn)
metadata = Alteryx.readMetadata(conn)
assert metadata == Alteryx.readMetadata(df)
assert metadata == Alteryx.readMetadata(incoming_connection_name='#1')
Alteryx.write(df, 1)
""")
    assert result["value"].tolist() == [42]
    _python_result("conn = '#1'; conn = conn.upper(); assert Alteryx.readMetadata(conn) == Alteryx.readMetadata(1)")


def test_python_runtime_connections_and_api_aliases(tmp_path):
    package = tmp_path / "helpers"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "calc.py").write_text("def double(series): return series * 2")
    (package / "unused.py").write_text("raise AssertionError('not selected')")
    result = _python_result(f"""
import ayx as ax
from ayx.Alteryx import read as fetch
from ayx import Package as deps
deps.installPackages(["pandas", "numpy"])
assert deps.isPackageInstalled("pandas")
assert deps.getPackageVersion("pandas")
assert ax.Utils.extractDigitsFromString("v2.1") == "2.1"
assert ax.Utils.ExternalModuleLoader({str(package / "calc.py")!r}).importPythonModule().double(3) == 6
module = ax.Alteryx.importPythonModule({str(package)!r}, submodules=["calc"])
def local(conn):
    return fetch(conn, batch_size=20, debug=True)
frame = local(ax.Alteryx.getIncomingConnectionNames(debug=False)[0])
assert frame.equals(fetch(connection_name="#1"))
assert frame.equals(fetch(1, 20))
assert frame.equals(fetch(*['#1']))
assert frame.equals(fetch(**{{'incoming_connection_name': '#1'}}))
frame["value"] = module.calc.double(frame["value"])
ax.Alteryx.write(pandas_df=frame, outgoing_connection_number=1, columns=ax.Alteryx.readMetadata(frame), debug=True)
""")
    assert result["value"].tolist() == [84]
    with pytest.raises(ValueError, match="line 2.*#2.*Available inputs: #1"):
        _python_result("i = 2\nAlteryx.read(f'#{i}')")


@pytest.mark.parametrize("call", [
    "Alteryx.read('#1', mode='x')", "Alteryx.read('#1', incoming_connection_name='#1')",
    "Alteryx.read('#1', 20, False, 1)", "Alteryx.readMetadata(debug=False)",
])
def test_python_rejects_unverified_boundary_calls(call):
    with pytest.raises(UnsupportedLowering, match="unsupported signature"):
        _python_result(call)


def test_python_original_excerpt_notebook_and_same_line_blockers(tmp_path):
    builder = WorkflowBuilder()
    tool = node(builder, "JupyterCode", """
<productionModeScript><![CDATA[

Alteryx.read( 1 ); Alteryx.read( 1 ); Alteryx.read(password = 'offline-secret')
]]></productionModeScript>""")
    path = tmp_path / "bad-python.yxmd"
    path.write_text(builder.render(), encoding="utf-8")
    output = tmp_path / "portfolio"
    scan_portfolio([path], jobs=1, output_dir=output)
    local = (output / "local-details.json").read_text(encoding="utf-8")
    details = (output / "blocker-details.md").read_text(encoding="utf-8")
    public = (output / "shareable-summary.json").read_text(encoding="utf-8")
    assert '"script_line": 3' in local and f'ToolID=\\"{tool}\\"' in local
    assert '"script_col": 0' in local and '"script_col": 19' in local
    assert "Alteryx.read( 1 )" in details and "offline-secret" not in details + local
    assert "script_excerpt" not in public and "Alteryx.read( 1 )" not in public

    script = saved_python_script({"notebook": {"cells": [
        {"cell_type": "code", "source": ["# first\n"]},
        {"cell_type": "markdown", "source": ["text"]},
        {"cell_type": "code", "source": ["\n", "Alteryx.read(\n    1\n)\n"]},
    ]}})
    errors = []
    lower_python_script(script, {}, audit_errors=errors)
    [finding] = deduplicate_blockers([compiler_blocker(error, "lower") for error in errors])
    assert (finding["script_cell"], finding["script_cell_line"], finding["script_cell_end_line"]) == (3, 2, 4)
    assert finding["script_excerpt"] == "Alteryx.read(\n    1\n)"


def test_rtf_color_scope_and_layout_empty_schema():
    block = rich_text_block(r"{\rtf1{\colortbl;\red255\green0\blue0;\red0\green0\blue255;}"
                            r"\cf1 red{\cf2 blue}\pard red\plain default\cf0 auto}")
    assert [(item["text"], item["color"]) for item in block["paragraphs"][0]["runs"]] == [
        ("red", "#ff0000"), ("blue", "#0000ff"), ("red", "#ff0000"), ("defaultauto", None),
    ]
    assert "color:#0000ff" in block["html"]
    with pytest.raises(ValueError, match="color"):
        rich_text_block(r"{\rtf1{\colortbl;\red256;}\cf1 bad}")
    fragment = json.dumps({"report_blocks": [block]})
    run, args = report_operation("PortfolioComposerLayout", {"grouping_mode": "PerRun", "layout_fields": ["Text"]})
    output = run(pd.DataFrame({"Text": [fragment, fragment]}), *args)
    assert len(report_fragment(output["Layout"][0])["report_blocks"]) == 2
    run, args = report_operation("PortfolioComposerLayout", {
        "grouping_mode": "PerGroup", "grouping_fields": ["Group"], "layout_fields": ["Text"],
    })
    assert run(pd.DataFrame(columns=["Group", "Text"]), *args).columns.tolist() == ["Group", "Layout"]
    with pytest.raises(ValueError, match="schema"):
        run(pd.DataFrame(), *args)
    with pytest.raises(ValueError, match="group fields"):
        run(pd.DataFrame(columns=["Text"]), *args)
    with pytest.raises(ValueError, match="Report field"):
        run(pd.DataFrame(columns=["Group"]), *args)
    with pytest.raises(NotImplementedError):
        report_operation("PortfolioComposerLayout", {"grouping_mode": "PerGroup"})


def _chart_xml(kind="Column", *, separate=True, watermark="None", combination=False):
    count = 2 if kind == "Pie" else 3
    fields = ["Total ", "[None]"] if kind == "Pie" else ["Total ", "[None]", "Other"]
    return f"""
      <ChartType>{kind}</ChartType><GroupingFields/><LabelField>Label</LabelField>
      <GeneralStyles ChartSizeW="320" ChartSizeH="225" ChartTitle="Results"/>
      <ChartTypeStyles ShowChartLegend="true" LegendSeparateImage="{str(separate).lower()}"
                       LegendPosition="Bottom" TransposeData="Record"/>
      <StylesSeries1 SeriesColor="#00488c"/><StylesSeries3 SeriesColor="#b30023"/>
      <WatermarkStyles UseWatermark="{watermark}" WatermarkText="Sample" WatermarkOpacity="60"/>
      <AllowMultiple value="true"/><CombinationChart value="{str(combination).lower()}"/>
      <SeriesList numSeries="{count}">
        {''.join(f'<Series{i}><Y_ValueField><![CDATA[{name}]]></Y_ValueField></Series{i}>' for i, name in enumerate(fields, 1))}
      </SeriesList>"""


@pytest.mark.parametrize("kind", ["Pie", "Column", "Bar", "Line", "Stacked", "Area"])
def test_legacy_chart_designer_shape_and_fragment_consumers(tmp_path, kind):
    Image = pytest.importorskip("PIL.Image")
    builder = WorkflowBuilder()
    chart = node(builder, "AlteryxReportChartGui", _chart_xml(kind))
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "chart.yxmd")
    config = next(tool.config["normalized"] for tool in workflow.nodes if tool.node_id == str(chart))
    run, args = report_operation("AlteryxReportChartGui", config)
    frame = pd.DataFrame({"Label": ["A", "B", "C"], "Total ": [2, 3, 4], "Other": [4, 1, 2]})
    result = run(frame, *args)
    assert result.columns.tolist() == ["Chart", "Legend"]
    images = [report_fragment(result[column][0])["report_blocks"][0] for column in result]
    for block in images:
        assert block["mime"] == "image/png"
        assert Image.open(io.BytesIO(base64.b64decode(block["data_b64"]))).size[0] == 320
    assert result.equals(run(frame, *args))
    assert "data:image/png;base64," in report_html(result["Legend"][0])
    assert result.equals(run(frame, *report_operation("AlteryxReportChartGui", {
        **config, "watermark_styles": {"UseWatermark": "None", "WatermarkText": "Different"},
    })[1]))
    with pytest.raises(NotImplementedError, match="combination"):
        report_operation("AlteryxReportChartGui", {**config, "combination_chart": "true"})
    with pytest.raises(NotImplementedError, match="table fragments"):
        render_report(result, tmp_path / "bad.xlsx", render_options({"output_file": "bad.xlsx", "data_field": "Chart"}))


def test_pdf_pages_and_chart_through_both_standalone_generators(tmp_path):
    pytest.importorskip("PIL.Image")
    pytest.importorskip("reportlab")
    PdfReader = pytest.importorskip("pypdf").PdfReader
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Label", "Total ", "Other"], [["A", "2", "4"], ["B", "3", "2"]])
    chart = node(builder, "AlteryxReportChartGui", _chart_xml(watermark="Text"))
    renderer = node(builder, "PortfolioComposerRender", """
        <OutputFile>charts.pdf</OutputFile><DataField>Chart</DataField>
        <PaperType Width="200" Height="300" Left="24" Right="26" Top="18" Bottom="18"/>
        <PortraitMode value="False"/>
        <DefaultStyles><Style Name="Other"/><Style Name="TextStyle" FontName="Verdana"
            FontSize="14" Justify="Left" ForeColor="#000088"/></DefaultStyles>
    """)
    builder.connect(source, chart)
    builder.connect(chart, renderer)
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "chart-pdf.yxmd")
    _, directories = _deliver(workflow, tmp_path, PROFILE)
    for directory in directories:
        pdf = PdfReader(directory / "charts.pdf")
        assert len(pdf.pages) == 1 and len(pdf.pages[0].images) == 1
        assert tuple(pdf.pages[0].mediabox) == (0, 0, 300, 200)

    entry = render_options({"output_file": "table.pdf", "data_field": "Report",
                            "paper_type": {"Width": 200, "Height": 200, "Top": 20, "Bottom": 20}})
    block = {"kind": "table", "data": [[f"row {index}"] for index in range(100)], "columns": ["row"], "header": True}
    rich = rich_text_block(r"{\rtf1{\colortbl;\red255\green0\blue0;}\cf1\b red}")
    report = pd.DataFrame({"Report": [json.dumps({"report_blocks": [rich, block]})]})
    path = tmp_path / "table.pdf"
    assert render_report(report, path, entry) == {path: None}
    pages = PdfReader(path).pages
    assert len(pages) > 1 and "red" in pages[0].extract_text() and "row 99" in pages[-1].extract_text()
    with pytest.raises(NotImplementedError, match="literal HTML"):
        render_report(pd.DataFrame({"Report": ["<b>literal</b>"]}), tmp_path / "literal.pdf", entry)
    assert not (tmp_path / "literal.pdf").exists()
    with pytest.raises(ValueError, match="no glyph"):
        render_report(pd.DataFrame({"Report": [json.dumps({"report_blocks": [
            {"kind": "text", "text": "你好"},
        ]})]}), tmp_path / "unicode.pdf", entry)


def test_batched_pdf_render_inside_a_macro_preserves_page_settings(tmp_path):
    pytest.importorskip("reportlab")
    PdfReader = pytest.importorskip("pypdf").PdfReader
    body = WorkflowBuilder()
    source = macro_input(body, fields=("Region", "Table"))
    sink = node(body, "PortfolioComposerRender", """
      <OutputFile>default.pdf</OutputFile><DataField>Table</DataField>
      <BatchMode value="True"/><GroupField>Region</GroupField><FilenameModifier>ReplaceFile</FilenameModifier>
      <PaperType Width="240" Height="360" Left="20" Right="20" Top="20" Bottom="20"/>
      <PortraitMode value="False"/>
    """)
    body.connect(source, sink)
    filename = write_macro(tmp_path, body, "WritePdf")
    parent = WorkflowBuilder()
    records = parent.add_text_input(["Region", "Value"], [["east", "17"], ["west", "23"]])
    table = node(parent, "PortfolioComposerTable", """
      <TableMode>Basic</TableMode><GroupingFields><Field name="Region"/></GroupingFields>
      <TableFields><Field name="Value"/></TableFields>
    """)
    parent.connect(records, table)
    parent.connect(table, macro_call(parent, filename))
    workflow = XmlWorkflowParser().parse_xml(parent.render(), tmp_path / "report-macro.yxmd")
    _, destinations = _deliver(workflow, tmp_path, None)
    for directory in destinations:
        for name, value in (("east", "17"), ("west", "23")):
            page = PdfReader(directory / f"{name}.pdf").pages[0]
            assert tuple(page.mediabox) == (0, 0, 360, 240)
            assert value in page.extract_text()


def test_app_pdf_filename_binding_keeps_page_settings_in_both_exports(tmp_path):
    pytest.importorskip("reportlab")
    PdfReader = pytest.importorskip("pypdf").PdfReader
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Value"], [[17]])
    table = node(builder, "PortfolioComposerTable", "<TableMode>Basic</TableMode>")
    sink = node(builder, "PortfolioComposerRender", """
      <OutputFile>saved.pdf</OutputFile><DataField>Table</DataField>
      <PaperType Width="280" Height="390" Left="24" Right="24" Top="20" Bottom="20"/>
      <PortraitMode value="False"/>
    """)
    builder.connect(source, table)
    builder.connect(table, sink)
    xml = render(builder, f"""
      <ModuleType>Wizard</ModuleType>
      <Questions><Question><Type>FileBrowse</Type><Name>report_path</Name><Default>saved.pdf</Default>
        <ToolId value="121"/></Question></Questions>
      <Actions><NoCondition><True><Action><Type>UpdateValue</Type><Variable>report_path</Variable>
        <ToolId value="122"/><Destination>{sink}/OutputFile</Destination>
      </Action></True></NoCondition></Actions>""")
    workflow = XmlWorkflowParser().parse_xml(xml, tmp_path / "bound.yxwz")
    package = tmp_path / "compiled"
    script = tmp_path / "readable.py"
    ModularPackageGenerator().generate(workflow).write(package)
    ReadablePythonGenerator().generate(workflow).write(script)
    for index, entry in enumerate((package / "cli.py", script)):
        out = tmp_path / f"output-{index}"
        process = subprocess.run([sys.executable, "-I", str(entry), "--output-dir", str(out),
                                  "--report-path", "updated.pdf"], capture_output=True, text=True, timeout=30)
        assert process.returncode == 0, process.stderr
        assert not (out / "saved.pdf").exists()
        page = PdfReader(out / "updated.pdf").pages[0]
        assert tuple(page.mediabox) == (0, 0, 390, 280)
        assert "17" in page.extract_text()


def test_crosstab_count_with_nulls_distinguishes_unobserved_buckets():
    frame = pd.DataFrame({"group": ["A", "A", "A", "B"], "head": ["foo", "foo", None, "bar"],
                          "data": [None, None, 8, 10]})
    result = pivot_crosstab(frame, ["group"], "head", "data",
                           crosstab_methods(["TotRow", "CountWithNulls", "Count", "TotCol"]), ",", None)
    assert result["Count_foo"].tolist() == [0.0, None, 0.0]
    assert result["CountWithNulls_foo"].tolist() == [2.0, None, 2.0]
    assert result["CountWithNulls__Null_"].tolist() == [1.0, None, 1.0]
    assert result["Total"].tolist() == [8.0, 10.0, 18.0]
    assert type(_cross_aggregate([None], "count")) is int


@pytest.mark.parametrize(("binding", "same"), [
    (r"<File>C:\data\table.xlsx|||Sheet</File><WorkingDir>D:\work</WorkingDir>", True),
    (r'<Attachment><Value value="D:\data\a.pdf"/></Attachment>', True),
    (r"<File>C:data.xlsx</File>", False),
    (r"<File>\data.xlsx</File>", False),
    (r'<File>C:\data.csv</File><Settings cmd_WorkingDir="relative"/>', False),
    (r'<Attachment><Value path="C:\%User.Directory%\file.pdf"/></Attachment>', False),
])
def test_macro_parent_salt_is_removed_only_for_absolute_bindings(tmp_path, binding, same):
    paths = [tmp_path / directory / "Report.yxmc" for directory in ("left", "right")]
    for path in paths:
        path.parent.mkdir()
        path.write_text(f"<AlteryxDocument><Configuration>{binding}</Configuration></AlteryxDocument>", encoding="utf-8")
    a, b = (_package_definition_key(path, tmp_path) for path in paths)
    assert (a == b) == same


def test_tool_container_placeholder_rejects_active_control_and_either_engine(tmp_path):
    builder = WorkflowBuilder()
    inert_parent = node(builder, "ToolContainer", "")
    control_parent = node(builder, "ControlContainer", "")
    for number, marker in enumerate([
        "", "", '<Configuration><Value name="ControlParams">factor=factor</Value></Configuration>',
        "<EngineSettings/>", '<EngineSettings Macro="active.yxmc"/>',
    ], 50):
        outside = '<EngineSettings EngineDll="active" />' if number == 53 else ""
        builder.nodes_xml.append(f'<Node ToolID="{number}"><GuiSettings/><Properties>{marker}</Properties>{outside}</Node>')
    xml = render(builder, containers=[(inert_parent, [50, 52, 53, 54]), (control_parent, [51])])
    workflow = XmlWorkflowParser().parse_xml(xml, tmp_path / "placeholders.yxmd")
    assert [tool.node_id for tool in workflow.nodes if tool.metadata.get("saved_metadata_placeholder")] == ["50"]


def test_static_smtp_validation_matches_runtime_endpoint_rules(monkeypatch):
    assert smtp_endpoint("[2001:db8::1]:587", "587") == ("2001:db8::1", 587)
    assert smtp_endpoint("2001:db8::1", "25") == ("2001:db8::1", 25)
    event = dict(sender="from@example.test", recipient="to@example.test", host="smtp.example.test:25",
                 port="587", security="StartTLS", dcm=False)
    assert not validate_event_email(event, None)["defects"]
    assert [item["code"] for item in validate_event_email(event, "html-smtp-v1")["defects"]] == ["invalid_smtp_endpoint"]
    monkeypatch.setenv("SMTP_PORT", "25")
    xml = """<AlteryxDocument><Properties><Events><Enabled value="True"/>
    <Event><EventType>Email</EventType><When>AfterError</When>
    <email_From>from@example.test</email_From><email_To>to@example.test</email_To>
    <email_SMTPServer>smtp.example.test:25</email_SMTPServer><email_Port>587</email_Port>
    </Event></Events></Properties></AlteryxDocument>"""
    findings = list(_event_checks(xml, validate_delivery=True, delivery_profile="html-smtp-v1"))
    assert any(item.get("reason_code") == "invalid_smtp_endpoint" and item["event_id"] == "0" for item in findings)


@pytest.mark.parametrize(("flag", "order"), [("", ["c", "b", "a"]), ("False", ["c", "b", "a"]),
                                            ("True", ["a", "b", "c"])])
def test_indb_stream_out_explicit_sort_or_unsorted_in_both_generators(tmp_path, flag, order):
    builder = WorkflowBuilder()
    data = builder.add_text_input(["Key", "Priority", "Label"], [["2", "20", "c"], ["1", "10", "b"], ["1", "20", "a"]])
    keys = '<Field field="Key" order="Ascending"/><Field field="Priority" order="Descending"/>'
    sort_xml = f'<Sort value="{flag}">{keys}</Sort>' if flag else keys
    stream = node(builder, "LockInStreamOut", f"<SortInfo>{sort_xml}</SortInfo>")
    builder.connect(data, stream)
    builder.connect(stream, builder.add_csv_output("order.csv"))
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "stream-out.yxmd")
    _, directories = _deliver(workflow, tmp_path, PROFILE)
    for directory in (tmp_path, *directories[1:]):
        assert pd.read_csv(directory / "order.csv")["Label"].tolist() == order


@pytest.mark.parametrize(("xml", "error"), [
    ('<SortRecords value="True"/>', "explicit ordered fields"),
    ('<SortRecords value="True"/><SortInfo><Field field="x"/></SortInfo>', "invalid or duplicate"),
    ('<SortRecords value="False"/><PreSQL>SELECT 1</PreSQL>', "active PreSQL"),
    ('<PostSQL><Sql>SELECT 1</Sql></PostSQL>', "active PostSQL"),
])
def test_indb_stream_out_blocks_implicit_sort_and_active_sql(tmp_path, xml, error):
    from alteryx2python.tools.indb import stream_out_options

    builder = WorkflowBuilder()
    node(builder, "LockInStreamOut", xml)
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "stream-out.yxmd")
    with pytest.raises((ValueError, NotImplementedError), match=error):
        stream_out_options(workflow.nodes[0].config["normalized"])


def _deliver_warnings(value, context):
    def callback(fn, *, warn):
        fn("positional")
        warn("keyword")

    def shadow(context):
        return context.upper()

    callback(context.record_warning, warn=context.record_warning)
    context.record_warning("direct")
    return shadow(value)


def _escape_context(value, context):
    return context.runtime_config


def test_source_linker_orders_future_imports_and_preserves_warning_callbacks():
    linker = SourceLinker()
    linker.imports.update({"from collections import deque", "from __future__ import generator_stop"})
    tracing = RemoveTracing()
    tree = tracing.apply(ast.parse(inspect.getsource(_deliver_warnings)).body[0])
    tree.args.args.pop()  # The outer adapter context is not exported.
    linker.definitions[tree.name] = ast.unparse(linker.bind_globals(tree, tracing.globals()))
    source = linker.render()
    assert source.index("from __future__ import generator_stop") < source.index("from collections import deque")
    namespace = {}
    exec(source, namespace)
    with pytest.warns(RuntimeWarning) as records:
        assert namespace[tree.name]("local context") == "LOCAL CONTEXT"
    assert [str(item.message) for item in records] == ["positional", "keyword", "direct"]
    with pytest.raises(UnsupportedLowering, match="context.runtime_config"):
        RemoveTracing().apply(ast.parse(inspect.getsource(_escape_context)).body[0])


def test_inspect_summary_uses_portfolio_blockers_and_preserves_filter_expression(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["value"], [[1]])
    expression = "  // preserved comment\n/* no condition */  "
    filter_id = node(builder, "Filter", f"<Mode>Custom</Mode><Expression><![CDATA[{expression}]]></Expression>"
                     "<Password>private-test-value</Password>")
    builder.connect(source, filter_id)
    builder.connect(filter_id, builder.add_csv_output("filtered.csv"), source_anchor="True")
    path = tmp_path / "bad-filter.yxmd"
    path.write_text(builder.render(), encoding="utf-8")
    directory = tmp_path / "inspect"
    report, status = _inspect_command(Namespace(workflow=str(path), summary=True, compact=False,
                                               output_dir=directory, answers=None, macro_root=[]))
    assert status == 2
    finding = next(item for item in report["blockers"] if item.get("expression") == expression)
    assert finding["tool_type"] == "Filter" and finding["node_id"] == str(filter_id)
    assert "private-test-value" not in finding["xml_snippet"] and "[REDACTED]" in finding["xml_snippet"]
    assert f"Node {filter_id} Filter" in _format_inspect_summary(report)
    assert expression in (directory / "blocker-details.md").read_text(encoding="utf-8")

    answers = tmp_path / "answers.json"
    answers.write_text("{}", encoding="utf-8")
    specialized, _ = _inspect_command(Namespace(workflow=str(path), summary=True, compact=False,
                                                output_dir=tmp_path / "specialized", answers=answers, macro_root=[]))
    assert "dynamic with supplied defaults" in _format_inspect_summary(specialized)


def test_inspect_macro_root_resolves_and_locates_child_blocker(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    body = WorkflowBuilder()
    source = macro_input(body)
    tool = node(body, "Filter", "<Mode>Custom</Mode><Expression>/* missing */</Expression>")
    body.connect(source, tool)
    out = node(body, "MacroOutput", "<Name>Output</Name>")
    body.connect(tool, out, source_anchor="True")
    filename = write_macro(root, body, "ExternalChecks")

    parent = WorkflowBuilder()
    source = parent.add_text_input(["value"], [[1]])
    call = macro_call(parent, filename)
    parent.connect(source, call)
    parent.connect(call, parent.add_csv_output("selected.csv"))
    path = tmp_path / "with-macro.yxmd"
    path.write_text(parent.render(), encoding="utf-8")
    directory = tmp_path / "inspect"
    result, _ = _inspect_command(Namespace(workflow=str(path), summary=True, compact=False,
                                          output_dir=directory, answers=None, macro_root=[root]))
    blocker = next(item for item in result["blockers"] if item.get("tool_type") == "Filter")
    assert blocker["source"] == str(root / filename)
    assert blocker["macro_call_path"] == [str(call)] and "/* missing */" in blocker["xml_snippet"]
    assert not any(item["category"] == "missing_macro" for item in result["blockers"])


def test_inspect_email_profile_is_a_policy_notice_not_a_conversion_blocker(tmp_path):
    builder = WorkflowBuilder()
    data = builder.add_text_input(["Value"], [[1]])
    email = node(builder, "Email", "<From>from@example.test</From><To>to@example.test</To>")
    builder.connect(data, email)
    path = tmp_path / "email.yxmd"
    path.write_text(builder.render(), encoding="utf-8")
    report, status = _inspect_command(Namespace(workflow=str(path), summary=True, compact=False,
                                               output_dir=tmp_path / "inspect", answers=None, macro_root=[]))
    assert status == 0 and not report["blockers"]
    assert [item["tool_type"] for item in report["delivery_policy"]] == ["Email"]
    assert report["delivery_policy"][0]["code"] == "email_draft_default"
    assert "Delivery policy: 1" in _format_inspect_summary(report)


def test_checkpoint_v3_cannot_resume_but_rescan_adopts_v4(tmp_path):
    builder = WorkflowBuilder()
    builder.add_text_input(["value"], [[1]])
    workflow = tmp_path / "scan.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    output = tmp_path / "scan"
    scan_portfolio([workflow], jobs=1, output_dir=output)
    metadata = output / "checkpoint-metadata.json"
    saved = json.loads(metadata.read_text(encoding="utf-8"))
    assert saved["analysis_contract"] == ANALYSIS_CONTRACT_VERSION == 4
    metadata.write_text(json.dumps({**saved, "analysis_contract": 3}), encoding="utf-8")
    with pytest.raises(CheckpointCompatibilityError, match="analysis_contract.*saved 3, requested 4"):
        scan_portfolio([workflow], jobs=1, output_dir=output, resume=True)
    scan_portfolio([workflow], jobs=1, output_dir=output, rescan=True)
    assert json.loads(metadata.read_text(encoding="utf-8"))["analysis_contract"] == 4
