"""Standalone package integration with Wave 1 interface contracts."""
import importlib
import sqlite3

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.workflow_generator import WorkflowBuilder

from test_sink_macro_effects import compile_run, macro_call, macro_input, node, render, write_macro


def app(builder, tmp_path, runtime, containers=()):
    return XmlWorkflowParser().parse_xml(render(builder, "<ModuleType>Wizard</ModuleType>" + runtime,
                                                containers), tmp_path / "app.yxwz")


def question(name, default, kind="TextBox"):
    return f"<Question><Type>{kind}</Type><Name>{name}</Name><Default>{default}</Default></Question>"


def action(kind, destination, content):
    return f"<Action><Type>{kind}</Type><Destination>{destination}</Destination>{content}</Action>"


@pytest.mark.parametrize("anchor", ["Input", "Input14"])
def test_macro_field_map_is_applied_at_boundary(tmp_path, monkeypatch, anchor):
    child = WorkflowBuilder()
    src = macro_input(child, anchor, ["declared"])
    result = child.add_formula([("doubled", "Int64", "8", "[declared] * 2")])
    out = node(child, "MacroOutput", "<Name>Output</Name>")
    child.connect(src, result)
    child.connect(result, out)
    builder = WorkflowBuilder()
    call = macro_call(builder, write_macro(tmp_path, child, "Mapped"), f'<Value name="Input.{anchor}">declared=actual</Value>')
    builder.connect(builder.add_text_input(["actual", "extra"], [[3, "keep"]]), call, target_anchor=anchor)
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "call.yxmd")
    canonical = run_workflow_graph(workflow, WorkflowContext()).node_results[str(call)].outputs["Output"]
    artifact, runner, config = compile_run(workflow, tmp_path, monkeypatch)
    generated = runner.run_pipeline(config)["frames"][artifact.manifest["terminal_keys"][str(call)]["Output"]]
    assert list(generated.columns) == ["declared", "extra", "doubled"]
    assert generated.to_dict("records") == canonical.to_dict("records") == [
        {"declared": 3, "extra": "keep", "doubled": 6},
    ]


@pytest.mark.parametrize("level", [0, 2])
def test_conditional_action_and_inverted_container_remain_dynamic(tmp_path, monkeypatch, level):
    builder = WorkflowBuilder()
    src = builder.add_text_input(["x"], [[3]])
    formula = builder.add_formula([("y", "Int64", "8", "[x] + 1")])
    container = node(builder, "ToolContainer", '<Disabled value="True"/>')
    macro = WorkflowBuilder()
    macro.connect(macro_input(macro, fields=["x", "y"]), macro.add_csv_output("guarded.csv"))
    output = macro_call(builder, write_macro(tmp_path, macro, "GuardedSink"))
    builder.connect(src, formula)
    builder.connect(formula, output)
    disable = action("UpdateValueFormula", f"{container}/Disabled/@value", "<Expression>! [Enabled]</Expression>")
    replace = action("UpdateValueFormula", f"{formula}/FormulaFields/FormulaField/@expression",
                     "<Expression>'[x] * 10'</Expression>")
    runtime = (
        "<Questions>" + question("Enabled", "False", "CheckBox") + question("Change", "False", "CheckBox")
        + question("unused", "") + "</Questions><Actions><NoCondition><True>" + disable
        + "</True></NoCondition><Condition><Expression>[Change]</Expression><True>" + replace
        + "</True><False/></Condition></Actions>"
    )
    workflow = app(builder, tmp_path, runtime, [(container, [formula, output])])
    artifact, runner, config = compile_run(workflow, tmp_path, monkeypatch, level=level)
    expected_source = artifact.source
    assert "unused" in config["parameters"]
    for enabled, change, expected in [(False, True, None), (True, False, 4), (True, True, 30)]:
        config["parameters"].update(enabled=enabled, change=change)
        runner.run_pipeline(config)
        path = tmp_path / "guarded.csv"
        if expected is None:
            assert not path.exists()
        else:
            assert pd.read_csv(path)["y"].tolist() == [expected]
            path.unlink()
    assert (tmp_path / "package/pipeline.py").read_text(encoding="utf-8") == expected_source


