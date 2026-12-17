from __future__ import annotations

import importlib
import json
import logging
from pathlib import Path
import subprocess
import sys
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import numpy as np
from openpyxl import load_workbook
import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.tools.blobconvert import blobconvert_tool
from alteryx2python.tools.dbfileoutput import _write_bulk_xlsx, write_xlsx
from alteryx2python.workflow_generator import WorkflowBuilder, escape


def _compile(xml, tmp_path):
    workflow = XmlWorkflowParser().parse_xml(xml, tmp_path / "workflow.yxmd")
    return ModularPackageGenerator().generate(workflow)


def _write_package(artifact, tmp_path, monkeypatch, name):
    path = tmp_path / name
    artifact.write(path)
    monkeypatch.syspath_prepend(str(tmp_path))
    return path


@pytest.mark.parametrize("rows", [1, 5000], ids=["openpyxl", "bulk"])
def test_numpy_scalars_survive_multisheet_excel(tmp_path, rows):
    value = np.float64(2124.6499999999996)
    frame = pd.DataFrame([[value, np.int64(42), np.bool_(True)]] * rows,
                         columns=["CHF", "Count", "Checked"], dtype=object)
    assert type(frame.iat[0, 0]) is np.float64
    path = tmp_path / "scalars.xlsx"
    if rows == 1:
        write_xlsx(path, frame, "First", mode="overwrite_sheet")
    else:
        assert _write_bulk_xlsx(path, frame, "First", header=True, native_integer_style=False)
    with ZipFile(path) as archive:
        xml = archive.read("xl/worksheets/sheet1.xml")
    assert b"np.float64" not in xml
    assert b"<v>2124.6499999999996</v>" in xml

    write_xlsx(path, frame.iloc[:1], "Second", mode="overwrite_sheet")
    book = load_workbook(path, read_only=True)
    try:
        assert book.sheetnames == ["First", "Second"]
        for sheet in book:
            values = next(sheet.iter_rows(min_row=2, max_row=2, values_only=True))
            # openpyxl can round previously saved cells when it rewrites the workbook.
            amount = pytest.approx(float(value), rel=0, abs=np.spacing(value)) if sheet.title == "First" else float(value)
            assert values == (amount, 42, True)
            assert tuple(map(type, values)) == (float, int, bool)
    finally:
        book.close()


