"""Typed boundary tests for Phase 1 and standalone -O0/-O2 packages."""

from copy import deepcopy
import os
from pathlib import Path
import pickle
import re
import runpy
import subprocess
import sys
import xml.etree.ElementTree as ET

import numpy as np
import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.yxdb_file import read_yxdb_frame
from alteryx2python.yxdb_writer import write_yxdb_table


FIXTURES = Path(__file__).parent / "fixtures"
ENGINE = Path("D:/Alteryx/bin/AlteryxEngineCmd.exe")
BUILD = runpy.run_path(str(FIXTURES / "stress_s2" / "build_workflows.py"))
Workflow, xml, value, fields, embedded_select, field, selection = (
    BUILD[name] for name in ("Workflow", "xml", "value", "fields", "embedded_select", "field", "selection")
)


def source(workflow, names, rows, types=None):
    """Use the native text input and explicit field types, including for empty inputs."""
    if not types:
        return workflow.text("Values", names, rows)
    sizes = {"V_WString": 64, "Int64": 8, "Double": 8, "Date": 10, "DateTime": 19}
    return workflow.node("AlteryxSelect", "Typed values", selection([
        field(name, type=dtype, size=sizes[dtype]) for name, dtype in types.items()
    ] + [field("*Unknown")]), workflow.text("Values", names, rows))


def typed_source(workflow, names, rows, types):
    """Preserve whitespace and Int64 values through the workflow input boundary."""
    inputs = getattr(workflow, "typed_inputs", {})
    filename = f"input{len(inputs) + 1}.yxdb"
    frame = pd.DataFrame(rows, columns=names, dtype=object)
    sizes = {"V_WString": 64, "Int64": 8, "Double": 8, "Date": 10, "DateTime": 19}
    frame.attrs["alteryx_schema"] = [{"name": name, "type": types[name], "size": sizes[types[name]]}
                                     for name in names]
    inputs[filename] = frame
    workflow.typed_inputs = inputs
    return workflow.node("DbFileInput", "Typed values", [xml("File", filename, FileFormat="19")])


def materialize_inputs(workflow, directory):
    for filename, frame in getattr(workflow, "typed_inputs", {}).items():
        write_yxdb_table(directory / filename, frame)


def capture_native(workflow, probes, directory):
    """Run the installed Designer engine and decode its typed output files."""
    if not ENGINE.is_file():
        pytest.skip("AlteryxEngineCmd.exe is unavailable")
    directory.mkdir()
    materialize_inputs(workflow, directory)
    workflow = deepcopy(workflow)
    properties = workflow.document.find("Properties")
    properties.extend([xml("Memory", default="True"), value("GlobalRecordLimit", 0),
                       xml("TempFiles", fileCollation="True")])
    properties.find("RuntimeProperties").extend([xml("Actions"), xml("Questions")])
    for name, (tool, anchor) in probes.items():
        workflow.node("DbFileOutput", name, [
            xml("File", str(directory / f"{name}.yxdb"), FileFormat="19", MaxRecords=""),
            xml("Passwords"), xml("FormatSpecificOptions"), value("MultiFile", False),
        ], (tool, anchor, "Input"))
    path = directory / "capture.yxmd"
    workflow.write(path)
    result = subprocess.run(
        [str(ENGINE), str(path)], cwd=directory, capture_output=True, text=True,
        encoding="utf-8-sig", errors="replace", timeout=60,
        env={**os.environ, "TEMP": str(directory), "TMP": str(directory)},
    )
    console = result.stdout + result.stderr
    if re.search(r"not licensed|no valid license", console, re.I):
        pytest.skip("EngineCmd is missing its workflow execution license")
    assert result.returncode in (0, 1), console
    artifacts = [directory / f"{name}.yxdb" for name in probes]
    if result.returncode == 0 and not any(path.is_file() for path in artifacts):
        pytest.skip("EngineCmd returned success without materializing any native output")
    assert all(path.is_file() for path in artifacts), result.stdout + result.stderr
    return {name: read_yxdb_frame(directory / f"{name}.yxdb") for name in probes}


def python_outputs(workflow, probes, directory, *, failure=None, normalized_fields=None):
    materialize_inputs(workflow, directory)
    path = directory / "workflow.yxmd"
    workflow.write(path)
    ir = XmlWorkflowParser().parse(path)
    for node_id, fields in (normalized_fields or {}).items():
        node = next(node for node in ir.nodes if node.node_id == node_id)
        node.config["normalized"]["summarize_fields"] = fields
    expected = {}
    if failure:
        with pytest.raises(ValueError, match=re.escape(failure)):
            run_workflow_graph(ir, WorkflowContext())
    else:
        phase1 = run_workflow_graph(ir, WorkflowContext())
        expected = {name: phase1.node_results[tool].outputs[anchor] for name, (tool, anchor) in probes.items()}
    for level in (0, 2):
        package = directory / f"package_o{level}"
        artifact = ModularPackageGenerator().generate(ir, optimization_level=level)
        artifact.write(package)
        terminal_keys = artifact.manifest["terminal_keys"]
        output = directory / f"output_o{level}.pkl"
        code = """
import pickle
from pathlib import Path
import sys
root = Path(sys.argv[1])
sys.path.insert(0, str(root.parent))
pipeline = __import__(root.name + '.pipeline', fromlist=['transform'])
from tomllib import loads
config = loads((root / 'config.toml').read_text(encoding='utf-8'))
from importlib import import_module
io = import_module(root.name + '.io_utils')
for entry in config.get('inputs', {}).values():
    entry['path'] = str(root.parent / entry['path'])
references = {key: io.read_reference_table(config, key) for key in config.get('references', {})}
inputs = {key: io.read_input_table(config, key) for key in config.get('inputs', {})}
result = pipeline.transform(inputs, parameters=config.get('parameters', {}), references=references)
assert 'alteryx2python' not in sys.modules and 'alteryx_runtime' not in sys.modules
with open(sys.argv[2], 'wb') as dest:
    pickle.dump(result, dest)
"""
        run = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(package), str(output)],
                             cwd=directory, capture_output=True, text=True, timeout=60)
        if failure:
            assert run.returncode and f"ValueError: {failure}" in run.stderr
            continue
        assert run.returncode == 0, run.stdout + run.stderr
        with output.open("rb") as handle:
            actual = pickle.load(handle)
        if isinstance(actual, pd.DataFrame):
            assert len(probes) == 1
            tool, anchor = next(iter(probes.values()))
            actual = {terminal_keys[tool][anchor]: actual}
        for name, (tool, anchor) in probes.items():
            pd.testing.assert_frame_equal(
                expected[name].reset_index(drop=True), actual[terminal_keys[tool][anchor]].reset_index(drop=True),
                check_exact=True, obj=f"{name} Phase 1 vs -O{level}",
            )
    return expected


