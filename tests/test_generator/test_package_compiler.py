"""Tests for config-decoupled native Python package compilation (Child 2)."""

from __future__ import annotations

import ast
import csv
import importlib
import json
from pathlib import Path
import re
import subprocess
import sys
from xml.etree import ElementTree

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parity.runner import capture_python
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.workflow_generator import WorkflowBuilder


def _read_csv(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


@pytest.mark.parametrize("optimization_level", [0, 2])
def test_formula2_string_and_numeric_boundaries(tmp_path, optimization_level):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["word", "digit"], [["Hello", "5"]])
    nullable = builder.add_formula([("missing", "V_WString", "16", "Null()")])
    builder.connect(source, nullable)
    formula = builder.add_formula([
        ("prefix", "Bool", "1", 'StartsWith([word], "he")'),
        ("case_sensitive", "Bool", "1", 'StartsWith([word], "he", 0)'),
        ("padded", "V_WString", "16", 'PadLeft([digit], 3, "ab")'),
        ("zero", "Double", "8", "ToNumber(Null())"),
        ("invalid_power", "Double", "8", "Pow(-8, 1.0 / 3)"),
        ("invalid_arcsine", "Double", "8", "Asin(2)"),
        ("invalid_arccosine", "Double", "8", "Acos(2)"),
        ("suffix", "V_WString", "16", '[missing] + "x"'),
        ("joined", "V_WString", "16", "[word] + [missing]"),
        ("left", "V_WString", "16", "Left([word], -1)"),
        ("right", "V_WString", "16", "Right([word], 0)"),
        ("letter", "V_WString", "16", "CharFromInt(65.7)"),
        ("remainder", "Int64", "8", "MOD(-7.5, 2.5)"),
        ("styled", "V_WString", "32", "ToString(0.1 + 0.2)"),
        ("predicate", "V_WString", "32", 'ToString([word] = "Hello")'),
        ("nonzero", "Bool", "1", "-2"),
    ])
    builder.connect(nullable, formula)
    builder.connect(formula, builder.add_csv_output("results.csv"))
    path = tmp_path / "formula2.yxmd"
    path.write_text(builder.render(), encoding="utf-8")

    package = tmp_path / "package"
    ir = XmlWorkflowParser().parse(path)
    ModularPackageGenerator().generate(ir, optimization_level=optimization_level).write(package)
    output = tmp_path / "output"
    run = subprocess.run(
        [sys.executable, "-I", str(package), "--output-dir", str(output)],
        capture_output=True, encoding="utf-8",
    )
    assert run.returncode == 0, run.stderr
    fields, row = _read_csv(output / "results.csv")
    actual = dict(zip(fields, row))
    assert actual["prefix"] == "True"
    assert actual["case_sensitive"] == "False"
    assert actual["padded"] == "aa5"
    assert float(actual["zero"]) == 0
    assert actual["invalid_power"] == ""
    assert actual["invalid_arcsine"] == actual["invalid_arccosine"] == ""
    assert actual["suffix"] == "x"
    assert actual["joined"] == "Hello"
    assert actual["left"] == "Hello"
    assert actual["right"] == ""
    assert actual["letter"] == "B"
    assert actual["remainder"] == "-1"
    assert actual["styled"] == "0.3"
    assert actual["predicate"] == "-1"
    assert actual["nonzero"] == "True"


@pytest.mark.parametrize("optimization_level", [0, 2])
def test_generated_unseeded_random_formula_obeys_designer_bounds(tmp_path, optimization_level):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["record"], [[str(i)] for i in range(64)])
    formula = builder.add_formula([
        ("unit", "Double", "8", "Rand()"),
        ("fractional", "Double", "8", "RandInt(2.7)"),
        ("negative", "Double", "8", "RandInt(-5)"),
        ("zero", "Double", "8", "RandInt(0)"),
        ("null", "Double", "8", "RandInt(Null())"),
    ])
    builder.connect(source, formula)
    builder.connect(formula, builder.add_csv_output("results.csv"))
    path = tmp_path / "random.yxmd"
    path.write_text(builder.render(), encoding="utf-8")

    package = tmp_path / "package"
    ir = XmlWorkflowParser().parse(path)
    ModularPackageGenerator().generate(ir, optimization_level=optimization_level).write(package)
    output = tmp_path / "output"
    run = subprocess.run(
        [sys.executable, "-I", str(package), "--output-dir", str(output)],
        capture_output=True, encoding="utf-8",
    )
    assert run.returncode == 0, run.stderr
    values = pd.read_csv(output / "results.csv")
    assert len(values) == 64
    assert values["unit"].between(0, 1).all()
    assert values["unit"].nunique() > 1
    assert values["fractional"].isin(range(4)).all()
    assert values["negative"].isin(range(-5, 1)).all()
    assert values["zero"].eq(0).all()
    assert values["null"].eq(0).all()


@pytest.mark.parametrize("engine", ["classic", "amp"])
def test_package_matches_native_formula_constant_substitution(tmp_path, engine):
    from xml.etree import ElementTree as ET

    fixture = Path(__file__).resolve().parents[1] / "fixtures/native_contracts/frontend_constants_2025_1.json"
    gold = json.loads(fixture.read_text(encoding="utf-8"))
    fields, *rows = gold["input"]
    builder = WorkflowBuilder()
    source = builder.add_text_input(fields, rows)
    formula = builder.add_formula([
        (name, "V_WString", "64", expr) for name, expr in gold["formula_fields"].items()
    ])
    sink = builder._node("DbFileOutput", '<File FileFormat="0">constant.csv</File>', (600, 186))
    builder.connect(source, formula)
    builder.connect(formula, sink)
    root = ET.fromstring(builder.render())
    properties = root.find("Properties")
    ET.SubElement(properties, "RunWithE2", value=str(engine == "amp"))
    constants = ET.SubElement(properties, "Constants")
    for name, value in gold["user_constants"].items():
        declaration = ET.SubElement(constants, "Constant")
        ET.SubElement(declaration, "Namespace").text = "User"
        ET.SubElement(declaration, "Name").text = name
        ET.SubElement(declaration, "Value").text = value
        ET.SubElement(declaration, "IsNumeric", value="False")
    workflow = XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), tmp_path / "constant.yxmd")
    ModularPackageGenerator().generate(workflow).write(tmp_path / "package")

    process = subprocess.run(
        [sys.executable, "-m", "package", "--output-dir", "python"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert process.returncode == 0, process.stderr
    assert _read_csv(tmp_path / "python/constant.csv") == gold["native_outputs"][engine]


def test_ubs_packages_keep_host_metadata_out_of_generated_python():
    root = Path(__file__).resolve().parents[2] / "examples" / "ubs_trading_benchmarks"
    for case in sorted(root.glob("0*")):
        source = next(case.glob("*.yx*"))
        answers = None
        if case.name.startswith("02"):
            answers = {"desk": "ALL", "trade_date": "2026-11-27", "threshold": 2000000}
        elif case.name.startswith("04"):
            answers = {
                "File Browse (10)": str(next(case.glob("ROB*.xlsx"))),
                "Text Box (57)": "ubs-local",
            }
        package = ModularPackageGenerator().generate(
            XmlWorkflowParser().parse(source), answers=answers,
            delivery_profile=None if case.name.startswith("04") else "html-draft-v1",
        )
        assert not package.manifest.get("migration_gaps")
        for path, code in package.files.items():
            if not path.endswith(".py"):
                continue
            assert re.search(r"(?i)(?<!\w)[a-z]:[/\\]|\bbase_dir\b|expected_output_schema|OneDrive", code) is None, path
            assert "positions.index(" not in code, path
            if path in {"pipeline.py", "transforms.py", "helpers.py"}:
                assert not re.search(r"(?m)^import (?:ctypes|os)\b", code), path
                assert "_sort_dictionary_key" not in code, path
        pipeline = package.files["transforms.py"]
        if case.name.startswith("02"):
            assert "def compute_is_wash_suspect(" in pipeline
            assert "def compute_rolling_split_notional(" in pipeline
            assert re.search(r"\.shift\(1(?:,|\))", pipeline)
            assert "multirow_frame" in pipeline
        if case.name.startswith("04"):
            assert "def join_name_to_source_field(" in pipeline
            assert ".str.rjust(3" in pipeline
            assert "regex=True" in pipeline
            assert "for row in out.to_dict('records')" not in pipeline


def test_fuzzy_match_package_specializes_configuration_checks(tmp_path, monkeypatch):
    from alteryx2python.parity.samples import generate_fuzzy_key_samples
@pytest.mark.parametrize("append", [False, True])
def test_optional_date_action_updates_text_input_cell_at_runtime(tmp_path, monkeypatch, append):
    from xml.etree import ElementTree as ET

    builder = WorkflowBuilder()
    if append:
        source = builder.add_text_input(["Dt"], [[""]])
        targets = builder.add_text_input(["Label"], [[" first "], ["second"]])
        formula_input = builder._node("AppendFields", "<CartesianMode>Error</CartesianMode>", (200, 200))
        builder.connect(targets, formula_input, target_anchor="Targets")
        builder.connect(source, formula_input, target_anchor="Source")
    else:
        source = builder.add_text_input(["Dt", "Label"], [["", " first "], ["", "second"]])
        formula_input = source
    formula = builder.add_formula([("Missing", "Bool", "1", "IsNull([Dt])")])
    builder.connect(formula_input, formula)
    root = ET.fromstring(builder.render())
    runtime = root.find("Properties/RuntimeProperties")
    ET.SubElement(runtime, "ModuleType").text = "Wizard"
    runtime.remove(runtime.find("Questions"))
    runtime.remove(runtime.find("Actions"))
    runtime.append(ET.fromstring("""
        <Questions><Question><Type>Date</Type><Name>report_date</Name><Default/>
          <ToolId value="121"/>
        </Question></Questions>
    """))
    runtime.append(ET.fromstring(f"""
        <Actions><NoCondition><True>
          <Action><Type>UpdateValue</Type><Variable>report_date</Variable>
            <ToolId value="122"/><Destination>{source}/Data/r[1]/c[1]</Destination>
          </Action>
        </True></NoCondition></Actions>
    """))
    path = tmp_path / "date_cell.yxwz"
    ET.ElementTree(root).write(path, encoding="utf-8")
    workflow = XmlWorkflowParser().parse(path)

    artifact = ModularPackageGenerator().generate(workflow)
    package_name = "date_cell_append_pkg" if append else "date_cell_pkg"
    artifact.write(tmp_path / package_name)
    monkeypatch.syspath_prepend(str(tmp_path))
    package = importlib.import_module(package_name)
    io_utils = importlib.import_module(f"{package_name}.io_utils")

    for answer in ("", "2026-11-21"):
        context = WorkflowContext({"answers": {"report_date": answer}})
        graph = run_workflow_graph(workflow, context)
        expected = graph.node_results[str(formula)].outputs["Output"]
        config = io_utils.load_config(overrides={"parameters": {"report_date": answer}})
        actual, = package.run_pipeline(config)["frames"].values()
        pd.testing.assert_frame_equal(actual, expected)
        assert actual["Missing"].tolist() == [not answer, not answer if append else True]
        assert actual["Label"].tolist() == [" first ", "second"]
        if answer:
            assert actual["Dt"].iloc[0] == pd.Timestamp(answer)
        else:
            assert actual["Dt"].tolist() == [None, None]

    if append:
        return
    root.find(f".//Node[@ToolID='{source}']/Properties/Configuration/Data/r/c").text = "Date: TOKEN"
    action = runtime.find(".//Action")
    ET.SubElement(action, "Replace", value="True")
    ET.SubElement(action, "ReplaceText").text = "TOKEN"
    partial = XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), path)
    partial_name = "partial_date_cell_pkg"
    ModularPackageGenerator().generate(partial).write(tmp_path / partial_name)
    partial_package = importlib.import_module(partial_name)
    partial_io = importlib.import_module(f"{partial_name}.io_utils")
    config = partial_io.load_config(overrides={"parameters": {"report_date": "2026-11-21"}})
    actual, = partial_package.run_pipeline(config)["frames"].values()
    assert actual["Dt"].iloc[0] == "Date: 2026-11-21"


