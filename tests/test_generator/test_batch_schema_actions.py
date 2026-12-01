import importlib
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.generator.native_fields import project_batch_schema
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


def _minimal_batch(path):
    builder = WorkflowBuilder()
    data_in = builder._node("MacroInput", "<Name>DataIn</Name>", (50, 50))
    data_out = builder._node("MacroOutput", "<Name>Out</Name>", (550, 50))
    first = builder._node("Detour", '<DetourRight value="False"/>', (100, 50))
    second = builder._node("Detour", '<DetourRight value="False"/>', (300, 50))
    first_end = builder._node("DetourEnd", "", (250, 50))
    second_end = builder._node("DetourEnd", "", (500, 50))
    multi_field = (
        '<FieldType>All</FieldType><Fields><Field name="*Unknown"/></Fields>'
        '<CopyOutput value="False"/><ChangeFieldType value="False"/>'
    )
    increment = builder._node("MultiFieldFormula", multi_field + "<Expression>[_CurrentField_]+1</Expression>", (150, 50))
    double = builder._node("MultiFieldFormula", multi_field + "<Expression>[_CurrentField_]*2</Expression>", (400, 50))
    select = builder._node(
        "Select", '<OrderChanged value="False"/><SelectFields><SelectField field="*Unknown" selected="True"/></SelectFields>',
        (450, 50),
    )
    for start, end, origin, destination in (
        (data_in, first, "Output", "Input"),
        (first, increment, "Left", "Input"),
        (first, first_end, "Right", "Right"),
        (increment, first_end, "Output", "Left"),
        (first_end, second, "Output", "Input"),
        (second, double, "Left", "Input"),
        (second, second_end, "Right", "Right"),
        (double, select, "Output", "Input"),
        (select, second_end, "Output", "Left"),
        (second_end, data_out, "Output", "Input"),
    ):
        builder.connect(start, end, source_anchor=origin, target_anchor=destination)

    root = ET.fromstring(builder.render())
    runtime = root.find("Properties/RuntimeProperties")
    ET.SubElement(ET.SubElement(runtime, "BatchMacro"), "OutputMode").text = "AllSame"
    questions = runtime.find("Questions")
    actions = ET.SubElement(ET.SubElement(runtime.find("Actions"), "NoCondition"), "True")
    def interface_node(tool_id, plugin):
        node = ET.SubElement(root.find("Nodes"), "Node", ToolID=str(tool_id))
        gui = ET.SubElement(node, "GuiSettings", Plugin=plugin)
        ET.SubElement(gui, "Position", x="100", y="20")
        ET.SubElement(ET.SubElement(node, "Properties"), "Configuration")

    for control_id, name in enumerate(("increment_fields", "double_fields", "select_fields"), 20):
        interface_node(control_id, "AlteryxGuiToolkit.Questions.ControlParam.ControlParam")
        question = ET.SubElement(questions, "Question")
        ET.SubElement(question, "Type").text = "ControlParam"
        ET.SubElement(question, "Name").text = name
        ET.SubElement(question, "ToolId", value=str(control_id))

    for action_id, (control_id, target, mode, expression) in enumerate([
        (20, f"{increment}/Fields", "UpdateRawXml", "[#1]"),
        (20, f"{first}/DetourRight/@value", "UpdateValueFormula", 'IIF([#1]=="skip","True","False")'),
        (21, f"{double}/Fields", "UpdateRawXml", "[#1]"),
        (21, f"{second}/DetourRight/@value", "UpdateValueFormula", 'IIF([#1]=="skip","True","False")'),
        (22, f"{select}/SelectFields", "UpdateRawXml", 'Replace([#1],\'type="String"\',\'type="Int64"\')'),
    ], 30):
        interface_node(action_id, "AlteryxGuiToolkit.Action.Action")
        action = ET.SubElement(actions, "Action")
        ET.SubElement(action, "Type").text = mode
        ET.SubElement(action, "ToolId", value=str(action_id))
        ET.SubElement(action, "Destination").text = target
        ET.SubElement(action, "Expression").text = expression
        connection = ET.SubElement(root.find("Connections"), "Connection", name="#1")
        ET.SubElement(connection, "Origin", ToolID=str(control_id), Connection="Question")
        ET.SubElement(connection, "Destination", ToolID=str(action_id), Connection="Question")
    ET.ElementTree(root).write(path, encoding="utf-8")