def records(frame):
    return frame.astype(object).where(frame.notna(), None).values.tolist()


def summarize_config(groups, actions):
    return [xml("SummarizeFields", [
        *(xml("SummarizeField", field=name, action="GroupBy", rename=name) for name in groups),
        *(xml("SummarizeField", [xml("Separator", "|")] if action.startswith("Concat") else [],
              field=name, action=action, rename=alias) for name, action, alias in actions),
    ])]


def join_node(workflow, left, right, *, position=False, project=None):
    config = [xml("JoinInfo", [xml("Field", field="key")], connection=anchor)
              for anchor in ("Left", "Right")]
    config.append(embedded_select(project or [field("*Unknown")], True))
    tool = workflow.node("Join", "Join", config, (left, "Output", "Left"), (right, "Output", "Right"))
    workflow.nodes[-1].find("Properties/Configuration").set("joinByRecordPos", str(position))
    return tool


def cross_config(method, groups=("grp", "sub"), separator="|"):
    return [fields("GroupFields", groups), xml("HeaderField", field="key"), xml("DataField", field="data"),
            xml("Methods", [xml("Method", method=method), xml("Separator", separator), value("FieldSize", 2048)])]


def rank_config(directions, groups=()):
    return [
        xml("RankingModes", [value("Mode", mode) for mode in
                            ("Standard", "Dense", "Competition", "Ordinal", "Fractional")]),
        xml("SortInfo", [xml("Field", field=name, order=order) for name, order in directions], locale="0"),
        fields("GroupFields", groups, "name"),
    ]


def join_values(amp=False):
    workflow = Workflow(amp)
    left = source(workflow, ("key", "id"), [
        ("GC01", 1), (None, 2), ("abc ", 3), ("001", 4),
        ("Zürich", 5), ("GC01", 6), ("(blank)", 7), ("Left", 8),
    ], {"key": "V_WString", "id": "Int64"})
    right = source(workflow, ("key", "id"), [
        ("gc01", 21), ("zürich", 22), ("abc", 23), ("01", 24),
        (None, 25), ("GC01", 26), ("(blank)", 27),
    ], {"key": "V_WString", "id": "Int64"})
    left, right = (workflow.blank(tool, "key") for tool in (left, right))
    joined = join_node(workflow, left, right, project=[
        field("Right_id", rename="Broker", type="V_String", size="2"),
        field("Left_id"), field("*Unknown"), dict(field="Right_key", selected=False),
    ])
    return workflow, {name: (joined, name) for name in ("Join", "Left", "Right")}


def summarize_values(amp=False):
    workflow = Workflow(amp)
    table = typed_source(workflow, ("grp", "num", "text"), [
        ("nulls", None, None), ("abc", None, None), ("ABC", 2, ""),
        ("abc", 4, "   "), ("abc", 2, "zzz"), ("abc", 8, "zzz"),
        (None, -1, "short"), (None, 1, None), ("nulls", None, None),
    ], {"grp": "V_WString", "num": "Double", "text": "V_WString"})
    actions = [("num", action, action) for action in (
        "Sum", "Avg", "Min", "Max", "First", "Last", "Count", "CountNonNull", "CountNull",
        "StdDev", "Variance", "Median", "Mode", "Percentile",
    )] + [("text", action, action) for action in (
        "CountBlank", "CountNonBlank", "CountDistinct", "CountDistinctNonNull", "Concat",
        "Longest", "Shortest",
    )]
    tool = workflow.node("Summarize", "Grouped aggregates", summarize_config(["grp"], actions), table)
    return workflow, {"summary": (tool, "Output")}


def cross_values():
    workflow = Workflow(False)
    table = source(workflow, ("grp", "sub", "key", "data"), [
        (None, "x", "A/B", None), (None, "x", "A/B", 2), (None, "x", "A/B", 4),
        (None, None, "(blank)", 1), (None, None, None, 9), ("a", None, "100%", None),
        ("a", None, "2024-09-20", -2), ("a", None, "foo bar", 0),
    ], {"grp": "V_WString", "sub": "V_WString", "key": "V_WString", "data": "Double"})
    table = workflow.blank(table, "key")
    probes = {}
    for method in ("Sum", "Avg", "Count", "First", "Last", "Concat"):
        tool = workflow.node("CrossTab", method, cross_config(method), table)
        probes[method] = (tool, "Output")
    return workflow, probes