def test_dynamic_select_and_sqlite_query_compile_once(tmp_path, monkeypatch):
    path = tmp_path / "input.sqlite"
    with sqlite3.connect(path) as database:
        database.execute("CREATE TABLE items (a INTEGER, b TEXT)")
        database.executemany("INSERT INTO items VALUES (?, ?)", [(1, "one"), (2, "two")])
    builder = WorkflowBuilder()
    reader = node(builder, "LockInInput", f"<Connection>{path.as_posix()}</Connection><Query>SELECT a, b FROM items</Query>")
    selection = node(builder, "Select",
                     '<SelectFields><SelectField field="a" selected="True"/><SelectField field="b" selected="True"/>'
                     '<SelectField field="*Unknown" selected="False"/></SelectFields>')
    builder.connect(reader, selection)
    query = action("UpdateValue", f"{reader}/Query", "<Variable>query</Variable>")
    select = action("UpdateRawXml", "-1/SelectFields", "<ToolId>9</ToolId><Expression>[fields]</Expression>")
    builder.connect(9, selection, source_anchor="Action", target_anchor="Action")
    payload = '&lt;SelectField field="a" selected="True"/&gt;'
    workflow = app(builder, tmp_path, "<Questions>" + question("query", "SELECT a, b FROM items")
                   + question("fields", payload) + "</Questions><Actions><NoCondition><True>" + query + select
                   + "</True></NoCondition></Actions>")
    artifact, runner, config = compile_run(workflow, tmp_path, monkeypatch)
    for query_text, field, expected in [
        ("SELECT a, b FROM items WHERE a = 1", "a", {"a": 1}),
        ("SELECT a, b FROM items WHERE a = 2", "b", {"b": "two"}),
    ]:
        config["parameters"].update(query=query_text, fields=f'<SelectField field="{field}" selected="True"/>')
        frame = runner.run_pipeline(config)["frames"][artifact.manifest["terminal_keys"][str(selection)]["Output"]]
        assert frame.to_dict("records") == [expected]
    assert (tmp_path / "package/pipeline.py").read_text(encoding="utf-8") == artifact.source


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("engine", ["phase1", 2])
def test_defers_nested_native_email_until_all_nodes_succeed(tmp_path, monkeypatch, fail, engine):
    from alteryx2python.tools import delivery

    sent = []
    if engine == "phase1":
        monkeypatch.setattr(delivery, "deliver_native_email", lambda frame, *args, **kwargs: sent.append(frame.copy()) or [])
    inner = WorkflowBuilder()
    email = node(inner, "Email", "<From>test@example.com</From><To>user@example.com</To>"
                 "<Subject>test</Subject><Body>Report</Body>")
    inner.connect(macro_input(inner), email)
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Report"], [["body"]])
    barrier = node(builder, "BlockUntilDone", "")
    builder.connect(source, barrier)
    macro = macro_call(builder, write_macro(tmp_path, inner, "EmailOnly"))
    builder.connect(barrier, macro, source_anchor="Output")
    if fail:
        message = node(builder, "Message", "<When>First</When><Type>Error</Type><MessageExpression>'failed'</MessageExpression>")
        builder.connect(barrier, message, source_anchor="Output2")
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "caller.yxmd")
    if engine == "phase1":
        ctx = WorkflowContext({"delivery_profile": delivery.PROFILE, "output_dir": tmp_path})
        run = lambda: run_workflow_graph(workflow, ctx)
    else:
        _, runner, _ = compile_run(workflow, tmp_path, monkeypatch, delivery_profile=delivery.PROFILE)
        output_dir = tmp_path / "drafts"
        active = importlib.import_module("package.io_utils").load_config(input_dir=tmp_path, output_dir=output_dir)
        run = lambda: runner.run_pipeline(active)
    if fail:
        with pytest.raises(ValueError, match="failed"):
            run()
    else:
        run()
    if engine == "phase1":
        assert len(sent) == (0 if fail else 1)
        assert not ctx.native_email_queue
    else:
        assert len(list(output_dir.glob("*.eml"))) == (0 if fail else 1)


def test_python_output_port_one_routes_to_both_edges(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["x"], [[4]])
    python = node(builder, "JupyterCode", """<productionModeScript><![CDATA[
from ayx import Alteryx
frame = Alteryx.read("#1")
frame["twice"] = frame["x"] * 2
Alteryx.write(frame, 1)
]]></productionModeScript>""")
    builder.connect(source, python, target_anchor="#1")
    for anchor in ("Output", "Output1"):
        builder.connect(python, builder.add_csv_output(f"{anchor}.csv"), source_anchor=anchor)
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "python.yxmd")
    artifact, runner, config = compile_run(workflow, tmp_path, monkeypatch)
    runner.run_pipeline(config)
    for anchor in ("Output", "Output1"):
        assert pd.read_csv(tmp_path / f"{anchor}.csv")["twice"].tolist() == [8]
    assert len([m for m in artifact.manifest["nodes"] if m["tool_type"] == "JupyterCode"]) == 1
    readable = ReadablePythonGenerator().generate(workflow)
    assert "Alteryx.write" not in readable.source
    builder.connect(python, builder.add_csv_output("missing.csv"), source_anchor="Output2")
    invalid = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "python.yxmd")
    for compiler in (ModularPackageGenerator(), ReadablePythonGenerator()):
        with pytest.raises(UnsupportedLowering, match="does not write outputs: Output2"):
            compiler.generate(invalid)


