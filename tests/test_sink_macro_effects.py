"""Differential coverage for observable macros that never publish a data stream."""
import importlib
from pathlib import Path
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.generator.ir_optimizer import optimize_workflow_ir
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.workflow_generator import WorkflowBuilder, escape


def node(builder, kind, config):
    if kind in {"ToolContainer", "ControlContainer"}:
        tool_id = builder.next_tool_id
        builder.next_tool_id += 1
        builder.nodes_xml.append(
            f'<Node ToolID="{tool_id}"><GuiSettings Plugin="AlteryxGuiToolkit.{kind}.{kind}"/>'
            f'<Properties><Configuration>{config}</Configuration></Properties></Node>'
        )
        return tool_id
    return builder._node(kind, config, (0, 0))


def macro_call(builder, filename, values=""):
    tool_id = builder.next_tool_id
    builder.next_tool_id += 1
    builder.nodes_xml.append(
        f'<Node ToolID="{tool_id}"><GuiSettings/><Properties><Configuration>{values}</Configuration>'
        f'</Properties><EngineSettings Macro="{filename}"/></Node>'
    )
    return tool_id


def render(builder, runtime="", containers=()):
    root = ET.fromstring(builder.render())
    for container, children in containers:
        nodes = root.find("Nodes")
        owner = nodes.find(f"Node[@ToolID='{container}']")
        nested = ET.SubElement(owner, "ChildNodes")
        for child in children:
            element = nodes.find(f"Node[@ToolID='{child}']")
            nodes.remove(element)
            nested.append(element)
    if runtime:
        properties = root.find("Properties")
        if properties is None:
            properties = ET.SubElement(root, "Properties")
        prior = properties.find("RuntimeProperties")
        if prior is not None:
            properties.remove(prior)
        properties.append(ET.fromstring("<RuntimeProperties>" + runtime + "</RuntimeProperties>"))
    return ET.tostring(root, encoding="unicode")


def macro_input(builder, name="Input", fields=("value",)):
    cols = "".join(f'<Field name="{field}"/>' for field in fields)
    return node(builder, "MacroInput",
                f"<Name>{name}</Name><TextInput><Configuration><Fields>{cols}</Fields>"
                "<Data/></Configuration></TextInput>")


def write_macro(tmp_path, builder, name, runtime=""):
    file = tmp_path / f"{name}.yxmc"
    file.write_text(render(builder, "<ModuleType>Macro</ModuleType>" + runtime), encoding="utf-8")
    return file.name


def compile_run(workflow, tmp_path, monkeypatch, *, level=2, config=None, **options):
    artifact = ModularPackageGenerator().generate(workflow, optimization_level=level, **options)
    package = tmp_path / "package"
    artifact.write(package)
    # Fixtures can execute several independently generated packages in one process.
    import sys

    for name in list(sys.modules):
        if name == "package" or name.startswith("package."):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.syspath_prepend(str(tmp_path))
    runner = importlib.import_module("package.runner")
    io = importlib.import_module("package.io_utils")
    active = io.load_config(input_dir=tmp_path, use_workflow_output_paths=True)
    if config:
        active["parameters"].update(config)
    return artifact, runner, active


def batch_writer(tmp_path, *, suppress=False):
    body = WorkflowBuilder()
    source = macro_input(body)
    out = node(
        body, "DbFileOutput",
        '<File FileFormat="25">report.xlsx|||PLACEHOLDER</File>'
        "<FormatSpecificOptions><OutputOption>OverwriteSheet</OutputOption>"
        f"<SuppressBlankFile>{str(suppress)}</SuppressBlankFile></FormatSpecificOptions>",
    )
    body.connect(source, out)
    return write_macro(tmp_path, body, "WriteTabsByFieldID", """
        <Questions><Question><Type>ControlParam</Type><Name>tab</Name><Default>Saved</Default></Question></Questions>
        <Actions><NoCondition><True><Action><Type>UpdateValue</Type><Variable>tab</Variable>
          <Replace value="True"/><ReplaceText>PLACEHOLDER</ReplaceText><Destination>2/File</Destination>
        </Action></True></NoCondition></Actions>
        <BatchMacro><OutputMode>AllSame</OutputMode></BatchMacro>
    """)


