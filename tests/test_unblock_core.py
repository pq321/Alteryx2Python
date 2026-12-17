from __future__ import annotations

import importlib
import logging
from pathlib import Path
import time
import tomllib
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.expressions.evaluator import evaluate_expression
from alteryx2python.expressions.numeric import compare_values
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.generator.ir_optimizer import optimize_workflow_ir
from alteryx2python.generator.macro_sources import collect_macro_sources, resolve_macro_path
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.parameters import prepare_parameters
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.ir.validators import validate_workflow_ir
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.app_config import configure_workflow
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.workflow_generator import WorkflowBuilder, escape


def _workflow(builder, tmp_path, runtime=""):
    root = ET.fromstring(builder.render())
    if runtime:
        props = root.find("Properties")
        existing = props.find("RuntimeProperties")
        if existing is not None:
            props.remove(existing)
        props.append(ET.fromstring(f"<RuntimeProperties>{runtime}</RuntimeProperties>"))
    return XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), tmp_path / "test.yxwz")


def _package(artifact, tmp_path, monkeypatch, name):
    artifact.write(tmp_path / name)
    monkeypatch.syspath_prepend(str(tmp_path))
    return importlib.import_module(name)


def _macro(builder, filename, config=""):
    node_id = builder._tool_id()
    builder.nodes_xml.append(f'<Node ToolID="{node_id}"><Properties><Configuration>{config}</Configuration>'
                             f'</Properties><EngineSettings Macro="{escape(filename)}"/></Node>')
    return node_id


def _input(builder, path, fmt=0):
    return builder._node("DbFileInput", f'<File FileFormat="{fmt}">{escape(path)}</File>', (0, 0))