def windows_values():
    workflow = Workflow(True)
    table = source(workflow, ("id", "grp", "num", "tie"), [
        (1, None, None, -2), (2, "b", 4, None), (3, None, 2, 3),
        (4, "b", 4, 2), (5, None, 2, 3), (6, None, 2, -1),
        (7, "b", None, 5), (8, "b", -2, 1),
    ], {"id": "Int64", "grp": "V_WString", "num": "Double", "tie": "Int64"})
    probes = {}
    for direction in ("Ascending", "Descending"):
        tool = workflow.node("Rank", direction,
                            rank_config([("num", direction), ("tie", "Descending")], ["grp"]), table)
        probes[direction] = (tool, "Output")
    running = workflow.node("RunningTotal", "Grouped totals", [
        fields("GroupByFields", ["grp"]), fields("RunningTotalFields", ["num", "tie"]),
    ], table)
    probes["running"] = (running, "Output")
    return workflow, probes


def tile_values(method):
    workflow = Workflow(False)
    table = source(workflow, ("id", "grp", "num"), [
        (1, None, None), (2, "b", 4), (3, None, 2), (4, "b", 4),
        (5, None, 2), (6, None, -1), (7, "b", None), (8, "b", -2),
    ], {"id": "Int64", "grp": "V_WString", "num": "Double"})
    options = {
        "EqualRecords": [value("NumTiles", 3), xml("EqualRecordsSortField", "num")],
        "EqualSum": [xml("SumField", "num"), value("NumTiles", 3)],
        "Manual": [xml("Field", "num"), xml("Cutoffs", "-1 2 4")],
        "SmartTile": [xml("Field", "num"), xml("NameField", "Verbose")],
        "UniqueValue": [fields("UniqueFields", ["num"]), value("DontSort", False)],
    }
    tool = workflow.node("Tile", method, [
        fields("GroupFields", ["grp"], "name"), xml("Method", method), xml(method, options[method]),
    ], table)
    return workflow, {method: (tool, "Output")}


@pytest.mark.parametrize("name,factory", [
    ("join", join_values), ("summary", summarize_values), ("cross", cross_values),
    ("windows", windows_values),
], ids=["join", "summary", "cross", "windows"])
def test_native_values(name, factory, tmp_path):
    workflow, probes = factory()
    native = capture_native(workflow, probes, tmp_path / "native")
    actual = python_outputs(workflow, probes, tmp_path)
    for anchor, frame in native.items():
        assert actual[anchor].columns.tolist() == frame.columns.tolist(), (name, anchor)
        assert records(actual[anchor]) == records(frame), (name, anchor)


def test_join_key_and_projection_matrix(tmp_path):
    workflow, probes = join_values()
    outputs = python_outputs(workflow, probes, tmp_path)
    assert outputs["Join"].columns.tolist() == ["Broker", "id", "key"]
    assert records(outputs["Join"]) == [
        ["27", 7, ""], ["21", 1, "GC01"], ["21", 6, "GC01"], ["26", 1, "GC01"],
        ["26", 6, "GC01"], ["22", 5, "Zürich"],
    ]
    assert records(outputs["Left"]) == [[None, 2], ["abc ", 3], ["001", 4], ["Left", 8]]
    assert records(outputs["Right"]) == [["abc", 23], ["01", 24], [None, 25]]


@pytest.mark.parametrize("empty", [None, "left", "right"])
def test_join_numeric_and_position_matrix(empty, tmp_path):
    workflow = Workflow(False)
    left_rows = [(1, "L1"), (0, "L0"), (None, "LN"), (9007199254740993, "large")]
    right_rows = [(-0.0, "R0"), (1.0, "R1"), (None, "RN")]
    left = typed_source(workflow, ("key", "label"), [] if empty == "left" else left_rows,
                  {"key": "Int64", "label": "V_WString"})
    right = typed_source(workflow, ("key", "label"), [] if empty == "right" else right_rows,
                   {"key": "Double", "label": "V_WString"})
    probes = {}
    for position in (False, True):
        joined = join_node(workflow, left, right, position=position)
        probes.update({f"{position}_{anchor}": (joined, anchor) for anchor in ("Join", "Left", "Right")})
    outputs = python_outputs(workflow, probes, tmp_path)
    assert outputs["False_Join"].columns.tolist() == ["key", "label", "Right_key", "Right_label"]
    assert outputs["True_Join"].columns.tolist() == outputs["False_Join"].columns.tolist()
    if empty:
        assert outputs["False_Join"].empty and outputs["True_Join"].empty
        assert len(outputs["False_Left"]) == (0 if empty == "left" else 4)
        assert len(outputs["False_Right"]) == (0 if empty == "right" else 3)
    else:
        assert records(outputs["False_Join"]) == [[0, "L0", -0.0, "R0"], [1, "L1", 1.0, "R1"]]
        assert records(outputs["False_Left"]) == [[None, "LN"], [9007199254740993, "large"]]
        assert records(outputs["False_Right"]) == [[None, "RN"]]
        assert records(outputs["True_Join"][["label", "Right_label"]]) == [["L1", "R0"], ["L0", "R1"], ["LN", "RN"]]


def test_summarize_action_matrix(tmp_path):
    workflow, probes = summarize_values()
    result = python_outputs(workflow, probes, tmp_path)["summary"]
    columns = result.columns.tolist()
    by_group = {row[0]: dict(zip(columns[1:], row[1:])) for row in records(result)}
    assert list(by_group) == [None, "ABC", "abc", "nulls"]
    assert by_group["nulls"] == {
        "Sum": 0, "Avg": None, "Min": None, "Max": None, "First": None, "Last": None,
        "Count": 2, "CountNonNull": 0, "CountNull": 2, "StdDev": None, "Variance": None,
        "Median": None, "Mode": None, "Percentile": None, "CountBlank": 2,
        "CountNonBlank": 0, "CountDistinct": 1, "CountDistinctNonNull": 0, "Concat": "",
        "Longest": "", "Shortest": "",
    }
    mixed = by_group["abc"]
    assert mixed == {
        "Sum": 14, "Avg": 14 / 3, "Min": 2, "Max": 8, "First": None, "Last": 8,
        "Count": 4, "CountNonNull": 3, "CountNull": 1, "StdDev": pytest.approx((28 / 3) ** 0.5),
        "Variance": pytest.approx(28 / 3), "Median": 4, "Mode": 2, "Percentile": 4,
        "CountBlank": 1, "CountNonBlank": 3, "CountDistinct": 3, "CountDistinctNonNull": 2,
        "Concat": "   |zzz|zzz", "Longest": "   ", "Shortest": "   ",
    }
    assert by_group["ABC"]["CountBlank"] == 1 and by_group[None]["Sum"] == 0


