from __future__ import annotations

import importlib
from pathlib import Path
import runpy
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.audit_contracts import contract_root, node_contract_issues
from alteryx2python.expressions.evaluator import evaluate_expression
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.generator import package_compiler
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.tools.datetime import datetime_tool, datetime_tool_format
from alteryx2python.tools.dbfileinput import dbfileinput_tool
from alteryx2python.tools.dynamicinput import dynamicinput_tool
from alteryx2python.tools.filter import filter_tool
from alteryx2python.workflow_generator import WorkflowBuilder, escape


def _parse(builder, tmp_path, runtime=None):
    root = ET.fromstring(builder.render())
    if runtime:
        existing = root.find("Properties/RuntimeProperties")
        root.find("Properties").remove(existing)
        root.find("Properties").append(ET.fromstring(f"<RuntimeProperties>{runtime}</RuntimeProperties>"))
    return XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), tmp_path / "test.yxmd")


def _node(workflow, node_id):
    return next(node for node in workflow.nodes if node.node_id == str(node_id))


def _package(workflow, tmp_path, monkeypatch, name):
    artifact = ModularPackageGenerator().generate(workflow)
    artifact.write(tmp_path / name)
    monkeypatch.syspath_prepend(str(tmp_path))
    return artifact, importlib.import_module(name)


def _run(package, tmp_path, **overrides):
    io = importlib.import_module(f"{package.__name__}.io_utils")
    config = io.load_config(overrides=overrides, input_dir=tmp_path, output_dir=tmp_path / "output")
    return package.run_pipeline(config)


@pytest.mark.parametrize("suffix", [".xlsx", ".xlsm"])
def test_parameterized_excel_output(tmp_path, monkeypatch, suffix):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["value"], [[17]])
    sink = builder._node(
        "DbFileOutput",
        f'<File FileFormat="25">saved{suffix}|||Default$</File>'
        '<FormatSpecificOptions><OutputOption>Overwrite</OutputOption>'
        '<PreserveFormat>True</PreserveFormat></FormatSpecificOptions>',
        (1, 1),
    )
    builder.connect(source, sink)
    default = "" if suffix == ".xlsx" else f"default{suffix}"
    workflow = _parse(builder, tmp_path, f"""
        <ModuleType>Wizard</ModuleType>
        <Questions><Question><Type>FileBrowse</Type><Name>workbook</Name><Default>{default}</Default>
          <Required value="True"/>
        </Question></Questions>
        <Actions><NoCondition><True><Action><Type>UpdateOutput</Type><Variable>workbook</Variable>
          <OutputTool>{sink}</OutputTool><Required value="True"/>
        </Action></True></NoCondition></Actions>
    """)
    artifact, package = _package(workflow, tmp_path, monkeypatch, f"excel_output_{suffix[1:]}")
    entry = artifact.config_spec.outputs[artifact.config_spec.output_key_by_node[str(sink)]]
    assert (entry["parameter"], entry["expected_suffix"], entry["parameter_required"]) == ("workbook", suffix, True)
    assert entry["replace_sheet"] and entry["preserve_format"] and entry["native_integer_style"]
    with pytest.raises(ValueError, match="Required input: workbook"):
        _run(package, tmp_path, parameters={"workbook": ""})
    with pytest.raises(ValueError, match="must have"):
        _run(package, tmp_path, parameters={"workbook": "wrong.csv|||Other$"})

    for answer, sheet in [(f"plain{suffix}", "Default"), (f"selected{suffix}|||'Other Sheet$'", "Other Sheet")]:
        result = _run(package, tmp_path, parameters={"workbook": answer})
        path = Path(result["outputs"][artifact.config_spec.output_key_by_node[str(sink)]])
        assert path == tmp_path / "output" / answer.partition("|||")[0]
        assert pd.read_excel(path, sheet_name=sheet)["value"].tolist() == [17]

    io = importlib.import_module(f"{package.__name__}.io_utils")
    config = io.load_config(overrides={"parameters": {"workbook": ""}}, output_dir=tmp_path / "output")
    fallback = {**entry, "path": f"fallback{suffix}|||Default$", "parameter_required": False}
    assert io.resolve_output_path(config, fallback) == tmp_path / "output" / f"fallback{suffix}"

    readable = ReadablePythonGenerator().generate(workflow)
    script = tmp_path / "readable_excel.py"
    readable.write(script)
    run = runpy.run_path(str(script))["run_workflow"]
    output_dir = run(input_dir=tmp_path, output_dir=tmp_path / "readable", workbook=f"readable{suffix}|||Other$")
    assert pd.read_excel(output_dir / f"readable{suffix}", sheet_name="Other")["value"].tolist() == [17]


