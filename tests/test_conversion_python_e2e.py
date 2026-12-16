import json
import runpy
import subprocess
import sys
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.diagnostics import compiler_blocker
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.python_generator import PythonGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder

from test_conversion_audit_e2e import _scan
from test_sink_macro_effects import macro_call, macro_input, node, render


def _python(builder, script):
    return builder._node("JupyterCode", f"<productionModeScript><![CDATA[{script}]]></productionModeScript>", (300, 0))


def _phase_one(workflow, directory):
    path = directory / "phase_one.py"
    path.write_text(PythonGenerator().generate(workflow), encoding="utf-8")
    return runpy.run_path(str(path))["run_workflow"]({"use_workflow_output_paths": True})


def _standalone(workflow, directory, level, command):
    artifact = ModularPackageGenerator().generate(workflow, optimization_level=level)
    artifact.write(directory / "generated")
    command = (
        "import sys\n"
        "sys.path.insert(0, '.')\n" + command
    )
    result = subprocess.run([sys.executable, "-I", "-c", command], cwd=directory,
                            text=True, capture_output=True, check=False, timeout=45)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _effect_workflow(directory, *, nested=False, disabled=False, unsupported=False, csv_sink=True):
    builder = WorkflowBuilder()
    reports = builder.add_text_input(["value"], [[5]])
    terminal = builder.add_formula([("twice", "Int64", "8", "[value] * 2")])
    other = builder.add_formula([("plus", "Int64", "8", "[value] + 1")])
    builder.connect(reports, terminal)
    builder.connect(reports, other)
    if csv_sink:
        builder.connect(terminal, builder.add_csv_output(str(directory / "business.csv")))
    marker = directory / "effect.txt"
    script = rf"""from ayx import Alteryx
from pathlib import Path
frame = Alteryx.read('#1')
with Path({str(marker)!r}).open('a', encoding='utf-8') as stream:
    stream.write(str(frame.iloc[0, 0]) + '\n')
"""
    if unsupported:
        script += "Alteryx.unsupportedApi(frame)\n"

    owner = WorkflowBuilder() if nested else builder
    source = macro_input(owner) if nested else reports
    tool = _python(owner, script)
    owner.connect(source, tool)
    containers = [(node(owner, "ToolContainer", '<Disabled value="True"/>'), [tool])] if disabled else []
    if nested:
        leaf = directory / "Effect.yxmc"
        leaf.write_text(render(owner, "<ModuleType>Macro</ModuleType>", containers), encoding="utf-8")
        wrapper = WorkflowBuilder()
        block = macro_call(wrapper, leaf.name)
        wrapper.connect(macro_input(wrapper), block)
        middle = directory / "Wrapper.yxmc"
        middle.write_text(render(wrapper, "<ModuleType>Macro</ModuleType>"), encoding="utf-8")
        site = macro_call(builder, middle.name)
        builder.connect(reports, site)
        return builder.render(), tool, marker, (str(site), str(block)), (terminal, other)
    return render(builder, containers=containers), tool, marker, (), (terminal, other)


@pytest.mark.parametrize("nested,disabled", [(False, False), (True, False), (False, True), (True, True)])
def test_terminal_python_executes_once_and_scan_stays_offline(tmp_path, nested, disabled):
    xml, _, marker, _, _ = _effect_workflow(tmp_path, nested=nested, disabled=disabled, unsupported=disabled)
    row, _ = _scan(tmp_path, xml)
    assert row["compilation"]["status"] == "compiled", row["blockers"]
    assert not marker.exists()
    workflow = XmlWorkflowParser().parse(tmp_path / "workflow.yxmd")
    _phase_one(workflow, tmp_path)
    assert pd.read_csv(tmp_path / "business.csv").to_dict("records") == [{"value": 5, "twice": 10}]
    if disabled:
        assert not marker.exists()
    else:
        assert marker.read_text(encoding="utf-8") == "5\n"
        marker.unlink()
    (tmp_path / "business.csv").unlink()
    _standalone(workflow, tmp_path, 2, """
from generated.io_utils import load_config
from generated.runner import run_pipeline
run_pipeline(load_config(use_workflow_output_paths=True))
""")
    assert pd.read_csv(tmp_path / "business.csv").to_dict("records") == [{"value": 5, "twice": 10}]
    if disabled:
        assert not marker.exists()
    else:
        assert marker.read_text(encoding="utf-8") == "5\n"


@pytest.mark.parametrize("nested", [False, True])
def test_unlowerable_terminal_python_reports_source_and_call_site(tmp_path, nested):
    xml, tool, marker, call_path, _ = _effect_workflow(tmp_path, nested=nested, unsupported=True)
    row, _ = _scan(tmp_path, xml)
    assert row["compilation"]["status"] == "blocked"
    matching = [item for item in row["blockers"] if item.get("api") == "Alteryx.unsupportedApi"]
    assert any(item["node_id"] == str(tool) and tuple(item.get("macro_call_path") or ()) == call_path for item in matching)
    workflow = XmlWorkflowParser().parse(tmp_path / "workflow.yxmd")
    with pytest.raises(UnsupportedLowering) as failure:
        ModularPackageGenerator().generate(workflow)
    blocker = compiler_blocker(failure.value, "lower", workflow=workflow)
    assert blocker["node_id"] == str(tool)
    assert blocker["api"] == "Alteryx.unsupportedApi"
    assert tuple(blocker.get("macro_call_path", ())) == call_path
    assert not marker.exists()


