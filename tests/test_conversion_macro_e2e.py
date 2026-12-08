import csv
import json
from pathlib import Path
import runpy
import subprocess
import sys
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pandas as pd
import pytest

from alteryx2python.batch_convert import batch_convert
from alteryx2python.generator.macro_sources import MacroResolutionError, portfolio_macro_roots, resolve_macro_path
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.python_generator import PythonGenerator
from alteryx2python.generator.readable import read_phase_one, workflow_from_dict
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.portfolio import scan_portfolio
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.runtime.scheduling import SchedulingConflictError, scheduling_dependencies
from alteryx2python.tools.unavailable import ToolUnavailableError
from alteryx2python.workflow_audit import collect_workflow_inventory
from alteryx2python.workflow_generator import WorkflowBuilder

from test_sink_macro_effects import compile_run, macro_call, macro_input, node, render, write_macro


def test_saved_dag_reports_inferred_control_conflict_before_optimization(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["value"], [[7]])
    child = builder.add_formula([("inner", "Int64", "8", "[value]")])
    trigger = builder.add_formula([("outer", "Int64", "8", "[inner]")])
    control = node(builder, "ControlContainer", '<Disabled value="False"/>')
    sink = builder.add_csv_output("unchanged.csv")
    builder.connect(source, child)
    builder.connect(child, trigger)
    builder.connect(trigger, control, target_anchor="Control")
    builder.connect(source, sink)
    workflow = XmlWorkflowParser().parse_xml(
        render(builder, containers=[(control, [child])]), tmp_path / "conflict.yxmd",
    )
    for run in (lambda: run_workflow_graph(workflow, WorkflowContext()),
                lambda: ModularPackageGenerator().generate(workflow)):
        with pytest.raises(SchedulingConflictError) as failure:
            run()
        assert failure.value.cycle[0] == failure.value.cycle[-1]
        assert set(failure.value.cycle) == {str(child), str(trigger)}
        assert (str(child), str(trigger), ("saved Output -> Input",)) in failure.value.constraints
        assert (str(trigger), str(child), (f"ControlContainer #{control} waits for Output",)) in failure.value.constraints
    assert not (tmp_path / "unchanged.csv").exists()


def test_saved_data_cycle_does_not_report_inferred_conflict(tmp_path):
    builder = WorkflowBuilder()
    first = builder.add_formula([("a", "Int64", "8", "[b]")])
    second = builder.add_formula([("b", "Int64", "8", "[a]")])
    builder.connect(first, second)
    builder.connect(second, first)
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "cycle.yxmd")
    with pytest.raises(ValueError, match="Workflow graph contains a cycle") as failure:
        run_workflow_graph(workflow, WorkflowContext())
    assert not isinstance(failure.value, SchedulingConflictError)


def test_barrier_finishes_reconverged_prefix_before_releasing_third_branch(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    gate = node(builder, "BlockUntilDone", "")
    third = builder.add_formula([("value", "Int64", "8", "[value] + 100")])
    first = builder.add_formula([("value", "Int64", "8", "[value] + 10")])
    second = builder.add_formula([("value", "Int64", "8", "[value] + 20")])
    union = builder.add_union()
    joined = builder.add_csv_output("joined.csv")
    last = builder.add_csv_output("third.csv")
    builder.connect(builder.add_text_input(["value"], [[1]]), gate)
    builder.connect(gate, first, source_anchor="Output")
    builder.connect(gate, second, source_anchor="Output2")
    builder.connect(gate, third, source_anchor="Output3")
    builder.connect(first, union)
    builder.connect(second, union)
    builder.connect(union, joined)
    builder.connect(third, last)
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "prefix.yxmd")
    saved = {(edge.source_node_id, edge.target_node_id) for edge in workflow.edges}
    assert scheduling_dependencies(workflow.nodes, workflow.edges) - saved == {
        (str(first), str(second)), (str(joined), str(third)),
    }
    phase_one = run_workflow_graph(workflow, WorkflowContext())
    order = phase_one.execution_order
    assert [int(item) for item in order if int(item) in (first, second, union, joined, third, last)] == [
        first, second, union, joined, third, last,
    ]
    for filename, expected in (("joined.csv", [11, 21]), ("third.csv", [101])):
        path = tmp_path / filename
        assert pd.read_csv(path)["value"].tolist() == expected
        path.unlink()
    _, runner, config = compile_run(workflow, tmp_path, monkeypatch)
    runner.run_pipeline(config)
    assert pd.read_csv(tmp_path / "joined.csv")["value"].tolist() == [11, 21]
    assert pd.read_csv(tmp_path / "third.csv")["value"].tolist() == [101]


