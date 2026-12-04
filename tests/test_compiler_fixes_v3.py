from __future__ import annotations

import ast
import importlib
import runpy
import sqlite3
import subprocess
import sys
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.audit_contracts import contract_root, node_contract_issues
from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator, UnsupportedLowering
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.tools.datetime import datetime_tool
from alteryx2python.tools.datetimenow import date_time_frame
from alteryx2python.tools.dbfileinput import _encoding, dbfileinput_tool
from alteryx2python.tools.dynamicreplace import dynamicreplace_tool
from alteryx2python.tools.filter import filter_tool
from alteryx2python.workflow_audit import audit_workflow
from alteryx2python.workflow_generator import WorkflowBuilder, escape


def _parse(builder, tmp_path, *, amp=False):
    root = ET.fromstring(builder.render())
    if amp:
        ET.SubElement(root.find("Properties"), "RunWithE2", value="True")
    return XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), tmp_path / "test.yxmd")


def _node(workflow, node_id):
    return next(node for node in workflow.nodes if node.node_id == str(node_id))


def _package(workflow, tmp_path, monkeypatch, name):
    artifact = ModularPackageGenerator().generate(workflow)
    for filename, source in artifact.files.items():
        if filename.endswith(".py"):
            ast.parse(source, filename=filename)
    artifact.write(tmp_path / name)
    monkeypatch.syspath_prepend(str(tmp_path))
    return artifact, importlib.import_module(name)


def _run(package, tmp_path, **overrides):
    io = importlib.import_module(f"{package.__name__}.io_utils")
    config = io.load_config(overrides=overrides, input_dir=tmp_path, output_dir=tmp_path / "output")
    return package.run_pipeline(config)


def _readable(workflow, tmp_path):
    path = tmp_path / "readable.py"
    ReadablePythonGenerator().generate(workflow).write(path)
    return runpy.run_path(str(path))["run_workflow"]


@pytest.mark.parametrize("input_count", [0, 1, 2])
def test_batch_macro_data_inputs_and_empty_controls(tmp_path, monkeypatch, input_count):
    macro = WorkflowBuilder()
    constant = macro.add_text_input(["x"], [[1]])
    names = ["LeftData", "RightData"][:input_count]
    boundaries = [macro._node("MacroInput", f"<Name>{name}</Name>", (0, 0)) for name in names]
    source = constant
    if boundaries:
        source = macro._node("Union", "<Mode>ByName</Mode>", (1, 1))
        for incoming in [constant, *boundaries]:
            macro.connect(incoming, source)
    formula = macro.add_formula([("result", "Int32", "4", "[x] + [Question.factor]")])
    output = macro._node("MacroOutput", "<Name>Out</Name>", (2, 0))
    macro.connect(source, formula)
    macro.connect(formula, output)
    root = ET.fromstring(macro.render())
    control_node = ET.SubElement(root.find("Nodes"), "Node", ToolID="100")
    ET.SubElement(control_node, "GuiSettings", Plugin="AlteryxGuiToolkit.Questions.ControlParam.ControlParam")
    ET.SubElement(ET.SubElement(control_node, "Properties"), "Configuration")
    runtime = root.find("Properties/RuntimeProperties")
    runtime.find("Questions").append(ET.fromstring(
        '<Question><Type>ControlParam</Type><Name>factor</Name><ToolId value="100"/></Question>'
    ))
    ET.SubElement(ET.SubElement(runtime, "BatchMacro"), "OutputMode").text = "AllSame"
    macro_path = tmp_path / "test_batch.yxmc"
    ET.ElementTree(root).write(macro_path, encoding="utf-8")

    parent = WorkflowBuilder()
    control = parent.add_text_input(["factor"], [[10], [20]])
    inputs = [(name, parent.add_text_input(["x"], [[number]])) for number, name in enumerate(names, 2)]
    call = parent._tool_id()
    parent.nodes_xml.append(
        f'<Node ToolID="{call}"><GuiSettings><Position x="1" y="1"/></GuiSettings>'
        '<Properties><Configuration><Value name="ControlParams">factor=factor</Value></Configuration></Properties>'
        f'<EngineSettings Macro="{macro_path.name}"/></Node>'
    )
    for anchor, node_id in reversed(inputs):
        parent.connect(node_id, call, target_anchor=anchor)
    parent.connect(control, call, target_anchor="Control")
    parent.connect(call, parent.add_csv_output("batch.csv"), source_anchor="Out")

    name = f"control_batch_pkg_{input_count}"
    artifact, package = _package(_parse(parent, tmp_path), tmp_path, monkeypatch, name)
    _run(package, tmp_path)
    actual = pd.read_csv(tmp_path / "output" / "batch.csv")
    assert actual["x"].tolist() == list(range(1, input_count + 2)) * 2
    assert actual["result"].tolist() == [
        x + factor for factor in (10, 20) for x in range(1, input_count + 2)
    ]
    macro_module = next(path for path in artifact.files if path.startswith("macros/test_batch") and path.endswith(".py"))
    module = importlib.import_module(f"{name}.macros.{macro_module.split('/')[-1][:-3]}")
    run_batch = module.run_test_batch_batch
    empty = run_batch(pd.DataFrame(), *[pd.DataFrame({"x": [3]}) for _ in names])
    assert empty.empty
    assert empty.columns.tolist() == ["x", "result"]