def test_reusable_python_failure_retains_both_original_call_sites(tmp_path):
    xml, tool, _, (_, middle), _ = _effect_workflow(tmp_path, nested=True, unsupported=True)
    root = ET.fromstring(xml)
    calls = root.find("Nodes")
    original = next(item for item in calls if item.find("EngineSettings").get("Macro") == "Wrapper.yxmc")
    duplicate = ET.fromstring(ET.tostring(original))
    duplicate.set("ToolID", "90")
    calls.append(duplicate)
    links = root.find("Connections")
    edge = next(item for item in links if item.find("Destination").get("ToolID") == original.get("ToolID"))
    duplicate_edge = ET.fromstring(ET.tostring(edge))
    duplicate_edge.find("Destination").set("ToolID", "90")
    links.append(duplicate_edge)
    row, _ = _scan(tmp_path, ET.tostring(root, encoding="unicode"))
    sites = {tuple(item["macro_call_path"]) for item in row["blockers"]
             if item.get("api") == "Alteryx.unsupportedApi" and item.get("node_id") == str(tool)}
    assert sites == {(original.get("ToolID"), middle), ("90", middle)}
    workflow = XmlWorkflowParser().parse(tmp_path / "workflow.yxmd")
    with pytest.raises(UnsupportedLowering) as failure:
        ModularPackageGenerator().generate(workflow)
    assert {tuple(site["macro_call_path"]) for site in failure.value.macro_call_sites} == sites


def test_outside_disabled_container_skips_unlowerable_effect_only_macro(tmp_path):
    xml, _, marker, (caller, _), _ = _effect_workflow(tmp_path, nested=True, unsupported=True)
    root = ET.fromstring(xml)
    nodes = root.find("Nodes")
    macro = nodes.find(f"Node[@ToolID='{caller}']")
    nodes.remove(macro)
    container = ET.fromstring('<Node ToolID="90"><GuiSettings Plugin="AlteryxGuiToolkit.ToolContainer.ToolContainer"/>'
                              '<Properties><Configuration><Disabled value="True"/></Configuration></Properties>'
                              '<ChildNodes/></Node>')
    container.find("ChildNodes").append(macro)
    nodes.append(container)
    row, _ = _scan(tmp_path, ET.tostring(root, encoding="unicode"))
    assert row["compilation"]["status"] == "compiled", row["blockers"]
    workflow = XmlWorkflowParser().parse(tmp_path / "workflow.yxmd")
    _phase_one(workflow, tmp_path)
    assert not marker.exists()
    assert pd.read_csv(tmp_path / "business.csv").to_dict("records") == [{"value": 5, "twice": 10}]


def test_saved_metadata_stub_is_inert_but_connected_unknown_blocks(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["value"], [[5]])
    builder.connect(source, builder.add_csv_output(str(tmp_path / "known.csv")))
    root = ET.fromstring(builder.render())
    for tool in ("90", "91"):
        root.find("Nodes").append(ET.fromstring(
            f'<Node ToolID="{tool}"><GuiSettings/><Properties><Configuration/></Properties><EngineSettings/></Node>'
        ))
    stub_text = ET.tostring(root, encoding="unicode")
    known, _ = _scan(tmp_path, stub_text, name="placeholders.yxmd")
    assert known["compilation"]["status"] == "compiled", known["blockers"]
    assert {issue["node_id"] for issue in known["findings"] if issue["code"] == "saved_metadata_placeholder"} == {"90", "91"}
    ET.SubElement(ET.SubElement(root.find("Connections"), "Connection"), "Origin", ToolID=str(source), Connection="Output")
    ET.SubElement(root.find("Connections")[-1], "Destination", ToolID="91", Connection="Input")
    blocked, _ = _scan(tmp_path, ET.tostring(root, encoding="unicode"), name="connected_unknown.yxmd")
    assert blocked["compilation"]["status"] == "blocked"
    assert any(issue["node_id"] == "91" for issue in blocked["blockers"])
    assert all(issue["node_id"] != "90" for issue in blocked["blockers"])


@pytest.mark.parametrize("nested,disabled", [(False, False), (True, False), (True, True)])
def test_terminal_python_preserves_implicit_transform_results(tmp_path, nested, disabled):
    xml, _, marker, _, (first, second) = _effect_workflow(tmp_path, nested=nested, disabled=disabled, csv_sink=False)
    workflow = XmlWorkflowParser().parse_xml(xml, tmp_path / "terminal.yxmd")
    actual = _standalone(workflow, tmp_path, 2, """
import json
import pandas as pd
from generated.pipeline import transform
out = transform({}, references={'reference_1': pd.read_csv('generated/references/reference_1.csv')})
print(json.dumps({key: value.to_dict('records') for key, value in out.items()}))
""")
    assert json.loads(actual) == {f"{first}:Output": [{"value": 5, "twice": 10}],
                                  f"{second}:Output": [{"value": 5, "plus": 6}]}
    assert (marker.read_text(encoding="utf-8") if marker.exists() else "") == ("" if disabled else "5\n")