def test_contradictory_barriers_report_exact_constraint_sources(tmp_path):
    builder = WorkflowBuilder()
    first_gate = node(builder, "BlockUntilDone", "")
    second_gate = node(builder, "BlockUntilDone", "")
    a, b, c = (builder.add_union() for _ in range(3))
    source = builder.add_text_input(["value"], [[1]])
    builder.connect(source, first_gate)
    builder.connect(source, second_gate)
    builder.connect(first_gate, c, source_anchor="Output")
    builder.connect(first_gate, a, source_anchor="Output2")
    builder.connect(second_gate, a, source_anchor="Output")
    builder.connect(second_gate, b, source_anchor="Output2")
    builder.connect(b, c)
    builder.connect(source, builder.add_csv_output("never.csv"))
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "contradictory.yxmd")
    for run in (lambda: run_workflow_graph(workflow, WorkflowContext()),
                lambda: ModularPackageGenerator().generate(workflow)):
        with pytest.raises(SchedulingConflictError) as failure:
            run()
        assert len(failure.value.cycle) == 4 and failure.value.cycle[0] == failure.value.cycle[-1]
        assert set(failure.value.constraints) == {
            (str(b), str(c), ("saved Output -> Input",)),
            (str(c), str(a), (f"BlockUntilDone #{first_gate} orders Output before Output2",)),
            (str(a), str(b), (f"BlockUntilDone #{second_gate} orders Output before Output2",)),
        }
    assert not (tmp_path / "never.csv").exists()


def test_barrier_waits_for_sibling_before_shared_entry(tmp_path):
    builder = WorkflowBuilder()
    gate = node(builder, "BlockUntilDone", "")
    source = builder.add_text_input(["value"], [[1]])
    shared = builder.add_union()
    sibling = builder.add_csv_output("sibling.csv")
    builder.connect(source, gate)
    builder.connect(gate, shared, source_anchor="Output")
    builder.connect(gate, sibling, source_anchor="Output")
    builder.connect(gate, shared, source_anchor="Output2")
    builder.connect(shared, builder.add_csv_output("shared.csv"))
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "shared_entry.yxmd")
    result = run_workflow_graph(workflow, WorkflowContext())
    assert result.execution_order.index(str(sibling)) < result.execution_order.index(str(shared))
    assert pd.read_csv(tmp_path / "sibling.csv")["value"].tolist() == [1]
    assert pd.read_csv(tmp_path / "shared.csv")["value"].tolist() == [1, 1]


def _batch_caller(tmp_path, grouping=""):
    inner = WorkflowBuilder()
    source = macro_input(inner)
    formula = inner.add_formula([("result", "Int64", "8", "[value] + OFFSET")])
    output = node(inner, "MacroOutput", "<Name>Result</Name>")
    inner.connect(source, formula)
    inner.connect(formula, output)
    child = tmp_path / "Batch" / "Offset.yxmcbatch"
    child.parent.mkdir()
    child.write_text(render(inner, f"""
        <ModuleType>Macro</ModuleType>
        <Questions><Question><Type>ControlParam</Type><Name>offset</Name><Default>0</Default></Question></Questions>
        <Actions><NoCondition><True><Action><Type>UpdateValue</Type><Variable>offset</Variable>
          <Replace value="True"/><ReplaceText>OFFSET</ReplaceText>
          <Destination>{formula}/FormulaFields/FormulaField/@expression</Destination>
        </Action></True></NoCondition></Actions>
        <BatchMacro><OutputMode>AllSame</OutputMode></BatchMacro>
    """), encoding="utf-8")

    outer = WorkflowBuilder()
    outer_input = macro_input(outer)
    offsets = outer.add_text_input(["offset_value"], [[10], [20]])
    call = macro_call(outer, r"Batch\Offset.yxmcbatch",
                      f'<Value name="ControlParams">offset=offset_value</Value>'
                      f'<Value name="BatchMacroGroupBy">{grouping}</Value>')
    outer_output = node(outer, "MacroOutput", "<Name>Output</Name>")
    outer.connect(outer_input, call)
    outer.connect(offsets, call, target_anchor="Control")
    outer.connect(call, outer_output, source_anchor="Result")
    parent = tmp_path / write_macro(tmp_path, outer, "Outer")

    builder = WorkflowBuilder()
    data = builder.add_text_input(["value"], [[1], [2]])
    root_call = macro_call(builder, parent.name)
    output = builder.add_csv_output("result.csv")
    builder.connect(data, root_call)
    builder.connect(root_call, output)
    caller = tmp_path / "caller.yxmd"
    caller.write_text(builder.render(), encoding="utf-8")
    return caller, parent, child


