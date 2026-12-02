"""Phase 1 and generated-package regressions for Batch B."""

from decimal import Decimal
import importlib

import pandas as pd
from pandas.testing import assert_frame_equal
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parity.runtime_facts import extract_runtime_facts
from alteryx2python.parity.snapshot import frame_snapshot
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.workflow_generator import WorkflowBuilder
from alteryx2python.yxdb_writer import write_yxdb_table


@pytest.fixture(params=[0, 2], ids=["O0", "O2"])
def compile_package(request, tmp_path, monkeypatch):
    def compile_workflow(workflow, *, facts=None):
        artifact = ModularPackageGenerator().generate(
            workflow, optimization_level=request.param, runtime_facts=facts,
        )
        package = tmp_path / f"batch_b_{tmp_path.name}"
        artifact.write(package)
        monkeypatch.syspath_prepend(str(tmp_path))
        return importlib.import_module(package.name).transform

    return compile_workflow


def _read_node(builder, path, *, yxdb=False):
    file_format = 19 if yxdb else 0
    return builder._node(
        "DbFileInput",
        f'<File FileFormat="{file_format}">{path}</File>'
        "<FormatSpecificOptions><HeaderRow>True</HeaderRow><Delimeter>,</Delimeter>"
        "<CodePage>65001</CodePage></FormatSpecificOptions>",
        (50, 50),
    )


def _workflow(builder, tmp_path):
    path = tmp_path / "workflow.yxmd"
    path.write_text(builder.render(), encoding="utf-8")
    return XmlWorkflowParser().parse(path)


def _phase_one(workflow):
    return run_workflow_graph(workflow, WorkflowContext()).node_results


def _output(nodes, node_id, anchor="Output"):
    return nodes[str(node_id)].outputs[anchor]


def _facts(workflow, executed):
    return extract_runtime_facts(workflow, {"nodes": {
        node_id: {"status": "success", "outputs": {
            anchor: frame_snapshot(frame) for anchor, frame in result.outputs.items()
        }}
        for node_id, result in executed.items()
    }})


def _assert_same_frame(expected, actual):
    assert_frame_equal(actual, expected)
    assert actual.attrs.get("alteryx_schema") == expected.attrs.get("alteryx_schema")


def _write_declared_yxdb(path, column, values, dtype, size, *, scale=None):
    frame = pd.DataFrame({column: pd.Series(values, dtype=object)})
    field = {"name": column, "type": dtype, "size": size}
    if scale is not None:
        field["scale"] = scale
    frame.attrs["alteryx_schema"] = [field]
    write_yxdb_table(path, frame)


def test_union_reconciles_decimal_scales_and_future_mixed_input(tmp_path, compile_package):
    left_path, right_path = tmp_path / "left.yxdb", tmp_path / "right.yxdb"
    _write_declared_yxdb(left_path, "Amount", [Decimal("1.25")], "FixedDecimal", 10, scale=2)
    _write_declared_yxdb(right_path, "Amount", [Decimal("2.125")], "FixedDecimal", 10, scale=3)
    builder = WorkflowBuilder()
    left, right = (_read_node(builder, path, yxdb=True) for path in (left_path, right_path))
    union = builder.add_union()
    builder.connect(left, union, target_anchor="#1")
    builder.connect(right, union, target_anchor="#2")
    workflow = _workflow(builder, tmp_path)

    baseline = _phase_one(workflow)
    facts = _facts(workflow, baseline)
    assert str(union) in facts["union_homogeneous_nodes"]
    transform = compile_package(workflow, facts=facts)

    def run_package(run):
        actual = transform({f"input_{node}": _output(run, node) for node in (left, right)})
        _assert_same_frame(_output(run, union), actual)
        return actual

    widened = run_package(baseline)
    assert widened["Amount"].tolist() == [Decimal("1.250"), Decimal("2.125")]
    assert widened["Amount"].iloc[0].as_tuple().exponent == -3
    assert widened.attrs["alteryx_schema"] == [{"name": "Amount", "type": "FixedDecimal", "size": "11.3"}]

    _write_declared_yxdb(right_path, "Amount", ["correction"], "V_WString", 20)
    mixed = run_package(_phase_one(workflow))
    assert mixed["Amount"].tolist() == ["1.25", "correction"]