def batch_workflow(tmp_path, *, controls, rows=((11,), (22,)), suppress=False, readers=False, barrier=True):
    builder = WorkflowBuilder()
    data = builder.add_text_input(["value"], rows)
    control = builder.add_text_input(["Tab"], [[tab] for tab in controls])
    gate = node(builder, "BlockUntilDone", "") if barrier else None
    if gate:
        builder.connect(data, gate)
    call = macro_call(builder, batch_writer(tmp_path, suppress=suppress),
                      '<Value name="ControlParams">tab=Tab</Value>')
    builder.connect(gate or data, call)
    builder.connect(control, call, target_anchor="Control")
    read_branch = []
    if readers:
        for tab in ("First", "Second"):
            source = node(builder, "DbFileInput", f'<File FileFormat="25">report.xlsx|||{tab}$</File>')
            sink = builder.add_csv_output(f"{tab}.csv")
            builder.connect(source, sink)
            read_branch.extend([source, sink])
    containers = []
    if gate and read_branch:
        owner = node(builder, "ControlContainer", '<Disabled value="False"/>')
        builder.connect(gate, owner, source_anchor="Output2", target_anchor="Control")
        containers.append((owner, read_branch))
    return XmlWorkflowParser().parse_xml(render(builder, containers=containers), tmp_path / "caller.yxmd"), str(call)


def seed_workbook(path):
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        pd.DataFrame({"value": [99]}).to_excel(writer, sheet_name="Seed", index=False)


@pytest.mark.parametrize("engine", ["phase1", 0, 2])
@pytest.mark.parametrize("barrier", [True, False])
def test_seeded_workbook_tabs_and_downstream_read_order(tmp_path, monkeypatch, engine, barrier):
    workbook = tmp_path / "report.xlsx"
    seed_workbook(workbook)
    workflow, caller = batch_workflow(tmp_path, controls=["First", "Second", "First"],
                                     readers=True, barrier=barrier)
    order = []
    if engine == "phase1":
        from alteryx2python.tools import dbfileoutput, dbfileinput

        real_write, real_read = dbfileoutput.write_xlsx, dbfileinput.read_excel_data

        def observe_write(path, frame, sheet, **options):
            order.append(("write", sheet))
            return real_write(path, frame, sheet, **options)

        def observe_read(path, **options):
            order.append(("read", options["sheet_name"]))
            return real_read(path, **options)

        monkeypatch.setattr(dbfileoutput, "write_xlsx", observe_write)
        monkeypatch.setattr(dbfileinput, "read_excel_data", observe_read)
        ctx = WorkflowContext()
        result = run_workflow_graph(workflow, ctx)
        assert result.node_results[caller].outputs == {}
        assert len(result.node_results[caller].trace.config["child_execution_orders"]) == 3
    else:
        artifact, runner, config = compile_run(workflow, tmp_path, monkeypatch, level=engine)
        io = importlib.import_module("package.io_utils")
        write_name = next(name for name in vars(io) if name.endswith("_write_xlsx"))
        real_write, real_read = getattr(io, write_name), runner.read_input_table

        def observe_write(path, frame, sheet, **options):
            order.append(("write", sheet))
            return real_write(path, frame, sheet, **options)

        def observe_read(active, key, **options):
            order.append(("read", active["inputs"][key]["sheet_name"]))
            return real_read(active, key, **options)

        monkeypatch.setattr(io, write_name, observe_write)
        monkeypatch.setattr(runner, "read_input_table", observe_read)
        result = runner.run_pipeline(config)
        assert sum(key.startswith("macro_") for key in result["outputs"]) == 1
        assert "run_workflow_graph" not in artifact.source
    assert order[:3] == [("write", "First"), ("write", "Second"), ("write", "First")]
    assert sorted(order[3:]) == [("read", "First"), ("read", "Second")]
    tabs = pd.read_excel(workbook, sheet_name=None)
    assert {name: frame["value"].tolist() for name, frame in tabs.items()} == {
        "Seed": [99], "First": [11, 22], "Second": [11, 22],
    }
    for tab in ("First", "Second"):
        assert pd.read_csv(tmp_path / f"{tab}.csv")["value"].tolist() == [11, 22]