def test_nested_batch_suffix_survives_phase_one_snapshot_and_package(tmp_path, monkeypatch):
    caller, parent, child = _batch_caller(tmp_path)
    library = tmp_path / "relocated"
    (library / "Batch").mkdir(parents=True)
    relocated = child.replace(library / "Batch" / child.name)
    with portfolio_macro_roots((tmp_path, library)):
        source = PythonGenerator().generate(XmlWorkflowParser().parse(caller))
    phase_one = tmp_path / "phase_one.py"
    phase_one.write_text(source, encoding="utf-8")
    parent.unlink()
    relocated.unlink()
    child.write_text("<WrongMacro/>", encoding="utf-8")
    runpy.run_path(str(phase_one))["run_workflow"]({"use_workflow_output_paths": True})
    expected = [(1, 11), (2, 12), (1, 21), (2, 22)]
    result = tmp_path / "result.csv"
    assert list(pd.read_csv(result).itertuples(index=False, name=None)) == expected
    result.unlink()
    restored = read_phase_one(phase_one)
    _, runner, config = compile_run(restored, tmp_path, monkeypatch)
    runner.run_pipeline(config)
    assert list(pd.read_csv(result).itertuples(index=False, name=None)) == expected


@pytest.mark.parametrize("archive_has_macro", [True, False])
def test_archive_resolves_exact_path_without_indexing_external_names(tmp_path, archive_has_macro):
    sources = tmp_path / "sources"
    sources.mkdir()
    caller, parent, child = _batch_caller(sources)
    archive = sources / "project.yxzp"
    with ZipFile(archive, "w") as package:
        package.write(caller, "Project/caller.yxmd")
        package.write(parent, "Project/Outer.yxmc")
        if archive_has_macro:
            package.write(child, "Batch/Offset.yxmcbatch")
    caller.unlink()
    parent.unlink()

    result = batch_convert([sources], tmp_path / "generated", jobs=1)
    row, = result["workflows"]
    if not archive_has_macro:
        assert row["status"] == "blocked"
        assert "Offset.yxmcbatch" in row["error"]["message"]
        return
    assert row["status"] == "converted", row
    assert len(row["embedded_macros"]) == 2
    package = Path(row["packages"]["o2"]["path"])
    output_dir = tmp_path / "run"
    execution = subprocess.run(
        [sys.executable, "-I", str(package / "cli.py"), "--output-dir", str(output_dir)],
        capture_output=True, text=True, timeout=30,
    )
    assert execution.returncode == 0, execution.stderr
    expected = [(1, 11), (2, 12), (1, 21), (2, 22)]
    assert list(pd.read_csv(output_dir / "result.csv").itertuples(index=False, name=None)) == expected
    workflow = workflow_from_dict(json.loads((package / "workflow.ir.json").read_text(encoding="utf-8")))
    (tmp_path / "phase_one.py").write_text(PythonGenerator().generate(workflow), encoding="utf-8")
    phase_one = runpy.run_path(str(tmp_path / "phase_one.py"))
    phase_one["run_workflow"]({"output_dir": str(tmp_path / "replay"), "redirect_sinks": True})
    replay, = (tmp_path / "replay").rglob("result.csv")
    assert list(pd.read_csv(replay).itertuples(index=False, name=None)) == expected