def _named_workflow(directory, names, logical, *, extra_read=None):
    builder = WorkflowBuilder()
    inputs = [builder.add_text_input([f"source_{i}"], [[i]]) for i in range(1, len(names) + 1)]
    script = ["from ayx import Alteryx as ax", "import pandas as pd",
              "out = pd.DataFrame({'connections': ['|'.join(ax.getIncomingConnectionNames())],"
              " 'anchors': ['|'.join(ax.getIncomingAnchorNames())]})"]
    for i, name in enumerate(logical):
        script.extend([f"out['value_{i}'] = int(ax.read({name!r}).iloc[0, 0])",
                       f"out['schema_{i}'] = '|'.join(ax.readMetadata({name!r}))"])
    if extra_read:
        script.append(f"ax.read({extra_read!r})")
    script.extend([
        "from ayx import Package",
        "Package.installPackages(['pandas'])",
        "for index, connection in enumerate(sorted(ax.getIncomingConnectionNames())):",
        "    data = ax.read(connection, batch_size=50, debug=False)",
        "    assert ax.readMetadata(connection) == ax.readMetadata(data)",
        "    assert int(data.iloc[0, 0]) == out.loc[0, f'value_{index}']",
        "ax.write(out, outgoing_connection_number=1, debug=False)",
    ])
    tool = _python(builder, "\n".join(script))
    for source in inputs:
        builder.connect(source, tool)
    builder.connect(tool, builder.add_csv_output(str(directory / "ports.csv")))
    root = ET.fromstring(builder.render())
    for edge, name in zip(root.findall("Connections/Connection"), names):
        if name:
            edge.set("name", name)
    return ET.tostring(root, encoding="unicode"), str(tool)


@pytest.mark.parametrize("names,logical", [
    (("#1", "#4", "#3", "#2"), ("#1", "#4", "#3", "#2")),
    (("#2", "#1"), ("#2", "#1")),
    (("", "#1", ""), ("#2", "#1", "#3")),
    (("", ""), ("#1", "#2")),
])
def test_saved_python_connection_order_and_binding_across_execution_paths(tmp_path, names, logical):
    xml, tool = _named_workflow(tmp_path, names, tuple(sorted(logical)))
    row, _ = _scan(tmp_path, xml)
    assert row["compilation"]["status"] == "compiled", row["blockers"]
    workflow = XmlWorkflowParser().parse(tmp_path / "workflow.yxmd")
    assert [edge.target_anchor for edge in workflow.edges if edge.target_node_id == tool] == ["Input"] * len(names)
    expected = {"connections": "|".join(logical), "anchors": "|".join(logical)}
    for i, name in enumerate(sorted(logical)):
        index = logical.index(name) + 1
        expected.update({f"value_{i}": index, f"schema_{i}": f"source_{index}"})
    _phase_one(workflow, tmp_path)
    path = tmp_path / "ports.csv"
    assert pd.read_csv(path).to_dict("records") == [expected]
    path.unlink()
    artifact = ReadablePythonGenerator().generate(workflow)
    script = tmp_path / "readable.py"
    script.write_text(artifact.source, encoding="utf-8")
    runpy.run_path(str(script))["run_workflow"](use_workflow_output_paths=True)
    assert pd.read_csv(path).to_dict("records") == [expected]
    path.unlink()
    for level in (0, 2):
        directory = tmp_path / f"level-{level}"
        directory.mkdir()
        _standalone(workflow, directory, level, """
from generated.io_utils import load_config
from generated.runner import run_pipeline
run_pipeline(load_config(use_workflow_output_paths=True))
""")
        assert pd.read_csv(path).to_dict("records") == [expected]
        path.unlink()


@pytest.mark.parametrize("names,reason", [(("#1", "#1"), "conflicting_input_name"),
                                           (("#2", "#1"), "missing_input_anchor")])
def test_python_connection_diagnostic_names_calls_and_saved_edges(tmp_path, names, reason):
    xml, tool = _named_workflow(tmp_path, names, (), extra_read="#1" if names[0] == names[1] else "#3")
    row, _ = _scan(tmp_path, xml)
    assert row["compilation"]["status"] == "blocked"
    issue = next(item for item in row["blockers"] if item.get("reason_code") == reason
                 and item.get("api") == "Alteryx.read")
    assert issue["node_id"] == tool
    assert issue["script_line"] == 4
    assert [edge["xml_ref"] for edge in issue["edges"]] == [["Connection", 0], ["Connection", 1]]
    assert [edge["connection_name"] for edge in issue["edges"]] == list(names)