def test_grouped_summarize_keeps_exact_boxed_int64_and_classic_null_order(tmp_path, compile_package):
    source_path = tmp_path / "trades.yxdb"
    frame = pd.DataFrame(
        {"Desk": ["Z", "A", "A", None], "Amount": [7, 9007199254740993, None, 2]}, dtype=object,
    )
    frame.attrs["alteryx_schema"] = [
        {"name": "Desk", "type": "V_WString", "size": 20},
        {"name": "Amount", "type": "Int64", "size": 8},
    ]
    write_yxdb_table(source_path, frame)
    builder = WorkflowBuilder()
    source = _read_node(builder, source_path, yxdb=True)
    summary = builder.add_summarize([("Desk", "GroupBy", "Desk"), ("Amount", "Sum", "Total")])
    builder.connect(source, summary)
    workflow = _workflow(builder, tmp_path)
    phase_one = _phase_one(workflow)

    actual = compile_package(workflow)({f"input_{source}": _output(phase_one, source)})
    _assert_same_frame(_output(phase_one, summary), actual)
    assert pd.isna(actual["Desk"].iloc[0])
    assert actual["Desk"].tolist()[1:] == ["A", "Z"]
    assert actual["Total"].tolist() == [2, 9007199254740993, 7]


@pytest.mark.parametrize(
    ("saved_columns", "expected_columns"),
    [
        (None, ["Trade", "Desk", "Risk", "Book"]),
        (["Book", "Trade", "Desk"], ["Book", "Trade", "Desk", "Risk"]),
    ],
)
def test_select_places_unknown_and_respects_saved_order(
    tmp_path, compile_package, saved_columns, expected_columns,
):
    path = tmp_path / "trades.csv"
    path.write_text("Desk,Trade,Risk,BookId,DropMe\nEQ,001,High,ABCDEF,discard\n", encoding="utf-8")
    builder = WorkflowBuilder()
    source = _read_node(builder, path)
    select = builder._node("Select", """
        <OrderChanged value="True"/>
        <SelectFields>
          <SelectField field="Trade" selected="True"/>
          <SelectField field="*Unknown" selected="True"/>
          <SelectField field="BookId" rename="Book" type="V_WString" size="3" selected="True"/>
          <SelectField field="DropMe" selected="False"/>
        </SelectFields>
    """, (100, 100))
    if saved_columns:
        fields = "".join(f'<Field name="{name}" type="V_WString" size="20"/>' for name in saved_columns)
        builder.nodes_xml[-1] = builder.nodes_xml[-1].replace(
            "</Properties>", f'<MetaInfo connection="Output"><RecordInfo>{fields}</RecordInfo></MetaInfo></Properties>',
        )
    builder.connect(source, select)
    workflow = _workflow(builder, tmp_path)
    with pytest.warns(RuntimeWarning, match="truncated to 3 characters"):
        phase_one = _phase_one(workflow)
    transform = compile_package(workflow)
    with pytest.warns(RuntimeWarning, match="truncated to 3 characters"):
        actual = transform({f"input_{source}": _output(phase_one, source)})
    _assert_same_frame(_output(phase_one, select), actual)
    assert list(actual) == expected_columns
    assert actual["Book"].tolist() == ["ABC"]
    assert next(field for field in actual.attrs["alteryx_schema"] if field["name"] == "Book")["size"] == 3


def test_forced_cast_select_keeps_order_of_preceding_select(tmp_path, compile_package):
    path = tmp_path / "input.csv"
    path.write_text("A,B\n20,10\n", encoding="utf-8")
    builder = WorkflowBuilder()
    source = _read_node(builder, path)
    reorder = builder._node("Select", """
        <OrderChanged value="True"/>
        <SelectFields>
          <SelectField field="B" selected="True"/>
          <SelectField field="A" selected="True"/>
          <SelectField field="*Unknown" selected="False"/>
        </SelectFields>
    """, (100, 100))
    cast = builder.add_select(
        [("A", "True"), ("B", "True")], include_unknown=False,
        field_types={"A": ("Int64:Forced", 8), "B": ("Int64:Forced", 8)},
    )
    builder.connect(source, reorder)
    builder.connect(reorder, cast)
    workflow = _workflow(builder, tmp_path)
    phase_one = _phase_one(workflow)

    actual = compile_package(workflow)({f"input_{source}": _output(phase_one, source)})
    _assert_same_frame(_output(phase_one, cast), actual)
    assert list(actual) == ["B", "A"]
    assert actual.iloc[0].tolist() == [10, 20]