@pytest.mark.parametrize("case", ["grouped", "ungrouped", "repeated", "null", "empty"])
def test_batch_group_matches_designer_in_phase_one_and_package(tmp_path, case):
    fixtures = Path(__file__).parent / "fixtures" / "real_workflows" / "batch_group"
    native = ET.parse(fixtures / "BatchGroupMatched.yxmd")
    macro = native.find("./Nodes/Node[@ToolID='3']")
    child_name = "Marker.yxmcbatch" if case == "ungrouped" else "Marker.yxmc"
    if case == "ungrouped":
        macro.find("EngineSettings").set("Macro", child_name)
        config = macro.find("./Properties/Configuration")
        config.remove(config.find("Value[@name='BatchMacroGroupBy']"))
    elif case in {"repeated", "null", "empty"}:
        control_values = {
            "repeated": ("West", "East", "West"), "null": ("East", None, "West"), "empty": (),
        }[case]
        control = native.find("./Nodes/Node[@ToolID='2']/Properties/Configuration")
        control.find("NumRows").set("value", str(len(control_values)))
        rows = control.find("Data")
        rows.clear()
        for value in control_values:
            ET.SubElement(ET.SubElement(rows, "r"), "c").text = value
        if case == "null":
            data_rows = native.findall("./Nodes/Node[@ToolID='1']/Properties/Configuration/Data/r")
            for row, value in zip(data_rows, ("East", None, "East")):
                row[1].text = value
    workflow_file = tmp_path / "caller.yxmd"
    native.write(workflow_file, encoding="utf-8", xml_declaration=True)
    (tmp_path / child_name).write_bytes((fixtures / "Marker.yxmc").read_bytes())
    workflow = XmlWorkflowParser().parse(workflow_file)

    issues, _ = collect_workflow_inventory(workflow)
    assert not {"unsupported_batch_group_by", "unreadable_macro"} & {item["code"] for item in issues}
    phase_one = tmp_path / "phase_one.py"
    phase_one.write_text(PythonGenerator().generate(workflow), encoding="utf-8")
    # Both conversion paths use the embedded macro, independent of the original source file.
    (tmp_path / child_name).unlink()
    runpy.run_path(str(phase_one))["run_workflow"]({"use_workflow_output_paths": True})
    phase_one_result = tmp_path / "result.csv"

    package = tmp_path / "package"
    ModularPackageGenerator().generate(read_phase_one(phase_one)).write(package)
    output_dir = tmp_path / "generated"
    completed = subprocess.run(
        [sys.executable, "-I", str(package / "cli.py"), "--output-dir", str(output_dir)],
        capture_output=True, text=True, timeout=30,
    )
    assert completed.returncode == 0, completed.stderr

    with (fixtures / f"designer-{case}.csv").open(newline="", encoding="utf-8-sig") as file:
        expected = list(csv.reader(file))
    for result in (phase_one_result, output_dir / "result.csv"):
        with result.open(newline="", encoding="utf-8-sig") as file:
            assert list(csv.reader(file)) == expected


@pytest.mark.parametrize("grouping", [
    "unverified_binding",
    "Input=value",  # Designer requires a grouped Control anchor.
    "Control=offset_value\nUnknown=value",
    "Control=offset_value\nControl=value",
])
def test_unknown_batch_grouping_blocks_both_paths_with_call_site(tmp_path, grouping):
    caller, _, _ = _batch_caller(tmp_path, grouping=grouping)
    workflow = XmlWorkflowParser().parse(caller)
    for run, failure in ((lambda: run_workflow_graph(workflow, WorkflowContext()), ToolUnavailableError),
                         (lambda: ModularPackageGenerator().generate(workflow), UnsupportedLowering)):
        with pytest.raises(failure, match=r"Offset\.yxmcbatch at node #3.*BatchMacroGroupBy"):
            run()
    issues, _ = collect_workflow_inventory(workflow)
    finding, = [item for item in issues if item["code"] == "unsupported_batch_group_by" and item["active"]]
    assert finding["node_id"] == "3"


