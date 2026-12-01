import json
from xml.etree import ElementTree

import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


@pytest.mark.parametrize("level", [0, 2])
def test_target_package_preserves_canonical_formula_tree_and_operator_types(tmp_path, level):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["amount"], [[1], [2]])
    formula = builder.add_formula([("doubled", "Int64", "8", "[amount]*2")])
    filter_id = builder.add_filter("[doubled] > 2")
    output = builder.add_csv_output("selected.csv")
    builder.connect(source, formula)
    builder.connect(formula, filter_id)
    builder.connect(filter_id, output, source_anchor="True")
    document = ElementTree.fromstring(builder.render())
    workflow = XmlWorkflowParser().parse_xml(ElementTree.tostring(document, encoding="unicode"), tmp_path / "typed.yxmd")
    package = ModularPackageGenerator().generate(workflow, optimization_level=level)

    plan = json.loads(package.files["canonical.ir.json"])
    nodes = {item["variant"]: item for item in plan["operators"]}
    assert nodes["TextInput"]["kind"] == "Scan"
    assert nodes["Formula"]["kind"] == "Derive"
    assert nodes["Filter"]["kind"] == "Filter"
    assert nodes["DbFileOutput"]["kind"] == "Write"
    expression = nodes["Formula"]["formulas"][0]["expression"]
    assert expression == {
        "kind": "BinaryExpression",
        "left": {"kind": "FieldReference", "name": "amount"},
        "operator": "*",
        "right": {"kind": "LiteralExpression", "value": 2},
    }