def _dynamic_replace(builder, source, rules):
    replace = builder._node(
        "DynamicReplace",
        '<Field_FieldName>Target</Field_FieldName><Field_Expression>Condition</Field_Expression>'
        '<Field_OutputValue>Replacement</Field_OutputValue><ValueIsExpression value="True"/>',
        (1, 1),
    )
    builder.connect(source, replace)
    builder.connect(rules, replace, target_anchor="Expressions")
    for anchor in ("Output", "Counts"):
        builder.connect(replace, builder.add_csv_output(f"{anchor}.csv"), source_anchor=anchor)
    return replace


def test_dynamic_replace_fixed_rules_use_input_rows_and_first_match(tmp_path, monkeypatch, workflow_context):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["amount"], [[2], [3], [4]])
    rules = [["amount", "[_CurrentField_] = 2", "[amount] * 10"], ["amount", "[amount] <= 3", "[amount] + 1"]]
    columns = ["Target", "Condition", "Replacement"]
    replace = _dynamic_replace(builder, source, builder.add_text_input(columns, rules))
    workflow = _parse(builder, tmp_path)
    interpreted = dynamicreplace_tool(
        {"Input": pd.DataFrame({"amount": [2, 3, 4]}), "Expressions": pd.DataFrame(rules, columns=columns)},
        _node(workflow, replace).config["normalized"], workflow_context,
    )
    _, package = _package(workflow, tmp_path, monkeypatch, "replacement_pkg")
    _run(package, tmp_path)
    generated = pd.read_csv(tmp_path / "output" / "Output.csv", skip_blank_lines=False)
    assert generated["amount"].iloc[:2].tolist() == [20, 4]
    assert pd.isna(generated["amount"].iloc[2])
    pd.testing.assert_frame_equal(generated, interpreted["Output"])
    counts = pd.read_csv(tmp_path / "output" / "Counts.csv")
    assert counts["Count"].tolist() == [1, 1, 1]
    pd.testing.assert_frame_equal(counts.fillna(""), interpreted["Counts"].fillna(""))


@pytest.mark.parametrize("condition,replacement", [("[amount] >", "9"), ("-1", "NoSuchFunction([amount])")])
def test_dynamic_replace_rejects_invalid_expressions(tmp_path, workflow_context, condition, replacement):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["amount"], [[2]])
    columns = ["Target", "Condition", "Replacement"]
    rules = [["amount", condition, replacement]]
    replace = _dynamic_replace(builder, source, builder.add_text_input(columns, rules))
    workflow = _parse(builder, tmp_path)
    with pytest.raises((UnsupportedExpressionError, ValueError)):
        dynamicreplace_tool(
            {"Input": pd.DataFrame({"amount": [2]}), "Expressions": pd.DataFrame(rules, columns=columns)},
            _node(workflow, replace).config["normalized"], workflow_context,
        )
    with pytest.raises(UnsupportedLowering):
        ModularPackageGenerator().generate(workflow)


