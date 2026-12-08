"""Contracts for the shared App binding model and its Python projection."""
from pathlib import Path
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.app_bindings import (
    analyze_app_interface, apply_macro_input_field_map, decode_macro_caller_values,
    resolve_action_destination,
)
from alteryx2python.expressions.ast import BinaryExpression, ConditionalExpression
from alteryx2python.generator.action_bindings import (
    ParameterExpression, emit_binding_expression,
)
from alteryx2python.generator.parameters import prepare_parameters
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.app_config import bind_answers, configure_workflow
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.workflow_generator import WorkflowBuilder


def _node(tool_id, kind, config):
    return (f'<Node ToolID="{tool_id}"><GuiSettings Plugin="AlteryxBasePluginsGui.{kind}.{kind}"/>'
            f'<Properties><Configuration>{config}</Configuration></Properties></Node>')


def _question(name, kind="TextBox", default="", tool_id=""):
    return (f'<Question><Type>{kind}</Type><Name>{name}</Name>'
            f'<ToolId value="{tool_id}"/><Default>{default}</Default></Question>')


def _action(mode, destination, extras="", tool_id=""):
    return (f'<Action><Type>{mode}</Type><ToolId value="{tool_id}"/>'
            f'<Destination>{destination}</Destination>{extras}</Action>')


def _connection(source, target, anchor, alias=""):
    return (f'<Connection Wireless="True" name="{alias}"><Origin ToolID="{source}" Connection="{anchor}"/>'
            f'<Destination ToolID="{target}" Connection="{anchor}"/></Connection>')


def _app(nodes, questions, actions="", connections=""):
    return ET.fromstring(
        f'<AlteryxDocument><Nodes>{nodes}</Nodes><Connections>{connections}</Connections>'
        f'<Properties><RuntimeProperties><Questions>{questions}</Questions><Actions>{actions}</Actions>'
        '</RuntimeProperties></Properties></AlteryxDocument>'
    )


def _parse(root):
    return XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), Path("contract.yxwz"))


def _binding(prepared, node_id, parameters):
    entry, = [binding for binding in prepared.metadata["action_bindings"] if binding["node_id"] == node_id]
    names = {key: f"parameters[{key!r}]" for key in parameters}
    helpers = {}
    expression = emit_binding_expression(entry["expression"], names, required_helpers=helpers)
    return eval(expression, {"parameters": parameters, **helpers})


def test_macro_caller_values_are_not_flattened_into_answers():
    root = _app(_node(1, "MacroInput", "<Name>Input</Name>")
                + _node(14, "MacroInput", "<Name>Secondary</Name><Abbrev>Input14</Abbrev>"),
                _question("threshold") + _question("pick", "ControlParam"))
    args = decode_macro_caller_values({
        "Input.Input": "Point=Centroid\nHeat (Optional)=purchase",
        "Input.Input14": "Account=Acct", "threshold": "4",
        "ControlParams": "pick=column", "BatchMacroGroupBy": "",
    }, root)
    assert args.answers == {"threshold": "4"}
    assert args.input_field_maps == {"Input": {"Point": "Centroid", "Heat (Optional)": "purchase"},
                                     "Secondary": {"Account": "Acct"}}
    assert args.control_fields == {"pick": "column"}
    assert args.macro_settings == {"BatchMacroGroupBy": ""}
    assert not args.unknown_keys
    frame = pd.DataFrame({"purchase": [2], "Centroid": ["origin"], "other": [True]})
    frame.attrs["alteryx_schema"] = [{"name": "purchase", "type": "Int64"}]
    mapped = apply_macro_input_field_map(frame, args.input_field_maps["Input"], ["Point", "Heat (Optional)"])
    assert list(mapped.columns) == ["Point", "Heat (Optional)", "other"]
    assert mapped["Heat (Optional)"].dtype == frame["purchase"].dtype
    assert mapped.attrs["alteryx_schema"] == [{"name": "Heat (Optional)", "type": "Int64"}]
    assert frame.attrs["alteryx_schema"] == [{"name": "purchase", "type": "Int64"}]
    assert list(frame.columns) == ["purchase", "Centroid", "other"]
    args = decode_macro_caller_values({"typo": 5, "Input.not_declared": "a=b"}, root)
    assert args.unknown_keys == ["typo", "Input.not_declared"]
    with pytest.raises(ValueError, match="Unknown question answers"):
        bind_answers(root, args.answers)