@pytest.mark.parametrize("save_schema", [False, True])
def test_appendfields_open_target_uses_collision_names_on_later_run(tmp_path, compile_package, save_schema):
    path = tmp_path / "trades.csv"
    path.write_text("Trade\nT1\n", encoding="utf-8")
    builder = WorkflowBuilder()
    target = _read_node(builder, path)
    if save_schema:
        builder.nodes_xml[-1] = builder.nodes_xml[-1].replace(
            "</Properties>", '<MetaInfo connection="Output"><RecordInfo>'
            '<Field name="Trade" type="V_WString" size="20"/></RecordInfo></MetaInfo></Properties>',
        )
    source = builder.add_text_input(["Limit"], [["100"]])
    append = builder._node("AppendFields", "<CartesianMode>Error</CartesianMode>", (250, 100))
    builder.connect(target, append, target_anchor="Targets")
    builder.connect(source, append, target_anchor="Source")
    workflow = _workflow(builder, tmp_path)
    baseline = _phase_one(workflow)
    facts = _facts(workflow, baseline)
    assert facts["node_output_columns"][str(target)]["Output"] == ["Trade"]
    transform = compile_package(workflow, facts=facts)

    def run_package(run):
        return transform(
            {f"input_{target}": _output(run, target)},
            references={f"reference_{source}": _output(run, source)},
        )

    _assert_same_frame(_output(baseline, append), run_package(baseline))
    path.write_text("Trade,Limit\nT1,25\n", encoding="utf-8")
    phase_one = _phase_one(workflow)
    actual = run_package(phase_one)
    _assert_same_frame(_output(phase_one, append), actual)
    assert list(actual) == ["Trade", "Limit", "Source_Limit"]
    assert actual.iloc[0].tolist() == ["T1", 25, 100]


def test_formula_and_multifield_declare_all_null_decimals_for_csv(tmp_path, compile_package):
    path = tmp_path / "trades.csv"
    path.write_text("Desk,Amount\nEQ,old\n", encoding="utf-8")
    builder = WorkflowBuilder()
    source = _read_node(builder, path)
    formula = builder.add_formula([("Amount", "FixedDecimal", "10.2", "Null()")])
    multi = builder._node("MultiFieldFormula", """
        <Fields><Field name="Amount" selected="True"/></Fields>
        <CopyOutput value="True"/><NewFieldAddOn>_Copy</NewFieldAddOn><NewFieldAddOnPos>Suffix</NewFieldAddOnPos>
        <Expression>Null()</Expression>
        <ChangeFieldType value="True"/><OutputFieldType type="FixedDecimal" size="12" scale="3"/>
    """, (250, 100))
    cleanse = builder._tool_id()
    builder.nodes_xml.append(f"""
        <Node ToolID="{cleanse}">
          <GuiSettings><Position x="350" y="100"/></GuiSettings>
          <Properties><Configuration><Value name="Check Box (117)">True</Value></Configuration></Properties>
          <EngineSettings Macro="Cleanse.yxmc"/>
        </Node>
    """)
    builder.connect(source, formula)
    builder.connect(formula, multi)
    builder.connect(multi, cleanse, target_anchor="Input2")
    builder.connect(cleanse, builder.add_csv_output(str(tmp_path / "clean.csv")), source_anchor="Output26")
    workflow = _workflow(builder, tmp_path)
    phase_one = _phase_one(workflow)

    actual = compile_package(workflow)({f"input_{source}": _output(phase_one, source)})
    _assert_same_frame(_output(phase_one, cleanse, "Output26"), actual)
    assert actual[["Amount", "Amount_Copy"]].iloc[0].tolist() == [Decimal(0), Decimal(0)]
    declared = {field["name"]: (field["type"], field["size"]) for field in actual.attrs["alteryx_schema"]}
    assert declared["Amount"] == ("FixedDecimal", "10.2")
    assert declared["Amount_Copy"] == ("FixedDecimal", "12.3")


@pytest.mark.parametrize(
    ("mode", "expected"), [("Empty", [0, 0, 0, 10]), ("NULL", [None, None, None, 10]), ("Nearest", [5, 20, 10, 10])],
)
def test_multirowformula_sorts_interleaved_groups_and_respects_boundaries(
    tmp_path, compile_package, mode, expected,
):
    path = tmp_path / "values.yxdb"
    values = pd.DataFrame({"Desk": ["B", "A", "B", None], "Value": [10, 20, 30, 5]})
    values.attrs["alteryx_schema"] = [
        {"name": "Desk", "type": "V_WString", "size": 20},
        {"name": "Value", "type": "Int64", "size": 8},
    ]
    write_yxdb_table(path, values)
    builder = WorkflowBuilder()
    source = _read_node(builder, path, yxdb=True)
    multirow = builder._node("MultiRowFormula", f"""
        <UpdateField value="False"/>
        <CreateField_Name>Previous</CreateField_Name><CreateField_Type>Int64</CreateField_Type>
        <CreateField_Size>8</CreateField_Size><NumRows value="1"/><OtherRows>{mode}</OtherRows>
        <Expression>[Row-1:Value]</Expression>
        <GroupByFields><Field field="Desk"/></GroupByFields>
    """, (250, 100))
    builder.connect(source, multirow)
    workflow = _workflow(builder, tmp_path)
    phase_one = _phase_one(workflow)

    actual = compile_package(workflow)({f"input_{source}": _output(phase_one, source)})
    _assert_same_frame(_output(phase_one, multirow), actual)
    assert actual["Value"].tolist() == [5, 20, 10, 30]
    assert [None if pd.isna(value) else value for value in actual["Previous"]] == expected