def test_summarize_precision_duplicate_aliases_and_empty_matrix(tmp_path):
    workflow = Workflow(True)
    table = typed_source(workflow, ("grp", "num", "text"), [
        ("key", 9007199254740993, "a"), ("key", 1, "a"), ("key", None, "A"),
    ], {"grp": "V_WString", "num": "Int64", "text": "V_WString"})
    actions = [("num", "Sum", "value"), ("num", "First", "value"),
               ("num", "Last", "last"), ("text", "ConcatDistinct", "concat")]
    nonempty = workflow.node("Summarize", "Precision", summarize_config(["grp"], actions), table)
    empty = (*workflow.empty(table), "Input")
    grouped = workflow.node("Summarize", "No groups", summarize_config(["grp"], actions), empty)
    global_ = workflow.node("Summarize", "Empty global", summarize_config([], actions), empty)
    count = workflow.node("Summarize", "Empty count", summarize_config([], [("num", "Count", "rows")]), empty)
    probes = {"grouped": (grouped, "Output"), "global": (global_, "Output"),
              "nonempty": (nonempty, "Output"), "count": (count, "Output")}
    outputs = python_outputs(workflow, probes, tmp_path)
    assert outputs["nonempty"].columns.tolist() == ["grp", "value", "value2", "last", "concat"]
    assert records(outputs["nonempty"]) == [["key", 9007199254740994, 9007199254740993, None, "a|A"]]
    assert outputs["grouped"].empty and list(outputs["grouped"]) == list(outputs["nonempty"])
    assert records(outputs["global"]) == [[0, None, None, ""]]
    assert outputs["count"].empty and list(outputs["count"]) == ["rows"]


def test_summarize_normalized_null_and_percentile_settings(tmp_path):
    workflow = Workflow(True)
    table = typed_source(workflow, ("value",), [(None,), (2,), (4,), (8,), (None,)], {"value": "Int64"})
    actions = [("value", "First", "first"), ("value", "Last", "last"), ("value", "Percentile", "q1")]
    tool = workflow.node("Summarize", "Normalize missing values", summarize_config([], actions), table)
    normalized = [
        {"field": name, "action": action, "rename": alias,
         **({"percentile": 25} if action == "Percentile" else {"ignore_nulls": True})}
        for name, action, alias in actions
    ]
    outputs = python_outputs(workflow, {"summary": (tool, "Output")}, tmp_path,
                             normalized_fields={tool: normalized})
    assert records(outputs["summary"]) == [[2, 8, 3]]


def test_crosstab_value_matrix(tmp_path):
    workflow, probes = cross_values()
    outputs = python_outputs(workflow, probes, tmp_path)
    for method, expected in {"Sum": 6, "Avg": 3, "Count": 2, "First": None,
                             "Last": 4, "Concat": "2.0|4.0"}.items():
        frame = outputs[method]
        suffix = "" if method in {"Sum", "First", "Last", "Concat"} else f"{method}_"
        assert list(frame) == ["grp", "sub", *[
            suffix + key for key in ("_Null_", "_", "100_", "2024_09_20", "A_B", "foo_bar")
        ]]
        missing = "" if method == "Concat" else None
        assert records(frame[["grp", "sub", f"{suffix}A_B"]]) == [
            [None, None, missing], [None, "x", expected], ["a", None, missing],
        ]
    assert records(outputs["Sum"][["_Null_", "_", "100_", "2024_09_20", "foo_bar"]]) == [
        [9, 1, None, None, None], [None, None, None, None, None], [None, None, None, -2, 0],
    ]


def test_rank_and_running_total_value_matrix(tmp_path):
    workflow, probes = windows_values()
    outputs = python_outputs(workflow, probes, tmp_path)
    columns = ["id", "StandardRanking", "DenseRanking", "ModifiedCompetitionRanking", "OrdinalRanking", "FractionalRanking"]
    assert records(outputs["Ascending"][columns]) == [
        [7, 1, 1, 1, 1, 1], [1, 1, 1, 1, 1, 1], [8, 2, 2, 2, 2, 2],
        [3, 2, 2, 3, 2, 2.5], [5, 2, 2, 3, 3, 2.5], [6, 4, 3, 4, 4, 4],
        [4, 3, 3, 3, 3, 3], [2, 4, 4, 4, 4, 4],
    ]
    assert records(outputs["Descending"][columns]) == [
        [4, 1, 1, 1, 1, 1], [2, 2, 2, 2, 2, 2],
        [3, 1, 1, 2, 1, 1.5], [5, 1, 1, 2, 2, 1.5], [6, 3, 2, 3, 3, 3],
        [8, 3, 3, 3, 3, 3], [7, 4, 4, 4, 4, 4], [1, 4, 3, 4, 4, 4],
    ]
    assert records(outputs["running"][["id", "RunTot_num", "RunTot_tie"]]) == [
        [1, 0, -2], [3, 2, 1], [5, 4, 4], [6, 6, 3],
        [2, 4, 0], [4, 8, 2], [7, 8, 7], [8, 6, 8],
    ]


