"""Regressions for saved Select order and native Excel temporal cells."""

from datetime import datetime, time
from importlib import import_module

import pandas as pd
import pytest
from openpyxl import Workbook, load_workbook

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.tools.dbfileoutput import write_xlsx
from alteryx2python.tools.select import select_tool
from alteryx2python.workflow_generator import WorkflowBuilder


COLT_HEADER = [
    "Booking System Reference", "Order Reference", "CRM", "Client Name", "CIS",
    "WI Type", "Trade Dat", "Settlemen", "Exch", "Sedol", "Instrument Name",
    "Settlement Currency", "Settlement Amount", "Direction", "Price", "Settlement Office",
    "No Confirm Reason", "Contracting Office",
]


@pytest.fixture(params=[None, 0, 2], ids=["phase1", "O0", "O2"])
def level(request):
    return request.param


def _parse(builder, directory):
    path = directory / "workflow.yxmd"
    path.write_text(builder.render(), encoding="utf-8")
    return XmlWorkflowParser().parse(path)


def _compile(workflow, directory, level, monkeypatch):
    package = directory / f"p9a_{directory.name}"
    ModularPackageGenerator().generate(workflow, optimization_level=level).write(package)
    monkeypatch.syspath_prepend(str(directory))
    return import_module(package.name)


def _select_output(builder, sink, tmp_path, level, monkeypatch):
    workflow = _parse(builder, tmp_path)
    if level is None:
        return run_workflow_graph(workflow, WorkflowContext()).node_results[str(sink)].outputs["Output"]
    source = workflow.nodes[0].node_id
    inputs = run_workflow_graph(workflow, WorkflowContext(), target_node_ids={source}).node_results
    package = _compile(workflow, tmp_path, level, monkeypatch)
    key, = import_module(f"{package.__name__}.io_utils").load_config()["references"]
    return package.transform(
        {}, references={key: inputs[source].outputs["Output"]},
    )


def _add_select(builder, fields, order):
    flag = f'<OrderChanged value="{order}"/>' if order is not None else ""
    return builder._node("Select", f"{flag}<SelectFields>{fields}</SelectFields>", (100, 100))


@pytest.mark.parametrize("wildcard", [False, True])
def test_select_resolves_casing_before_cast_rename_and_exclusion(tmp_path, monkeypatch, level, wildcard):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Trade Date", "BicCode", "Drop", "Desk"], [["Mon", "12", "x", "EQ"]])
    select = _add_select(builder, f"""
        <SelectField field="BICCODE" rename="BICCODE" type="Int32" selected="True"/>
        <SelectField field="TRADE DATE" selected="True"/>
        <SelectField field="drop" selected="False"/>
        <SelectField field="*Unknown" selected="{wildcard}"/>
    """, True)
    builder.connect(source, select)
    result = _select_output(builder, select, tmp_path, level, monkeypatch)
    assert list(result) == ["BICCODE", "Trade Date"] + (["Desk"] if wildcard else [])
    assert result["BICCODE"].tolist() == [12]
    assert result.attrs["alteryx_schema"][0]["name"] == "BICCODE"


@pytest.mark.parametrize("forced", [False, True])
def test_select_casts_keep_colt_input_order(tmp_path, monkeypatch, level, forced):
    builder = WorkflowBuilder()
    casts = {
        "CRM": ("Int64", 8), "CIS": ("Int64", 8), "Trade Dat": ("Date", 10),
        "Settlemen": ("Date", 10), "Settlement Amount": ("Double", 8), "Price": ("Double", 8),
    }
    values = {"CRM": "12", "CIS": "23", "Trade Dat": "2026-11-30", "Settlemen": "2026-12-14",
              "Settlement Amount": "14.5", "Price": "1.25"}
    source = builder.add_text_input(COLT_HEADER, [[values.get(name, "other") for name in COLT_HEADER]])
    cast = builder.add_select(
        [(name, "True") for name in casts],
        field_types={name: (f"{dtype}:Forced" if forced else dtype, size)
                     for name, (dtype, size) in casts.items()},
    )
    builder.connect(source, cast)
    output = _select_output(builder, cast, tmp_path, level, monkeypatch)

    assert list(output.columns) == COLT_HEADER
    assert output.loc[0, list(casts)].tolist() == [12, 23, "2026-11-30", "2026-12-14", 14.5, 1.25]
    declarations = {field["name"]: field["type"] for field in output.attrs["alteryx_schema"]}
    assert {name: declarations[name] for name in casts} == {name: dtype for name, (dtype, _) in casts.items()}