def test_seven_question_app_compiles_once_and_runs_all_configs_without_recompilation(tmp_path: Path):
    from examples.python_pipeline_comparison.app_reference import run_report
    from examples.python_pipeline_comparison.compare_app import ALTERNATE_TRADES, CONTROL_SPECS, TRADES, build_app

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    app_path = data_dir / "transaction-app.yxwz"
    build_app(app_path)
    (data_dir / "trades.csv").write_text(TRADES, encoding="utf-8")
    (data_dir / "alternate-trades.csv").write_text(ALTERNATE_TRADES, encoding="utf-8")
    (data_dir / "empty-trades.csv").write_text(TRADES.splitlines()[0] + "\n", encoding="utf-8")
    (data_dir / "reports-a").mkdir()
    (data_dir / "reports-b").mkdir()

    workflow = XmlWorkflowParser().parse(app_path)
    artifact = ModularPackageGenerator().generate(workflow)

    pipeline_py = artifact.files["pipeline.py"]
    config_toml = artifact.files["config.toml"]

    # 1. Verify pipeline.py is concise, modular, native Pandas, and free of input injection / Alteryx baggage
    assert "alteryx_schema" not in pipeline_py
    assert "declare_field" not in pipeline_py
    assert "bounded_text" not in pipeline_py
    assert "nullable_integer" not in pipeline_py
    assert "trades.csv" not in pipeline_py
    assert "'APAC'" not in pipeline_py
    assert "'Reviewed'" not in pipeline_py
    assert "to_dict('records')" not in pipeline_py
    bindings = next((node for node in ast.parse(pipeline_py).body
                     if isinstance(node, ast.ClassDef) and node.name == "_BindingScope"), None)
    binding_lines = bindings.end_lineno - bindings.lineno + 1 if bindings else 0
    assert len(pipeline_py.splitlines()) - binding_lines <= 70
    # Simple app has no reusable macros or multi-row reference tables -> adaptive layout omits them
    assert not any(k.startswith(("macros/", "references/")) for k in artifact.files)
    assert "[inputs.input_1]" in config_toml
    assert "[outputs.output_8]" in config_toml
    assert 'region = "APAC"' in config_toml

    pkg_dir = tmp_path / "tx_report_pkg"
    artifact.write(pkg_dir)

    defaults = {item[0]: item[4] for item in CONTROL_SPECS}
    cases = {
        "defaults": defaults,
        "alternate": {
            **defaults,
            "suffix": 'Ops "review"',
            "include_archived": True,
            "region": "EMEA",
            "detail": False,
            "summary": True,
            "report_date": "2026-12-01",
            "report_folder": "reports-b",
            "input_file": "alternate-trades.csv",
        },
        "empty": {
            **defaults,
            "region": "EMEA",
            "input_file": "empty-trades.csv",
        },
    }
    alternate_artifact = ModularPackageGenerator().generate(workflow, answers=cases["alternate"])
    assert {key: value for key, value in artifact.files.items() if key.endswith(".py")} == {
        key: value for key, value in alternate_artifact.files.items() if key.endswith(".py")
    }

    # 2. Run ALL THREE cases against the SINGLE compiled Python package by swapping config JSON only!
    for case_name, ans in cases.items():
        expected_dir = tmp_path / f"expected_{case_name}"
        actual_dir = tmp_path / f"actual_{case_name}"
        full_ans = {
            **ans,
            "input_file": str(data_dir / ans["input_file"]),
            "report_folder": str(data_dir / ans["report_folder"]),
        }
        run_report(full_ans, expected_dir)

        case_cfg = tmp_path / f"{case_name}.json"
        case_cfg.write_text(
            json.dumps({
                "parameters": {
                    **ans,
                    "report_folder": str(data_dir / ans["report_folder"]),
                }
            }),
            encoding="utf-8",
        )

        # Test package directory execution (`python -I <pkg_dir>`) on defaults and direct `cli.py` on others
        cmd = (
            [sys.executable, "-I", str(pkg_dir)]
            if case_name == "defaults"
            else [sys.executable, "-I", str(pkg_dir / "cli.py")]
        )
        proc = subprocess.run(
            [*cmd, "--config", str(case_cfg), "--input-dir", str(data_dir), "--output-dir", str(actual_dir)],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert _read_csv(actual_dir / "report.csv") == _read_csv(expected_dir / "report.csv")


@pytest.mark.parametrize("amp,expected", [(False, ["A", "B"]), (True, ["B", "A"])])
def test_summarize_group_order_follows_workflow_engine(tmp_path, amp, expected):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["key", "amount"], [["B", "3"], ["A", "1"], ["B", "2"]])
    summary = builder.add_summarize([("key", "GroupBy", "key"), ("amount", "Sum", "total")])
    sink = builder.add_csv_output("summary.csv")
    builder.connect(source, summary)
    builder.connect(summary, sink)
    xml = builder.render().replace(
        "</Properties></AlteryxDocument>",
        f'<RunWithE2 value="{amp}" /></Properties></AlteryxDocument>',
    )
    workflow = XmlWorkflowParser().parse_xml(xml, tmp_path / "workflow.yxmd")

    result = run_workflow_graph(workflow, WorkflowContext(), target_node_ids={str(summary)})
    assert result.node_results[str(summary)].outputs["Output"]["key"].tolist() == expected

    ModularPackageGenerator().generate(workflow).write(tmp_path / "package")
    process = subprocess.run(
        [sys.executable, "-m", "package", "--output-dir", "phase2"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert process.returncode == 0, process.stderr
    assert [row[0] for row in _read_csv(tmp_path / "phase2" / "summary.csv")[1:]] == expected


def test_multirow_reference_table_and_user_variable_and_summarize_sort(tmp_path: Path):
    xml = """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput"><Position x="50" y="50"/></GuiSettings>
      <Properties>
        <Configuration>
          <NumRows value="3"/>
          <Fields><Field name="desk"/><Field name="lots"/></Fields>
          <Data>
            <r><c>EMEA</c><c>4</c></r>
            <r><c>APAC</c><c>2</c></r>
            <r><c>APAC</c><c>3</c></r>
          </Data>
        </Configuration>
        <Annotation><Name>desk_trades</Name></Annotation>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxTextInput"/>
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxBasePluginsGui.Formula.Formula"><Position x="160" y="50"/></GuiSettings>
      <Properties><Configuration><FormulaFields>
        <FormulaField expression="[lots] * [%User.unit_fee%]" field="fee" size="8" type="Int64"/>
      </FormulaFields></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxFormula"/>
    </Node>
    <Node ToolID="3">
      <GuiSettings Plugin="AlteryxSpatialPluginsGui.Summarize.Summarize"><Position x="260" y="50"/></GuiSettings>
      <Properties><Configuration><SummarizeFields>
        <SummarizeField field="desk" action="GroupBy" rename="desk"/>
        <SummarizeField field="fee" action="Sum" rename="total_fee"/>
      </SummarizeFields></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxSpatialPluginsEngine.dll" EngineDllEntryPoint="AlteryxSummarize"/>
    </Node>
    <Node ToolID="4">
      <GuiSettings Plugin="AlteryxBasePluginsGui.Sort.Sort"><Position x="360" y="50"/></GuiSettings>
      <Properties><Configuration><SortInfo locale="1033"><Field field="desk" order="Ascending"/></SortInfo></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxSort"/>
    </Node>
    <Node ToolID="5">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"><Position x="460" y="50"/></GuiSettings>
      <Properties><Configuration>
        <File FileFormat="0">fees.csv</File>
        <FormatSpecificOptions><HeaderRow>True</HeaderRow><Delimeter>,</Delimeter><CodePage>65001</CodePage></FormatSpecificOptions>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileOutput"/>
    </Node>
  </Nodes>
  <Connections>
    <Connection><Origin ToolID="1" Connection="Output"/><Destination ToolID="2" Connection="Input"/></Connection>
    <Connection><Origin ToolID="2" Connection="Output"/><Destination ToolID="3" Connection="Input"/></Connection>
    <Connection><Origin ToolID="3" Connection="Output"/><Destination ToolID="4" Connection="Input"/></Connection>
    <Connection><Origin ToolID="4" Connection="Output"/><Destination ToolID="5" Connection="Input"/></Connection>
  </Connections>
  <Properties>
    <Constants>
      <Constant><Namespace>User</Namespace><Name>unit_fee</Name><Value>10</Value><IsNumeric value="True"/></Constant>
    </Constants>
    <RuntimeProperties/>
  </Properties>
</AlteryxDocument>
"""
    wf_path = tmp_path / "fees.yxmd"
    wf_path.write_text(xml, encoding="utf-8")
    workflow = XmlWorkflowParser().parse(wf_path)

    artifact = ModularPackageGenerator().generate(workflow)
    assert "references/desk_trades.csv" in artifact.files
    # Multi-row TextInput is externalized to CSV, NOT hardcoded as DataFrame literal in pipeline.py!
    assert "EMEA" not in artifact.files["pipeline.py"]
    assert "user_unit_fee = 10" in artifact.files["config.toml"]
    # Summarize + Sort grouped into one cohesive stage function
    assert "def summarize_by_desk(" in artifact.files["transforms.py"]

    pkg_dir = tmp_path / "fees_pkg"
    artifact.write(pkg_dir)

    out_default = tmp_path / "out_10"
    out_override = tmp_path / "out_25"
    p1 = subprocess.run(
        [sys.executable, "-I", str(pkg_dir / "cli.py"), "--output-dir", str(out_default)],
        capture_output=True, text=True, check=False,
    )
    assert p1.returncode == 0, p1.stderr
    assert _read_csv(out_default / "fees.csv") == [["desk", "total_fee"], ["APAC", "50"], ["EMEA", "40"]]

    # Override User.unit_fee via --set without touching Python code!
    p2 = subprocess.run(
        [sys.executable, "-I", str(pkg_dir / "cli.py"), "--set", "user_unit_fee=25", "--output-dir", str(out_override)],
        capture_output=True, text=True, check=False,
    )
    assert p2.returncode == 0, p2.stderr
    assert _read_csv(out_override / "fees.csv") == [["desk", "total_fee"], ["APAC", "125"], ["EMEA", "100"]]


def test_reusable_and_iterative_macros_execute_standalone_and_match_phase1(tmp_path: Path):
    macro = tmp_path / "bump.yxmc"
    macro.write_text(
        """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.MacroInput.MacroInput"><Position x="50" y="50"/></GuiSettings>
      <Properties><Configuration><Name>Input</Name></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxMacroInput"/>
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxBasePluginsGui.Formula.Formula"><Position x="150" y="50"/></GuiSettings>
      <Properties><Configuration><FormulaFields>
        <FormulaField expression="[v] + 5" field="v" size="8" type="Int64"/>
      </FormulaFields></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxFormula"/>
    </Node>
    <Node ToolID="3">
      <GuiSettings Plugin="AlteryxBasePluginsGui.MacroOutput.MacroOutput"><Position x="250" y="50"/></GuiSettings>
      <Properties><Configuration><Name>Output</Name></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxMacroOutput"/>
    </Node>
  </Nodes>
  <Connections>
    <Connection><Origin ToolID="1" Connection="Output"/><Destination ToolID="2" Connection="Input"/></Connection>
    <Connection><Origin ToolID="2" Connection="Output"/><Destination ToolID="3" Connection="Input"/></Connection>
  </Connections>
  <Properties><RuntimeProperties/></Properties>
</AlteryxDocument>
""",
        encoding="utf-8",
    )

    caller = tmp_path / "caller.yxmd"
    caller.write_text(
        f"""<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput"><Position x="50" y="50"/></GuiSettings>
      <Properties><Configuration>
        <NumRows value="2"/><Fields><Field name="v"/></Fields><Data><r><c>1</c></r><r><c>10</c></r></Data>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxTextInput"/>
    </Node>
    <Node ToolID="2">
      <GuiSettings><Position x="150" y="50"/></GuiSettings>
      <Properties><Configuration/></Properties>
      <EngineSettings Macro="{macro.name}"/>
    </Node>
    <Node ToolID="3">
      <GuiSettings><Position x="250" y="50"/></GuiSettings>
      <Properties><Configuration/></Properties>
      <EngineSettings Macro="{macro.name}"/>
    </Node>
    <Node ToolID="4">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"><Position x="350" y="50"/></GuiSettings>
      <Properties><Configuration>
        <File FileFormat="0">bumped.csv</File>
        <FormatSpecificOptions><HeaderRow>True</HeaderRow><Delimeter>,</Delimeter><CodePage>65001</CodePage></FormatSpecificOptions>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileOutput"/>
    </Node>
  </Nodes>
  <Connections>
    <Connection><Origin ToolID="1" Connection="Output"/><Destination ToolID="2" Connection="Input"/></Connection>
    <Connection><Origin ToolID="2" Connection="Output"/><Destination ToolID="3" Connection="Input"/></Connection>
    <Connection><Origin ToolID="3" Connection="Output"/><Destination ToolID="4" Connection="Input"/></Connection>
  </Connections>
  <Properties><RuntimeProperties/></Properties>
</AlteryxDocument>
""",
        encoding="utf-8",
    )
    workflow = XmlWorkflowParser().parse(caller)
    artifact = ModularPackageGenerator().generate(workflow)
    assert "macros/bump.py" in artifact.files
    assert artifact.files["pipeline.py"].count("run_bump(") == 2

    pkg_dir = tmp_path / "macro_pkg"
    out_dir = tmp_path / "macro_out"
    artifact.write(pkg_dir)
    proc = subprocess.run(
        [sys.executable, "-I", str(pkg_dir / "cli.py"), "--output-dir", str(out_dir)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert _read_csv(out_dir / "bumped.csv") == [["v"], ["11"], ["20"]]


def test_generated_filter_chain_evaluates_second_predicate_on_surviving_rows(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder._node("DbFileInput", '<File FileFormat="0">data.csv</File>', (20, 40))
    choose = builder.add_filter('[keep] = "yes"')
    positive = builder.add_filter("[x] > 0")
    sink = builder.add_csv_output("selected.csv")
    builder.connect(source, choose)
    builder.connect(choose, positive, source_anchor="True")
    builder.connect(positive, sink, source_anchor="True")
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "filters.yxmd")
    artifact = ModularPackageGenerator().generate(workflow)
    stages = {entry["node_id"]: entry["function"] for entry in artifact.manifest["nodes"]}
    assert stages[str(choose)] == stages[str(positive)]
    package = tmp_path / "sequential_filter_pkg"
    artifact.write(package)
    monkeypatch.syspath_prepend(str(tmp_path))
    transform = importlib.import_module(package.name).transform
    data = pd.DataFrame({"keep": ["yes", "no"], "x": [2, "not-a-number"]})
    assert transform({f"input_{source}": data}).to_dict("records") == [{"keep": "yes", "x": 2}]


@pytest.mark.parametrize("mode", ["AllSame", "AutoByName", "AutoByPosition"])
def test_generated_batch_uses_declared_output_mode(tmp_path, monkeypatch, mode):
    examples = Path(__file__).resolve().parents[2] / "examples" / "cli"
    macro = examples / "BatchFactor.yxmc"
    (tmp_path / macro.name).write_text(
        macro.read_text(encoding="utf-8").replace("<OutputMode>AllSame</OutputMode>", f"<OutputMode>{mode}</OutputMode>"),
        encoding="utf-8",
    )
    caller = examples / "batch-macro.yxmd"
    workflow = XmlWorkflowParser().parse_xml(caller.read_text(encoding="utf-8"), tmp_path / caller.name)
    artifact = ModularPackageGenerator().generate(workflow)
    package = tmp_path / f"batch_mode_{mode}"
    artifact.write(package)
    monkeypatch.syspath_prepend(str(tmp_path))
    macro_file = next(path for path in (package / "macros").glob("*.py") if path.stem != "__init__")
    module = importlib.import_module(f"{package.name}.macros.{macro_file.stem}")
    run = next(value for name, value in vars(module).items() if name.startswith("run_") and name.endswith("_batch"))

    empty = run(pd.DataFrame({"control": []}), pd.DataFrame({"x": [2]}))
    assert list(empty) == ["x", "y"] and empty.empty

    # Vary the schema returned by different batch invocations.
    batches = iter([{"Output": pd.DataFrame({"left": [1]})}, {"Output": pd.DataFrame({"right": [2]})}])
    monkeypatch.setattr(module, "_run_macro_body", lambda *args: next(batches))
    controls = pd.DataFrame({"control": [1, 2]})
    if mode == "AllSame":
        with pytest.raises(ValueError, match="different field layouts"):
            run(controls, pd.DataFrame())
    else:
        result = run(controls, pd.DataFrame())
        expected = (pd.DataFrame({"left": [1, 2]}) if mode == "AutoByPosition" else
                    pd.DataFrame({"left": [1.0, None], "right": [None, 2.0]}))
        pd.testing.assert_frame_equal(result, expected)


def test_generated_batch_bindings_use_each_control_from_the_same_row(tmp_path, monkeypatch):
    from copy import deepcopy
    from xml.etree import ElementTree as ET

    examples = Path(__file__).resolve().parents[2] / "examples" / "cli"
    macro = ET.parse(examples / "BatchFactor.yxmc")
    runtime = macro.find("Properties/RuntimeProperties")
    questions = runtime.find("Questions/Question/Questions")
    second = deepcopy(questions.find("Question"))
    second.find("Name").text = "offset"
    second.find("Default").text = "0"
    second.find("ToolId").set("value", "6")
    questions.append(second)
    actions = runtime.find("Actions/NoCondition/True")
    update = deepcopy(actions.find("Action"))
    update.find("Variable").text = "offset"
    update.find("ReplaceText").text = "OFFSET"
    actions.append(update)
    macro.find(".//FormulaField").set("expression", "[x] * FACTOR + OFFSET")
    macro.write(tmp_path / "BatchFactor.yxmc", encoding="utf-8")

    caller = ET.parse(examples / "batch-macro.yxmd")
    caller.find(".//Value[@name='ControlParams']").text = "factor=coeff\noffset=increment"
    control = caller.find(".//Node[@ToolID='3']/Properties/Configuration")
    ET.SubElement(control.find("Fields"), "Field", name="increment")
    for row, value in zip(control.findall("Data/r"), ["7", "9"]):
        ET.SubElement(row, "c").text = value
    path = tmp_path / "caller.yxmd"
    caller.write(path, encoding="utf-8")

    workflow = XmlWorkflowParser().parse(path)
    expected = run_workflow_graph(workflow, WorkflowContext()).node_results["2"].outputs["Output"]
    package = tmp_path / "multi_control"
    ModularPackageGenerator().generate(workflow).write(package)
    monkeypatch.syspath_prepend(str(tmp_path))
    module = importlib.import_module("multi_control.macros.batchfactor")
    actual = module.run_batchfactor_batch(
        pd.DataFrame({"coeff": [3, 4], "increment": [7, 9]}),
        pd.DataFrame({"x": [2, 5]}),
        control_fields={"factor": "coeff", "offset": "increment"},
    )
    assert actual["y"].tolist() == expected["y"].tolist() == [13, 22, 17, 29]


def test_declared_truncation_applies_when_the_same_package_receives_new_data(tmp_path: Path, monkeypatch):
    # Workflow with narrow V_WString(3) Select where actual data "ABCDEF" exceeds width 3
    builder = WorkflowBuilder()
    (tmp_path / "raw.csv").write_text("code,region\nABCDEF,APAC\nXYZ,EMEA\n", encoding="utf-8")
    inp = builder._node(
        "DbFileInput",
        '<File FileFormat="0">raw.csv</File><FormatSpecificOptions><HeaderRow>True</HeaderRow><Delimeter>,</Delimeter><CodePage>65001</CodePage></FormatSpecificOptions>',
        (50, 50),
    )
    sel = builder.add_select(
        [("code", "True"), ("region", "True")],
        include_unknown=False,
        field_types={"code": ("V_WString", 3), "region": ("V_WString", 10)},
    )
    flt = builder.add_filter('[region] = "APAC"')
    out = builder.add_csv_output("matched.csv")
    builder.connect(inp, sel)
    builder.connect(sel, flt)
    builder.connect(flt, out, source_anchor="True")

    wf_path = tmp_path / "quirks.yxmd"
    wf_path.write_text(builder.render(), encoding="utf-8")
    workflow = XmlWorkflowParser().parse(wf_path)

    artifact = ModularPackageGenerator().generate(workflow)
    # Fixed selections expose their columns in the generated pandas code.
    assert "df.loc[:," in artifact.files["transforms.py"]
    pkg_dir = tmp_path / "truncation_pkg"
    artifact.write(pkg_dir)

    # The public function runs on in-memory inputs, preserves them, and returns only the last table.
    monkeypatch.syspath_prepend(str(tmp_path))
    transform = importlib.import_module(pkg_dir.name).transform
    for code in ("ABC", "ABCDEF"):
        data = pd.DataFrame({"code": [code], "region": ["APAC"]})
        if code == "ABCDEF":
            with pytest.warns(RuntimeWarning, match="truncated to 3 characters"):
                result = transform({f"input_{inp}": data})
        else:
            result = transform({f"input_{inp}": data})
        assert result.to_dict("records") == [{"code": "ABC", "region": "APAC"}]
        assert data.at[0, "code"] == code
    empty = transform({f"input_{inp}": data.iloc[:0]})
    assert empty.empty and list(empty) == ["code", "region"]

    p2_out = tmp_path / "p2_out"
    proc = subprocess.run(
        [sys.executable, "-I", str(pkg_dir), "--input-dir", str(tmp_path), "--output-dir", str(p2_out)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert _read_csv(p2_out / "matched.csv") == [["code", "region"], ["ABC", "APAC"]]


def test_dynamic_input_files_and_reader_are_runtime_bindings(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    paths = builder.add_text_input(["path"], [["recorded-data.csv"]])
    reader = builder._node("DynamicInput", """
        <InputConfiguration><Configuration><File FileFormat="0">old/schema.csv</File>
        <FormatSpecificOptions><CodePage>65001</CodePage></FormatSpecificOptions></Configuration></InputConfiguration>
        <Mode>ReadList</Mode><ReadList_Field>path</ReadList_Field><ReadList_Type>Path</ReadList_Type>
    """, (100, 50))
    sink = builder.add_csv_output("report.csv")
    builder.connect(paths, reader)
    builder.connect(reader, sink)
    xml = builder.render()
    parser = XmlWorkflowParser()

    def compile_xml(source):
        return ModularPackageGenerator().generate(parser.parse_xml(source, tmp_path / "dynamic.yxmd"))

    artifact = compile_xml(xml)
    alternate = compile_xml(xml.replace("old/schema.csv", "new/schema.csv").replace("recorded-data.csv", "other.csv"))
    for key, source in artifact.files.items():
        if key.endswith(".py"):
            assert source == alternate.files[key]
            assert "old/schema.csv" not in source and "recorded-data.csv" not in source
    with pytest.raises(UnsupportedLowering, match="replay-only path field"):
        compile_xml(xml.replace("<ReadList_Field>path", "<ReadList_Field>__a2p_path_2"))

    pkg = tmp_path / "dynamic_input_pkg"
    artifact.write(pkg)
    monkeypatch.syspath_prepend(str(tmp_path))
    transform = importlib.import_module(pkg.name).transform
    operation = f"dynamic_input_{reader}"
    references = {artifact.config_spec.reference_key_by_node[str(paths)]: pd.DataFrame({"path": ["in-memory.csv"]})}

    def resolve(frame, field):
        assert frame[field].tolist() == ["in-memory.csv"]
        return pd.DataFrame({"amount": [30]})

    result = transform({}, references=references, operations={operation: resolve})
    assert result.to_dict("records") == [{"amount": 30}]

    (tmp_path / "recorded-data.csv").write_text("amount\n42\n", encoding="utf-8")
    (tmp_path / "fresh-schema.csv").write_text("amount\n", encoding="utf-8")
    config = tmp_path / "run.json"
    config.write_text(json.dumps({"operations": {operation: {"template": "fresh-schema.csv"}}}), encoding="utf-8")
    out = tmp_path / "out"
    proc = subprocess.run(
        [sys.executable, "-I", str(pkg), "--config", str(config), "--output-dir", str(out)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert list(out.iterdir()) == [out / "report.csv"]
    assert _read_csv(out / "report.csv") == [["amount"], ["42"]]


def test_directory_and_file_exists_are_injected_into_transform(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    directory = builder._node("Directory", "<Directory>old-folder</Directory><FileSpec>*.csv</FileSpec>", (10, 20))
    check = builder.add_formula([("exists", "Bool", "1", "FileExists([FullPath])")])
    project = builder.add_select([("FileName", "True"), ("exists", "True")], include_unknown=False)
    sink = builder.add_csv_output("files.csv")
    builder.connect(directory, check)
    builder.connect(check, project)
    builder.connect(project, sink)
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "scan.yxmd")
    artifact = ModularPackageGenerator().generate(workflow)
    assert all("old-folder" not in source for name, source in artifact.files.items() if name.endswith(".py"))
    pkg = tmp_path / "directory_pkg"
    artifact.write(pkg)
    monkeypatch.syspath_prepend(str(tmp_path))
    transform = importlib.import_module(pkg.name).transform
    operation = f"directory_{directory}"
    result = transform({}, operations={
        operation: lambda: pd.DataFrame({"FullPath": ["virtual.csv"], "FileName": ["virtual.csv"]}),
        "file_exists": lambda path: path == "virtual.csv",
    })
    assert result.to_dict("records") == [{"FileName": "virtual.csv", "exists": True}]

    new_dir = tmp_path / "new-folder"
    new_dir.mkdir()
    (new_dir / "actual.csv").touch()
    config = tmp_path / "runtime.json"
    config.write_text(json.dumps({"operations": {operation: {"directory": "new-folder"}}}), encoding="utf-8")
    out = tmp_path / "out"
    proc = subprocess.run(
        [sys.executable, "-I", str(pkg), "--config", str(config), "--output-dir", str(out)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert _read_csv(out / "files.csv")[1][0] == "actual.csv"


def test_workflow_logging_and_email_events_decoupled_into_config(tmp_path: Path):
    xml = """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput"><Position x="50" y="50"/></GuiSettings>
      <Properties><Configuration>
        <NumRows value="1"/><Fields><Field name="msg"/></Fields><Data><r><c>hello</c></r></Data>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxTextInput"/>
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"><Position x="180" y="50"/></GuiSettings>
      <Properties><Configuration>
        <File FileFormat="0">result.csv</File>
        <FormatSpecificOptions><HeaderRow>True</HeaderRow><Delimeter>,</Delimeter><CodePage>65001</CodePage></FormatSpecificOptions>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileOutput"/>
    </Node>
  </Nodes>
  <Connections>
    <Connection><Origin ToolID="1" Connection="Output"/><Destination ToolID="2" Connection="Input"/></Connection>
  </Connections>
  <Properties>
    <Events>
      <Enabled value="True"/>
      <Event>
        <EventType>RunCommand</EventType>
        <When>After</When>
        <Enabled value="True"/>
        <cmd_Program>audit_logger.exe</cmd_Program>
      </Event>
      <Event>
        <EventType>SendEmail</EventType>
        <SendMail value="True"/>
        <When>AfterNoErrors</When>
        <Enabled value="True"/>
        <email_From>bot@example.com</email_From>
        <email_To>ops@example.com</email_To>
        <email_Subject>Done</email_Subject>
        <email_Body>Attached</email_Body>
        <email_Attachments><attachment value="result.csv"/></email_Attachments>
      </Event>
    </Events>
    <RuntimeProperties/>
  </Properties>
</AlteryxDocument>
"""
    wf_path = tmp_path / "with_events.yxmd"
    wf_path.write_text(xml, encoding="utf-8")
    workflow = XmlWorkflowParser().parse(wf_path)
    artifact = ModularPackageGenerator().generate(
        workflow, delivery_profile="html-draft-v1", log_event_ids=("0",)
    )

    # Events live in config.toml and io_utils/cli lifecycle, NOT cluttering pipeline.py!
    assert "[[events.hooks]]" in artifact.files["config.toml"]
    assert "workflow_lifecycle" not in artifact.files["pipeline.py"]
    assert "workflow_lifecycle" in artifact.files["cli.py"]

    pkg_dir = tmp_path / "ev_pkg"
    out_dir = tmp_path / "ev_out"
    log_file = tmp_path / "audit.jsonl"
    artifact.write(pkg_dir)
    proc = subprocess.run(
        [
            sys.executable, "-I", str(pkg_dir / "cli.py"),
            "--output-dir", str(out_dir),
            "--workflow-log", str(log_file),
        ],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert (out_dir / "result.csv").is_file()
    assert (out_dir / "event-1.eml").is_file()
    records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["event_id"] == "0"
    assert records[0]["status"] == "success"


def test_vectorized_string_math_conditional_and_relational_operators(tmp_path: Path):
    """Exercise vectorized functions and conditionals through the generated package."""
    builder = WorkflowBuilder()
    left_in = builder.add_text_input(
        ["id", "raw_name", "score", "tag"],
        [
            ["K1", "  alice smith ", "95", "vip_gold"],
            ["K2", "bob jones", "45", "std_silver"],
            ["K2", "bob jones", "45", "std_silver"],
            ["K3", "", "-10", "trial_bronze"],
        ],
    )
    right_in = builder.add_text_input(
        ["id", "tier_mult"],
        [["K1", "2"], ["K2", "1"]],
    )
    sel_l = builder.add_select(
        [("id", "True"), ("raw_name", "True"), ("score", "True"), ("tag", "True")],
        include_unknown=False,
        field_types={"score": ("Int64", 8), "raw_name": ("V_WString", 64), "tag": ("V_WString", 32)},
    )
    sel_r = builder.add_select(
        [("id", "True"), ("tier_mult", "True")],
        include_unknown=False,
        field_types={"tier_mult": ("Int64", 8)},
    )
    dedup = builder.add_unique("id")
    joined = builder.add_join("id", "id")
    calc = builder.add_formula([
        ("clean_name", "V_WString", "64", "TitleCase(Trim([raw_name]))"),
        ("padded_id", "V_WString", "16", 'PadLeft([id], 4, "0")'),
        ("upper_code", "V_WString", "16", "UpperCase(Left([tag], 3)) + '_' + LowerCase(Right([id], 1))"),
        ("mid_slice", "V_WString", "16", 'Replace(Substring([tag], 0, 4), "_", "-")'),
        ("path_col", "V_WString", "64", 'FileAddPaths([clean_name], "report.csv")'),
        ("fmt_dt", "V_WString", "16", 'DateTimeFormat("2026-03-15", "%Y/%m")'),
        ("abs_score", "Int64", "8", "Ceil([score], 1) * [tier_mult]"),
        ("band", "V_WString", "16", 'IF [score] >= 80 THEN "HIGH" ELSEIF [score] >= 40 THEN "MID" ELSE "LOW" ENDIF'),
        ("has_vip", "Bool", "1", 'Contains([tag], "vip") OR EndsWith([tag], "gold") OR StartsWith([tag], "std") AND !IsEmpty([raw_name]) AND !IsNull([score])'),
    ])
    rgx = builder.add_regex("tag", r"^([a-z]+)_", output_fields=[("tag_prefix", "V_String", 16)])
    ttc = builder.add_text_to_columns("tag", "_")
    rnk = builder.add_rank("abs_score")
    rtot = builder.add_running_total("abs_score")
    rec_id = builder.add_record_id()
    sampled = builder.add_sample("First", "5")
    sink = builder.add_csv_output("enriched.csv")

    builder.connect(left_in, sel_l)
    builder.connect(right_in, sel_r)
    builder.connect(sel_l, dedup)
    builder.connect(dedup, joined, source_anchor="Unique", target_anchor="Left")
    builder.connect(sel_r, joined, target_anchor="Right")
    builder.connect(joined, calc, source_anchor="Join")
    builder.connect(calc, rgx)
    builder.connect(rgx, ttc)
    builder.connect(ttc, rnk)
    builder.connect(rnk, rtot)
    builder.connect(rtot, rec_id)
    builder.connect(rec_id, sampled)
    builder.connect(sampled, sink)

    wf_path = tmp_path / "operators.yxmd"
    root = ElementTree.fromstring(builder.render())
    ElementTree.SubElement(root.find("Properties"), "RunWithE2", value="True")
    ElementTree.ElementTree(root).write(wf_path, encoding="utf-8")
    workflow = XmlWorkflowParser().parse(wf_path)
    artifact = ModularPackageGenerator().generate(workflow)
    pkg_dir = tmp_path / "ops_pkg"
    out_dir = tmp_path / "ops_out"
    artifact.write(pkg_dir)

    proc = subprocess.run(
        [sys.executable, "-I", str(pkg_dir), "--output-dir", str(out_dir)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    rows = _read_csv(out_dir / "enriched.csv")
    assert rows[0][0] == "RecordID"
    assert len(rows) == 3  # header + K1, K2
    records = [dict(zip(rows[0], row)) for row in rows[1:]]
    assert {row["id"]: row["band"] for row in records} == {"K1": "HIGH", "K2": "MID"}


def test_union_reshape_stateful_reporting_and_loop_macros(tmp_path: Path):
    """Exercise Union, GenerateRows, MultiFieldFormula, MultiRowFormula, Message, HTML Report, Excel, and Iterative/Batch Macros."""
    # 1. Union + GenerateRows + MultiFieldFormula + MultiRowFormula + Message + Excel Output
    xml = """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput"><Position x="50" y="50"/></GuiSettings>
      <Properties><Configuration>
        <NumRows value="1"/><Fields><Field name="grp"/><Field name="x"/></Fields>
        <Data><r><c>A</c><c>2</c></r></Data>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxTextInput"/>
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput"><Position x="50" y="130"/></GuiSettings>
      <Properties><Configuration>
        <NumRows value="1"/><Fields><Field name="grp"/><Field name="x"/></Fields>
        <Data><r><c>A</c><c>4</c></r></Data>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxTextInput"/>
    </Node>
    <Node ToolID="3">
      <GuiSettings Plugin="AlteryxBasePluginsGui.Union.Union"><Position x="150" y="90"/></GuiSettings>
      <Properties><Configuration><Mode>ByName</Mode></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxUnion"/>
    </Node>
    <Node ToolID="4">
      <GuiSettings Plugin="AlteryxBasePluginsGui.GenerateRows.GenerateRows"><Position x="250" y="90"/></GuiSettings>
      <Properties><Configuration>
        <UpdateField value="False"/>
        <CreateField_Name>step_n</CreateField_Name>
        <CreateField_Type>Int32</CreateField_Type>
        <CreateField_Size>4</CreateField_Size>
        <Expression_Init>1</Expression_Init>
        <Expression_Cond>[step_n] &lt;= 2</Expression_Cond>
        <Expression_Loop>[step_n] + 1</Expression_Loop>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxGenerateRows"/>
    </Node>
    <Node ToolID="5">
      <GuiSettings Plugin="AlteryxBasePluginsGui.MultiRowFormula.MultiRowFormula"><Position x="350" y="90"/></GuiSettings>
      <Properties><Configuration>
        <UpdateField value="False"/>
        <CreateField_Name>prev_step</CreateField_Name>
        <CreateField_Type>Int32</CreateField_Type>
        <CreateField_Size>4</CreateField_Size>
        <NumRows value="1"/>
        <Expression>[Row-1:step_n] + [step_n]</Expression>
        <GroupByFields><Field field="grp"/></GroupByFields>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxMultiRowFormula"/>
    </Node>
    <Node ToolID="6">
      <GuiSettings Plugin="AlteryxBasePluginsGui.Message.Message"><Position x="450" y="90"/></GuiSettings>
      <Properties><Configuration>
        <When>First</When><Type>Message</Type><MessageExpression>"Processed group " + [grp]</MessageExpression>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxMessage"/>
    </Node>
    <Node ToolID="7">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"><Position x="550" y="90"/></GuiSettings>
      <Properties><Configuration>
        <File FileFormat="25">out.xlsx|||Sheet1</File>
        <FormatSpecificOptions><OutputOption>OverwriteFile</OutputOption></FormatSpecificOptions>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileOutput"/>
    </Node>
  </Nodes>
  <Connections>
    <Connection name="#1"><Origin ToolID="1" Connection="Output"/><Destination ToolID="3" Connection="Input"/></Connection>
    <Connection name="#2"><Origin ToolID="2" Connection="Output"/><Destination ToolID="3" Connection="Input"/></Connection>
    <Connection><Origin ToolID="3" Connection="Output"/><Destination ToolID="4" Connection="Input"/></Connection>
    <Connection><Origin ToolID="4" Connection="Output"/><Destination ToolID="5" Connection="Input"/></Connection>
    <Connection><Origin ToolID="5" Connection="Output"/><Destination ToolID="6" Connection="Input"/></Connection>
    <Connection><Origin ToolID="6" Connection="Output"/><Destination ToolID="7" Connection="Input"/></Connection>
  </Connections>
  <Properties><RuntimeProperties/></Properties>
</AlteryxDocument>
"""
    wf_path = tmp_path / "stateful.yxmd"
    wf_path.write_text(xml, encoding="utf-8")
    workflow = XmlWorkflowParser().parse(wf_path)
    artifact = ModularPackageGenerator().generate(workflow)

    pkg_dir = tmp_path / "stateful_pkg"
    out_dir = tmp_path / "stateful_out"
    artifact.write(pkg_dir)
    proc = subprocess.run(
        [sys.executable, "-I", str(pkg_dir), "--output-dir", str(out_dir)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    df_xlsx = pd.read_excel(out_dir / "out.xlsx")
    assert len(df_xlsx) == 4
    assert list(df_xlsx["prev_step"]) == [1, 3, 3, 3]

    # 2. Iterative Macro standalone execution
    iter_macro = tmp_path / "countdown.yxmc"
    iter_macro.write_text(
        """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.MacroInput.MacroInput"><Position x="50" y="50"/></GuiSettings>
      <Properties><Configuration><Name>IterIn</Name></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxMacroInput"/>
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxBasePluginsGui.Formula.Formula"><Position x="150" y="50"/></GuiSettings>
      <Properties><Configuration><FormulaFields>
        <FormulaField expression="[n] - 1" field="n" size="8" type="Int64"/>
      </FormulaFields></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxFormula"/>
    </Node>
    <Node ToolID="3">
      <GuiSettings Plugin="AlteryxBasePluginsGui.Filter.Filter"><Position x="250" y="50"/></GuiSettings>
      <Properties><Configuration><Mode>Custom</Mode><Expression>[n] &gt; 0</Expression></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxFilter"/>
    </Node>
    <Node ToolID="4">
      <GuiSettings Plugin="AlteryxBasePluginsGui.MacroOutput.MacroOutput"><Position x="350" y="30"/></GuiSettings>
      <Properties><Configuration><Name>LoopOut</Name></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxMacroOutput"/>
    </Node>
    <Node ToolID="5">
      <GuiSettings Plugin="AlteryxBasePluginsGui.MacroOutput.MacroOutput"><Position x="350" y="100"/></GuiSettings>
      <Properties><Configuration><Name>DoneOut</Name></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxMacroOutput"/>
    </Node>
  </Nodes>
  <Connections>
    <Connection><Origin ToolID="1" Connection="Output"/><Destination ToolID="2" Connection="Input"/></Connection>
    <Connection><Origin ToolID="2" Connection="Output"/><Destination ToolID="3" Connection="Input"/></Connection>
    <Connection><Origin ToolID="3" Connection="True"/><Destination ToolID="4" Connection="Input"/></Connection>
    <Connection><Origin ToolID="3" Connection="False"/><Destination ToolID="5" Connection="Input"/></Connection>
  </Connections>
  <Properties><RuntimeProperties>
    <IterativeMacro>
      <Input>IterIn</Input><Output>LoopOut</Output><IterationLimit value="15"/><LimitBehavior>Error</LimitBehavior>
    </IterativeMacro>
  </RuntimeProperties></Properties>
</AlteryxDocument>
""",
        encoding="utf-8",
    )
    iter_caller = tmp_path / "iter_run.yxmd"
    iter_caller.write_text(
        f"""<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput"><Position x="50" y="50"/></GuiSettings>
      <Properties><Configuration>
        <NumRows value="1"/><Fields><Field name="n"/></Fields><Data><r><c>3</c></r></Data>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxTextInput"/>
    </Node>
    <Node ToolID="2">
      <GuiSettings><Position x="150" y="50"/></GuiSettings>
      <Properties><Configuration/></Properties>
      <EngineSettings Macro="{iter_macro.name}"/>
    </Node>
    <Node ToolID="3">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"><Position x="250" y="50"/></GuiSettings>
      <Properties><Configuration>
        <File FileFormat="0">done.csv</File>
        <FormatSpecificOptions><HeaderRow>True</HeaderRow><Delimeter>,</Delimeter><CodePage>65001</CodePage></FormatSpecificOptions>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileOutput"/>
    </Node>
  </Nodes>
  <Connections>
    <Connection><Origin ToolID="1" Connection="Output"/><Destination ToolID="2" Connection="IterIn"/></Connection>
    <Connection><Origin ToolID="2" Connection="DoneOut"/><Destination ToolID="3" Connection="Input"/></Connection>
  </Connections>
  <Properties><RuntimeProperties/></Properties>
</AlteryxDocument>
""",
        encoding="utf-8",
    )
    iter_art = ModularPackageGenerator().generate(XmlWorkflowParser().parse(iter_caller))
    iter_pkg = tmp_path / "iter_pkg"
    iter_out = tmp_path / "iter_out"
    iter_art.write(iter_pkg)
    proc_i = subprocess.run(
        [sys.executable, "-I", str(iter_pkg), "--output-dir", str(iter_out)],
        capture_output=True, text=True, check=False,
    )
    assert proc_i.returncode == 0, proc_i.stderr
    assert _read_csv(iter_out / "done.csv") == [["n"], ["0"]]


def test_transaction_reporting_html_and_email_draft_package(tmp_path: Path, monkeypatch):
    """Compile the full transaction reporting + HTML + Email draft benchmark into a modular package."""
    import shutil

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "examples/python_pipeline_comparison"))
    from examples.python_pipeline_comparison.compare import EXAMPLE, PROFILE, build_workflow, outputs

    wf_path = tmp_path / "transactions.yxmd"
    build_workflow(wf_path)
    shutil.copyfile(EXAMPLE / "transactions.csv", tmp_path / "transactions.csv")

    workflow = XmlWorkflowParser().parse(wf_path)
    artifact = ModularPackageGenerator().generate(workflow, delivery_profile=PROFILE)

    pkg_dir = tmp_path / "tx_pkg"
    out_dir = tmp_path / "tx_out"
    artifact.write(pkg_dir)
    proc = subprocess.run(
        [sys.executable, "-I", str(pkg_dir), "--input-dir", str(tmp_path), "--output-dir", str(out_dir)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    observed = outputs(out_dir)
    assert observed["headers"]["Subject"] == "Posted transaction summary"
    assert len(observed["csv"]) > 1
    assert observed["html"] == observed["email_table"]


def test_crosstab_transpose_datetime_and_vectorized_lowering_edges(tmp_path: Path):
    """Exercise CrossTab, Transpose, DateTime, Tile, and vectorized_lowering scalar/casefold AST edges."""
    from alteryx2python.expressions.ast import (
        BinaryExpression,
        FieldReference,
        FunctionExpression,
        LiteralExpression,
        UnaryExpression,
    )
    from alteryx2python.generator.vectorized_lowering import try_lower_vectorized

    builder = WorkflowBuilder()
    src = builder.add_text_input(
        ["grp", "metric", "val", "dt_str"],
        [
            ["G1", "rev", "10", "2026-01-15"],
            ["G1", "cost", "4", "2026-01-15"],
            ["G2", "rev", "20", "2026-02-10"],
            ["G2", "cost", "8", "2026-02-10"],
        ],
    )
    sel = builder.add_select(
        [("grp", "True"), ("metric", "True"), ("val", "True"), ("dt_str", "True")],
        include_unknown=False,
        field_types={"val": ("Double", 8), "dt_str": ("V_WString", 16)},
    )
    dt = builder.add_datetime("dt_str", "dt_parsed", "yyyy-MM-dd")
    tiled = builder.add_tile("EqualRecords", 2, "val")
    ct = builder.add_crosstab("grp", "metric", "val", method="Sum")
    tp = builder.add_transpose(["grp"], ["rev", "cost"])
    sink = builder.add_csv_output("reshaped.csv")

    builder.connect(src, sel)
    builder.connect(sel, dt)
    builder.connect(dt, tiled)
    builder.connect(tiled, ct)
    builder.connect(ct, tp)
    builder.connect(tp, sink)

    wf_path = tmp_path / "reshape.yxmd"
    wf_path.write_text(builder.render(), encoding="utf-8")
    workflow = XmlWorkflowParser().parse(wf_path)
    artifact = ModularPackageGenerator().generate(workflow)
    pkg_dir = tmp_path / "reshape_pkg"
    out_dir = tmp_path / "reshape_out"
    artifact.write(pkg_dir)

    proc = subprocess.run(
        [sys.executable, "-I", str(pkg_dir), "--output-dir", str(out_dir)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    rows = _read_csv(out_dir / "reshaped.csv")
    assert len(rows) == 5  # header + 2 groups * 2 metrics

    # Direct AST edge coverage on try_lower_vectorized
    assert try_lower_vectorized(FunctionExpression("Null", []), "df").code == "None"
    assert "strftime" in try_lower_vectorized(
        FunctionExpression("DateTimeToday", []), "df", param_names={"__as_of__": "as_of"}
    ).code
    assert ".str.len()" in try_lower_vectorized(
        FunctionExpression("Length", [FieldReference("name")]), "df"
    ).code
    assert "len(" in try_lower_vectorized(
        FunctionExpression("Length", [LiteralExpression("abc")]), "df"
    ).code
    cf_series = try_lower_vectorized(
        BinaryExpression(FieldReference("code"), "=", LiteralExpression("ABC")),
        "df",
        known_column_kinds={"code": "string"},
        casefold_comparisons=True,
    )
    assert "casefold" in cf_series.code
    cf_two_cols = try_lower_vectorized(
        BinaryExpression(FieldReference("a"), "!=", FieldReference("b")),
        "df",
        known_column_kinds={"a": "string", "b": "string"},
        casefold_comparisons=True,
    )
    assert "casefold" in cf_two_cols.code
    special_q = try_lower_vectorized(
        BinaryExpression(
            FieldReference("Question.region"),
            "=",
            FieldReference("User.default_region"),
        ),
        "df",
        param_names={"region": "region"},
        param_meta={"region": {"kind": "DropDown"}},
        static_constants={"User.default_region": "APAC"},
        casefold_comparisons=True,
    )
    assert "casefold" in special_q.code
    neg_expr = try_lower_vectorized(
        UnaryExpression("-", FieldReference("val")), "df", known_column_kinds={"val": "numeric"},
    )
    assert neg_expr.code == "(-df['val'])"
    null_cmp = try_lower_vectorized(BinaryExpression(FieldReference("val"), "!=", LiteralExpression(None)), "df")
    assert null_cmp.code == "df['val'].notna()"
    assert ".lstrip()" in try_lower_vectorized(FunctionExpression("TrimLeft", [FieldReference("val")]), "df").code
    assert ".rstrip()" in try_lower_vectorized(FunctionExpression("TrimRight", [FieldReference("val")]), "df").code
    assert ".abs()" in try_lower_vectorized(FunctionExpression("Abs", [FieldReference("val")]), "df").code
    assert "pd.to_numeric" in try_lower_vectorized(
        FunctionExpression("ToNumber", [FunctionExpression("ToString", [FieldReference("val")])]), "df"
    ).code


def test_step_auditing_logs_text_jsonl_skip_redaction_and_failures(tmp_path: Path):
    """Verify template-driven step auditing across text stderr, JSONL files, secret redaction, OFF mode, and error capture."""
    from examples.python_pipeline_comparison.compare_app import TRADES, build_app

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    app_path = data_dir / "transaction-app.yxwz"
    build_app(app_path)
    (data_dir / "trades.csv").write_text(TRADES, encoding="utf-8")
    (data_dir / "reports-a").mkdir()

    workflow = XmlWorkflowParser().parse(app_path)
    artifact = ModularPackageGenerator().generate(workflow)
    assert "audit_utils.py" in artifact.files
    assert "[logging]" in artifact.files["config.toml"]
    assert "run_stage(" in artifact.files["pipeline.py"]
    assert "audit.run_step(" not in artifact.files["pipeline.py"]
    assert "_STAGE_AUDIT" in artifact.files["audit_utils.py"]

    pkg_dir = tmp_path / "audited_pkg"
    artifact.write(pkg_dir)

    # 1. Default text mode logs every step (INPUT -> STEP -> STEP -> OUTPUT -> DONE) to stderr and writes JSONL to --audit-log
    out_dir = tmp_path / "out_text"
    audit_jsonl = tmp_path / "audit_trail.jsonl"
    override_cfg = tmp_path / "cfg.json"
    override_cfg.write_text(
        json.dumps({
            "parameters": {
                "report_folder": str(data_dir / "reports-a"),
                "api_token": "super-secret-token-123",
            }
        }),
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(pkg_dir),
            "--config",
            str(override_cfg),
            "--input-dir",
            str(data_dir),
            "--output-dir",
            str(out_dir),
            "--audit-log",
            str(audit_jsonl),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert [p.name for p in out_dir.iterdir()] == ["report.csv"]

    assert "START pipeline" in proc.stderr
    assert "[Step 1] INPUT input_1 (DbFileInput #1) | 3 rows x 4 cols" in proc.stderr
    assert "[Step 2] STEP select_trade_id_and_region (Select->Formula->Filter->Select #2,5,6,7)" in proc.stderr
    assert "3x4 -> 1x6 (rows -2" in proc.stderr
    assert "[Step 3] OUTPUT output_8 (DbFileOutput #8) | 1 rows x 6 cols" in proc.stderr
    assert "-> report.csv" in proc.stderr
    assert "DONE pipeline | steps=3 | outputs=1" in proc.stderr
    assert "super-secret-token-123" not in proc.stderr
    assert "***REDACTED***" in proc.stderr
    assert "T001" not in proc.stderr

    records = [json.loads(line) for line in audit_jsonl.read_text(encoding="utf-8").splitlines()]
    assert [r["kind"] for r in records] == ["pipeline_start", "input", "transform", "output", "pipeline_end"]
    assert records[0]["parameters"]["api_token"] == "***REDACTED***"
    assert records[2]["row_delta"] == -2
    assert "display_amount" in records[2]["columns_added"]
    assert "status" in records[2]["columns_removed"]

    # 2. --log-level OFF silences stderr completely while preserving normal execution
    out_off = tmp_path / "out_off"
    proc_off = subprocess.run(
        [
            sys.executable,
            "-I",
            str(pkg_dir),
            "--config",
            str(override_cfg),
            "--input-dir",
            str(data_dir),
            "--output-dir",
            str(out_off),
            "--log-level",
            "OFF",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_off.returncode == 0
    assert proc_off.stderr == ""
    assert _read_csv(out_off / "report.csv") == _read_csv(out_dir / "report.csv")

    # 3. Runtime failure logs FAIL audit record with step & error details before propagating exception
    bad_dir = tmp_path / "empty_in_dir"
    bad_dir.mkdir()
    bad_audit = tmp_path / "failed_audit.jsonl"
    proc_fail = subprocess.run(
        [
            sys.executable,
            "-I",
            str(pkg_dir),
            "--input-dir",
            str(bad_dir),
            "--output-dir",
            str(tmp_path / "out_fail"),
            "--log-format",
            "jsonl",
            "--audit-log",
            str(bad_audit),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_fail.returncode != 0
    fail_records = [json.loads(line) for line in bad_audit.read_text(encoding="utf-8").splitlines()]
    assert fail_records[-1]["kind"] == "pipeline_end"
    assert fail_records[-1]["status"] == "failed"
    assert fail_records[-1]["error_type"] == "FileNotFoundError"






def test_standalone_formula_promotes_decimal_after_append(tmp_path):
    builder = WorkflowBuilder()
    targets = builder.add_text_input(["lots", "price"], [["3", "0.1"], ["2", ""]])
    source = builder.add_text_input(["value"], [["1.25"]])
    decimal = builder.add_formula([("Multiplier", "FixedDecimal", "19.2", "[value]")])
    append = builder._node("AppendFields", "<CartesianMode>Error</CartesianMode>", (320, 200))
    amount = builder.add_formula([("金額", "Double", "8", "[lots] * [price] * [Multiplier]")])
    builder.connect(source, decimal)
    builder.connect(targets, append, target_anchor="Targets")
    builder.connect(decimal, append, target_anchor="Source")
    builder.connect(append, amount)
    builder.connect(amount, builder.add_csv_output("amount.csv"))
    workflow_path = tmp_path / "mixed.yxmd"
    xml = builder.render().replace("<CodePage>28591</CodePage>", "<CodePage>65001</CodePage>")
    workflow_path.write_text(xml, encoding="utf-8")
    workflow = XmlWorkflowParser().parse(workflow_path)
    baseline = run_workflow_graph(workflow, WorkflowContext())
    expected = baseline.node_results[str(amount)].outputs["Output"]["金額"]
    assert expected.iloc[0] == pytest.approx(0.375)
    assert pd.isna(expected.iloc[1])

    package = tmp_path / "package"
    artifact = ModularPackageGenerator().generate(workflow)
    artifact.write(package)
    assert "def compute_金額(" in artifact.files["transforms.py"]
    assert "apply_binary_series" in artifact.files["transforms.py"]
    output = tmp_path / "output"
    run = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(package), "--output-dir", str(output)],
        capture_output=True, encoding="utf-8",
    )
    assert run.returncode == 0, run.stderr
    phase_one = _read_csv(tmp_path / "amount.csv")
    phase_two = _read_csv(output / "amount.csv")
    assert [row[:-1] for row in phase_two] == [row[:-1] for row in phase_one]
    assert phase_two[0][-1] == phase_one[0][-1]
    assert phase_two[1][-1] == format(float(phase_one[1][-1]), ".15g")
    assert phase_two[2][-1] == phase_one[2][-1] == ""


def test_native_package_formula_preserves_null_arithmetic(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["raw"], [["0"], ["2"], [""]])
    formula = builder.add_formula([
        ("denominator", "Double", "8", "[raw]"),
        ("null_sum", "Double", "8", "Null() + 1"),
        ("typed_sum", "Double", "8", "[denominator] + 1"),
        ("zero_division", "Double", "8", "1 / 0"),
        ("ratio", "Double", "8", "1 / [denominator]"),
        ("ratio_missing", "Int32", "4", "IF IsNull(1 / [denominator]) THEN 1 ELSE 0 ENDIF"),
        ("label", "V_WString", "12", '"text" + Null()'),
    ])
    builder.connect(source, formula)
    builder.connect(formula, builder.add_csv_output("results.csv"))
    path = tmp_path / "null_arithmetic.yxmd"
    path.write_text(builder.render(), encoding="utf-8")
    workflow = XmlWorkflowParser().parse(path)
    expected = run_workflow_graph(workflow, WorkflowContext()).node_results[str(formula)].outputs["Output"]
    assert expected["null_sum"].isna().all()
    assert expected["zero_division"].isna().all()
    assert expected["typed_sum"].iloc[:2].tolist() == [1.0, 3.0]
    assert pd.isna(expected["typed_sum"].iloc[2])
    assert expected["ratio"].isna().tolist() == [True, False, True]
    assert expected["ratio"].iloc[1] == 0.5
    assert expected["ratio_missing"].tolist() == [1, 0, 1]
    assert expected["label"].tolist() == ["text"] * 3

    artifact = ModularPackageGenerator().generate(workflow)
    pipeline = artifact.files["transforms.py"]
    assert ".mask(" in pipeline
    assert "to_dict('records')" not in pipeline
    package = tmp_path / "package"
    artifact.write(package)
    output = tmp_path / "output"
    run = subprocess.run(
        [sys.executable, "-I", str(package), "--output-dir", str(output)],
        capture_output=True, encoding="utf-8",
    )
    assert run.returncode == 0, run.stderr
    assert (output / "results.csv").read_bytes() == (tmp_path / "results.csv").read_bytes()


@pytest.mark.parametrize("mode", ["omitted", "Empty", "NULL", "Nearest"])
def test_multirow_numeric_boundaries_match_designer(tmp_path, mode):
    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "native_contracts" / "formula_2025_1.json"
    probe = json.loads(fixture.read_text(encoding="utf-8"))["multirow_formula"]
    expected = [
        float(row[-1]) if row[-1] else None
        for row in probe["native_csv_by_other_rows"][mode]["rows"]
    ]
    builder = WorkflowBuilder()
    source = builder.add_text_input(["raw"], probe["input_rows"])
    typed = builder.add_formula([("value", "Double", "8", "[raw]")])
    moving_sum = builder.add_multi_row_formula(probe["expression"], "sum")
    builder.connect(source, typed)
    builder.connect(typed, moving_sum)
    builder.connect(moving_sum, builder.add_csv_output("results.csv"))
    xml = builder.render()
    other_rows = "" if mode == "omitted" else f"<OtherRows>{mode}</OtherRows>"
    path = tmp_path / "multirow_boundary.yxmd"
    path.write_text(xml.replace("<OtherRows>Empty</OtherRows>", other_rows), encoding="utf-8")
    workflow = XmlWorkflowParser().parse(path)
    output = run_workflow_graph(workflow, WorkflowContext()).node_results[str(moving_sum)].outputs["Output"]
    assert output["sum"].astype(object).where(output["sum"].notna(), None).tolist() == expected

    artifact = ModularPackageGenerator().generate(workflow)
    pipeline = artifact.files["pipeline.py"]
    if mode in {"omitted", "Empty"}:
        assert ".shift(1, fill_value=0)" in artifact.files["transforms.py"]
    package = tmp_path / "package"
    artifact.write(package)
    destination = tmp_path / "output"
    run = subprocess.run(
        [sys.executable, "-I", str(package), "--output-dir", str(destination)],
        capture_output=True, encoding="utf-8",
    )
    assert run.returncode == 0, run.stderr
    assert (destination / "results.csv").read_bytes() == (tmp_path / "results.csv").read_bytes()


def test_multirow_unrecognized_boundary_does_not_lower(tmp_path):
    from alteryx2python.generator.readable import ReadablePythonGenerator
    from alteryx2python.parser.tool_parsers.multirowformula_parser import parse_multirowformula_config

    result = parse_multirowformula_config({"OtherRows": {"text": "PreviousOrZero"}})
    assert result.warnings == [
        "MultiRowFormula unknown OtherRows 'PreviousOrZero'. Expected Empty, NULL, Nearest"
    ]

    builder = WorkflowBuilder()
    source = builder.add_text_input(["value"], [["2"]])
    target = builder.add_multi_row_formula("[Row-1:value] + 1", "sum")
    builder.connect(source, target)
    path = tmp_path / "invalid_other_rows.yxmd"
    path.write_text(
        builder.render().replace("<OtherRows>Empty</OtherRows>", "<OtherRows>PreviousOrZero</OtherRows>"),
        encoding="utf-8",
    )
    workflow = XmlWorkflowParser().parse(path)
    with pytest.raises(ValueError, match="unknown OtherRows"):
        run_workflow_graph(workflow, WorkflowContext())
    for generator in (ReadablePythonGenerator(), ModularPackageGenerator()):
        with pytest.raises(ValueError, match="unknown OtherRows"):
            generator.generate(workflow)