@pytest.mark.skipif(sys.platform != "win32", reason="Designer dictionary collation uses Windows")
def test_sort_replays_retained_designer_yxdb(tmp_path):
    evidence = Path(__file__).parents[1] / "docs/tools/evidence/2026-11-20/prior/sort"
    original = read_yxdb_frame(evidence / "node1-anchor1.yxdb")
    workflow = Workflow(False)
    table = typed_source(workflow, list(original), records(original), {"Prod": "V_WString", "Row": "Int64"})
    probes = {}
    for tool, locale, direction in ((14, 1033, "Ascending"), (19, 1033, "Descending"),
                                    (23, 1053, "Ascending"), (37, 0, "Ascending")):
        probes[str(tool)] = (workflow.sort(table, f"Sort {tool}", [("Prod", direction)], locale=locale), "Output")
    outputs = python_outputs(workflow, probes, tmp_path)
    for tool, frame in outputs.items():
        assert records(frame) == records(read_yxdb_frame(evidence / f"node{tool}-anchor1.yxdb"))


def test_sort_and_unique_value_matrix(tmp_path):
    workflow = Workflow(False)
    table = typed_source(workflow, ("id", "key", "group", "num", "date", "time", "allnull"), [
        (1, None, "x", None, None, None, None),
        (2, "", "x", -3, "2024-09-20", "2024-09-20 12:00:00", None),
        (3, "a", "x", 0, "2024-09-19", "2024-09-20 11:10:00", None),
        (4, "A", "x", 1, "2024-09-19", "2024-09-19 18:00:00", None),
        (5, "a ", "x", 3, None, None, None),
        (6, None, "x", None, None, None, None),
        (7, "", "x", 0, "2024-09-19", "2024-09-20 01:01:01", None),
        (8, "a", "y", 0, "2024-09-19", "2024-09-20 11:10:00", None),
        (9, "a", "x", -3, "2024-09-19", "2024-09-20 11:10:00", None),
    ], {"id": "Int64", "key": "V_WString", "group": "V_WString", "num": "Double",
        "date": "Date", "time": "DateTime", "allnull": "V_WString"})
    empty = (*workflow.empty(table), "Input")
    probes = {}
    for name, keys, stream in [
        ("asc", [("num", "Ascending")], table), ("desc", [("num", "Descending")], table),
        ("mixed", [("date", "Ascending"), ("time", "Descending")], table),
        ("null", [("allnull", "Descending")], table), ("empty", [("key", "Ascending")], empty),
    ]:
        probes[name] = (workflow.sort(stream, name, keys), "Output")
    for name, stream in [("present", table), ("empty", empty)]:
        unique = workflow.node("Unique", name, [fields("UniqueFields", ["key", "group"])], stream)
        for anchor in ("Unique", "Duplicates"):
            # Both anchors must be consumed by the package compiler.
            ordered = workflow.sort((unique, anchor, "Input"), anchor, [("allnull", "Ascending")])
            probes[f"{name}_{anchor}"] = (ordered, "Output")
    outputs = python_outputs(workflow, probes, tmp_path)
    expected_ids = {
        "asc": [1, 6, 2, 9, 3, 7, 8, 4, 5], "desc": [5, 4, 3, 7, 8, 2, 9, 1, 6],
        "mixed": [1, 5, 6, 3, 8, 9, 7, 4, 2], "null": list(range(1, 10)), "empty": [],
        "present_Unique": [1, 2, 4, 3, 8, 5], "present_Duplicates": [6, 7, 9],
        "empty_Unique": [], "empty_Duplicates": [],
    }
    assert {name: frame["id"].tolist() for name, frame in outputs.items()} == expected_ids


def test_joinmultiple_field_and_ordinal_matrix(tmp_path):
    workflow = Workflow(False)
    tables = [
        typed_source(workflow, ("key", label), rows, {"key": "V_WString", label: "Int64"})
        for label, rows in [
            ("a", [("GC01", 1), (None, 2), ("GC01", 3), ("001", 4), ("Zürich ", 5)]),
            ("b", [("gc01", 11), (None, 12), ("GC01", 13), ("01", 14), ("zürich", 15)]),
            ("c", [("gc01", 21), (None, 22)]),
        ]
    ]
    streams = [(node, "Output", "Input", f"#{index}") for index, node in enumerate(tables, 1)]
    probes = {}
    for name, position, inner in [("outer", False, False), ("inner", False, True), ("position", True, False),
                                  ("position_inner", True, True)]:
        node = workflow.node("JoinMultiple", name, [
            value("JoinByRecPos", position), value("OutputJoinOnly", inner), xml("CartesianMode", "Allow"),
            xml("JoinFields", [xml("JoinInfo", [xml("Field", field="key")], connection=f"#{index}")
                               for index in range(1, 4)]),
            embedded_select([dict(field="Input_#3_key", selected=False), field("*Unknown")]),
        ], *streams)
        probes[name] = (node, "Output")
    outputs = python_outputs(workflow, probes, tmp_path)
    # Designer 2025.1 Classic and AMP distinguish case and match NULL keys.
    assert records(outputs["inner"][["a", "b", "c"]]) == [[2, 12, 22]]
    assert records(outputs["outer"][["a", "b", "c"]]) == [
        [2, 12, 22], [4, None, None], [None, 14, None], [1, 13, None], [3, 13, None],
        [5, None, None], [None, 11, 21], [None, 15, None],
    ]
    assert records(outputs["position"][["a", "b", "c"]]) == [
        [1, 11, 21], [2, 12, 22], [3, 13, None], [4, 14, None], [5, 15, None],
    ]
    assert records(outputs["position_inner"][["a", "b", "c"]]) == [[1, 11, 21], [2, 12, 22]]