def test_scoped_wireless_parameters_and_action_validation(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    src = builder.add_text_input(["x"], [[3]])
    first = builder.add_formula([("a", "Int64", "8", "[x] + [#1]")])
    second = builder.add_formula([("b", "Int64", "8", "[a] + [#1]")])
    target = builder.add_csv_output("wireless.csv")
    builder.connect(src, first)
    builder.connect(first, second)
    builder.connect(second, target)
    builder.connect(90, first, source_anchor="Question", target_anchor="Question")
    builder.connect(91, second, source_anchor="Question", target_anchor="Question")
    runtime = '''<Questions>
        <Question><ToolId>90</ToolId><Type>NumericUpDown</Type><Name>alpha</Name><Default>1</Default></Question>
        <Question><ToolId>91</ToolId><Type>NumericUpDown</Type><Name>beta</Name><Default>2</Default></Question>
    </Questions><Actions><NoCondition><True><Action><Type>Error</Type>
        <Expression>[alpha] &lt; 0</Expression><Description>alpha must be positive</Description>
    </Action></True></NoCondition></Actions>'''
    from xml.etree import ElementTree as ET

    xml = ET.fromstring(render(builder, "<ModuleType>Wizard</ModuleType>" + runtime))
    for edge in xml.findall("./Connections/Connection"):
        if edge.find("Origin").get("Connection") == "Question":
            edge.set("name", "#1")
    workflow = XmlWorkflowParser().parse_xml(ET.tostring(xml, encoding="unicode"), tmp_path / "wireless.yxwz")
    artifact, runner, config = compile_run(workflow, tmp_path, monkeypatch)
    path = tmp_path / "wireless.csv"
    for alpha, beta in [(4, 8), (7, 3)]:
        config["parameters"].update(alpha=alpha, beta=beta)
        runner.run_pipeline(config)
        assert pd.read_csv(path).to_dict("records") == [{"x": 3, "a": 3 + alpha, "b": 3 + alpha + beta}]
    path.unlink()
    config["parameters"].update(alpha=-1)
    with pytest.raises(ValueError, match="alpha must be positive"):
        runner.run_pipeline(config)
    assert not path.exists()
    assert (tmp_path / "package/pipeline.py").read_text(encoding="utf-8") == artifact.source


def test_runtime_field_lists_and_ordered_scalar_options(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    rows = builder.add_text_input(["x", "y"], [[1, 2], [2, 1]])
    sort = node(builder, "Sort", '<SortInfo locale="0"><Field field="x" order="Ascending"/></SortInfo>')
    summarize = node(builder, "Summarize", '<SummarizeFields><SummarizeField field="x" action="First" rename="first"/></SummarizeFields>')
    sink = node(builder, "DbFileOutput", '<File FileFormat="0">saved.csv</File><FormatSpecificOptions>'
                '<HeaderRow>True</HeaderRow><Delimeter>,</Delimeter></FormatSpecificOptions>')
    builder.connect(rows, sort)
    builder.connect(sort, summarize)
    builder.connect(summarize, sink)
    writes = [
        action("UpdateRawXml", f"{sort}/SortInfo", "<Expression>[order]</Expression>"),
        action("UpdateRawXml", f"{summarize}/SummarizeFields", "<Expression>[summary]</Expression>"),
        action("UpdateValue", f"{sink}/File", "<Variable>filename</Variable>"),
        action("UpdateValue", f"{sink}/File", '<Variable>label</Variable><Replace value="True"/><ReplaceText>NAME</ReplaceText>'),
        action("UpdateValueFormula", f"{sink}/FormatSpecificOptions/Delimeter", "<Expression>[delimiter]</Expression>"),
    ]
    runtime = (
        "<Questions>" + question("order", '&lt;Field field="x" order="Ascending"/&gt;')
        + question("summary", '&lt;SummarizeField field="x" action="First" rename="first"/&gt;')
        + question("filename", "NAME.csv") + question("label", "saved") + question("delimiter", ",")
        + "</Questions><Actions><NoCondition><True>" + "".join(writes) + "</True></NoCondition></Actions>"
    )
    artifact, runner, config = compile_run(app(builder, tmp_path, runtime), tmp_path, monkeypatch)
    for field, delimiter, label in [("x", ";", "x_result"), ("y", "|", "y_result")]:
        config["parameters"].update(
            order=f'<Field field="{field}" order="Descending"/>',
            summary='<SummarizeField field="x" action="First" rename="first"/>'
                    '<SummarizeField field="y" action="First" rename="other"/>',
            filename="NAME.csv", label=label, delimiter=delimiter,
        )
        runner.run_pipeline(config)
        assert (tmp_path / f"{label}.csv").read_text().splitlines() == [
            f"first{delimiter}other", f"{2 if field == 'x' else 1}{delimiter}{1 if field == 'x' else 2}",
        ]
    assert (tmp_path / "package/pipeline.py").read_text(encoding="utf-8") == artifact.source