def test_crew_ensure_fields_reads_only_field_list_values(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Desk"], [["EQ"], ["FX"]])
    ensure = builder._tool_id()
    builder.nodes_xml.append(
        f'<Node ToolID="{ensure}"><Properties><Configuration>'
        '<Value name="Fields">AgeBand</Value><Value name="Field Names">Region</Value>'
        '<Value name="FieldList">Rank</Value><Value name="Text Box (9)">Bucket</Value>'
        '<Value>Flag</Value><Value name="FieldType">Int64</Value>'
        '<Value name="Size">8</Value><Value name="Default">false</Value>'
        '</Configuration></Properties><EngineSettings Macro="CReW_EnsureFields.yxmc"/></Node>'
    )
    builder.connect(source, ensure)
    builder.connect(ensure, builder.add_csv_output("report.csv"))
    artifact = _compile(builder.render(), tmp_path)
    pkg = _write_package(artifact, tmp_path, monkeypatch, "cr3_crew_pkg")
    frame = importlib.import_module(pkg.name).transform(
        {}, references={"lookup_desk": pd.DataFrame({"Desk": ["EQ", "FX"]})}
    )
    assert list(frame) == ["Desk", "AgeBand", "Region", "Rank", "Bucket", "Flag"]
    assert frame.iloc[:, 1:].isna().all().all()


@pytest.mark.parametrize(("page", "encoding", "value"), [
    ("65001", "utf-8", "Zurich é CHF"),
    ("1200", "utf-16-le", "日本語"),
    ("1201", "utf-16-be", "日本語"),
    ("28591", "latin-1", "Zurich é CHF"),
    ("20127", "ascii", "CHF"),
    ("1252", "cp1252", "€"),
])
def test_numeric_blob_code_pages_round_trip(page, encoding, value):
    ctx = WorkflowContext()
    config = {"field": "payload", "mode": "text", "text_code_page": page}
    encoded = blobconvert_tool(
        {"Input": pd.DataFrame({"payload": [value]})}, {**config, "to_blob": True}, ctx
    )["Output"]
    assert encoded.iat[0, 0] == value.encode(encoding)
    decoded = blobconvert_tool({"Input": encoded}, config, ctx)["Output"]
    assert decoded.iat[0, 0] == value


def test_empty_batch_infers_schema_and_publishes_headers(tmp_path, monkeypatch):
    examples = Path(__file__).resolve().parents[1] / "examples/cli"
    (tmp_path / "BatchFactor.yxmc").write_bytes((examples / "BatchFactor.yxmc").read_bytes())
    caller = ET.parse(examples / "batch-macro.yxmd")
    controls = caller.find(".//Node[@ToolID='3']/Properties/Configuration/Data")
    controls.clear()
    builder = WorkflowBuilder()
    builder.add_csv_output("summary.csv")
    sink_node = ET.fromstring(builder.nodes_xml[0])
    sink_node.set("ToolID", "4")
    caller.find("Nodes").append(sink_node)
    edge = ET.SubElement(caller.find("Connections"), "Connection")
    ET.SubElement(edge, "Origin", ToolID="2", Connection="Output")
    ET.SubElement(edge, "Destination", ToolID="4", Connection="Input")
    xml = ET.tostring(caller.getroot(), encoding="unicode")
    workflow = XmlWorkflowParser().parse_xml(xml, tmp_path / "workflow.yxmd")
    pkg = _write_package(ModularPackageGenerator().generate(workflow), tmp_path, monkeypatch, "cr3_batch_pkg")
    macro = importlib.import_module(f"{pkg.name}.macros.batchfactor")

    data = pd.DataFrame({"x": pd.Series([2, 5], dtype="int64")})
    nonempty = macro.run_batchfactor_batch(pd.DataFrame({"coeff": [2]}), data)
    result = macro.run_batchfactor_batch(pd.DataFrame({"coeff": []}), data)
    pd.testing.assert_frame_equal(result, nonempty.iloc[:0])
    pd.testing.assert_frame_equal(
        macro.run_batchfactor_batch(pd.DataFrame(), data), nonempty.iloc[:0]
    )
    pd.testing.assert_frame_equal(data, pd.DataFrame({"x": [2, 5]}, dtype="int64"))

    runtime = run_workflow_graph(
        workflow, WorkflowContext(), target_node_ids={"2"}
    ).node_results["2"].outputs["Output"]
    assert runtime.empty and list(runtime) == ["x", "y"]

    out = tmp_path / "output"
    proc = subprocess.run(
        [sys.executable, "-I", str(pkg / "cli.py"), "--output-dir", str(out)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert (out / "summary.csv").read_text(encoding="latin-1").splitlines() == ["x,y"]


def test_empty_batch_prefers_declared_columns_and_probes_once(tmp_path, monkeypatch):
    examples = Path(__file__).resolve().parents[1] / "examples/cli"
    child = ET.parse(examples / "BatchFactor.yxmc")
    output = child.find(".//Node[@ToolID='3']")
    record = ET.SubElement(ET.SubElement(output.find("Properties"), "MetaInfo", connection="Input"), "RecordInfo")
    ET.SubElement(record, "Field", name="declared", type="Double")
    extra_output = ET.fromstring(ET.tostring(output))
    extra_output.set("ToolID", "6")
    extra_output.find("./Properties/Configuration/Name").text = "Inferred"
    extra_output.find("Properties").remove(extra_output.find("./Properties/MetaInfo"))
    child.find("Nodes").append(extra_output)
    edge = ET.SubElement(child.find("Connections"), "Connection")
    ET.SubElement(edge, "Origin", ToolID="2", Connection="Output")
    ET.SubElement(edge, "Destination", ToolID="6", Connection="Input")
    child.write(tmp_path / "BatchFactor.yxmc", encoding="utf-8")
    artifact = _compile((examples / "batch-macro.yxmd").read_text(encoding="utf-8"), tmp_path)
    pkg = _write_package(artifact, tmp_path, monkeypatch, "cr3_batch_multiple_pkg")
    macro = importlib.import_module(f"{pkg.name}.macros.batchfactor")
    calls = []

    def probe(scope, parameters, frame):
        assert scope.probe
        calls.append((parameters, frame))
        return {"Output": pd.DataFrame({"ignored": [1]}), "Inferred": pd.DataFrame({"read_from_body": [1]})}

    monkeypatch.setattr(macro, "_run_macro_body", probe)
    data = pd.DataFrame({"x": [1]})
    declared, inferred = macro.run_batchfactor_batch(pd.DataFrame(), data)
    assert list(declared) == ["declared"] and declared.empty
    assert list(inferred) == ["read_from_body"] and inferred.empty
    assert len(calls) == 1
    defaults, probe_input = calls[0]
    assert str(defaults["factor"]) == "2"
    assert probe_input is not data
    pd.testing.assert_frame_equal(probe_input, data.iloc[:0])

    def failing_probe(*args):
        raise ValueError("requires at least one row")

    monkeypatch.setattr(macro, "_run_macro_body", failing_probe)
    declared, inferred = macro.run_batchfactor_batch(pd.DataFrame(), data)
    assert list(declared) == ["declared"] and declared.empty
    assert inferred.shape == (0, 0)


def test_cli_validates_set_keys_and_preserves_float_defaults(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["x"], [[1], [2]])
    formula = builder.add_formula([
        ("alert", "Double", "8", "[x] + [%User.min_alert_notional_chf%]"),
        ("today", "Date", "10", "DateTimeToday()"),
    ])
    builder.connect(source, formula)
    builder.connect(formula, builder.add_csv_output("report.csv"))
    root = ET.fromstring(builder.render())
    constants = ET.SubElement(root.find("Properties"), "Constants")
    constants.append(ET.fromstring(
        "<Constant><Namespace>User</Namespace><Name>min_alert_notional_chf</Name>"
        '<Value>0.5</Value><IsNumeric value="True"/></Constant>'
    ))
    artifact = _compile(ET.tostring(root, encoding="unicode"), tmp_path)
    pkg = _write_package(artifact, tmp_path, monkeypatch, "cr3_cli_pkg")
    config = pkg / "config.toml"
    config.write_text(config.read_text(encoding="utf-8").replace("= 0.5", "= 0.0"), encoding="utf-8")
    cli = importlib.import_module(f"{pkg.name}.cli")
    ran = []

    def run(configuration):
        ran.append(configuration["parameters"])
        return {"output_dir": str(tmp_path)}

    monkeypatch.setattr(cli, "run_pipeline", run)
    with pytest.raises(ValueError, match=r"min_alert_notional_chff.*Valid parameters.*Did you mean 'user_min_alert_notional_chf'"):
        cli.main(["--set", "user_min_alert_notional_chff=50000"])
    assert not ran
    assert cli.main(["--set", "user_min_alert_notional_chf=50000", "--as-of", "2026-12-03"]) == 0
    assert type(ran[-1]["user_min_alert_notional_chf"]) is float
    assert ran[-1]["user_min_alert_notional_chf"] == 50000.0
    assert ran[-1]["as_of"] == "2026-12-03"
    assert cli.main(["--set", "as_of=2026-12-04"]) == 0
    assert ran[-1]["as_of"] == "2026-12-04"


def test_custom_stages_and_workflow_telemetry(tmp_path, monkeypatch, capsys):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["x"], [[1], [2]])
    script = 'from ayx import Alteryx\nAlteryx.write_to_debug("cr3 debug marker")\nAlteryx.write(Alteryx.read("#1"), 1)'
    python = builder._node("JupyterCode", f"<productionModeScript>{escape(script)}</productionModeScript>", (0, 0))
    builder.connect(source, python)
    builder.connect(python, builder.add_csv_output("report.csv"))
    pkg = _write_package(_compile(builder.render(), tmp_path), tmp_path, monkeypatch, "cr3_audit_pkg")
    audit_cls = importlib.import_module(f"{pkg.name}.audit_utils").AuditLogger
    loggers = [logging.getLogger(name) for name in ("workflow.python", "workflow.message")]
    logger_state = [(logger.level, logger.propagate, logger.handlers[:]) for logger in loggers]
    audit = audit_cls(level="DEBUG")

    def custom(frame):
        """Compute an extra stage.

        Additional details.
        """
        loggers[1].info("cr3 workflow message")
        return frame

    try:
        frame = pd.DataFrame({"x": [1]})
        assert audit.run_stage(custom, frame) is frame
        audit.skip_stage(custom)
        assert [(record["tool"], record["summary"], record["status"]) for record in audit.records] == [
            ("CustomStage", "Compute an extra stage.", "ok"),
            ("CustomStage", "Compute an extra stage.", "skipped"),
        ]
        assert "cr3 workflow message" in capsys.readouterr().err
    finally:
        audit.close()
    assert [(logger.level, logger.propagate, logger.handlers) for logger in loggers] == logger_state

    log = tmp_path / "audit.jsonl"
    proc = subprocess.run(
        [sys.executable, "-I", str(pkg / "cli.py"), "--log-level", "DEBUG", "--audit-log", str(log)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "cr3 debug marker" in proc.stderr
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert any(record.get("logger") == "workflow.python" and record.get("level") == "DEBUG"
               and record.get("message") == "cr3 debug marker" for record in records)


def test_select_keyword_sort_audit_and_missing_relative_path_hint(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder._node("DbFileInput", '<File FileFormat="0">inputs/trades.csv</File>', (0, 0))
    keys = ["region", "desk", "currency", "client", "trade_date", "trade_id"]
    select = builder.add_select([(name, "True") for name in keys], include_unknown=False)
    sort = builder.add_sort([(name, "Descending" if name == "trade_id" else "Ascending") for name in keys])
    builder.connect(source, select)
    builder.connect(select, sort)
    builder.connect(sort, builder.add_csv_output("report.csv"))
    artifact = _compile(builder.render(), tmp_path)
    assert "key=df.columns.get_loc" in artifact.files["transforms.py"]
    assert "trade_date Asc, trade_id Desc" in artifact.files["transforms.py"]

    pkg = _write_package(artifact, tmp_path, monkeypatch, "cr3_paths_pkg")
    audit = importlib.import_module(f"{pkg.name}.audit_utils")
    assert any("trade_date Asc, trade_id Desc" in summary for _, summary in audit._STAGE_AUDIT.values())
    io = importlib.import_module(f"{pkg.name}.io_utils")
    input_dir = tmp_path / "inputs"
    input_dir.mkdir()
    (input_dir / "trades.csv").write_text(",".join(keys) + "\n", encoding="utf-8")
    config = io.load_config(input_dir=input_dir)
    key = next(iter(config["inputs"]))
    assert io.resolve_input_path(config, config["inputs"][key]) == input_dir / "inputs" / "trades.csv"
    with pytest.raises(FileNotFoundError, match=r"Pass .* as --input-dir.*config\.toml"):
        io.read_input_table(config, key)
    config = io.load_config(input_dir=tmp_path)
    assert list(io.read_input_table(config, key)) == keys
