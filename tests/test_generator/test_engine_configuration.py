import csv
import subprocess
import sys
from xml.etree import ElementTree as ET

import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


@pytest.mark.parametrize("amp", [False, True])
def test_simple_filter_operand_location_and_mode_priority(tmp_path, amp):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Count"], [[1], [2], [3]])
    output_cases = [
        ("top", "", "2", None, [] if amp else ["2"]),
        ("nested", "2", None, None, ["2"]),
        ("priority", "3", "2", "[Count]=1", ["3"]),
    ]
    for name, nested, top, expression, _ in output_cases:
        config = ET.Element("Configuration")
        ET.SubElement(config, "Mode").text = "Simple"
        simple = ET.SubElement(config, "Simple")
        ET.SubElement(simple, "Field").text = "Count"
        ET.SubElement(simple, "Operator").text = "="
        if nested:
            ET.SubElement(ET.SubElement(simple, "Operands"), "Operand").text = nested
        if top:
            ET.SubElement(ET.SubElement(config, "Operands"), "Operand").text = top
        if expression:
            ET.SubElement(config, "Expression").text = expression
        node = builder._node("Filter", "".join(ET.tostring(item, encoding="unicode") for item in config), (250, 100))
        builder.connect(source, node)
        builder.connect(node, builder.add_csv_output(f"{name}.csv"), source_anchor="True")
    root = ET.fromstring(builder.render())
    ET.SubElement(root.find("Properties"), "RunWithE2", value=str(amp))
    ir = XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), tmp_path / "filter.yxmd")
    ModularPackageGenerator().generate(ir).write(tmp_path / "target")
    process = subprocess.run(
        [sys.executable, "-m", "target", "--output-dir", "out"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert process.returncode == 0, process.stderr
    for name, _, _, _, values in output_cases:
        with (tmp_path / "out" / f"{name}.csv").open(newline="", encoding="latin-1") as stream:
            assert list(csv.reader(stream)) == [["Count"], *[[value] for value in values]]


def test_amp_findreplace_defaults_to_replacing_every_match(tmp_path):
    builder = WorkflowBuilder()
    targets = builder.add_text_input(["label"], [["cat cat"], ["Cat cat"]])
    lookup = builder.add_text_input(["term", "replacement"], [["cat", "X"]])
    node = builder._node(
        "FindReplace", "<FieldFind>label</FieldFind><FieldSearch>term</FieldSearch>"
        "<ReplaceFoundField>replacement</ReplaceFoundField><ReplaceMode>Replace</ReplaceMode>"
        "<FindMode>FindAny</FindMode>", (250, 100),
    )
    builder.connect(targets, node, target_anchor="Targets")
    builder.connect(lookup, node, target_anchor="Source")
    builder.connect(node, builder.add_csv_output("result.csv"))
    root = ET.fromstring(builder.render())
    ET.SubElement(root.find("Properties"), "RunWithE2", value="True")
    ir = XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), tmp_path / "find.yxmd")
    ModularPackageGenerator().generate(ir).write(tmp_path / "target")
    process = subprocess.run(
        [sys.executable, "-m", "target", "--output-dir", "out"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert process.returncode == 0, process.stderr
    with (tmp_path / "out/result.csv").open(newline="", encoding="latin-1") as stream:
        assert list(csv.reader(stream)) == [["label"], ["X X"], ["Cat X"]]


@pytest.mark.parametrize("amp", [False, True])
@pytest.mark.parametrize("level", [0, 2])
def test_csv_text_and_conversions_match_designer(tmp_path, amp, level):
    # Designer 2025.1.2 observations in m3_tools/batch1/csv-typed-verified-*.
    (tmp_path / "input.csv").write_bytes(
        b"Account,Amount,Rate\r\n0012345,10,2.5\r\n0000009,20,\r\n",
    )
    builder = WorkflowBuilder()
    source = builder._node(
        "DbFileInput", '<File FileFormat="0">input.csv</File><FormatSpecificOptions>'
        '<CodePage>65001</CodePage></FormatSpecificOptions>', (80, 80),
    )
    limited = builder._node(
        "DbFileInput", '<File FileFormat="0">input.csv</File><FormatSpecificOptions>'
        '<CodePage>65001</CodePage><FieldLen>4</FieldLen></FormatSpecificOptions>', (80, 200),
    )
    selected = builder.add_select(
        [("Account", "True"), ("Amount", "True"), ("Rate", "True")],
        field_types={"Amount": ("Int32", None), "Rate": ("Double", None)},
    )
    formula = builder.add_formula([("AmountPlus", "Int32", "", "ToNumber([Amount])+1")])
    totals = builder.add_summarize([("Amount", "Sum", "Total")])
    builder.connect(source, selected)
    builder.connect(source, formula)
    builder.connect(selected, totals)
    expected = {
        "raw": (source, [["Account", "Amount", "Rate"], ["0012345", "10", "2.5"], ["0000009", "20", ""]]),
        "limited": (limited, [["Account", "Amount", "Rate"], ["0012", "10", "2.5"], ["0000", "20", ""]]),
        "formula": (formula, [["Account", "Amount", "Rate", "AmountPlus"], ["0012345", "10", "2.5", "11"],
                              ["0000009", "20", "", "21"]]),
        "totals": (totals, [["Total"], ["30"]]),
    }
    for name, (node, _) in expected.items():
        builder.connect(node, builder.add_csv_output(f"{name}.csv"))
    root = ET.fromstring(builder.render())
    ET.SubElement(root.find("Properties"), "RunWithE2", value=str(amp))
    ir = XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), tmp_path / "csv.yxmd")
    ModularPackageGenerator().generate(ir, optimization_level=level).write(tmp_path / "target")
    process = subprocess.run(
        [sys.executable, "-m", "target", "--input-dir", ".", "--output-dir", "out"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert process.returncode == 0, process.stderr
    for name, (_, rows) in expected.items():
        with (tmp_path / "out" / f"{name}.csv").open(newline="", encoding="latin-1") as stream:
            assert list(csv.reader(stream)) == rows
