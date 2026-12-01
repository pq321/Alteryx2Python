import csv
import subprocess
import sys
from xml.etree import ElementTree

import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


@pytest.mark.parametrize("amp", [False, True])
@pytest.mark.parametrize("level", [0, 2])
def test_join_right_field_prefix_follows_retained_left_names(tmp_path, amp, level):
    builder = WorkflowBuilder()
    left = builder.add_text_input(["ID", "Value"], [[1, 3]])
    right = builder.add_text_input(["Key", "Value"], [[1, 7]])
    cases = [
        ("both", "", [["ID", "Value", "Key", "Right_Value"], ["1", "3", "1", "7"]]),
        ("drop", '<SelectField field="Left_Value" selected="False"/>', [["ID", "Key", "Value"], ["1", "1", "7"]]),
        ("rename", '<SelectField field="Left_Value" rename="Prior"/>', [["ID", "Prior", "Key", "Value"], ["1", "3", "1", "7"]]),
        ("explicit", '<SelectField field="Left_Value" selected="False"/><SelectField field="Right_Value" selected="True"/>',
         [["ID", "Key", "Value"], ["1", "1", "7"]]),
    ]
    for name, selection, _ in cases:
        config = (
            '<JoinInfo connection="Left"><Field field="ID"/></JoinInfo>'
            '<JoinInfo connection="Right"><Field field="Key"/></JoinInfo>'
            '<SelectConfiguration><Configuration outputConnection="Join">'
            '<OrderChanged value="False"/><SelectFields>' + selection +
            '<SelectField field="*Unknown" selected="True"/></SelectFields></Configuration></SelectConfiguration>'
        )
        join = builder._node("Join", config, (300, 100))
        builder.connect(left, join, target_anchor="Left")
        builder.connect(right, join, target_anchor="Right")
        builder.connect(join, builder.add_csv_output(f"{name}.csv"), source_anchor="Join")
    root = ElementTree.fromstring(builder.render())
    ElementTree.SubElement(root.find("Properties"), "RunWithE2", value=str(amp))
    workflow = XmlWorkflowParser().parse_xml(ElementTree.tostring(root, encoding="unicode"), tmp_path / "join.yxmd")
    ModularPackageGenerator().generate(workflow, optimization_level=level).write(tmp_path / "target")
    result = subprocess.run(
        [sys.executable, "-m", "target", "--output-dir", "out"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    for name, _, expected in cases:
        with (tmp_path / "out" / f"{name}.csv").open(encoding="utf-8", newline="") as stream:
            assert list(csv.reader(stream)) == expected
