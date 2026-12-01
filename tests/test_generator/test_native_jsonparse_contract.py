import csv
import subprocess
import sys
from xml.etree import ElementTree

import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


def _workflow(tmp_path, amp, cases):
    builder = WorkflowBuilder()
    for label, fragment, values in cases:
        source = builder.add_text_input(["ID", "Document"], list(enumerate(values, 1)))
        parser = builder._node("JSONParse", "<JSON_Field>Document</JSON_Field>" + fragment, (300, 100))
        builder.connect(source, parser)
        builder.connect(parser, builder.add_csv_output(f"{label}.csv"))
    root = ElementTree.fromstring(builder.render())
    ElementTree.SubElement(root.find("Properties"), "RunWithE2", value=str(amp))
    return XmlWorkflowParser().parse_xml(ElementTree.tostring(root, encoding="unicode"), tmp_path / "json.yxmd")


def _execute(tmp_path, level, workflow):
    ModularPackageGenerator().generate(workflow, optimization_level=level).write(tmp_path / "target")
    result = subprocess.run(
        [sys.executable, "-m", "target", "--output-dir", "out"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr


def _read(tmp_path, filename):
    with (tmp_path / "out" / f"{filename}.csv").open(encoding="utf-8", newline="") as stream:
        return list(csv.reader(stream))


@pytest.mark.parametrize("level", [0, 2])
@pytest.mark.parametrize("amp", [False, True])
def test_jsonparse_scalar_modes_designer_contract(tmp_path, level, amp):
    # Native cache cases in m3_tools/batch2/canvas/json-xml-{classic,amp}.
    rows = ['{"word":"one","number":2,"decimal":1.5,"truth":true,"falsy":false,"empty":null}']
    legacy = '<SingleField value="False"/>'
    single = "<Mode>SingleField</Mode>"
    cases = [
        ("default", "", rows),
        ("legacy", legacy, rows),
        ("explicit", legacy + single, rows),
    ]
    _execute(tmp_path, level, _workflow(tmp_path, amp, cases))
    single_rows = [
        ["ID", "JSON_Name", "JSON_ValueString"],
        ["1", "word", "one"], ["1", "number", "2"], ["1", "decimal", "1.5"],
        ["1", "truth", "1"], ["1", "falsy", "0"], ["1", "empty", ""],
    ]
    multi_rows = [
        ["ID", "JSON_Name", "JSON_ValueString", "JSON_ValueInt", "JSON_ValueFloat", "JSON_ValueBool"],
        ["1", "word", "one", "", "", ""], ["1", "number", "", "2", "", ""],
        ["1", "decimal", "", "", "1.5", ""], ["1", "truth", "", "", "", "True"],
        ["1", "falsy", "", "", "", "False"], ["1", "empty", "", "", "", ""],
    ]
    assert _read(tmp_path, "default") == single_rows
    assert _read(tmp_path, "legacy") == multi_rows
    assert _read(tmp_path, "explicit") == (single_rows if amp else multi_rows)


@pytest.mark.parametrize("level", [0, 2])
def test_amp_jsonparse_array_and_object_modes(tmp_path, level):
    # Typed native cases in m3_tools/batch2/canvas/json-shapes-amp.
    cases = [
        ("arrays", "<Mode>Flatten</Mode>", ['[1,null,true,"abc",[2],{"x":1}]', "[]", '{"x":1}']),
        ("objects", "<Mode>Unnest</Mode>", ['{"a":1,"b":{"k":2}}', '{"a":3,"c":false}', '{"a":null}']),
    ]
    _execute(tmp_path, level, _workflow(tmp_path, True, cases))
    assert _read(tmp_path, "arrays") == [
        ["ID", "Document_flatten", "Document_idx"],
        ["1", "1", "1"], ["1", "", "2"], ["1", "true", "3"], ["1", "abc", "4"],
        ["1", "[2]", "5"], ["1", '{"x":1}', "6"], ["2", "", "1"], ["3", "", "1"],
    ]
    assert _read(tmp_path, "objects") == [
        ["ID", "Document.a", "Document.b", "Document.c"],
        ["1", "1", '{"k":2}', ""], ["2", "3", "", "False"], ["3", "", "", ""],
    ]


@pytest.mark.parametrize("mode", ["Flatten", "Unnest"])
def test_classic_jsonparse_rejects_amp_only_modes(tmp_path, mode):
    workflow = _workflow(tmp_path, False, [("data", f"<Mode>{mode}</Mode>", ['{"a":1}'])])
    with pytest.raises(UnsupportedLowering, match=f"JSONParse {mode} requires AMP"):
        ModularPackageGenerator().generate(workflow)
