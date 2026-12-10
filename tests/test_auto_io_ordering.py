"""Shared-file scheduling through the interpreter, generated code, and onboarding."""

from email import policy
from email.parser import BytesParser
import importlib
import json
import time

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.ir.models import EdgeIR, NodeIR
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.platform_onboard import onboard_package
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.runtime.scheduling import scheduling_dependencies
from alteryx2python.workflow_generator import WorkflowBuilder, escape


def _workflow(builder, tmp_path):
    return XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "shared_files.yxmd")


def _compile(workflow, tmp_path, level=2, **options):
    artifact = ModularPackageGenerator().generate(workflow, optimization_level=level, **options)
    package = tmp_path / f"io_order_{tmp_path.name}"
    artifact.write(package)
    return package, artifact.config_spec


def _run(package, monkeypatch, output_dir, *, input_dir=None, **runtime):
    monkeypatch.syspath_prepend(str(package.parent))
    module = importlib.import_module(package.name)
    io = importlib.import_module(f"{package.name}.io_utils")
    config = io.load_config(input_dir=input_dir, output_dir=output_dir)
    config["runtime"].update(runtime)
    return module.run_pipeline(config)


def _input(builder, path, fmt=0):
    return builder._node("DbFileInput", f'<File FileFormat="{fmt}">{escape(path)}</File>', (0, 0))


def _excel_output(builder, path, mode):
    return builder._node(
        "DbFileOutput", f'<File FileFormat="25">{escape(path)}</File>'
        f"<FormatSpecificOptions><OutputOption>{mode}</OutputOption></FormatSpecificOptions>", (0, 0),
    )


def _workbook_branches(builder, *, barrier=None, sources=()):
    builder.next_tool_id = 10
    update = _excel_output(builder, "./report.xlsx|||Sheet2", "OverwriteSheet")
    builder.next_tool_id = 20
    replace = _excel_output(builder, "report.xlsx|||Sheet1", "OverwriteFile")
    if barrier is None:
        builder.connect(sources[0], update)
        builder.connect(sources[1], replace)
    else:
        builder.connect(barrier, update, source_anchor="Output")
        builder.connect(barrier, replace, source_anchor="Output2")
    return str(update), str(replace)


@pytest.mark.parametrize("optimization_level", [0, 2])
def test_replace_workbook_precedes_sheet_update_in_runtime_and_package(tmp_path, monkeypatch, optimization_level):
    builder = WorkflowBuilder()
    sources = [builder.add_text_input(["value"], [[value]]) for value in [2, 1]]
    update, replace = _workbook_branches(builder, sources=sources)
    workflow = _workflow(builder, tmp_path)

    result = run_workflow_graph(workflow, WorkflowContext())
    assert result.execution_order.index(replace) < result.execution_order.index(update)
    package, spec = _compile(workflow, tmp_path, level=optimization_level)
    compiled_dir = tmp_path / "compiled"
    result = _run(package, monkeypatch, compiled_dir)
    assert list(result["outputs"]) == [spec.output_key_by_node[node] for node in (replace, update)]
    for output_dir in (tmp_path, compiled_dir):
        sheets = pd.read_excel(output_dir / "report.xlsx", sheet_name=None)
        assert {name: frame["value"].tolist() for name, frame in sheets.items()} == {"Sheet1": [1], "Sheet2": [2]}


def _delay_workflow(tmp_path, seconds):
    builder = WorkflowBuilder()
    delayed_source = builder.add_text_input(["value"], [["delayed"]])
    immediate_source = builder.add_text_input(["value"], [["Immediate"]])
    # Give both branches the same depth so the delayed branch would otherwise write first.
    immediate_step = builder.add_formula([("value", "V_WString", "20", "LowerCase([value])")])
    builder.connect(immediate_source, immediate_step)
    if seconds is not None:
        delay = builder._node(
            "RunCommand", f"<ProgramName>cmd</ProgramName><Arguments>/c timeout /t {seconds} /nobreak</Arguments>",
            (0, 0),
        )
        builder.connect(delayed_source, delay)
        delayed_source = delay
    builder.next_tool_id = 10
    delayed_write = builder.add_csv_output("report.csv")
    builder.next_tool_id = 20
    immediate_write = builder.add_csv_output("report.csv")
    builder.connect(delayed_source, delayed_write)
    builder.connect(immediate_step, immediate_write)
    return _workflow(builder, tmp_path), str(immediate_write), str(delayed_write)


@pytest.mark.parametrize("seconds", [0, 40])
def test_runcommand_delay_establishes_order_when_sleep_is_skipped(tmp_path, monkeypatch, seconds):
    workflow, immediate, delayed = _delay_workflow(tmp_path, seconds)
    assert (immediate, delayed) in scheduling_dependencies(workflow.nodes, workflow.edges)
    package, spec = _compile(workflow, tmp_path)

    waits = []
    monkeypatch.setattr(time, "sleep", waits.append)
    result = _run(package, monkeypatch, tmp_path / "compiled", skip_delay_commands=True)
    assert waits == []
    assert list(result["outputs"]) == [spec.output_key_by_node[node] for node in (immediate, delayed)]
    assert pd.read_csv(tmp_path / "compiled/report.csv")["value"].tolist() == ["delayed"]