def test_macro_resolution_prefers_exact_relative_owner_and_rejects_ambiguous_fallback(tmp_path):
    names = ("caller", "library_a", "library_b")
    for name in names:
        (tmp_path / name).mkdir()
    first, second = (tmp_path / name / "Offset.yxmcbatch" for name in names[1:])
    for file in (first, second):
        file.write_text("<AlteryxDocument/>", encoding="utf-8")
    base = tmp_path / "caller"
    with portfolio_macro_roots((tmp_path, first.parent, second.parent)):
        assert resolve_macro_path(r"..\library_b\Offset.yxmcbatch", base) == second
        with pytest.raises(MacroResolutionError) as failure:
            resolve_macro_path("Offset.yxmcbatch", base)
        assert failure.value.candidates == (first, second)
        adjacent = base / first.name
        adjacent.write_bytes(first.read_bytes())
        assert resolve_macro_path(first.name, base) == adjacent


@pytest.mark.parametrize("cached", [False, True])
def test_packaged_macro_ownership_matches_scan_conversion_and_snapshot(tmp_path, cached):
    sources, external = tmp_path / "sources", tmp_path / "external"
    sources.mkdir()
    external.mkdir()
    external_macro = external / "Parent.yxmc"

    def leaf(offset):
        body = WorkflowBuilder()
        formula = body.add_formula([("value", "Int64", "8", f"[value] + {offset}")])
        body.connect(macro_input(body), formula)
        body.connect(formula, node(body, "MacroOutput", "<Name>Output</Name>"))
        return render(body, "<ModuleType>Macro</ModuleType>")

    external_macro.write_text(leaf(1000), encoding="utf-8")
    parent = WorkflowBuilder()
    nested = macro_call(parent, "Leaf.yxmc")
    parent.connect(macro_input(parent), nested)
    parent.connect(nested, node(parent, "MacroOutput", "<Name>Output</Name>"))
    parent_xml = render(parent, "<ModuleType>Macro</ModuleType>")
    caller = WorkflowBuilder()
    call = macro_call(caller, external_macro.as_posix())
    caller.connect(caller.add_text_input(["value"], [[1]]), call)
    caller.connect(call, caller.add_csv_output("result.csv"))

    def package(name, offsets):
        path = sources / f"{name}.yxzp"
        with ZipFile(path, "w") as archive:
            archive.writestr("flow/caller.yxmd", caller.render())
            for index, offset in enumerate(offsets):
                archive.writestr(f"library-{index}/Parent.yxmc", parent_xml)
                archive.writestr(f"library-{index}/Leaf.yxmc", leaf(offset))
        return path

    first = package("first", [10, 10])
    second = package("second", [20])
    broken = package("broken", [10, 30])
    cache = tmp_path / "cache" if cached else None
    scan_dir = tmp_path / "scan"
    scan_portfolio([sources], jobs=1, output_dir=scan_dir, cache_dir=cache, macro_roots=(external,))
    findings = {Path(row["source"]).name: row for row in json.loads(
        (scan_dir / "local-details.json").read_bytes()
    )["rows"]}
    assert findings[first.name]["compilation"]["status"] == "compiled"
    assert findings[second.name]["compilation"]["status"] == "compiled"
    assert findings[broken.name]["compilation"]["status"] == "blocked"
    issue = next(item for item in findings[broken.name]["blockers"] if item.get("reason_code") == "ambiguous_macro")
    assert {Path(path).parent.name for path in issue["candidates"]} == {"library-0", "library-1"}

    converted = batch_convert([sources], tmp_path / "generated", jobs=1, cache_dir=cache, macro_roots=(external,))
    rows = {Path(row["source"]).name: row for row in converted["workflows"]}
    assert rows[broken.name]["status"] == "blocked"
    assert rows[broken.name]["error"]["reason_code"] == "ambiguous_macro"
    for archive, expected in ((first, 11), (second, 21)):
        row = rows[archive.name]
        assert row["status"] == "converted", row
        files = [Path(path) for path in row["embedded_macros"]]
        assert {path.name for path in files} == {"Parent.yxmc", "Leaf.yxmc"}
        assert all(path.parent.name == "library-0" for path in files)
        if cache:
            for path in files:
                path.write_text("<UnavailableMacro/>", encoding="utf-8")
        archive.unlink()
        standalone = Path(row["packages"]["o2"]["path"])
        output_dir = tmp_path / f"{archive.stem}-standalone"
        execution = subprocess.run(
            [sys.executable, "-I", str(standalone / "cli.py"), "--output-dir", str(output_dir)],
            capture_output=True, text=True, timeout=30,
        )
        assert execution.returncode == 0, execution.stderr
        assert pd.read_csv(output_dir / "result.csv")["value"].tolist() == [expected]
        frozen = workflow_from_dict(json.loads((standalone / "workflow.ir.json").read_text(encoding="utf-8")))
        phase_one = tmp_path / f"{archive.stem}.py"
        phase_one.write_text(PythonGenerator().generate(frozen), encoding="utf-8")
        replay_dir = tmp_path / f"{archive.stem}-replay"
        runpy.run_path(str(phase_one))["run_workflow"]({"output_dir": str(replay_dir), "redirect_sinks": True})
        replay, = replay_dir.rglob("result.csv")
        assert pd.read_csv(replay)["value"].tolist() == [expected]