@pytest.mark.parametrize("preceding_order", [False, True])
def test_select_rename_keeps_its_input_position(tmp_path, monkeypatch, level, preceding_order):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Desk", "Trade", "Old", "Risk"], [["EQ", "10", "old", "High"]])
    previous = _add_select(builder, """
        <SelectField field="Risk" selected="True"/>
        <SelectField field="Trade" selected="True" rename="TradeID"/>
        <SelectField field="Old" selected="True"/>
        <SelectField field="Desk" selected="True"/>
    """, preceding_order)
    select = _add_select(builder, """
        <SelectField field="TradeID" rename="Old" type="Int64" selected="True"/>
        <SelectField field="Old" selected="False"/>
        <SelectField field="*Unknown" selected="True"/>
    """, False)
    builder.connect(source, previous)
    builder.connect(previous, select)
    output = _select_output(builder, select, tmp_path, level, monkeypatch)

    assert list(output.columns) == (["Risk", "Old", "Desk"] if preceding_order else ["Desk", "Old", "Risk"])
    assert output["Old"].tolist() == [10]


@pytest.mark.parametrize("order", [True, None])
def test_select_expands_unknown_at_its_saved_position(tmp_path, monkeypatch, level, order):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Desk", "Trade", "Risk"], [["EQ", "10", "High"]])
    select = _add_select(builder, """
        <SelectField field="Trade" selected="True"/>
        <SelectField field="*Unknown" selected="True"/>
    """, order)
    builder.connect(source, select)
    assert list(_select_output(builder, select, tmp_path, level, monkeypatch)) == ["Trade", "Desk", "Risk"]


def test_select_tool_preserves_order_with_saved_metadata():
    frame = pd.DataFrame({"Desk": ["EQ"], "Trade": ["10"], "Risk": ["High"]})
    output = select_tool({"Input": frame}, {
        "order_changed": False,
        "select_fields": [{"source": "Trade", "rename": "Trade ID"}, {"source": "*Unknown"}],
        "expected_output_schema": {"fields": [{"name": name} for name in ["Trade ID", "Risk", "Desk"]]},
    }, WorkflowContext())["Output"]
    assert list(output) == ["Desk", "Trade ID", "Risk"]


def _seed_workbook(path):
    book = Workbook()
    book.active.title = "Data"
    book.active.append(["stale data"])
    book.create_sheet("Keep").append(["untouched"])
    book.save(path)
    book.close()


def _assert_temporal_cells(path, row=2):
    book = load_workbook(path, read_only=True)
    try:
        sheet = book["Data"]
        header = [cell.value for cell in sheet[1]]
        for column, expected in [
            ("Day", "2026-11-30T00:00:00"),
            ("Moment", "2026-11-30T14:35:09"),
            ("Clock", "14:35:09"),
        ]:
            cell = sheet.cell(row, header.index(column) + 1)
            assert (cell.data_type, cell.value.isoformat()) == ("d", expected)
        return [cell.value for cell in sheet[row]]
    finally:
        book.close()