@pytest.mark.parametrize("excel", [False, True])
def test_unconnected_reader_uses_generated_output_path(tmp_path, monkeypatch, excel):
    builder = WorkflowBuilder()
    if excel:
        reader = _input(builder, "report.xlsx|||Sheet2$", fmt=25)
        update, _ = _workbook_branches(builder, sources=[
            builder.add_text_input(["value"], [[22]]), builder.add_text_input(["value"], [[11]]),
        ])
        producer = update
    else:
        reader = _input(builder, "./handoff.csv")
        source = builder.add_text_input(["value"], [[22]])
        writer = builder.add_csv_output("handoff.csv")
        builder.connect(source, writer)
        producer = str(writer)
    sink = builder.add_csv_output("result.csv")
    builder.connect(reader, sink)
    workflow = _workflow(builder, tmp_path)

    package, spec = _compile(workflow, tmp_path)
    entry = spec.inputs[spec.input_key_by_node[str(reader)]]
    assert entry["generated_from_output"] == spec.output_key_by_node[producer]
    if excel:
        assert entry["sheet_name"] == "Sheet2"
    input_dir = tmp_path / "empty_input"
    input_dir.mkdir()
    _run(package, monkeypatch, tmp_path / "compiled", input_dir=input_dir)
    assert pd.read_csv(tmp_path / "compiled/result.csv")["value"].tolist() == [22]