def test_crosstab_numeric_headers_empty_reshape_and_running_total(tmp_path):
    workflow = Workflow(False)
    types = {"id": "Int64", "key": "Int64", "data": "Double", "date": "Date", "text": "V_WString"}
    table = typed_source(workflow, tuple(types), [
        (1, 9007199254740993, 2.5, "2024-09-20", "some text"),
        (2, None, -1.5, None, None),
    ], types)
    empty = (*workflow.empty(table), "Input")
    probes = {}
    for name, stream in (("present", table), ("empty", empty)):
        pivot = workflow.node("CrossTab", name, cross_config("Sum", ("id",)), stream)
        transpose = workflow.node("Transpose", name, [
            fields("KeyFields", ["id"]), xml("DataFields", [
                xml("Field", field=key, selected=True) for key in ("key", "data", "date", "text")
            ]),
        ], stream)
        probes[f"cross_{name}"] = (pivot, "Output")
        probes[f"transpose_{name}"] = (transpose, "Output")
    running = workflow.node("RunningTotal", "Empty", [
        fields("GroupByFields", ["key"]), fields("RunningTotalFields", ["id", "data"]),
    ], empty)
    probes["running_empty"] = (running, "Output")
    outputs = python_outputs(workflow, probes, tmp_path)
    assert outputs["cross_present"].columns.tolist() == ["id", "_Null_", "9007199254740993"]
    assert records(outputs["cross_present"]) == [[1, None, 2.5], [2, -1.5, None]]
    assert records(outputs["transpose_present"]) == [
        [1, "key", "9007199254740993"], [1, "data", "2.5"], [1, "date", "2024-09-20"], [1, "text", "some text"],
        [2, "key", None], [2, "data", "-1.5"], [2, "date", None], [2, "text", None],
    ]
    assert list(outputs["cross_empty"]) == ["id"]
    assert list(outputs["transpose_empty"]) == ["id", "Name", "Value"]
    assert list(outputs["running_empty"])[-2:] == ["RunTot_id", "RunTot_data"]
    assert all(outputs[name].empty for name in ("cross_empty", "transpose_empty", "running_empty"))


def test_findreplace_literal_values_and_append_matrix(tmp_path):
    workflow = Workflow(False)
    targets = typed_source(workflow, ("key",), [
        (".x.$([",), ("none",), (None,), ("ZÜRICH",), ("x.x",), (".",),
    ], {"key": "V_WString"})
    lookup = typed_source(workflow, ("term", "replacement", "id"), [
        (".", "old", 1), (".", "DOT", 2), ("$", "DOLLAR", 3), ("(", "PAREN", 4),
        ("[", "BRACKET", 5), (None, "NULL", 6), ("Zürich", "city", 7),
    ], {"term": "V_WString", "replacement": "V_WString", "id": "Int64"})
    probes = {}
    for name, mode, action, multiple in [
        ("any", "FindAny", "Replace", True), ("first", "FindAny", "Replace", False),
        ("begin", "FindBegin", "Replace", True), ("whole", "FindWhole", "Replace", True),
        ("append", "FindWhole", "Append", False),
    ]:
        node = workflow.node("FindReplace", name, [
            xml("FieldFind", "key"), xml("FieldSearch", "term"), xml("ReplaceFoundField", "replacement"),
            xml("FindMode", mode), value("NoCase", True), value("MatchWholeWord", False),
            xml("ReplaceMode", action), value("ReplaceMultipleFound", multiple),
            fields("ReplaceAppendFields", ["id"] if action == "Append" else []),
        ], (targets, "Output", "Targets"), (lookup, "Output", "Source"))
        probes[name] = (node, "Output")
    outputs = python_outputs(workflow, probes, tmp_path)
    for name, expected in {
        "any": ["DOTxDOTDOLLARPARENBRACKET", "none", None, "city", "xDOTx", "DOT"],
        "first": ["DOTx.$([", "none", None, "city", "xDOTx", "DOT"],
        "begin": ["DOTx.$([", "none", None, "city", "x.x", "DOT"],
        "whole": [".x.$([", "none", None, "city", "x.x", "DOT"],
    }.items():
        assert records(outputs[name]) == [[value] for value in expected]
    assert outputs["append"]["id"].tolist() == [None, None, None, 7, None, 2]


def add_macro(workflow, macro, options, stream, input_anchor="Input"):
    tool = workflow.node(macro, macro, [xml("Value", value, name=name) for name, value in options.items()],
                         (stream, "Output", input_anchor))
    gui = workflow.nodes[-1].find("GuiSettings")
    gui.attrib.pop("Plugin")
    engine = workflow.nodes[-1].find("EngineSettings")
    engine.attrib.clear()
    engine.set("Macro", macro)
    return tool