def test_wireless_question_numbers_are_scoped_to_formula_and_filter():
    builder = WorkflowBuilder()
    source = builder.add_text_input(["x"], [["2"], ["5"]])
    formula = builder.add_formula([("result", "Int64", "8", "[x] + [#1]")])
    filter_tool = builder._node("Filter", "<Mode>Custom</Mode><Expression>[result] &gt; [#1]</Expression>", (250, 0))
    builder.connect(source, formula)
    builder.connect(formula, filter_tool)
    root = ET.fromstring(builder.render())
    runtime = root.find("Properties/RuntimeProperties")
    runtime.find("Questions").extend([
        ET.fromstring(_question("offset", "NumericUpDown", "10", "20")),
        ET.fromstring(_question("floor", "NumericUpDown", "13", "21")),
        ET.fromstring(_question("orphan", "Date", "2020-01-01", "22")),
        ET.fromstring(_question("unused_year", "NumericUpDown", "", "23")),
    ])
    root.find("Connections").extend([
        ET.fromstring(_connection(20, formula, "Question", "#1")),
        ET.fromstring(_connection(21, filter_tool, "Question", "#1")),
    ])
    workflow = _parse(root)
    analysis = analyze_app_interface(workflow)
    assert analysis.scoped_references == {str(formula): {"#1": "offset"}, str(filter_tool): {"#1": "floor"}}
    assert analysis.bound_questions == {"offset", "floor"}
    assert analysis.unused_questions == ("orphan", "unused_year")
    prepared, expressions, specs = prepare_parameters(workflow, None)
    assert prepared.metadata["unused_questions"] == ["orphan", "unused_year"]
    assert {spec["name"] for spec in specs} == {"offset", "floor", "orphan", "unused_year"}
    assert next(spec["default"] for spec in specs if spec["name"] == "unused_year") == 0
    assert expressions[str(formula), ("formula_fields", 0, "expression")].right == ParameterExpression("offset")
    assert expressions[str(filter_tool), ("expression",)].right == ParameterExpression("floor")
    result = run_workflow_graph(workflow, WorkflowContext())
    assert result.node_results[str(filter_tool)].outputs["True"]["result"].tolist() == [15]


@pytest.mark.parametrize("targets", [(), (2,), (1, 2)])
def test_sentinel_select_destination_requires_one_compatible_outgoing_target(targets):
    select = '<SelectFields><SelectField field="x" selected="True"/></SelectFields>'
    action = _action("UpdateSelect", "-1/SelectFields",
                     "<SelectTool value='-1'/><Variable>fields</Variable>", "9")
    root = _app(_node(1, "Select", select) + _node(2, "Select", select),
                _question("fields", "ListBox", "x=False"), action,
                "".join(_connection(9, target, "Action") for target in targets))
    native_action = root.find(".//Actions/Action")
    if targets == (2,):
        destination = resolve_action_destination(root, native_action)
        assert destination.target_id == "2"
        assert destination.element_path == ("SelectFields",)
        assert destination.write_to == "subtree"
        configured, _ = configure_workflow(root, native_value_targets=True)
        assert [field.get("selected") for field in configured.findall(".//SelectField")] == ["True", "False"]
    else:
        with pytest.raises(ValueError, match="ambiguous" if targets else "not found"):
            resolve_action_destination(root, native_action)


@pytest.mark.parametrize("connections", [_connection(9, 1, "Action") + _connection(9, 2, "Action"),
                                         _connection(9, 3, "Action")])
def test_explicit_target_conflict_rejects_multiple_or_incompatible_wires(connections):
    config = '<DetourRight value="False"/>'
    root = _app(_node(1, "Detour", config) + _node(2, "Detour", config) + _node(3, "Detour", ""),
                _question("enabled", "CheckBox", "False"),
                _action("UpdateValue", "1/DetourRight/@value", "<Variable>enabled</Variable>", "9"),
                connections)
    with pytest.raises(ValueError, match="Conflicting Action destination"):
        configure_workflow(root)


@pytest.mark.parametrize("style", ["inverted", "conditional", "partial"])
def test_container_disabled_bindings_match_runtime(style):
    dest = "1/Disabled/@value"
    inverted = _action("UpdateValueFormula", dest, "<Expression>NOT [#1]</Expression>", "9")
    conditional = ('<Condition><ToolId value="9"/><Expression>[#1]</Expression><True>'
                   + _action("UpdateValueFormula", dest, '<Expression>"False"</Expression>')
                   + '</True><False>' + _action("UpdateValueFormula", dest, '<Expression>"True"</Expression>')
                   + '</False></Condition>')
    partial = _action("UpdateValueReplace", dest,
                      "<Variable>enabled</Variable><ReplaceText>False</ReplaceText>")
    root = _app(_node(1, "ToolContainer", '<Disabled value="False"/>'),
                _question("enabled", "CheckBox", "False", "7"),
                {"inverted": inverted, "conditional": conditional, "partial": partial}[style],
                _connection(7, 9, "Question", "#1") if style != "partial" else "")
    if style == "conditional":
        root.find("./Connections/Connection/Destination").set("Connection", "Condition")
    prepared, _, _ = prepare_parameters(_parse(root), None)
    for enabled in (True, False):
        configured, _ = configure_workflow(root, {"enabled": enabled}, native_value_targets=True)
        expected = enabled if style == "partial" else not enabled
        assert _binding(prepared, "1", {"enabled": enabled}) is expected
        assert (configured.find(".//Disabled").get("value").lower() == "true") is expected


