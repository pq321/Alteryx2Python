"""Contracts for the delivered package, exercised without Designer or live services."""

import ast
import hashlib
import importlib
import json
import re
import subprocess
import sys
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.generator.native_reshape import column_selection
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.generator.source_linker import SourceLinker
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.tools.transpose import transpose_fields
from alteryx2python.workflow_generator import WorkflowBuilder


def _workflow(builder, tmp_path, offset=0):
    tree = ET.fromstring(builder.render())
    for element in tree.iter():
        if "ToolID" in element.attrib:
            element.set("ToolID", str(int(element.get("ToolID")) + offset))
    return XmlWorkflowParser().parse_xml(ET.tostring(tree, encoding="unicode"), tmp_path / "trades.yxmd")


def _load(artifact, tmp_path, monkeypatch, name):
    artifact.write(tmp_path / name)
    monkeypatch.syspath_prepend(str(tmp_path))
    return importlib.import_module(name)


def _branches(count=2):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Desk", "Qty"], [["B", 3], ["A", 4]])
    for index in range(count):
        stage = builder.add_sort([("Desk", "Ascending")])
        builder.connect(source, stage)
        builder.connect(stage, builder.add_csv_output(f"desk report {index + 1}.csv"))
    return builder


def test_shared_function_has_separate_calls_audit_and_exact_source_links(tmp_path, monkeypatch):
    builder = _branches()
    compiler = ModularPackageGenerator()
    workflow = _workflow(builder, tmp_path, 300)
    artifact = compiler.generate(workflow)
    renumbered = compiler.generate(_workflow(builder, tmp_path, 700))
    for name, text in artifact.files.items():
        if name.endswith(".py") or name in {"config.toml", "README.md"}:
            assert text == renumbered.files[name], name
            assert not re.search(r"\b(?:input|output|reference)_\d+\b|(?:Sort|TextInput|DbFileOutput) #\d+", text)
    assert "config.yaml" not in artifact.files
    assert "_prompt_interactive" not in artifact.files["cli.py"]
    assert "def run_pipeline" not in artifact.source
    assert "adapters/_mounted.py" not in artifact.files
    assert "from .adapters.fabric" not in artifact.files["runner.py"]
    assert "def sort_by_" in artifact.files["transforms.py"]
    assert artifact.files["transforms.py"].count("def sort_by_") == 1
    report = json.loads(artifact.files["reports/maintainability.json"])
    assert report["shared_calls"] == 1 and report["stage_calls"] == 2
    assert report["python_lines"] == sum(len(v.splitlines()) for k, v in artifact.files.items() if k.endswith(".py"))
    assert report["business_lines"] + report["support_lines"] == report["python_lines"]
    assert sum(report["source_coverage"].values()) == len(workflow.nodes)
    assert "flowchart TD" in artifact.files["README.md"]
    assert "pandas" in artifact.files["requirements.txt"].splitlines()
    assert set(artifact.manifest["file_sha256"]) == set(artifact.files)
    for name, digest in artifact.manifest["file_sha256"].items():
        assert digest == hashlib.sha256(artifact.files[name].encode()).hexdigest()
    assert {entry["node_id"] for entry in artifact.manifest["nodes"]} == {n.node_id for n in workflow.nodes}
    stages = [entry for entry in artifact.manifest["nodes"] if entry["tool_type"] == "Sort"]
    assert len({entry["call_line"] for entry in stages}) == 2
    assert len({entry["function"] for entry in stages}) == 1
    for entry in stages:
        line = artifact.files[entry["file"]].splitlines()[entry["line"] - 1]
        assert line.startswith("def " + entry["function"] + "(")
        assert entry["stage"] in artifact.source.splitlines()[entry["call_line"] - 1]
        assert f"pipeline.py#L{entry['call_line']}" in artifact.files["README.md"]

    package = _load(artifact, tmp_path, monkeypatch, "two_reports")
    data = pd.DataFrame({"Desk": ["Z", "A"], "Qty": [11, 15]})
    frames = package.transform({}, references={"lookup_desk_qty": data})
    assert list(frames) == ["desk_report_1", "desk_report_2"]
    assert [frame["Qty"].tolist() for frame in frames.values()] == [[15, 11], [15, 11]]
    assert frames["desk_report_1"] is not frames["desk_report_2"]
    assert data["Desk"].tolist() == ["Z", "A"]
    io = importlib.import_module("two_reports.io_utils")
    result = package.run_pipeline(io.load_config(output_dir=tmp_path / "out"))
    records = [row for row in result["audit"] if row.get("kind") == "transform"]
    assert [row["step"] for row in records] == [entry["stage"] for entry in stages]
    assert [row["tool"] for row in records] == ["Sort #302", "Sort #304"]
    with pytest.raises(KeyError):
        package.transform({}, references={"reference_301": data})