def test_simple_filter_not_contains(tmp_path, monkeypatch, workflow_context):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["id", "value"], [[1, "xAbCx"], [2, ""], [3, "different"]])
    filter_id = builder._node(
        "Filter", "<Mode>Simple</Mode><Simple><Field>value</Field><Operator>NotContains</Operator>"
        "<Operands><Operand>abc</Operand></Operands></Simple>", (1, 1),
    )
    builder.connect(source, filter_id)
    for anchor in ("True", "False"):
        builder.connect(filter_id, builder.add_csv_output(f"{anchor}.csv"), anchor)
    workflow = _parse(builder, tmp_path)
    node = _node(workflow, filter_id)
    assert not list(node_contract_issues(node, "classic", contract_root()))
    frame = pd.DataFrame({"id": [1, 2, 3], "value": ["xAbCx", None, "different"]})
    result = filter_tool({"Input": frame}, node.config["normalized"], workflow_context)
    assert result["True"]["id"].tolist() == [2, 3]
    assert result["False"]["id"].tolist() == [1]
    _, package = _package(workflow, tmp_path, monkeypatch, "not_contains_pkg")
    _run(package, tmp_path)
    assert pd.read_csv(tmp_path / "output" / "True.csv")["id"].tolist() == [2, 3]
    assert pd.read_csv(tmp_path / "output" / "False.csv")["id"].tolist() == [1]


def test_smart_round_runtime_and_linked_formula(tmp_path, monkeypatch):
    values = [None, float("nan"), 0, 0.0087654, 0.123456, 2.555, 99.8765, 117, 564.321, 1230, 6893.213, -117]
    expected = [None, None, 0, 0.00877, 0.123, 2.56, 99.9, 117.5, 560, 1225, 6900, -117.5]
    expression = parse_expression("SmartRound([x])")
    for value, rounded in zip(values, expected, strict=True):
        assert evaluate_expression(expression, {"x": value}) == (None if rounded is None else pytest.approx(rounded))

    builder = WorkflowBuilder()
    source = builder.add_text_input(["x"], [[117], [-117], [""]])
    formula = builder.add_formula([("rounded", "Double", "8", "SMARTROUND([x])")])
    builder.connect(source, formula)
    builder.connect(formula, builder.add_csv_output("rounded.csv"))
    _, package = _package(_parse(builder, tmp_path), tmp_path, monkeypatch, "smart_round_pkg")
    _run(package, tmp_path)
    result = pd.read_csv(tmp_path / "output" / "rounded.csv")["rounded"]
    assert result.iloc[:2].tolist() == [117.5, -117.5]
    assert pd.isna(result.iloc[2])


@pytest.mark.parametrize(
    ("format_name", "expected"),
    [
        ("mmm", "%b"), ("mmmm", "%B"), ("mm", "%m"), ("yyyy", "%Y"), ("yy", "%y"), ("dd", "%d"),
        ("yyyy-MM-ddTHH:mm:ss", "%Y-%m-%dT%H:%M:%S"),
        ("yyyy-MM-ddThh:mm:ss", "%Y-%m-%dT%H:%M:%S"),
        ("yyyy-MM-ddTHH:mm:ssZ", "%Y-%m-%dT%H:%M:%SZ"),
        ("yyyy-MM-dd HH:mm:ss", "%Y-%m-%d %H:%M:%S"),
        ("dd-MMM-yy", "%d-%b-%y"), ("dd-MMM-yyyy", "%d-%b-%Y"),
        ("MMM-yy", "%b-%y"), ("MMM yyyy", "%b %Y"), ("yyyyMMdd", "%Y%m%d"),
        ("MM/dd/yyyy", "%m/%d/%Y"), ("dd/MM/yyyy", "%d/%m/%Y"),
        ("", "%Y-%m-%d %H:%M:%S"), ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%SZ"),
    ],
)
def test_datetime_tool_format_tokens(format_name, expected):
    assert datetime_tool_format(format_name) == expected