def test_external_paths_are_preserved_offline_and_can_be_redirected(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    paths = [r"\\files.example.invalid\share\book.xlsx", r"Z:\in\other.csv", r"Z:drive-relative.csv"]
    sources = [_input(builder, path, 25 if path.endswith(".xlsx") else 0) for path in paths]
    for i, source in enumerate(sources):
        builder.connect(source, builder.add_csv_output(f"report{i}.csv"))

    def reject_production_io(original):
        def checked(path, *args, **kwargs):
            assert not str(path).startswith(("\\\\files.example.invalid", "Z:"))
            return original(path, *args, **kwargs)
        return checked

    with monkeypatch.context() as offline:
        for method in ("stat", "open", "resolve"):
            offline.setattr(Path, method, reject_production_io(getattr(Path, method)))
        workflow = _workflow(builder, tmp_path)
        compiler = ModularPackageGenerator()
        artifact = compiler.generate(workflow)
        staged = compiler.generate(workflow, portable_staged_inputs=True,
                                   input_bindings={str(sources[0]): "override/book.xlsx"})
        ReadablePythonGenerator().generate(workflow)
    entries = tomllib.loads(artifact.files["config.toml"])["inputs"]
    assert [entry["path"] for entry in entries.values()] == paths
    assert all(entry["external_path"] for entry in entries.values())
    staged_entries = list(staged.config_spec.inputs.values())
    assert staged_entries[0]["path"] == "override/book.xlsx"
    assert staged_entries[1]["path"].endswith("/other.csv")
    assert all("external_path" not in entry for entry in staged_entries[:2])
    assert staged_entries[2]["path"] == paths[2]
    package = _package(artifact, tmp_path, monkeypatch, "external_paths_pkg")
    io = importlib.import_module(f"{package.__name__}.io_utils")
    assert io.resolve_input_path({}, next(iter(entries.values()))) == Path(paths[0])
    config = io.load_config(input_dir=tmp_path)
    assert io.resolve_input_path(config, config["inputs"][artifact.config_spec.input_key_by_node[str(sources[0])]]) == tmp_path / "book.xlsx"


def test_blank_file_browse_binds_saved_workbook_without_probing(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    path = r"\\files.example.invalid\datasource\cached.xlsx"
    source = _input(builder, path + "|||Sheet1$", 25)
    builder.connect(source, builder.add_csv_output("report.csv"))
    runtime = f"""
        <ModuleType>Wizard</ModuleType>
        <Questions><Question><Type>FileBrowse</Type><Name>workbook</Name><Default/></Question></Questions>
        <Actions><NoCondition><True><Action><Type>UpdateInput</Type><Variable>workbook</Variable>
          <InputTool>{source}</InputTool><Required value="True"/>
        </Action></True></NoCondition>
        <Condition><Expression>FileExists("{path}")</Expression>
          <True><Action><Type>Error</Type><Expression>1</Expression></Action></True>
        </Condition></Actions>
    """
    original_exists = Path.exists

    def exists(candidate, *args, **kwargs):
        if str(candidate).startswith(r"\\files.example.invalid"):
            raise PermissionError(candidate)
        return original_exists(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", exists)
    workflow = _workflow(builder, tmp_path, runtime)
    artifact = ModularPackageGenerator().generate(workflow)
    config = tomllib.loads(artifact.files["config.toml"])
    assert config["parameters"]["workbook"] == ""
    entry = config["inputs"]["workbook"]
    assert entry["path"] == path
    assert entry["parameter"] == "workbook"
    assert entry["sheet_name"] == "Sheet1"
    package = _package(artifact, tmp_path, monkeypatch, "blank_file_pkg")
    io = importlib.import_module(f"{package.__name__}.io_utils")
    loaded = io.load_config(input_dir=tmp_path)
    with pytest.raises(ValueError, match="Required input: workbook"):
        package.run_pipeline(loaded)
    loaded["parameters"]["workbook"] = "customer.xlsx"
    assert io.resolve_input_path(loaded, entry) == tmp_path / "customer.xlsx"
    with pytest.raises(PermissionError):
        configure_workflow(ET.fromstring(workflow.source_xml), {"workbook": "customer.xlsx"})


def test_blank_required_text_and_update_formula_destination(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["x"], [["cached"]])
    formula = builder.add_formula([("result", "Int64", "8", "2")])
    builder.connect(source, formula)
    workflow = _workflow(builder, tmp_path, f"""
        <Questions><Question><Type>TextBox</Type><Name>name</Name><Required value="True"/></Question></Questions>
        <Actions><NoCondition><True>
        <Action><Type>UpdateValue</Type><Variable>name</Variable><Destination>{source}/Data/r/c</Destination></Action>
        <Action><Type>UpdateValueFormula</Type><Expression>[Destination] + " + 3"</Expression>
          <Destination>{formula}/FormulaFields/FormulaField/@expression</Destination>
        </Action></True></NoCondition></Actions>
    """)
    prepared, _, specs = prepare_parameters(workflow, None, bind_for_package=True)
    assert prepared.nodes[0].config["normalized"]["rows"] == [["cached"]]
    assert prepared.nodes[1].config["normalized"]["formula_fields"][0]["expression"] == "2 + 3"
    assert specs[0]["required"] and specs[0]["default"] == ""
    ModularPackageGenerator().generate(workflow)


@pytest.mark.parametrize("name,two_inputs", [
    ("CReW_ParallelBlockUntilDone.yxmc", True),
    ("CrEw_LabElledBlockUntilDone.YXMC", False),
])
def test_crew_barriers_route_copies_and_order_downstream_chains(tmp_path, monkeypatch, name, two_inputs):
    builder = WorkflowBuilder()
    first = builder.add_text_input(["x"], [[1]])
    second = builder.add_text_input(["x"], [[2]]) if two_inputs else first
    barrier = _macro(builder, "missing\\" + name)
    later = builder.add_csv_output("later.csv")
    step = builder.add_formula([("x", "Int64", "8", "[x] + 10")])
    earlier = builder.add_csv_output("earlier.csv")
    if two_inputs:
        builder.connect(second, barrier, target_anchor="Input2")
    builder.connect(first, barrier, target_anchor="Input1")
    builder.connect(barrier, later, source_anchor="Output 2")
    builder.connect(barrier, step, source_anchor="Output 1")
    builder.connect(step, earlier)
    workflow = _workflow(builder, tmp_path)
    assert collect_macro_sources(workflow) == ({}, [])
    runtime = run_workflow_graph(workflow, WorkflowContext(runtime_config={"output_dir": str(tmp_path), "redirect_sinks": True}))
    outputs = runtime.node_results[str(barrier)].outputs
    assert outputs["Output 1"] is not outputs["Output 2"]
    assert runtime.execution_order.index(str(earlier)) < runtime.execution_order.index(str(later))
    artifact = ModularPackageGenerator().generate(workflow)
    package = _package(artifact, tmp_path, monkeypatch, f"crew_barrier_{two_inputs}")
    references = {"lookup_x": pd.DataFrame({"x": [1]})}
    if two_inputs:
        references["lookup_x_2"] = pd.DataFrame({"x": [2]})
    result = package.transform({}, references=references)
    assert [frame["x"].tolist() for frame in result.values()] == [[11], [2 if two_inputs else 1]]


def test_crew_wait_and_ensure_fields_lower_without_macro_sources(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["x"], [[1], [2]])
    wait = _macro(builder, "CReW_WaitASecond.yxmc", '<Value name="Numeric Up Down (12)">2</Value>')
    ensure = _macro(builder, "CReW_EnsureFields.yxmc", '<Value name="Fields">x,missing\nother</Value>')
    builder.connect(source, wait, target_anchor="Input7")
    builder.connect(wait, ensure, source_anchor="Output8", target_anchor="Input12")
    builder.connect(ensure, builder.add_csv_output("report.csv"), source_anchor="Output13")
    workflow = _workflow(builder, tmp_path)
    assert collect_macro_sources(workflow) == ({}, [])
    artifact = ModularPackageGenerator().generate(workflow)
    package = _package(artifact, tmp_path, monkeypatch, "crew_fields_pkg")
    waits = []
    monkeypatch.setattr(time, "sleep", waits.append)
    result = package.transform({}, references={"lookup_x": pd.DataFrame({"x": [1, 2]})})
    assert result.to_dict("list") == {"x": [1, 2], "missing": [None, None], "other": [None, None]}
    assert waits == [2, 2]


def test_installed_macro_roots(tmp_path, monkeypatch):
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "program"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "app"))
    addons = tmp_path / "program/Alteryx/DataProducts/AddOnData/Macros"
    for i, directory in enumerate((addons, addons / "CREW Macros/Macros", addons / "Custom",
                                   tmp_path / "app/Alteryx/Macros")):
        directory.mkdir(parents=True, exist_ok=True)
        source = directory / f"example_{i}.yxmc"
        source.touch()
        assert resolve_macro_path(source.name, tmp_path) == source


def test_adjacent_quote_and_bracket_and_boolean_string_comparison():
    expression = parse_expression('IF [x] = 1 THEN"Book" ELSE[y] ENDIF')
    assert evaluate_expression(expression, {"x": 1, "y": "Other"}) == "Book"
    assert evaluate_expression(expression, {"x": 0, "y": "Other"}) == "Other"
    assert compare_values(True, "tRuE", "==")
    assert compare_values("-1", True, "==")
    assert compare_values(False, "0", "==")
    assert compare_values("False", True, "!=")
    assert not compare_values(True, "unrelated", "==")


def test_serialized_auto_by_pos_compiles(tmp_path):
    examples = Path(__file__).resolve().parents[1] / "examples/cli"
    macro = examples / "BatchFactor.yxmc"
    (tmp_path / macro.name).write_text(macro.read_text(encoding="utf-8").replace(
        "<OutputMode>AllSame</OutputMode>", "<OutputMode>AutoByPos</OutputMode>"), encoding="utf-8")
    caller = examples / "batch-macro.yxmd"
    workflow = XmlWorkflowParser().parse_xml(caller.read_text(encoding="utf-8"), tmp_path / caller.name)
    optimized = optimize_workflow_ir(workflow)
    assert next(iter(optimized.loop_macros.values())).output_mode == "AutoByPosition"
    ModularPackageGenerator().generate(workflow)


def test_disabled_container_cycle_does_not_block_live_branch(tmp_path):
    builder = WorkflowBuilder()
    live = builder.add_text_input(["x"], [[1]])
    builder.connect(live, builder.add_csv_output("report.csv"))
    left = builder.add_formula([("x", "Int64", "8", "[x]")])
    right = builder.add_formula([("x", "Int64", "8", "[x]")])
    children = "".join(builder.nodes_xml[-2:])
    builder.nodes_xml[-2:] = [
        '<Node ToolID="99"><GuiSettings Plugin="AlteryxGuiToolkit.ToolContainer.ToolContainer"/>'
        '<Properties><Configuration><Disabled value="True"/></Configuration></Properties>'
        f'<ChildNodes>{children}</ChildNodes></Node>'
    ]
    builder.connect(left, right)
    builder.connect(right, left)
    workflow = _workflow(builder, tmp_path)
    assert validate_workflow_ir(workflow) == []
    ModularPackageGenerator().generate(workflow)
    next(n for n in workflow.nodes if n.node_id == "99").config["normalized"]["disabled"] = False
    assert any("cycle" in error for error in validate_workflow_ir(workflow))


def test_unknown_connector_is_a_lowering_error(tmp_path):
    builder = WorkflowBuilder()
    builder.next_tool_id = 2
    builder.nodes_xml = ['<Node ToolID="1"><GuiSettings Plugin="AlteryxConnectorGui.SharePointInput_2_7_1"/>'
                         '<Properties><Configuration/></Properties></Node>']
    builder.connect(1, builder.add_csv_output("report.csv"))
    with pytest.raises(UnsupportedLowering, match=r"Unsupported tool/connector: SharePointInput_2_7_1 \(node #1\)"):
        ModularPackageGenerator().generate(_workflow(builder, tmp_path))


def test_frequency_table_data_anchor_and_python_debug(tmp_path, monkeypatch, caplog):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["x"], [["a"], ["a"], ["b"]])
    frequency = builder._tool_id()
    builder.nodes_xml.append(f'<Node ToolID="{frequency}"><GuiSettings Plugin="FrequencyTable"/>'
                             '<Properties><Configuration><Value name="field">x</Value></Configuration></Properties></Node>')
    script = 'from ayx import Alteryx\nAlteryx.write_to_debug("counting")\nAlteryx.write(Alteryx.read("#1"), 1)'
    python = builder._node("JupyterCode", f"<productionModeScript>{escape(script)}</productionModeScript>", (0, 0))
    builder.connect(source, frequency)
    builder.connect(frequency, python, source_anchor="Data")
    builder.connect(python, builder.add_csv_output("report.csv"))
    workflow = _workflow(builder, tmp_path)
    artifact = ModularPackageGenerator().generate(workflow)
    package = _package(artifact, tmp_path, monkeypatch, "frequency_debug_pkg")
    with caplog.at_level(logging.DEBUG, logger="workflow.python"):
        result = package.transform({}, references={"lookup_x": pd.DataFrame({"x": ["a", "a", "b"]})})
    assert result.to_dict("list") == {"x": ["a", "b"], "Count": [2, 1]}
    assert "counting" in caplog.messages


def test_control_container_log_precedes_guarded_consumer(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["x"], [[1]])
    log = builder._node("ControlContainer", '<Disabled value="False"/>', (0, 0))
    guarded = builder._node("ControlContainer", '<Disabled value="False"/>', (0, 0))
    sink = builder.add_csv_output("report.csv")
    builder.connect(source, sink)
    builder.connect(log, guarded, source_anchor="Log", target_anchor="Control")
    workflow = _workflow(builder, tmp_path)
    by_id = {node.node_id: node for node in workflow.nodes}
    # Reparenting/inlining can leave an IR container with stale child and anchor lists.
    by_id[str(sink)].config["container_id"] = str(guarded)
    by_id[str(log)].output_anchors.clear()
    workflow.nodes.sort(key=lambda node: node.node_id != str(sink))
    artifact = ModularPackageGenerator().generate(workflow)
    package = _package(artifact, tmp_path, monkeypatch, "control_log_pkg")
    assert package.transform({}, references={"lookup_x": pd.DataFrame({"x": [1]})})["x"].tolist() == [1]