@pytest.mark.parametrize("engine", ["phase1", 0, 2])
@pytest.mark.parametrize(("controls", "rows", "suppress", "expected"), [
    ([], [[1]], False, ["Seed"]),
    (["First", "Second"], [], False, ["Seed", "First", "Second"]),
    (["First", "Second"], [], True, ["Seed"]),
])
def test_zero_controls_and_empty_data_have_different_effects(tmp_path, monkeypatch, engine,
                                                            controls, rows, suppress, expected):
    workbook = tmp_path / "report.xlsx"
    seed_workbook(workbook)
    workflow, call = batch_workflow(tmp_path, controls=controls, rows=rows, suppress=suppress)
    if engine == "phase1":
        result = run_workflow_graph(workflow, WorkflowContext())
        assert len(result.node_results[call].trace.config["child_execution_orders"]) == len(controls)
    else:
        _, runner, config = compile_run(workflow, tmp_path, monkeypatch, level=engine)
        runner.run_pipeline(config)
    with pd.ExcelFile(workbook) as book:
        assert book.sheet_names == expected


@pytest.mark.parametrize("engine", ["phase1", 0, 2])
def test_second_invocation_failure_preserves_first_effect(tmp_path, monkeypatch, engine):
    workbook = tmp_path / "report.xlsx"
    seed_workbook(workbook)
    workflow, _ = batch_workflow(tmp_path, controls=["First", "bad/tab", "Never"])
    if engine == "phase1":
        run = lambda: run_workflow_graph(workflow, WorkflowContext())
    else:
        _, runner, config = compile_run(workflow, tmp_path, monkeypatch, level=engine)
        run = lambda: runner.run_pipeline(config)
    with pytest.raises((ValueError, NotImplementedError), match="Invalid character|single worksheet name"):
        run()
    with pd.ExcelFile(workbook) as book:
        assert book.sheet_names == ["Seed", "First"]


@pytest.mark.parametrize("engine", ["phase1", 0, 2])
def test_nested_and_reused_sinks_respect_disabled_container(tmp_path, monkeypatch, engine):
    inner, outer, builder = WorkflowBuilder(), WorkflowBuilder(), WorkflowBuilder()
    src = macro_input(inner)
    inner.connect(src, inner.add_csv_output("shared.csv"))
    src = macro_input(outer)
    outer.connect(src, macro_call(outer, write_macro(tmp_path, inner, "Inner")))
    macro = write_macro(tmp_path, outer, "Outer")
    first = builder.add_text_input(["value"], [[42]])
    second = builder.add_text_input(["value"], [[-1]])
    live, disabled = macro_call(builder, macro), macro_call(builder, macro)
    builder.connect(first, live)
    builder.connect(second, disabled)
    container = node(builder, "ToolContainer", '<Disabled value="True"/>')
    # A direct observable sink activates O2 backward reachability.
    builder.connect(second, builder.add_csv_output("direct.csv"))
    workflow = XmlWorkflowParser().parse_xml(render(builder, containers=[(container, [disabled])]),
                                             tmp_path / "caller.yxmd")
    if engine == "phase1":
        result = run_workflow_graph(workflow, WorkflowContext())
        assert result.node_results[str(live)].outputs == {}
    else:
        opt = optimize_workflow_ir(workflow)
        assert next(spec for spec in opt.reusable_macros.values()
                    if Path(spec.macro_path).stem == "Outer").effect_summary.nested_effects
        artifact, runner, config = compile_run(workflow, tmp_path, monkeypatch, level=engine)
        namespaced = [key for key in artifact.config_spec.outputs if key.startswith("macro_")]
        assert len(namespaced) == 2
        assert {artifact.config_spec.outputs[key]["path"] for key in namespaced} == {"shared.csv"}
        result = runner.run_pipeline(config)
        assert len(set(namespaced) & result["outputs"].keys()) == 1
    assert pd.read_csv(tmp_path / "shared.csv")["value"].tolist() == [42]