def test_excel_temporal_schema_survives_workflow(tmp_path, monkeypatch, level):
    builder = WorkflowBuilder()
    left = builder.add_text_input(
        ["ID", "Trade Dat", "Moment"],
        [["2", "2026-12-01", "2026-12-01 10:00:00"], ["1", "2026-11-30", "2026-11-30 14:35:09"]],
    )
    right = builder.add_text_input(["Key", "Desk"], [["2", "FX"], ["1", "EQ"]])
    select = builder.add_select(
        [("Trade Dat", "True"), ("Moment", "True")],
        field_types={"Trade Dat": ("Date", 10), "Moment": ("DateTime", 19)},
    )
    formula = builder.add_formula([("Clock", "Time", "8", "[Moment]")])
    filter_ = builder.add_filter("[ID] > 0")
    join = builder.add_join("ID", "Key")
    builder.nodes_xml[-1] = builder.nodes_xml[-1].replace(
        '<SelectFields><SelectField field="*Unknown"',
        '<SelectFields><SelectField field="Left_Trade Dat" rename="Day" selected="True"/>'
        '<SelectField field="*Unknown"',
    )
    union = builder.add_union()
    sort = builder.add_sort([("Day", "Descending")])
    sample = builder._node(
        "Sample", '<Mode>First</Mode><N>2</N><GroupFields><Field name="Desk"/></GroupFields>',
        (400, 100),
    )
    unique = builder.add_unique("ID")
    builder.connect(left, select)
    builder.connect(select, formula)
    builder.connect(formula, filter_)
    builder.connect(filter_, join, "True", "Left")
    builder.connect(right, join, "Output", "Right")
    builder.connect(join, union, "Join")
    builder.connect(join, union, "Join")
    builder.connect(union, sort)
    builder.connect(sort, sample)
    builder.connect(sample, unique)
    for suffix in (".xlsx", ".xlsm"):
        sink = builder._node(
            "DbFileOutput", f'<File FileFormat="25">trades{suffix}|||Data$</File>'
            "<FormatSpecificOptions><OutputOption>OverwriteSheet</OutputOption></FormatSpecificOptions>",
            (500, 100),
        )
        builder.connect(unique, sink, "Unique")
        _seed_workbook(tmp_path / f"trades{suffix}")

    workflow = _parse(builder, tmp_path)
    if level is None:
        results = run_workflow_graph(workflow, WorkflowContext()).node_results
        for node, anchor in [
            (select, "Output"), (formula, "Output"), (filter_, "True"), (join, "Join"),
            (union, "Output"), (sort, "Output"), (sample, "Output"), (unique, "Unique"),
        ]:
            frame = results[str(node)].outputs[anchor]
            declarations = {field["name"]: field["type"] for field in frame.attrs["alteryx_schema"]}
            day = "Day" if node >= join else "Trade Dat"
            assert (declarations[day], declarations["Moment"]) == ("Date", "DateTime")
            if node != select:
                assert declarations["Clock"] == "Time"
        assert results[str(sort)].outputs["Output"]["ID"].tolist() == [2, 2, 1, 1]
    else:
        package = _compile(workflow, tmp_path, level, monkeypatch)
        config = import_module(f"{package.__name__}.io_utils").load_config(output_dir=tmp_path)
        package.run_pipeline(config)

    for suffix in (".xlsx", ".xlsm"):
        path = tmp_path / f"trades{suffix}"
        assert _assert_temporal_cells(path) == [
            1, datetime(2026, 11, 30), datetime(2026, 11, 30, 14, 35, 9), time(14, 35, 9), 1, "EQ",
        ]
        book = load_workbook(path, read_only=True)
        try:
            assert book["Keep"]["A1"].value == "untouched"
            assert book["Data"].max_row == 3
        finally:
            book.close()


@pytest.mark.parametrize(("suffix", "mode", "count"), [
    (".xlsx", "replace_file", 5000),  # bulk writer
    (".xlsm", "replace_file", 5000),  # openpyxl write-only
    (".xlsm", "append", 3),          # openpyxl with an existing workbook
])
def test_excel_temporal_writers_keep_invalid_null_and_text_cells(tmp_path, suffix, mode, count):
    frame = pd.DataFrame([
        ["2026-11-30T23:00:00", "2026-11-30T14:35:09", "14:35:09", "2026-11-30"],
        ["invalid", "invalid", "invalid", "invalid"],
        [None, float("nan"), pd.NA, "null"],
        *[["2026-11-30 12:00:00", "2026-11-30 14:35:09", "14:35:09", "2026-11-30"]] * (count - 3),
    ], columns=["Day", "Moment", "Clock", "Text"])
    frame.attrs["alteryx_schema"] = [
        {"name": name, "type": dtype}
        for name, dtype in zip(frame.columns, ["Date", "DateTime", "Time", "V_WString"])
    ]
    path = tmp_path / f"trades{suffix}"
    if mode == "append":
        write_xlsx(path, frame.iloc[:1], "Data")
    write_xlsx(path, frame, "Data", mode=mode)
    row = 3 if mode == "append" else 2
    assert _assert_temporal_cells(path, row)[-1] == "2026-11-30"
    book = load_workbook(path, read_only=True)
    try:
        sheet = book["Data"]
        assert [(cell.data_type, cell.value) for cell in sheet[row + 1]] == [("s", "invalid")] * 4
        assert [cell.value for cell in sheet[row + 2]] == [None, None, None, "null"]
    finally:
        book.close()
    assert frame["Day"].iloc[0] == "2026-11-30T23:00:00"