def test_document_chain_preserves_nested_and_missing_fields_with_new_data(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    documents = ['{"Dictionary":["A","B"],"amount":3}', '{"amount":null}', '{"name":"extra"}']
    source = builder.add_text_input(["Desk", "Payload"], list(enumerate(documents, 1)))
    parse = builder._node("JSONParse", "<JSON_Field>Payload</JSON_Field>", (120, 80))
    formula = builder.add_formula([("Key", "V_WString", "80", "[JSON_Name]")])
    keep = builder.add_filter('[Key] != "ignored"')
    pivot = builder.add_crosstab("Desk", "Key", "JSON_ValueString", "First")
    builder.connect(source, parse)
    builder.connect(parse, formula)
    builder.connect(formula, keep)
    builder.connect(keep, pivot, source_anchor="True")
    workflow = _workflow(builder, tmp_path)
    compiler = ModularPackageGenerator()
    business, trace = (compiler.generate(workflow, optimization_level=level) for level in (2, 0))
    operators = [node for node in business.manifest["nodes"] if node.get("stage")]
    assert len(operators) == 4
    assert {node["function"] for node in operators} == {"parse_json_payload"}
    assert sum(op["stage_boundary"] for op in operators) == 1
    assert all(not op["variables"] for op in operators if not op["stage_boundary"])
    steps = json.loads(trace.files["reports/maintainability.json"])["components"]
    assert all(step["inputs"] for step in steps if step["kind"] == "transform")
    assert trace.manifest["code_layout"] == "traceable"
    assert "trace_hook" not in business.source
    assert "trace_hook" in trace.source
    optimized = _load(business, tmp_path, monkeypatch, "parsed_records")
    ungrouped = _load(trace, tmp_path, monkeypatch, "parsed_steps")
    baseline = run_workflow_graph(workflow, WorkflowContext())
    frame = baseline.node_results[str(source)].outputs["Output"]
    key = business.config_spec.reference_key_by_node[str(source)]
    actual = optimized.transform({}, references={key: frame})
    pd.testing.assert_frame_equal(actual, baseline.node_results[str(pivot)].outputs["Output"], check_exact=True)
    for values in [frame.iloc[:0], frame.iloc[[1]], pd.DataFrame({"Desk": [7], "Payload": ['{"value":false}']})]:
        left = optimized.transform({}, references={key: values})
        right = ungrouped.transform({}, references={key: values})
        # Trace mode also exposes the unused False anchor of the filter.
        right = right[trace.manifest["terminal_keys"][str(pivot)]["Output"]]
        pd.testing.assert_frame_equal(left, right, check_exact=True)
        assert left.attrs == right.attrs
    for module in (optimized, ungrouped):
        with pytest.raises(json.JSONDecodeError):
            module.transform({}, references={key: pd.DataFrame({"Desk": [1], "Payload": ["bad"]})})


def test_relocation_names_unicode_collisions_and_invalid_windows_filenames(tmp_path):
    builder = WorkflowBuilder()
    for index in range(2):
        source = builder._node("DbFileInput", f'<File FileFormat="0">feed{index}/trades.csv</File>', (10, 10))
        builder.connect(source, builder.add_csv_output(f"folder{index}/clean.csv"))
    workflow = _workflow(builder, tmp_path)
    compiler = ModularPackageGenerator()
    first = compiler.generate(workflow)
    second = compiler.generate(workflow, input_bindings={"1": "staged/alternate.csv"})
    assert first.config_spec.input_key_by_node == second.config_spec.input_key_by_node
    assert list(first.config_spec.inputs) == ["trades", "trades_2"]
    assert list(first.config_spec.outputs) == ["clean", "clean_2"]
    assert first.source == second.source
    assert "alternate.csv" in second.config_toml
    builder = _branches()
    workflow = _workflow(builder, tmp_path)
    workflow.nodes[0].metadata["annotation"] = {"Name": "CON"}
    workflow.nodes[1].metadata["annotation"] = {"Name": "Node #808"}
    workflow.nodes[2].metadata["annotation"] = {"Name": "每日交易"}
    workflow.nodes[3].metadata["annotation"] = {"Name": "Sort (809)"}
    workflow.nodes[4].metadata["annotation"] = {"Name": "Desk #805"}
    artifact = compiler.generate(workflow)
    assert "references/reference_con.csv" in artifact.files
    assert "每日交易" in artifact.config_spec.outputs
    assert "desk_805" in artifact.config_spec.outputs
    assert "808" not in artifact.source and "809" not in artifact.source
    assert "def sort_by_desk(" in artifact.files["transforms.py"]


@pytest.mark.parametrize("mode", ["dynamic", "reusable"])
def test_single_file_renumbering_keeps_business_source_stable(tmp_path, mode):
    builder = WorkflowBuilder()
    source = builder._node("DbFileInput", '<File FileFormat="0">trades.csv</File>', (10, 10))
    summary = builder.add_summarize([("Desk", "GroupBy", "Desk"), ("Value", "Sum", "Sales")])
    sort = builder.add_sort([("Desk", "Ascending")])
    builder.connect(source, summary)
    builder.connect(summary, sort)
    builder.connect(sort, builder.add_csv_output("sales.csv"))
    first, second = [
        ReadablePythonGenerator().generate(_workflow(builder, tmp_path, offset), parameter_mode=mode)
        for offset in (700, 800)
    ]
    assert first.source == second.source
    assert "SUMMARY_GROUP_KEYS_DESK" in first.source
    assert any(row["node_id"] == str(source + 700) for row in first.manifest["nodes"])
    if mode == "reusable":
        assert "def run_workflow(*, input_trades, output_sales)" in first.source


def test_direct_file_copy_omits_empty_computation_module(tmp_path):
    builder = WorkflowBuilder()
    source = builder._node("DbFileInput", '<File FileFormat="0">trades.csv</File>', (10, 10))
    builder.connect(source, builder.add_csv_output("archive.csv"))
    artifact = ModularPackageGenerator().generate(_workflow(builder, tmp_path))
    assert not artifact.manifest["components"]
    assert "transforms.py" not in artifact.files
    assert "_BindingScope" not in artifact.source
    assert "read_table('inputs', 'trades')" in artifact.source


def test_automatic_question_labels_do_not_collide_with_cli_flags(tmp_path, monkeypatch):
    path = "examples/cli/parameter-app.yxwz"
    tree = ET.parse(path)
    question = next(q for q in tree.iter("Question") if q.findtext("Name") == "factor")
    name = "Numeric Up Down (390)"
    question.find("Name").text = name
    if question.find("Description") is None:
        ET.SubElement(question, "Description")
    question.find("Description").text = "Log level"
    xml = ET.tostring(tree.getroot(), encoding="unicode").replace(">factor<", f">{name}<")
    workflow = XmlWorkflowParser().parse_xml(xml, tmp_path / "quantity.yxwz")
    artifact = ModularPackageGenerator().generate(workflow)
    assert "log_level_2" in artifact.config_spec.parameters
    assert "390" not in artifact.source and "390" not in artifact.config_toml
    package = _load(artifact, tmp_path, monkeypatch, "parameter_collision")
    cli = importlib.import_module(package.__name__ + ".cli")
    runs = []
    monkeypatch.setattr(cli, "run_pipeline", lambda config: runs.append(config) or {"output_dir": ""})
    assert cli.main(["--log-level", "OFF", "--log-level-2", "3"]) == 0
    assert runs[0]["parameters"]["log_level_2"] == 3
    assert runs[0]["logging"]["enabled"] is False
    with pytest.raises(ValueError, match="Unknown --set parameter"):
        cli.main(["--set", "log_level_23=4"])


@pytest.mark.parametrize("unknown", [False, True])
def test_wide_column_selection_keeps_dynamic_columns_and_order(unknown):
    configured = {f"Field{i}": unknown for i in range(180)}
    configured.update({"Key": True, "Changed": not unknown, "*Unknown": unknown})
    columns = ["Future", "Changed", "Field50", "Key", "Field1"]
    frame = pd.DataFrame(columns=columns)
    source = "\n".join(column_selection("frame", configured, keys=["Key"]))
    assert "Field50" not in source and len(source.splitlines()) <= 2
    namespace = {"frame": frame}
    exec(source, namespace)
    assert namespace["fields"] == transpose_fields(
        columns, ["Key"], [{"field": field, "selected": value} for field, value in configured.items()]
    )


@pytest.mark.parametrize("wildcard", [False, True])
def test_wide_select_keeps_order_width_types_and_unknown_columns(tmp_path, monkeypatch, wildcard):
    from alteryx2python.tools.select import project_select

    builder = WorkflowBuilder()
    source = builder._node("DbFileInput", '<File FileFormat="0">trades.csv</File>', (10, 10))
    fields = [f"Metric{index}" for index in range(100)]
    select = builder.add_select(
        [(name, "True") for name in fields] + [("Drop", "False")],
        include_unknown=wildcard, field_types={name: ("V_WString", 4) for name in fields},
    )
    builder.connect(source, select)
    workflow = _workflow(builder, tmp_path)
    config = workflow.nodes[-1].normalized_config
    config["order_changed"] = False
    artifact = ModularPackageGenerator().generate(workflow)
    module = _load(artifact, tmp_path, monkeypatch, f"wide_trades_{wildcard}")
    code = artifact.files["transforms.py"]
    assert len(code.splitlines()) < 50
    assert code.count("'Metric50'") == 1
    if not wildcard:
        assert "for _column in _columns:" in code
    data = pd.DataFrame({name: ["123456", None] for name in ["Future", "Drop", *reversed(fields)]})
    expected = project_select(data, config["select_fields"], order_changed=False)
    result = module.transform({"trades": data})
    pd.testing.assert_frame_equal(result, expected, check_exact=True)
    assert result.attrs == expected.attrs
    assert result["Metric50"].iloc[0] == "1234" and data["Metric50"].iloc[0] == "123456"
    assert ("Future" in result) == wildcard and "Drop" not in result


def test_shared_helpers_require_the_same_closure_and_remove_unused_definitions():
    first, second = SourceLinker(), SourceLinker()
    for linker in first, second:
        linker.definitions.update(
            outer="def outer():\n    return inner()", inner="def inner():\n    return value",
            dead="def dead():\n    return 123", compatible="def compatible():\n    return 4",
        )
        linker._names = {("module", name, "[]"): name for name in linker.definitions}
    first.definitions["value"] = "value = 1"
    second.definitions["value"] = "value = 2"
    second.retain_dependencies({"outer", "compatible"}, shared=first)
    assert set(second.definitions) == {"outer", "inner", "value"}
    assert "from .helpers import compatible" in second.imports
    ast.parse(second.render())


def test_global_set_literals_are_stable_without_reordering_fields():
    linker = SourceLinker()
    linker.bind_globals(
        ast.parse("def values():\n    return FIELDS").body[0],
        {"__name__": "sample", "FIELDS": {"Zulu": {"C", "B", "A"}, "Alpha": [3, 2, 1]}},
    )
    assert linker.definitions["_sample_FIELDS"] == "_sample_FIELDS = {'Zulu': {'A', 'B', 'C'}, 'Alpha': [3, 2, 1]}"


def test_control_log_keeps_original_ids_in_data_and_out_of_source(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Signal"], [[1]])
    control = builder._node("ControlContainer", '<Disabled value="False"/>', (10, 10))
    builder.connect(source, control, target_anchor="Control")
    builder.connect(control, builder.add_csv_output("log.csv"), source_anchor="Log")
    compiler = ModularPackageGenerator()
    before, after = [compiler.generate(_workflow(builder, tmp_path, n)) for n in (3000, 9000)]
    for path, text in before.files.items():
        if path.endswith(".py"):
            assert text == after.files[path]
    module = _load(after, tmp_path, monkeypatch, "control_log")
    signal = pd.DataFrame({"Signal": [1]})
    events = module.transform({}, references={"lookup_signal": signal})
    assert events["ToolID"].tolist() == [9000 + control] * 2
    assert str(events["ToolID"].dtype) == "int32"
    assert module.transform({}, references={"lookup_signal": signal.iloc[:0]}).empty


def test_generated_package_runs_in_directory_with_spaces_and_dots(tmp_path):
    artifact = ModularPackageGenerator().generate(_workflow(_branches(), tmp_path))
    package = tmp_path / "monthly trades.2026"
    artifact.write(package)
    for filename in (package, package / "cli.py"):
        result = subprocess.run(
            [sys.executable, "-I", str(filename), "--output-dir", str(tmp_path / "out")],
            capture_output=True, text=True, timeout=40,
        )
        assert result.returncode == 0, result.stderr
    assert (tmp_path / "out/desk report 1.csv").read_bytes() == (tmp_path / "out/desk report 2.csv").read_bytes()