@pytest.mark.parametrize("value", [7, -1])
def test_nested_validation_only_macro_executes_with_unconnected_output(tmp_path, monkeypatch, value):
    inner = WorkflowBuilder()
    source = macro_input(inner)
    message = node(inner, "Message", "<When>Filter</When><Filter>[value] &lt; 0</Filter>"
                   "<Type>Error</Type><MessageExpression>'negative input'</MessageExpression>")
    inner.connect(source, message)
    validation = write_macro(tmp_path, inner, "Check")

    outer = WorkflowBuilder()
    outer_input = macro_input(outer)
    outer.connect(outer_input, macro_call(outer, validation))
    outer_macro = write_macro(tmp_path, outer, "Outer")

    caller = WorkflowBuilder()
    source = caller.add_text_input(["value"], [[value]])
    validated = macro_call(caller, outer_macro)
    caller.connect(source, validated)
    caller.connect(source, caller.add_csv_output("result.csv"))
    workflow = XmlWorkflowParser().parse_xml(caller.render(), tmp_path / "validation.yxmd")
    _, runner, config = compile_run(workflow, tmp_path, monkeypatch)
    stable = tmp_path / "result.csv"
    if value < 0:
        with pytest.raises(ValueError, match="negative input"):
            run_workflow_graph(workflow, WorkflowContext())
        with pytest.raises(ValueError, match="negative input"):
            runner.run_pipeline(config)
    else:
        run_workflow_graph(workflow, WorkflowContext())
        assert pd.read_csv(stable)["value"].tolist() == [value]
        stable.unlink()
        runner.run_pipeline(config)
        assert pd.read_csv(stable)["value"].tolist() == [value]


def test_interface_validation_only_macro_accepts_caller_answer(tmp_path, monkeypatch):
    body = WorkflowBuilder()
    validation = write_macro(tmp_path, body, "RequirePositive", """
        <Questions>
          <Question><Type>NumericUpDown</Type><Name>limit</Name><Default>0</Default></Question>
        </Questions>
        <Actions><NoCondition><True><Action><Type>Error</Type>
          <Expression>[limit] &lt;= 0</Expression><Description>limit must be positive</Description>
        </Action></True></NoCondition></Actions>
    """)
    caller = WorkflowBuilder()
    macro_call(caller, validation, '<Value name="limit">4</Value>')
    source = caller.add_text_input(["value"], [[1]])
    caller.connect(source, caller.add_csv_output("result.csv"))
    workflow = XmlWorkflowParser().parse_xml(caller.render(), tmp_path / "validation.yxmd")
    _, runner, config = compile_run(workflow, tmp_path, monkeypatch)
    run_workflow_graph(workflow, WorkflowContext())
    (tmp_path / "result.csv").unlink()
    runner.run_pipeline(config)
    assert pd.read_csv(tmp_path / "result.csv")["value"].tolist() == [1]