def test_ordered_formula_condition_and_partial_configuration_writes():
    file_target = "1/File"
    root = _app(
        _node(1, "DbFileInput", '<File FileFormat="0">/saved/TOKEN.csv</File>')
        + _node(2, "TextInput", "<Fields><Field name='x'/></Fields><Data><r><c>left:TOKEN:right</c></r></Data>")
        + _node(3, "LockInInput", "<Query>SELECT TOKEN</Query>")
        + _node(4, "Directory", "<Directory>/saved/TOKEN</Directory>"),
        _question("part", default="old") + _question("flag", "CheckBox", "False"),
        "".join(
            _action("UpdateValueReplace", dest, "<Variable>part</Variable><ReplaceText>TOKEN</ReplaceText>")
            for dest in (file_target, "2/Data/r[1]/c[1]", "3/Query", "4/Directory")
        ) + '<Condition><Expression>[flag]</Expression><True>'
        + _action("UpdateValueFormula", file_target, '<Expression>Replace([Destination], ".csv", "-next.csv")</Expression>')
        + '</True></Condition>',
    )
    prepared, _, _ = prepare_parameters(_parse(root), None)
    params = {"part": "new", "flag": True}
    expected = ["/saved/new-next.csv", "left:new:right", "SELECT new", "/saved/new"]
    assert [_binding(prepared, str(i), params) for i in range(1, 5)] == expected
    configured, _ = configure_workflow(root, params, native_value_targets=True)
    assert [configured.findtext(path) for path in (".//File", ".//Data/r/c", ".//Query", ".//Directory")] == expected


def test_conditional_data_expression_branches_lower_to_existing_ast():
    root = _app(
        _node(1, "Formula", '<FormulaFields><FormulaField field="x" expression="[x] * 2" type="Int64"/></FormulaFields>'),
        _question("choose", "CheckBox", "False") + _question("offset", "NumericUpDown", "3"),
        '<Condition><Expression>[choose]</Expression><True>'
        + _action("UpdateValueFormula", "1/FormulaFields/FormulaField/@expression",
                  '<Expression>"[x] + " + ToString([offset])</Expression>')
        + '</True></Condition>',
    )
    _, expressions, _ = prepare_parameters(_parse(root), None)
    ast = expressions["1", ("formula_fields", 0, "expression")]
    assert isinstance(ast, ConditionalExpression)
    assert ast.condition == ParameterExpression("choose")
    assert isinstance(ast.true_value, BinaryExpression)
    assert ast.true_value.right == ParameterExpression("offset")
    assert ast.false_value.operator == "*"


@pytest.mark.parametrize(("kind", "tag", "payload", "expected"), [
    ("Select", "SelectFields", '<SelectField field="x" selected="False" size="8"/>',
     [{"source": "x", "rename": "x", "selected": False, "size": 8, "forced": False, "dtype": None}]),
    ("Sort", "SortInfo", '<Field field="x" order="Descending"/>', [{"field": "x", "order": "Descending"}]),
    ("Summarize", "SummarizeFields", '<SummarizeField field="x" action="Sum" rename="total"/>',
     [{"field": "x", "action": "Sum", "rename": "total", "concat_start": "", "separator": "", "concat_end": ""}]),
])
def test_update_raw_xml_is_a_typed_field_list(kind, tag, payload, expected):
    root = _app(_node(1, kind, f"<{tag}/>"), _question("fields"),
                _action("UpdateRawXml", f"1/{tag}", "<Expression>[fields]</Expression>"))
    prepared, _, _ = prepare_parameters(_parse(root), None)
    assert _binding(prepared, "1", {"fields": payload}) == expected
    with pytest.raises(ValueError, match="Invalid UpdateRawXml"):
        _binding(prepared, "1", {"fields": "<Node ToolID='99'/>"})