def test_datacleansing_value_matrix(tmp_path):
    workflow = Workflow(False)
    table = typed_source(workflow, ("text", "num", "nullfield"), [
        (None, None, None), ("", None, None), (" \tHello\n  O'NEIL—１２! \t", -3.0, None),
        (" a b \r\n ", None, None), (None, 0.0, None),
    ], {"text": "V_WString", "num": "Double", "nullfield": "V_WString"})
    probes = {}
    for name, options in [
        ("nulls", {"Check Box (135)": "True", "Check Box (136)": "True",
                   "Check Box (84)": "True", "Check Box (117)": "True"}),
        ("trim", {"Check Box (15)": "True", "Check Box (109)": "True"}),
        ("no_whitespace", {"Check Box (122)": "True"}),
        ("no_letters", {"Check Box (53)": "True"}),
        ("no_numbers_punctuation", {"Check Box (58)": "True", "Check Box (70)": "True"}),
        *((mode, {"Check Box (77)": "True", "Drop Down (81)": mode}) for mode in ("upper", "lower", "title")),
    ]:
        tool = add_macro(workflow, "Cleanse.yxmc", options, table, "Input2")
        probes[name] = (tool, "Output26")
    outputs = python_outputs(workflow, probes, tmp_path)
    assert records(outputs["nulls"]) == [["", 0.0], [" \tHello\n  O'NEIL—１２! \t", -3.0],
                                         [" a b \r\n ", 0.0], ["", 0.0]]
    assert outputs["trim"]["text"].iloc[2] == "Hello O'NEIL—１２!"
    assert outputs["no_whitespace"]["text"].iloc[2] == "HelloO'NEIL—１２!"
    assert outputs["no_letters"]["text"].iloc[2] == " \t\n  '—１２! \t"
    assert outputs["no_numbers_punctuation"]["text"].iloc[2] == " \tHello\n  ONEIL \t"
    assert outputs["upper"]["text"].iloc[2] == " \tHELLO\n  O'NEIL—１２! \t"
    assert outputs["lower"]["text"].iloc[2] == " \thello\n  o'neil—１２! \t"
    assert outputs["title"]["text"].iloc[2] == " \tHello\n  O'neil—１２! \t"


def test_imputation_value_matrix(tmp_path):
    workflow = Workflow(False)
    table = typed_source(workflow, ("value", "allnull"), [
        (None, None), (2.0, None), (2.0, None), (9.0, None), (-1.0, None),
    ], {"value": "Double", "allnull": "Double"})
    probes = {}
    for method in ("Mean", "Median", "Mode", "Constant"):
        options = {
            "listbox Select Incoming Fields": '"value"' if method != "Constant" else '"value","allnull"',
            "radio Null Value": "True",
            "checkbox Impute Indicator": "True",
            "checkbox Imputed Values Separate Field": "True",
            "radio " + (method if method != "Constant" else "User Specified Replace With Value"): "True",
            "updown User Replace With Value": "12.5",
        }
        tool = add_macro(workflow, "Imputation_v3.yxmc", options, table)
        probes[method] = (tool, "Output")
    tool = add_macro(workflow, "Imputation_v3.yxmc", {
        "listbox Select Incoming Fields": '"value"',
        "radio User Specified Replace From Value": "True",
        "updown User Replace Value": "-1",
        "radio User Specified Replace With Value": "True",
        "updown User Replace With Value": "7",
        "checkbox Impute Indicator": "True",
    }, table)
    probes["sentinel"] = (tool, "Output")
    outputs = python_outputs(workflow, probes, tmp_path)
    for method, replacement in {"Mean": 3.0, "Median": 2.0, "Mode": 2.0, "Constant": 12.5}.items():
        frame = outputs[method]
        assert records(frame[["value", "value_ImputedValue", "value_Indicator"]]) == [
            [None, replacement, 1], [2, 2, 0], [2, 2, 0], [9, 9, 0], [-1, -1, 0],
        ]
    assert outputs["Constant"]["allnull_ImputedValue"].tolist() == [12.5] * 5
    assert records(outputs["sentinel"][["value", "value_Indicator"]]) == [[None, 0], [2, 0], [2, 0], [9, 0], [7, 1]]


@pytest.mark.parametrize("method", ["Mean", "Median", "Mode"])
def test_imputation_all_null_estimate_fails_consistently(method, tmp_path):
    workflow = Workflow(False)
    table = typed_source(workflow, ("value",), [(None,), (None,)], {"value": "Double"})
    tool = add_macro(workflow, "Imputation_v3.yxmc", {
        "listbox Select Incoming Fields": '"value"',
        "radio Null Value": "True",
        "radio " + method: "True",
    }, table)
    python_outputs(workflow, {"imputed": (tool, "Output")}, tmp_path,
                   failure="Imputation cannot estimate a replacement from an empty field")


@pytest.mark.parametrize("method", ["EqualRecords", "EqualSum", "Manual", "SmartTile", "UniqueValue"])
def test_tile_value_matrix(method, tmp_path):
    workflow, probes = tile_values(method)
    result = python_outputs(workflow, probes, tmp_path)[method]
    assert result["id"].is_unique and set(result["id"]) == set(range(1, 9))
    if method == "EqualRecords":
        assert records(result[["id", "Tile_Num", "Tile_SequenceNum"]]) == [
            [3, 1, 1], [5, 1, 2], [6, 2, 1], [1, 3, 1],
            [2, 1, 1], [4, 1, 2], [8, 2, 1], [7, 3, 1],
        ]
    elif method == "UniqueValue":
        assert records(result[["id", "Tile_Num", "Tile_SequenceNum"]]) == [
            [1, 1, 1], [6, 2, 1], [3, 3, 1], [5, 3, 2],
            [7, 1, 1], [8, 2, 1], [2, 3, 1], [4, 3, 2],
        ]
    elif method == "Manual":
        assert records(result[["id", "Tile_Num"]]) == [[1, None], [3, 2], [5, 2], [6, 1],
                                                     [2, 3], [4, 3], [7, None], [8, 1]]
    elif method == "SmartTile":
        assert records(result[["id", "Tile_Num", "Tile_SequenceNum"]]) == [
            [3, 1, 1], [5, 1, 2], [6, -1, 1], [1, None, None],
            [2, 1, 1], [4, 1, 2], [8, -1, 1], [7, None, None],
        ]
        assert "SmartTile_Name" in result
    else:
        assert records(result[["id", "Tile_Num", "Tile_SequenceNum"]]) == [
            [1, 1, 1], [3, 2, 1], [5, 3, 1], [6, 3, 2],
            [2, 1, 1], [4, 2, 1], [7, 3, 1], [8, 3, 2],
        ]