def test_dynamic_replace_legacy_assignment_and_counts(workflow_context):
    outputs = dynamicreplace_tool(
        {"Input": pd.DataFrame({"x": [2]}), "Expressions": pd.DataFrame({"Field": ["y"], "Value": ["[x] + 1"]})},
        {"field_field_name": "Field", "field_output_value": "Value", "value_is_expression": True},
        workflow_context,
    )
    assert outputs["Output"]["y"].tolist() == [3]
    assert outputs["Counts"].to_dict("records") == [{"Expressions": 1, "Applied": 1}]


def test_readable_forwards_command_timeout_and_skip_delays(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["x"], [[1]])
    delay = builder._node("RunCommand", "<ProgramName>timeout.exe</ProgramName><Arguments>/t 10</Arguments>", (1, 1))
    command = builder._node(
        "RunCommand", f"<ProgramName>{escape(sys.executable)}</ProgramName><Arguments>-c pass</Arguments>", (2, 2),
    )
    builder.connect(source, delay)
    builder.connect(delay, command)
    builder.connect(command, builder.add_csv_output("command.csv"))
    run = _readable(_parse(builder, tmp_path), tmp_path)
    timeouts, delays = [], []
    monkeypatch.setattr("time.sleep", delays.append)

    def execute(*args, timeout, **kwargs):
        timeouts.append(timeout)
        if timeout < 1:
            raise subprocess.TimeoutExpired(args[0], timeout)

    monkeypatch.setattr(subprocess, "run", execute)
    runtime = {"input_dir": tmp_path, "allowed_commands": [sys.executable]}
    run(**runtime)
    with pytest.raises(subprocess.TimeoutExpired, match="0.05"):
        run(**runtime, command_timeout_seconds=0.05, skip_delay_commands=True)
    assert timeouts == [30, 0.05]
    assert delays == [10]
    assert pd.read_csv(tmp_path / "output" / "command.csv")["x"].tolist() == [1]


def test_fuzzy_match_dynamic_config_key_compiles_in_both_targets(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["id", "name"], [[11, "Acme"], [7, "Other"], [10, "ACME"]])
    match = builder._node(
        "FuzzyMatch", '<RecordIdField>id</RecordIdField><OutputScore value="True"/>'
        '<MatchFields><MatchField><FieldName>name</FieldName></MatchField></MatchFields>', (1, 1),
    )
    builder.connect(source, match)
    builder.connect(match, builder.add_csv_output("matches.csv"))
    workflow = _parse(builder, tmp_path)
    _, package = _package(workflow, tmp_path, monkeypatch, "fuzzy_match_pkg")
    _run(package, tmp_path)
    run = _readable(workflow, tmp_path)
    readable_dir = run(input_dir=tmp_path, output_dir=tmp_path / "single")
    for directory in (tmp_path / "output", readable_dir):
        assert pd.read_csv(directory / "matches.csv").to_dict("records") == [
            {"id": 10, "id2": 11, "MatchScore": 100.0},
        ]


@pytest.mark.parametrize("database", ["source.sqlite", "DSN=Snowflake", "mssql://server/report.db"])
def test_lockininput_sqlite_or_explicit_unsupported_lowering(tmp_path, monkeypatch, database):
    builder = WorkflowBuilder()
    source = builder._node("LockInInput", f"<Connection>{database}</Connection><Table>source table</Table>", (1, 1))
    builder.connect(source, builder.add_csv_output("sqlite.csv"))
    workflow = _parse(builder, tmp_path)
    if database != "source.sqlite":
        for generator in (ModularPackageGenerator(), ReadablePythonGenerator()):
            with pytest.raises(UnsupportedLowering, match="LockInInput requires a supported local SQLite connection"):
                generator.generate(workflow)
        return

    with sqlite3.connect(tmp_path / database) as connection:
        connection.execute('CREATE TABLE "source table" (id INTEGER)')
        connection.execute('INSERT INTO "source table" VALUES (21)')
    _, package = _package(workflow, tmp_path, monkeypatch, "sqlite_pkg")
    _run(package, tmp_path)
    readable_dir = _readable(workflow, tmp_path)(input_dir=tmp_path, output_dir=tmp_path / "single")
    for directory in (tmp_path / "output", readable_dir):
        assert pd.read_csv(directory / "sqlite.csv")["id"].tolist() == [21]