def test_used_question_with_unsupported_consumer_has_one_precise_blocker():
    root = _app(_node(1, "TextInput", "<Fields/>"), _question("content") + _question("unused", "RadioButton", "True"),
                _action("UpdateRawXml", "1/Fields", "<OuterXml value='True'/><Expression>[content]</Expression>"))
    analysis = analyze_app_interface(root)
    assert analysis.used_questions == analysis.unsupported_questions == {"content"}
    assert analysis.blockers == ("UpdateRawXml has unsupported subtree: 1/Fields",)
    assert analysis.unused_questions == ("unused",)
    with pytest.raises(UnsupportedLowering, match=r"^UpdateRawXml has unsupported subtree: 1/Fields$"):
        prepare_parameters(_parse(root), None)


def test_sentinel_select_resolves_nested_join_projection_not_incompatible_wire():
    root = _app(
        _node(1, "Directory", "<SelectFields/>")
        + _node(2, "Join", "<SelectConfiguration><Configuration><SelectFields/></Configuration></SelectConfiguration>"),
        _question("fields", "ListBox", "x=True"),
        _action("UpdateSelect", "-1/SelectFields", "<Variable>fields</Variable>", "9"),
        _connection(9, 1, "Action") + _connection(9, 2, "Action"),
    )
    destination = resolve_action_destination(root, root.find(".//Actions/Action"))
    assert destination.path == "2/SelectConfiguration/Configuration/SelectFields"
    prepared, _, _ = prepare_parameters(_parse(root), None, bind_for_package=True)
    assert _binding(prepared, "2", {"fields": ["Right_x=True"]}) == [
        {"source": "Right_x", "rename": "x", "input": "", "selected": True}
    ]


@pytest.mark.parametrize(("kind", "tag"), [("ToolContainer", "Disabled"), ("Detour", "DetourRight")])
def test_wireless_scalar_predicate_uses_the_receiving_node_scope(kind, tag):
    root = _app(
        _node(1, kind, f'<{tag} value="NOT [#1]"/>'),
        _question("enable", "CheckBox", "False", "7"),
        connections=_connection(7, 1, "Question", "#1"),
    )
    prepared, _, _ = prepare_parameters(_parse(root), None)
    for enable in (True, False):
        configured, _ = configure_workflow(root, {"enable": enable})
        assert _binding(prepared, "1", {"enable": enable}) is not enable
        assert configured.find(f".//{tag}").get("value") == str(not enable)


@pytest.mark.parametrize("selector", ["[2]", "[@field='result']"])
def test_ordered_partial_expression_writes_and_format_option(selector):
    destination = f"1/FormulaFields/FormulaField{selector}/@expression"
    root = _app(
        _node(1, "Formula",
              '<FormulaFields><FormulaField field="x" expression="[x]" type="Int64"/>'
              '<FormulaField field="result" expression="[x] * SCALE + BIAS" type="Int64"/></FormulaFields>')
        + _node(2, "DbFileInput", '<File FileFormat="0">x.csv</File>'
                '<FormatSpecificOptions><ImportLine>LINE</ImportLine></FormatSpecificOptions>'),
        _question("scale", "NumericUpDown", "2") + _question("bias", "NumericUpDown", "3"),
        _action("UpdateValueReplace", destination,
                "<Variable>scale</Variable><ReplaceText>SCALE</ReplaceText>")
        + _action("UpdateValueReplace", destination,
                  "<Variable>bias</Variable><ReplaceText>BIAS</ReplaceText>")
        + _action("UpdateValueReplace", "2/FormatSpecificOptions/ImportLine",
                  "<Variable>bias</Variable><ReplaceText>LINE</ReplaceText>"),
    )
    prepared, expressions, _ = prepare_parameters(_parse(root), None)
    formula = expressions["1", ("formula_fields", 1, "expression")]
    assert formula.left.right == ParameterExpression("scale")
    assert formula.right == ParameterExpression("bias")
    assert _binding(prepared, "2", {"bias": 12}) == "12"


def test_file_event_and_bare_expression_question_tokens_are_used():
    root = _app(
        _node(1, "Directory", "<Directory>/reports/%Question.region%</Directory>")
        + _node(2, "Formula", '<FormulaFields><FormulaField field="x" expression="[x] + %Question.offset%" type="Int64"/></FormulaFields>'),
        _question("region", default="east") + _question("offset", "NumericUpDown", "8")
        + _question("notification", default="done"),
    )
    ET.SubElement(root.find("./Properties"), "Events").append(
        ET.fromstring("<Event><cmd_CommandArguments>%Question.notification%</cmd_CommandArguments></Event>")
    )
    workflow = _parse(root)
    analysis = analyze_app_interface(workflow)
    assert analysis.event_references == {"notification"}
    assert analysis.bound_questions == {"region", "offset", "notification"}
    prepared, expressions, _ = prepare_parameters(workflow, None)
    assert expressions["2", ("formula_fields", 0, "expression")].right == ParameterExpression("offset")
    assert _binding(prepared, "1", {"region": "west"}) == "/reports/west"
