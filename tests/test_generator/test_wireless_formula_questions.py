from xml.etree import ElementTree as ET

import pytest

from alteryx2python.expressions.ast import LiteralExpression
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.generator.parameters import ParameterExpression
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.generator.wireless_questions import bind_formula_questions
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


def _wire(connection_list, question, target, *, wireless="True"):
    connection = ET.SubElement(connection_list, "Connection", name="#1", Wireless=wireless)
    ET.SubElement(connection, "Origin", ToolID=str(question), Connection="Question")
    ET.SubElement(connection, "Destination", ToolID=str(target), Connection="Question")


def _configured_formulas(path, *, conflict=False):
    builder = WorkflowBuilder()
    inputs = builder.add_text_input(["#1"], [["12"]])
    fields = [
        ("result", "Bool", "1", "[#1]"),
        ("description", "String", "16", "'[#1]'"),
    ]
    formulas = [builder.add_formula(fields) for _ in range(3)]
    for formula in formulas:
        builder.connect(inputs, formula)
    root = ET.fromstring(builder.render())
    questions = root.find("Properties/RuntimeProperties/Questions")
    for tool_id, name in [(10, "left"), (11, "right")]:
        question = ET.SubElement(questions, "Question")
        ET.SubElement(question, "Type").text = "CheckBoxGroup"
        ET.SubElement(question, "Name").text = name
        ET.SubElement(question, "ToolId", value=str(tool_id))
    connections = root.find("Connections")
    _wire(connections, 10, formulas[0])
    _wire(connections, 11, formulas[1])
    _wire(connections, 10, formulas[2], wireless="False")
    if conflict:
        _wire(connections, 11, formulas[0])
    workflow = XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), path)
    workflow.metadata["answers"] = {"left": True, "right": False}
    ids = [str(node_id) for node_id in formulas]
    return workflow, ids


def test_wireless_formula_questions_bind_only_wired_nodes(tmp_path):
    workflow, (first, second, _) = _configured_formulas(tmp_path / "wireless.yxmd")
    expressions = {}
    bind_formula_questions(workflow, expressions, [])
    path = ("formula_fields", 0, "expression")
    assert expressions == {
        (first, path): LiteralExpression(True),
        (second, path): LiteralExpression(False),
    }
    preserve = ("formula_fields", 1, "expression")
    expressions[(first, preserve)] = parse_expression("'[#1]'")
    bind_formula_questions(workflow, expressions, [{"name": "left"}])
    assert expressions[(first, path)] == LiteralExpression(True)
    expressions.pop((first, path))
    bind_formula_questions(workflow, expressions, [{"name": "left"}])
    assert expressions[(first, path)] == ParameterExpression("left")
    assert expressions[(first, preserve)] == LiteralExpression("[#1]")


def test_wireless_question_alias_conflict_is_diagnostic(tmp_path):
    workflow, _ = _configured_formulas(tmp_path / "wireless.yxmd", conflict=True)
    with pytest.raises(UnsupportedLowering, match="conflicts on Formula"):
        bind_formula_questions(workflow, {}, [])