@pytest.mark.parametrize("method,config,values,numbers,sequences", [
    ("EqualRecords", [value("NumTiles", 5)], [2, 10, 2], [1, 3, 5], [1, 1, 1]),
    ("EqualSum", [value("NumTiles", 3), xml("SumField", "value")],
     [1, 3, 5, 2, 7, 2, 4, 8], [1, 1, 1, 1, 2, 2, 3, 3], [1, 2, 3, 4, 1, 2, 1, 2]),
    ("EqualSum", [value("NumTiles", 3), xml("SumField", "value")],
     [0, 2, 1, 100, 0, 1, 0], [1, 1, 1, 2, 3, 3, 3], [1, 2, 3, 1, 1, 2, 3]),
    ("SmartTile", [xml("Field", "value"), xml("NameField", "None")],
     [1, 2, 4, 8, 16, 32, 64], [1, 1, 0, 0, 0, -1, -1], [1, 2, 1, 2, 3, 1, 2]),
    ("SmartTile", [xml("Field", "value"), xml("NameField", "Verbose")],
     [3, 3, 3], [-3, -3, -3], [1, 2, 3]),
], ids=["few-records", "balanced-sum", "outlier-sum", "smart-positive", "smart-constant"])
def test_tile_retained_designer_cases(method, config, values, numbers, sequences, tmp_path):
    """Replay the typed observations in node-coverage-2026-11-27/tiling-group-native."""
    workflow = Workflow(False)
    table = typed_source(workflow, ("id", "value"), list(enumerate(values, start=1)),
                         {"id": "Int64", "value": "Int64"})
    tool = workflow.node("Tile", method, [xml("Method", method), xml(method, deepcopy(config))], table)
    result = python_outputs(workflow, {"tile": (tool, "Output")}, tmp_path)["tile"]
    assert result["value"].tolist() == (sorted(values, reverse=True) if method == "SmartTile" else values)
    assert result["Tile_Num"].tolist() == numbers
    assert result["Tile_SequenceNum"].tolist() == sequences
    if len(values) == 3 and method == "SmartTile":
        assert result["SmartTile_Name"].tolist() == ["Extremely Low (Below 3)"] * 3


def test_join_preserves_all_pandas_missing_key_representations():
    from alteryx2python.tools.join import join_frames
    from alteryx2python.tools.joinmultiple import _join_by_fields

    keys = pd.Series([None, pd.NA, np.nan, ""], dtype=object)
    left = pd.DataFrame({"key": keys, "left": [1, 2, 3, 4]})
    right = pd.DataFrame({"key": keys, "right": [5, 6, 7, 8]})
    joined, left_only, right_only = join_frames(left, right, ["key"], ["key"], [], False, False)
    assert records(joined) == [["", 4, "", 8]]
    assert left_only["left"].tolist() == [1, 2, 3]
    assert right_only["right"].tolist() == [5, 6, 7]
    multiple = _join_by_fields([("#1", left), ("#2", right)], {"#1": ["key"], "#2": ["key"]}, False,
                               sorted_grouping=True)
    assert records(multiple[["Input_#1_left", "Input_#2_right"]]) == [
        *[[a, b] for a in (1, 2, 3) for b in (5, 6, 7)], [4, 8],
    ]


def test_running_total_keeps_nullable_int64_precision(tmp_path):
    workflow = Workflow(False)
    table = typed_source(workflow, ("group", "number"), [
        (None, 9007199254740993), (None, None), (None, 1), ("x", 2),
    ], {"group": "V_WString", "number": "Int64"})
    tool = workflow.node("RunningTotal", "Totals", [
        fields("GroupByFields", ["group"]), fields("RunningTotalFields", ["number"]),
    ], table)
    result = python_outputs(workflow, {"total": (tool, "Output")}, tmp_path)["total"]
    assert result["RunTot_number"].tolist() == [9007199254740993, 9007199254740993, 9007199254740994, 2]


def test_reshape_retained_designer_values(tmp_path):
    """Replay CrossTab and Transpose values captured in node-coverage-2026-11-27."""
    workflow = Workflow(False)
    cross = typed_source(workflow, ("order_id", "key", "data"), [
        (1, "A", "客户"), (1, "A", "quoted, text"), (1, "B", "Éast"),
        (2, "B", "second order"), (3, "A", None),
    ], {"order_id": "Int64", "key": "V_WString", "data": "V_WString"})
    pivot = workflow.node("CrossTab", "Concatenate", cross_config("Concat", ("order_id",), r",\s"), cross)
    mixed = typed_source(workflow, ("event", "region", "amount", "description"), [
        (1, "北", 10, "quoted, text"), (2, "West", 20, None), (3, "East", 70, "Éast"),
    ], {"event": "Int64", "region": "V_WString", "amount": "Int64", "description": "V_WString"})
    transposed = workflow.node("Transpose", "Transpose", [
        fields("KeyFields", ["event", "region"]),
        xml("DataFields", [xml("Field", field=name, selected=True) for name in ("amount", "description")]),
    ], mixed)
    outputs = python_outputs(workflow, {"cross": (pivot, "Output"), "transpose": (transposed, "Output")}, tmp_path)
    assert list(outputs["cross"]) == ["order_id", "A", "B"]
    assert records(outputs["cross"]) == [[1, "客户, quoted, text", "Éast"], [2, "", "second order"], [3, "", ""]]
    assert records(outputs["transpose"]) == [
        [1, "北", "amount", "10"], [1, "北", "description", "quoted, text"],
        [2, "West", "amount", "20"], [2, "West", "description", None],
        [3, "East", "amount", "70"], [3, "East", "description", "Éast"],
    ]