def test_datetime_custom_round_trip(tmp_path, monkeypatch, workflow_context):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["raw"], [["2025-11-28T13:05:02Z"]])
    parser = builder._node(
        "DateTime", '<IsFrom value="False"/><InputFieldName>raw</InputFieldName>'
        "<Format>Custom</Format><CustomFormat>yyyy-MM-ddTHH:mm:ssZ</CustomFormat>"
        "<OutputFieldName>parsed</OutputFieldName>", (1, 1),
    )
    formatter = builder.add_datetime("parsed", "month", "mmm")
    builder.connect(source, parser)
    builder.connect(parser, formatter)
    builder.connect(formatter, builder.add_csv_output("dates.csv"))
    workflow = _parse(builder, tmp_path)
    result = datetime_tool({"Input": pd.DataFrame({"raw": ["2025-11-28T13:05:02Z"]})},
                           _node(workflow, parser).config["normalized"], workflow_context)
    assert result["Output"]["parsed"].tolist() == ["2025-11-28 13:05:02"]
    _, package = _package(workflow, tmp_path, monkeypatch, "datetime_pkg")
    _run(package, tmp_path)
    assert pd.read_csv(tmp_path / "output" / "dates.csv")["month"].tolist() == ["Nov"]


@pytest.mark.parametrize(
    ("suffix", "file_format", "filename_mode", "action"),
    [(".txt", 0, "FileName", "Path"), (".tsv", 0, "FullPath", "Path"), (".xlsm", 56, "FileName", "FileName")],
)
def test_dynamic_input_formats_and_source_names(
    tmp_path, monkeypatch, workflow_context, suffix, file_format, filename_mode, action,
):
    builder = WorkflowBuilder()
    name = f"source{suffix}"
    path = tmp_path / name
    if suffix == ".xlsm":
        pd.DataFrame({"value": [17, 21]}).to_excel(path, sheet_name="Data", index=False, engine="openpyxl")
        options = ""
        reference = f"{name}|||Saved$"
        source_selection = "Data"
    else:
        delimiter = "|" if suffix == ".txt" else "\t"
        path.write_text(f"ignore\nvalue{delimiter}label\n17{delimiter}caf\u00e9\n21{delimiter}tea\n", encoding="cp1252")
        options = ("<FormatSpecificOptions><ImportLine>2</ImportLine><CodePage>1252</CodePage>"
                   + ("<Delimeter>|</Delimeter>" if suffix == ".txt" else "") + "</FormatSpecificOptions>")
        reference = source_selection = name
    source = builder.add_text_input(["source"], [[source_selection]])
    dynamic = builder._node(
        "DynamicInput", f"<Mode>ReadList</Mode><ReadList_Field>source</ReadList_Field><ReadList_Type>{action}</ReadList_Type>"
        f'<InputConfiguration><Configuration><File FileFormat="{file_format}" OutputFileName="{filename_mode}" RecordLimit="1">'
        f"{reference}</File>{options}</Configuration></InputConfiguration>", (1, 1),
    )
    builder.connect(source, dynamic)
    builder.connect(dynamic, builder.add_csv_output("dynamic.csv"))
    workflow = _parse(builder, tmp_path)
    config = {**_node(workflow, dynamic).config["normalized"], "base_dir": str(tmp_path)}
    result = dynamicinput_tool({"Input": pd.DataFrame({"source": [source_selection]})}, config, workflow_context)
    expected_name = path.stem if filename_mode == "FileName" else str(path)
    assert result["Output"]["FileName"].tolist() == [expected_name]
    _, package = _package(workflow, tmp_path, monkeypatch, f"dynamic_{suffix[1:]}")
    _run(package, tmp_path)
    output = pd.read_csv(tmp_path / "output" / "dynamic.csv", encoding="latin-1")
    assert output["FileName"].tolist() == [expected_name]
    assert output["value"].tolist() == [17]
    if suffix != ".xlsm":
        assert output["label"].tolist() == ["caf\u00e9"]