def test_union_manual_delayed_audits_compiles_and_executes(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    left = builder.add_text_input(["quantity"], [[5]])
    right = builder.add_text_input(["count"], [[7]])
    union = builder._node(
        "Union", '<Mode>ManualDelayed</Mode><AutoResetMode>Custom</AutoResetMode>'
        '<MultiMetaInfo><MetaInfo name="#1"><RecordInfo><Field name="quantity" column="1"/>'
        '</RecordInfo></MetaInfo><MetaInfo name="#2"><RecordInfo><Field name="count" column="1"/>'
        '</RecordInfo></MetaInfo></MultiMetaInfo>', (1, 1),
    )
    builder.connect(left, union)
    builder.connect(right, union)
    builder.connect(union, builder.add_csv_output("union.csv"))
    workflow = _parse(builder, tmp_path)
    report = audit_workflow(workflow, run=True)
    assert not [issue for issue in report["inventory"] if issue["node_id"] == str(union)]
    assert report["execution"]["status"] == "completed"
    assert next(node for node in report["execution"]["nodes"] if node["node_id"] == str(union))["status"] == "success"
    _, package = _package(workflow, tmp_path, monkeypatch, "delayed_union_pkg")
    _run(package, tmp_path)
    assert pd.read_csv(tmp_path / "output" / "union.csv")["quantity"].tolist() == [5, 7]


@pytest.mark.parametrize("operator,match", [("IsTrue", 1), ("IsFalse", 2)])
def test_simple_boolean_filter_excludes_nulls(tmp_path, monkeypatch, workflow_context, operator, match):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["id"], [[1], [2], [3], [4]])
    typed = builder.add_formula([("flag", "Bool", "1", "IF [id] = 1 THEN True ELSEIF [id] = 2 THEN False ELSE Null() ENDIF")])
    filt = builder._node(
        "Filter", f"<Mode>Simple</Mode><Simple><Field>flag</Field><Operator>{operator}</Operator></Simple>", (1, 1),
    )
    builder.connect(source, typed)
    builder.connect(typed, filt)
    for anchor in ("True", "False"):
        builder.connect(filt, builder.add_csv_output(f"{anchor}.csv"), source_anchor=anchor)
    workflow = _parse(builder, tmp_path)
    interpreted = filter_tool(
        {"Input": pd.DataFrame({"id": [1, 2, 3, 4], "flag": [True, False, None, pd.NA]})},
        _node(workflow, filt).config["normalized"], workflow_context,
    )
    rejected = [value for value in range(1, 5) if value != match]
    assert interpreted["True"]["id"].tolist() == [match]
    assert interpreted["False"]["id"].tolist() == rejected
    _, package = _package(workflow, tmp_path, monkeypatch, f"filter_{operator.lower()}_pkg")
    _run(package, tmp_path)
    assert pd.read_csv(tmp_path / "output" / "True.csv")["id"].tolist() == [match]
    assert pd.read_csv(tmp_path / "output" / "False.csv")["id"].tolist() == rejected