@pytest.mark.parametrize("level", [0, 2])
def test_batch_schema_action_guards_are_scoped_per_invocation(tmp_path, monkeypatch, level):
    _minimal_batch(tmp_path / "schema_batch.yxmc")
    caller = WorkflowBuilder()
    frame = caller.add_text_input(["left", "right"], [["10", "20"]])
    control = caller.add_text_input(["a", "b", "select"], [["skip", "skip", "ignored"]])
    caller_root = ET.fromstring(caller.render())
    macro = ET.SubElement(caller_root.find("Nodes"), "Node", ToolID="100")
    ET.SubElement(ET.SubElement(macro, "GuiSettings"), "Position", x="400", y="100")
    settings = ET.SubElement(ET.SubElement(macro, "Properties"), "Configuration")
    ET.SubElement(settings, "Value", name="ControlParams").text = "increment_fields=a\ndouble_fields=b\nselect_fields=select"
    ET.SubElement(macro, "EngineSettings", Macro="schema_batch.yxmc")
    for node, anchor in ((frame, "DataIn"), (control, "Control")):
        connection = ET.SubElement(caller_root.find("Connections"), "Connection")
        ET.SubElement(connection, "Origin", ToolID=str(node), Connection="Output")
        ET.SubElement(connection, "Destination", ToolID="100", Connection=anchor)
    caller_path = tmp_path / "caller.yxmd"
    ET.ElementTree(caller_root).write(caller_path, encoding="utf-8")

    package = tmp_path / f"schema_package_{level}"
    ModularPackageGenerator().generate(XmlWorkflowParser().parse(caller_path), optimization_level=level).write(package)
    monkeypatch.syspath_prepend(str(tmp_path))
    module = importlib.import_module(f"{package.name}.macros.schema_batch")
    data = pd.DataFrame({"left": [10], "right": [20]})
    selected = '<SelectField field="right" type="String" size="8" forced="True"/><SelectField field="*Unknown" selected="True"/>'
    rows = [
        ("skip", "skip", "malformed"),
        ('<Field name="left"/>', "skip", "malformed"),
        ("skip", '<Field name="right"/>', selected),
        ('<Field name="left"/>', '<Field name="right"/>', selected),
    ]
    control_table = pd.DataFrame(rows, columns=["a", "b", "select"])
    actual = module.run_schema_batch_batch(
        control_table, data, control_fields={"increment_fields": "a", "double_fields": "b", "select_fields": "select"}
    )
    assert actual.columns.tolist() == ["left", "right"]
    assert actual.values.tolist() == [[10, 20], [11, 20], [10, 40], [11, 40]]
    assert data.values.tolist() == [[10, 20]]


@pytest.mark.parametrize("order_changed", [False, True])
def test_batch_select_respects_forced_projection_order(order_changed):
    data = pd.DataFrame({"first": ["10"], "second": ["20"]})
    payload = '<SelectField field="second" type="INT64" forced="True"/><SelectField field="first" type="Int64" forced="True"/>'
    result = project_batch_schema(data, payload, [], order_changed)
    assert result.columns.tolist() == (["second", "first"] if order_changed else ["first", "second"])
    assert result.dtypes.astype(str).tolist() == ["Int64", "Int64"]


def test_batch_select_distinguishes_empty_configuration_from_unselected_fields():
    data = pd.DataFrame({"field": [1, 2]}, index=[5, 7])
    with pytest.raises(ValueError, match="Invalid SelectFields"):
        project_batch_schema(data, "", [], True)
    result = project_batch_schema(data, '<SelectField field="field" selected="False"/>', [], True)
    assert result.shape == (2, 0)
    assert result.index.tolist() == [5, 7]


@pytest.mark.parametrize("forced", ["True", "False"])
def test_batch_select_omits_fields_absent_from_input(forced):
    data = pd.DataFrame({"Trade": ["A", "B"], "Price": [10, 20]})
    payload = (
        '<SelectField field="Trade" selected="True"/>'
        f'<SelectField field="Missing" selected="True" type="Int32" size="4" forced="{forced}"/>'
        '<SelectField field="*Unknown" selected="True"/>'
    )
    pd.testing.assert_frame_equal(project_batch_schema(data, payload, [], False), data)