@pytest.mark.parametrize("ignore_quotes", [False, True])
def test_csv_options_and_formula_enabled(tmp_path, monkeypatch, workflow_context, ignore_quotes):
    builder = WorkflowBuilder()
    (tmp_path / "data.csv").write_text('id,"text"\n1,""\n2,"abc"\n3,bad,extra\n', encoding="ascii")
    source = builder._node(
        "DbFileInput", '<File FileFormat="0">data.csv</File><FormatSpecificOptions>'
        f"<IgnoreQuotes>{ignore_quotes}</IgnoreQuotes><IgnoreErrors>True</IgnoreErrors>"
        "</FormatSpecificOptions>", (0, 0),
    )
    formula = builder._node(
        "Formula", '<FormulaFields><FormulaField field="ignored" type="Double" size="8" enabled="false" expression="bad("/>'
        '<FormulaField field="present" type="Int32" size="4" enabled="true" expression="9"/></FormulaFields>', (1, 1),
    )
    builder.connect(source, formula)
    builder.connect(formula, builder.add_csv_output("read.csv"))
    workflow = _parse(builder, tmp_path)
    for node_id in (source, formula):
        assert not list(node_contract_issues(_node(workflow, node_id), "classic", contract_root()))
    input_config = {**_node(workflow, source).config["normalized"], "base_dir": str(tmp_path)}
    expected_header = '"text"' if ignore_quotes else "text"
    expected_values = ['""', '"abc"'] if ignore_quotes else ["", "abc"]
    with pytest.warns(pd.errors.ParserWarning, match="Skipping line"):
        read = dbfileinput_tool({}, input_config, workflow_context)["Output"]
    assert read[expected_header].tolist() == expected_values

    _, package = _package(workflow, tmp_path, monkeypatch, f"csv_options_{ignore_quotes}")
    with pytest.warns(pd.errors.ParserWarning, match="Skipping line"):
        _run(package, tmp_path)
    output = pd.read_csv(tmp_path / "output" / "read.csv", keep_default_na=False)
    assert output.columns.tolist() == ["id", expected_header, "present"]
    assert output[expected_header].tolist() == expected_values
    assert output["present"].tolist() == [9, 9]


def test_compiler_handles_disabled_formula_and_escapes_stage_docstrings(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["x"], [[1]])
    disabled = builder._node(
        "Formula", '<FormulaFields><FormulaField field="unused" type="Int32" enabled="false" expression="bad("/>'
        "</FormulaFields>", (1, 1),
    )
    scalar = builder.add_formula([
        ("label", "V_WString", "80", 'IF [x] = 1 THEN ToString([x]) ELSEIF [x] = 2 THEN "y" ELSE "z" ENDIF'),
    ])
    builder.connect(source, disabled)
    builder.connect(disabled, scalar)
    builder.connect(scalar, builder.add_csv_output("stage.csv"))
    from alteryx2python.generator import pipeline_emitter

    describe = pipeline_emitter._describe_node_audit

    def describe_with_control_chars(node, config):
        label, summary = describe(node, config)
        if node.tool_type == "Formula":
            summary += ' \\ \""" ' + chr(0) + ' trailing quote"\n'
        return label, summary

    monkeypatch.setattr(pipeline_emitter, "_describe_node_audit", describe_with_control_chars)
    _, package = _package(_parse(builder, tmp_path), tmp_path, monkeypatch, "stage_doc_pkg")
    _run(package, tmp_path)
    output = pd.read_csv(tmp_path / "output" / "stage.csv", dtype={"label": str})
    assert output.to_dict("records") == [{"x": 1, "label": "1"}]


def test_generated_syntax_error_identifies_file_line_and_source(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    builder.connect(builder.add_text_input(["x"], [[1]]), builder.add_csv_output("test.csv"))
    monkeypatch.setattr(package_compiler, "render_audit_utils_py", lambda: "def broken():\n    return ]\n")
    with pytest.raises(SyntaxError) as caught:
        ModularPackageGenerator().generate(_parse(builder, tmp_path))
    error = caught.value
    assert (error.filename, error.lineno) == ("audit_utils.py", 2)
    assert "audit_utils.py, line 2" in error.msg
    assert "unmatched ']'" in error.msg
    assert "return ]" in error.msg