@pytest.mark.parametrize("pattern,raw,padded", [
    ("d-M-yyyy", "3-2-2026", "03-02-2026"),
    ("M/dd/yyyy", "2/03/2026", "02/03/2026"),
    ("dd/MM/yyyy", "03/02/2026", "3/2/2026"),
    ("d/M/yyyy", "3/2/2026", "03/02/2026"),
    ("M-d-yyyy", "2-3-2026", "02-03-2026"),
    ("dd-MM-yyyy", "03-02-2026", "3-2-2026"),
])
def test_datetime_day_month_tokens(tmp_path, monkeypatch, workflow_context, pattern, raw, padded):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["raw"], [[raw], [padded]])
    parser = builder._node(
        "DateTime", '<IsFrom value="False"/><InputFieldName>raw</InputFieldName>'
        f"<Format>Custom</Format><CustomFormat>{pattern}</CustomFormat><OutputFieldName>parsed</OutputFieldName>", (1, 1),
    )
    formatter = builder.add_datetime("parsed", "formatted", pattern)
    now = builder._tool_id()
    builder.nodes_xml.append(
        f'<Node ToolID="{now}"><GuiSettings Plugin="DateTimeNow"><Position x="1" y="1"/></GuiSettings>'
        f'<Properties><Configuration><Value name="OutputFormat">{pattern}</Value></Configuration></Properties>'
        r'<EngineSettings Macro="DateTimeNow\Supporting_Macros\DTNEngine.yxmc"/></Node>'
    )
    builder.connect(source, parser)
    builder.connect(parser, formatter)
    builder.connect(formatter, builder.add_csv_output("dates.csv"))
    builder.connect(now, builder.add_csv_output("clock.csv"), source_anchor="DTN")
    workflow = _parse(builder, tmp_path)
    parsed = datetime_tool(
        {"Input": pd.DataFrame({"raw": [raw, padded, None]})},
        _node(workflow, parser).config["normalized"], workflow_context,
    )["Output"]
    assert parsed["parsed"].iloc[:2].tolist() == ["2026-02-03"] * 2
    assert pd.isna(parsed["parsed"].iloc[2])
    formatted = datetime_tool({"Input": parsed}, _node(workflow, formatter).config["normalized"], workflow_context)["Output"]
    assert formatted["formatted"].iloc[:2].tolist() == [raw, raw]
    assert pd.isna(formatted["formatted"].iloc[2])
    as_of = "2026-02-03T01:02:03"
    assert date_time_frame(as_of, pattern)["DateTimeNow"].tolist() == [raw]
    name = f"date_tokens_{pattern.replace('/', '_slash_').replace('-', '_dash_').lower()}_pkg"
    _, package = _package(workflow, tmp_path, monkeypatch, name)
    _run(package, tmp_path, parameters={"as_of": as_of})
    assert pd.read_csv(tmp_path / "output" / "dates.csv")["formatted"].tolist() == [raw, raw]
    assert pd.read_csv(tmp_path / "output" / "clock.csv")["DateTimeNow"].tolist() == [raw]
    if pattern == "d-M-yyyy":
        directory = _readable(workflow, tmp_path)(input_dir=tmp_path, output_dir=tmp_path / "single", as_of=as_of)
        assert pd.read_csv(directory / "dates.csv")["formatted"].tolist() == [raw, raw]
        assert pd.read_csv(directory / "clock.csv")["DateTimeNow"].tolist() == [raw]


@pytest.mark.parametrize("quote_break,expected", [
    (None, ["Ħello\r\n2,world"]),
    (True, ["Ħello\r\n2,world"]),
    (False, ["Ħello", 'world"']),
])
def test_csv_quote_record_break_and_iso_8859_3(tmp_path, monkeypatch, workflow_context, quote_break, expected):
    (tmp_path / "input.csv").write_bytes('id,text\r\n1,"Ħello\r\n2,world"\r\n'.encode("iso-8859-3"))
    builder = WorkflowBuilder()
    option = "" if quote_break is None else f"<QuoteRecordBreak>{quote_break}</QuoteRecordBreak>"
    source = builder._node(
        "DbFileInput", '<File FileFormat="0">input.csv</File>'
        f"<FormatSpecificOptions><CodePage>28593</CodePage>{option}</FormatSpecificOptions>", (1, 1),
    )
    sink = builder._node(
        "DbFileOutput", '<File FileFormat="0">read.csv</File>'
        "<FormatSpecificOptions><CodePage>65001</CodePage><HeaderRow>True</HeaderRow></FormatSpecificOptions>", (2, 2),
    )
    builder.connect(source, sink)
    workflow = _parse(builder, tmp_path, amp=True)
    node = _node(workflow, source)
    assert not list(node_contract_issues(node, "amp", contract_root()))
    interpreted = dbfileinput_tool({}, node.config["normalized"], workflow_context)["Output"]
    assert interpreted["text"].tolist() == expected
    _, package = _package(workflow, tmp_path, monkeypatch, f"quote_break_{str(quote_break).lower()}_pkg")
    _run(package, tmp_path)
    for directory in [tmp_path / "output", _readable(workflow, tmp_path)(input_dir=tmp_path, output_dir=tmp_path / "single")]:
        assert pd.read_csv(directory / "read.csv")["text"].tolist() == expected


@pytest.mark.parametrize("page,encoding", [
    *((28590 + index, f"iso-8859-{index}") for index in range(1, 10)),
    (28605, "iso-8859-15"),
])
def test_csv_iso_code_page_aliases(page, encoding):
    for code_page in (str(page), f"cp{page}"):
        assert _encoding({"format_specific_options": {"CodePage": code_page}}) == encoding