def test_zero_output_macro_rejects_outgoing_data_edge(tmp_path):
    body = WorkflowBuilder()
    source = macro_input(body)
    body.connect(source, body.add_csv_output("never.csv"))
    caller = WorkflowBuilder()
    call = macro_call(caller, write_macro(tmp_path, body, "NoOutput"))
    caller.connect(caller.add_text_input(["value"], [[1]]), call)
    caller.connect(call, caller.add_csv_output("bad.csv"), source_anchor="Nonexistent")
    workflow = XmlWorkflowParser().parse_xml(caller.render(), tmp_path / "caller.yxmd")
    with pytest.raises(UnsupportedLowering, match="no MacroOutput.*Nonexistent"):
        ModularPackageGenerator().generate(workflow)
    with pytest.raises(ValueError, match="no MacroOutput.*Nonexistent"):
        run_workflow_graph(workflow, WorkflowContext())
    assert not (tmp_path / "never.csv").exists()


@pytest.mark.parametrize("controls", [["First", "Second"], []])
def test_readable_batch_sink_executes_native_body_without_dummy_output(tmp_path, controls):
    from alteryx2python.generator.readable import ReadablePythonGenerator

    seed_workbook(tmp_path / "report.xlsx")
    workflow, _ = batch_workflow(tmp_path, controls=controls)
    artifact = ReadablePythonGenerator().generate(workflow)
    namespace = {"__file__": str(tmp_path / "readable.py"), "__name__": "readable"}
    exec(compile(artifact.source, namespace["__file__"], "exec"), namespace)
    namespace["run_workflow"](input_dir=tmp_path, use_workflow_output_paths=True)
    with pd.ExcelFile(tmp_path / "report.xlsx") as book:
        assert book.sheet_names == ["Seed", *controls]


def test_generated_child_uses_parent_adapter_and_scopes_bindings_by_caller(tmp_path, monkeypatch):
    body, builder = WorkflowBuilder(), WorkflowBuilder()
    body.connect(macro_input(body), body.add_csv_output("same.csv"))
    path = write_macro(tmp_path, body, "Shared")
    first, second = macro_call(builder, path), macro_call(builder, path)
    for call, value in [(first, 1), (second, 2)]:
        builder.connect(builder.add_text_input(["value"], [[value]]), call)
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "caller.yxmd")
    artifact, runner, config = compile_run(workflow, tmp_path, monkeypatch)
    calls = []

    class Adapter:
        def read_table(self, section, key, label):
            values = [1] if key == "reference_3" else [2]
            return pd.DataFrame({"value": values})

        def write_table(self, frame, key, label):
            calls.append((key, frame["value"].tolist()))
            return tmp_path / "virtual" / artifact.config_spec.outputs[key]["path"]

    result = runner.run_pipeline(config, adapter=Adapter())
    assert set(result["outputs"]) == {f"macro_{first}__output_2", f"macro_{second}__output_2"}
    assert {key: values for key, values in calls} == {
        f"macro_{first}__output_2": [1], f"macro_{second}__output_2": [2],
    }
    assert not (tmp_path / "same.csv").exists()


@pytest.mark.parametrize("engine", ["phase1", 2])
def test_macro_writes_and_reads_follow_parent_output_directory(tmp_path, monkeypatch, engine):
    output_dir = tmp_path / "redirected"
    output_dir.mkdir()
    seed_workbook(output_dir / "report.xlsx")
    workflow, _ = batch_workflow(tmp_path, controls=["First", "Second"], readers=True)
    if engine == "phase1":
        run_workflow_graph(workflow, WorkflowContext({
            "input_dir": tmp_path, "output_dir": output_dir, "redirect_sinks": True,
        }))
    else:
        _, runner, _ = compile_run(workflow, tmp_path, monkeypatch, level=engine)
        config = importlib.import_module("package.io_utils").load_config(input_dir=tmp_path, output_dir=output_dir)
        runner.run_pipeline(config)
    assert not (tmp_path / "report.xlsx").exists()
    assert pd.read_excel(output_dir / "report.xlsx", sheet_name="Seed")["value"].tolist() == [99]
    for tab in ("First", "Second"):
        assert pd.read_csv(output_dir / f"{tab}.csv")["value"].tolist() == [11, 22]