def test_read_transform_overwrite_preserves_explicit_path(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    reader = _input(builder, "data.csv")
    formula = builder.add_formula([("value", "Int64", "8", "[value] + 1")])
    writer = builder.add_csv_output("data.csv")
    builder.connect(reader, formula)
    builder.connect(formula, writer)
    workflow = _workflow(builder, tmp_path)
    path = tmp_path / "data.csv"
    path.write_text("value\n1\n", encoding="ascii")

    result = run_workflow_graph(workflow, WorkflowContext())
    assert result.execution_order == [str(node) for node in (reader, formula, writer)]
    assert pd.read_csv(path)["value"].tolist() == [2]
    package, spec = _compile(workflow, tmp_path)
    assert "generated_from_output" not in spec.inputs[spec.input_key_by_node[str(reader)]]
    _run(package, monkeypatch, tmp_path / "compiled", input_dir=tmp_path, use_workflow_output_paths=True)
    assert pd.read_csv(path)["value"].tolist() == [3]


def test_explicit_block_until_done_overrides_inference(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["value"], [[1]])
    barrier = builder._node("BlockUntilDone", "", (0, 0))
    builder.connect(source, barrier)
    update, replace = _workbook_branches(builder, barrier=barrier)
    workflow = _workflow(builder, tmp_path)

    pairs = scheduling_dependencies(workflow.nodes, workflow.edges)
    assert (update, replace) in pairs and (replace, update) not in pairs
    result = run_workflow_graph(workflow, WorkflowContext())
    assert result.execution_order.index(update) < result.execution_order.index(replace)
    package, spec = _compile(workflow, tmp_path)
    result = _run(package, monkeypatch, tmp_path / "compiled")
    assert list(result["outputs"]) == [spec.output_key_by_node[node] for node in (update, replace)]
    assert list(pd.read_excel(tmp_path / "compiled/report.xlsx", sheet_name=None)) == ["Sheet1"]


def test_email_draft_reads_each_unconnected_attachment_after_its_writer(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Report"], [["<p>Report</p>"]])
    mail = builder._node("Email", "<From>from@example.com</From><To>to@example.com</To><Subject>Report</Subject>"
                        "<Attachments><Attachment>first.csv</Attachment><Attachment>second.csv</Attachment></Attachments>",
                        (0, 0))
    builder.connect(source, mail)
    files = [builder.add_csv_output(name) for name in ("first.csv", "second.csv")]
    for writer in files:
        builder.connect(source, writer)
    workflow = _workflow(builder, tmp_path)
    pairs = scheduling_dependencies(workflow.nodes, workflow.edges)
    assert {(str(writer), str(mail)) for writer in files} <= pairs
    package, spec = _compile(workflow, tmp_path, delivery_profile="html-draft-v1")
    result = _run(package, monkeypatch, tmp_path / "compiled")
    email_path = result["outputs"][spec.output_key_by_node[str(mail)]]
    message = BytesParser(policy=policy.default).parsebytes(email_path.read_bytes())
    assert [part.get_filename() for part in message.iter_attachments()] == ["first.csv", "second.csv"]


def _node(node_id, tool_type, **config):
    return NodeIR(node_id, node_id, tool_type, tool_type, config)


def _edge(source, target, source_anchor="Output"):
    return EdgeIR(f"{source}-{target}", source, source_anchor, target, "Input")


def test_inferred_edge_on_one_file_cannot_close_cycle_on_another():
    nodes = [_node("1", "DbFileInput", file="a.csv"), _node("2", "DbFileOutput", file="a.csv"),
             _node("3", "DbFileInput", file="b.csv"), _node("4", "DbFileOutput", file="b.csv")]
    edges = [_edge("1", "4"), _edge("3", "2")]
    expected = {("1", "4"), ("3", "2"), ("2", "1")}
    assert scheduling_dependencies(nodes, edges) == expected
    assert scheduling_dependencies(nodes[::-1], edges[::-1]) == expected


def test_inactive_branches_and_dynamic_paths_do_not_add_dependencies():
    nodes = [
        _node("1", "ToolContainer", disabled=True, child_node_ids=["2"]),
        _node("2", "DbFileOutput", file="data.csv"),
        _node("3", "Detour", detour_right=True),
        _node("4", "DbFileOutput", file="data.csv"),
        _node("5", "DbFileInput", file="data.csv"),
        _node("6", "BlobOutput", file_name="data.csv", modify_method="path"),
        _node("7", "DbFileOutput", file="*.csv"),
        _node("8", "DbFileInput", file="*.csv"),
        _node("9", "DbFileOutput", file="%User.target%.csv"),
        _node("10", "DbFileInput", file="%User.target%.csv"),
    ]
    assert scheduling_dependencies(nodes, [_edge("3", "4", "Left")]) == {("3", "4")}


def test_shared_paths_use_windows_normalization_and_classify_static_writers():
    nodes = [
        _node("1", "DbFileOutput", file=r"reports\result.csv", base_dir=r"C:\workflow",
              format_specific_options={"OutputOption": "AppendExisting"}),
        _node("2", "PortfolioComposerRender", output_file=r"c:\WORKFLOW\reports\..\reports\RESULT.csv"),
        _node("3", "BlobOutput", file_name="attachment.bin", modify_method="None"),
        _node("4", "Email", attachments=["attachment.bin", "unrelated.csv"]),
        _node("5", "CReWWaitASecond", seconds=40),
    ]
    assert scheduling_dependencies(nodes, [_edge("5", "2")]) == {("2", "1"), ("3", "4"), ("5", "2")}


def test_delays_are_counted_once_and_use_original_ancestors():
    nodes = [
        _node("1", "CReWWaitASecond", seconds=10),
        _node("2", "Formula"), _node("3", "Formula"),
        _node("4", "DbFileInput", file="data.csv"),
        _node("5", "RunCommand", program_name="sleep", arguments="8"),
        _node("6", "RunCommand", program_name="sleep", arguments="8"),
        _node("7", "DbFileOutput", file="data.csv"),
    ]
    edges = [_edge("1", "2"), _edge("1", "3"), _edge("2", "4"), _edge("3", "4"),
             _edge("5", "6"), _edge("6", "7")]
    inferred = scheduling_dependencies(nodes, edges) - {(edge.source_node_id, edge.target_node_id) for edge in edges}
    assert inferred == {("4", "7")}


@pytest.mark.parametrize(("platform", "seconds", "configured_skip"), [
    ("fabric", 40, None), ("databricks", 40, None), ("fabric", 40, False), ("fabric", None, None),
])
def test_onboarding_defaults_only_recognized_delays(tmp_path, monkeypatch, platform, seconds, configured_skip):
    workflow, _, _ = _delay_workflow(tmp_path, seconds)
    package, _ = _compile(workflow, tmp_path)
    config_path = package / "config.yaml"
    original = json.loads(config_path.read_bytes())
    if configured_skip is not None:
        original["runtime"] = {"skip_delay_commands": configured_skip}
        config_path.write_text(json.dumps(original), encoding="utf-8")
        toml = package / "config.toml"
        with toml.open("a", encoding="utf-8") as stream:
            stream.write(f"\n[runtime]\nskip_delay_commands = {json.dumps(configured_skip)}\n")

    deployment = tmp_path / "deployment"
    mounted = tmp_path / "mounted"
    mount_option = {"files_root" if platform == "fabric" else "volume_root": str(mounted)}
    report = onboard_package(package, deployment, platform=platform, build_wheel=False,
                             input_subdir="inputs", output_subdir="outputs", **mount_option)
    bundle = deployment / report["package"]
    config = json.loads((deployment / report["config"]).read_bytes())
    assert json.loads((bundle / f"config.{platform}.yaml").read_bytes()) == config
    assert json.loads(config_path.read_bytes()) == original
    checklist = (deployment / report["required_inputs_doc"]).read_text(encoding="utf-8")
    if seconds is None:
        assert "runtime" not in config
        assert "skip_delay_commands" not in checklist
        return
    assert config["runtime"]["skip_delay_commands"] is (configured_skip is not False)
    assert f"`config.{platform}.yaml`" in checklist
    assert "`runtime.skip_delay_commands: false`" in checklist
    if platform == "fabric" and configured_skip is None:
        def unexpected_sleep(duration):
            pytest.fail(f"Onboarded Fabric run slept for {duration}s")

        monkeypatch.setattr(time, "sleep", unexpected_sleep)
        monkeypatch.syspath_prepend(str(bundle.parent))
        importlib.import_module(bundle.name).run_pipeline(config)
        assert pd.read_csv(mounted / "outputs/report.csv")["value"].tolist() == ["delayed"]
