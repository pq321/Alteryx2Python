import csv
import subprocess
import sys

import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


def _run_package(tmp_path, builder, output, *, amp, optimization_level):
    builder.connect(output, builder.add_csv_output("result.csv"))
    source = builder.render().replace(
        "<Properties><Memory", f'<Properties><RunWithE2 value="{amp}"/><Memory'
    )
    workflow = XmlWorkflowParser().parse_xml(source, tmp_path / "source.yxmd")
    package = tmp_path / "package"
    ModularPackageGenerator().generate(workflow, optimization_level=optimization_level).write(package)
    result = subprocess.run(
        [sys.executable, "-I", str(package), "--output-dir", str(tmp_path / "result")],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    with (tmp_path / "result" / "result.csv").open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.reader(stream))


@pytest.mark.parametrize("level", [0, 2])
@pytest.mark.parametrize("amp", [False, True])
def test_ungrouped_unique_value_tile_sorts_and_assigns_sequences(tmp_path, level, amp):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Group", "RowID"], [["b", "1"], ["a", "2"], ["b", "3"], ["a", "4"]])
    tile = builder._node(
        "Tile",
        '<Method>UniqueValue</Method><UniqueValue><UniqueFields><Field field="Group"/>'
        '</UniqueFields><DontSort value="False"/></UniqueValue>',
        (250, 100),
    )
    builder.connect(source, tile)
    output = _run_package(tmp_path, builder, tile, amp=amp, optimization_level=level)
    assert output == [
        ["Group", "RowID", "Tile_Num", "Tile_SequenceNum"],
        ["a", "2", "1", "1"], ["a", "4", "1", "2"], ["b", "1", "2", "1"], ["b", "3", "2", "2"],
    ]


@pytest.mark.parametrize("level", [0, 2])
@pytest.mark.parametrize("amp", [False, True])
@pytest.mark.parametrize(("reference", "expected"), [
    ("[Row-1:Amount]", ["0", "30", "0", "20"]),
    ("[Row-1:Previous]+[Amount]", ["30", "70", "20", "30"]),
])
def test_multirow_output_is_grouped_and_stable(tmp_path, level, amp, reference, expected):
    builder = WorkflowBuilder()
    source = builder.add_text_input(
        ["Group", "Amount"], [["b", "20"], ["a", "30"], ["b", "10"], ["a", "40"]],
    )
    row = builder._node(
        "MultiRowFormula",
        '<UpdateField value="False"/><CreateField_Name>Previous</CreateField_Name>'
        '<CreateField_Type>Int32</CreateField_Type><CreateField_Size>4</CreateField_Size>'
        '<OtherRows>Empty</OtherRows><NumRows value="1"/>'
        f'<Expression>{reference}</Expression><GroupByFields><Field field="Group"/></GroupByFields>',
        (250, 100),
    )
    builder.connect(source, row)
    output = _run_package(tmp_path, builder, row, amp=amp, optimization_level=level)
    assert output == [
        ["Group", "Amount", "Previous"],
        ["a", "30", expected[0]], ["a", "40", expected[1]],
        ["b", "20", expected[2]], ["b", "10", expected[3]],
    ]


@pytest.mark.parametrize("level", [0, 2])
@pytest.mark.parametrize("amp", [False, True])
def test_multi_field_copy_uses_engine_field_order(tmp_path, level, amp):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Group", "Label"], [["north", "blue"], ["south", "red"]])
    formula = builder._node(
        "MultiFieldFormula",
        '<FieldType>Text</FieldType><Fields orderChanged="False"><Field name="Label"/>'
        '<Field name="Group"/><Field name="*Unknown" selected="False"/></Fields>'
        '<NewFieldAddOn>Upper_</NewFieldAddOn><NewFieldAddOnPos>Prefix</NewFieldAddOnPos>'
        '<CopyOutput value="True"/><ChangeFieldType value="False"/>'
        '<Expression>Uppercase([_CurrentField_])</Expression>',
        (250, 100),
    )
    builder.connect(source, formula)
    output = _run_package(tmp_path, builder, formula, amp=amp, optimization_level=level)
    if amp:
        assert output == [
            ["Group", "Label", "Upper_Group", "Upper_Label"],
            ["north", "blue", "NORTH", "BLUE"], ["south", "red", "SOUTH", "RED"],
        ]
    else:
        assert output == [
            ["Group", "Label", "Upper_Label", "Upper_Group"],
            ["north", "blue", "BLUE", "NORTH"], ["south", "red", "RED", "SOUTH"],
        ]
