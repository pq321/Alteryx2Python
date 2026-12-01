import csv
import json
from pathlib import Path
import subprocess
import sys
from xml.etree import ElementTree as ET

import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.app_config import compile_workflow
from alteryx2python.tools.unavailable import ToolUnavailableError


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "native_contracts"


def _app(engine, variant, source):
    root = ET.parse(FIXTURES / "frontend_actions_2025_1.yxwz").getroot()
    amp = str(engine == "amp")
    root.find("Properties/RunWithE2").set("value", amp)
    root.find("Properties/RuntimeProperties/EnableEngine2").set("value", amp)
    group = root.find(".//Actions/NoCondition/True")
    value_action, formula_action = group
    if variant == "value-formula-ref":
        formula_action.find("Expression").text = '"[x] + " + ToString([#1])'
    elif variant == "formula-value":
        group.remove(value_action)
        value_action.find("ReplaceText").text = "10"
        group.append(value_action)
    elif variant == "value-value":
        formula_action.find("Type").text = "UpdateValue"
        formula_action.find("Mode").text = "Simple"
        formula_action.remove(formula_action.find("Expression"))
        ET.SubElement(formula_action, "Variable").text = "factor"
    elif variant in {"one-token", "two-tokens"}:
        group.remove(formula_action)
        fields = root.find("./Nodes/Node[@ToolID='2']/Properties/Configuration/FormulaFields")
        expression = "[x] + (2)" if variant == "two-tokens" else "[x] + 100"
        ET.SubElement(fields, "FormulaField", field="Second", type="Int64", size="8", expression=expression)
    elif variant == "missing-constant":
        properties = root.find("Properties")
        properties.remove(properties.find("Constants"))
    return XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), source)


@pytest.mark.parametrize("engine", ["classic", "amp"])
@pytest.mark.parametrize(
    "variant", ["value-formula", "value-formula-ref", "formula-value", "value-value", "one-token", "two-tokens"]
)
def test_compiled_app_matches_native_action_outputs(tmp_path, engine, variant):
    gold = json.loads((FIXTURES / "frontend_actions_2025_1.json").read_text(encoding="utf-8"))
    workflow = _app(engine, variant, tmp_path / "source.yxwz")
    ModularPackageGenerator().generate(workflow).write(tmp_path / "package")
    cases = [(7, f"{engine}-{variant}")] if variant.endswith("-token") or variant == "two-tokens" else [
        (2, f"{engine}-default-{variant}"),
        (7, f"{engine}-override-{variant}"),
    ]
    for value, name in cases:
        output = tmp_path / name
        result = subprocess.run(
            [sys.executable, "-m", "package", "--set", f"factor={value}", "--output-dir", str(output)],
            cwd=tmp_path, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        with (output / "result.csv").open(encoding="utf-8-sig", newline="") as stream:
            assert list(csv.reader(stream)) == gold[name]


def test_amp_compile_rejects_missing_wired_question_constant(tmp_path):
    malformed = _app("amp", "missing-constant", tmp_path / "missing-constant.yxwz")
    with pytest.raises(UnsupportedLowering, match="missing Question constant declarations: factor"):
        ModularPackageGenerator().generate(malformed)


def _select_app(multiple):
    root = ET.parse(FIXTURES / "frontend_actions_2025_1.yxwz").getroot()
    question = root.find(".//Questions/Question[Name='factor']")
    question.find("Type").text = "ListBox"
    ET.SubElement(question, "Multiple", value=str(multiple))
    ET.SubElement(question, "Multiple_Custom", value="False")
    ET.SubElement(question, "Manual_Values").text = "x\nresult\n"
    question.find("Default").attrib.clear()
    question.find("Default").text = "x=False,result=True"
    group = root.find(".//Actions/NoCondition/True")
    group.clear()
    action = ET.SubElement(group, "Action")
    ET.SubElement(action, "Type").text = "UpdateSelect"
    ET.SubElement(action, "Variable").text = "factor"
    ET.SubElement(action, "SelectTool", value="6")
    root.find(".//Node[@ToolID='2']//FormulaField").set("expression", "[x] * 2")
    return root


def test_configured_update_select_compiles_to_selected_output(tmp_path):
    configured, answers = compile_workflow(_select_app(True), native_value_targets=True)
    assert answers == {"factor": ["x=False", "result=True"]}
    workflow = XmlWorkflowParser().parse_xml(ET.tostring(configured, encoding="unicode"), tmp_path / "select.yxmd")
    ModularPackageGenerator().generate(workflow).write(tmp_path / "package")
    result = subprocess.run(
        [sys.executable, "-m", "package", "--output-dir", "target"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    with (tmp_path / "target/result.csv").open(encoding="utf-8-sig", newline="") as stream:
        assert list(csv.reader(stream)) == [["result"], ["4"], ["10"]]


def test_configured_update_select_rejects_single_choice():
    with pytest.raises(ToolUnavailableError, match="requires a multi-select ListBox"):
        compile_workflow(_select_app(False), native_value_targets=True)
