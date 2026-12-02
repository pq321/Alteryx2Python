"""Business expectations for the Session 2 standalone compiler."""
from __future__ import annotations

import csv
from collections import Counter
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser

FIXTURES = Path(__file__).parent / "fixtures" / "stress_s2"
SCENARIOS = Path(__file__).resolve().parents[1] / "reports" / "stress_s2"


def _read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.reader(handle))


def _records(path):
    header, *rows = _read_csv(path)
    return [dict(zip(header, row, strict=True)) for row in rows]


def _run(source, level, outputs, tmp_path):
    package = tmp_path / "package"
    ModularPackageGenerator().generate(
        XmlWorkflowParser().parse(source), optimization_level=level
    ).write(package)
    run = subprocess.run(
        [sys.executable, "-I", str(package), "--input-dir", str(tmp_path), "--output-dir", str(outputs)],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    assert run.returncode == 0, run.stderr


@pytest.fixture(scope="module")
def scenarios():
    return runpy.run_path(str(SCENARIOS / "build_workflows.py"))


@pytest.mark.parametrize("level", [0, 2])
@pytest.mark.parametrize("amp", [False, True], ids=["classic", "amp"])
@pytest.mark.parametrize("scenario", ["trade", "risk"])
def test_business_workflows_run_at_both_optimizations(scenarios, scenario, level, amp, tmp_path):
    workflow = scenarios[f"{scenario}_workflow"](amp)
    source = tmp_path / f"{scenario}.yxmd"
    workflow.write(source)
    if scenario == "risk":
        shutil.copyfile(SCENARIOS / "allocation_export.csv", tmp_path / "allocation_export.csv")
    output_dir = tmp_path / "output"
    _run(source, level, output_dir, tmp_path)
    assert {path.name for path in output_dir.iterdir()} == set(workflow.outputs)

    golden = json.loads((FIXTURES / f"{scenario}_expectations.json").read_text(encoding="utf-8"))
    for filename, expected in golden.items():
        header, *rows = _read_csv(output_dir / filename)
        if "header" in expected:
            assert header == expected["header"], filename
        projection = [header.index(column) for column in expected["columns"]]
        actual = [[row[index] for index in projection] for row in rows]
        if expected.get("unordered"):
            assert Counter(map(tuple, actual)) == Counter(map(tuple, expected["rows"])), filename
        else:
            assert actual == expected["rows"], filename

    if scenario == "trade":
        assert len(_records(output_dir / "shock_grid.csv")) == 36
        assert _read_csv(output_dir / "shock_grid.csv") == _read_csv(output_dir / "shock_grid_warn.csv")
        assert [row["BreakID"] for row in _records(output_dir / "break_id_string.csv")] == [
            f"{value:06}" for value in range(1001, 1010)
        ]
        assert [row["BreakID"] for row in _records(output_dir / "break_id_int64.csv")] == [
            str(value) for value in range(1001, 1010)
        ]
        joined = _read_csv(output_dir / "matched_fills.csv")[0]
        assert joined[:2] == ["BrokerNotional", "TradeID"]
        assert "Right_MatchKey" not in joined
        rollup_header, *rollup = _read_csv(output_dir / "ledger_empty_partition.csv")
        assert len(rollup) == 5 and rollup_header[-1] == "ApprovedBy" and all(not row[-1] for row in rollup)
    else:
        empty = _records(output_dir / "balance_window_empty.csv")
        nullable = _records(output_dir / "balance_window_null.csv")
        nearest = _records(output_dir / "balance_window_nearest.csv")
        assert [rows[0]["PriorBalance"] for rows in (empty, nullable, nearest)] == ["0", "", "101.125"]
        assert all(rows[2]["PriorBalance"] == "" and rows[1]["NextTradeDate"] == ""
                   for rows in (empty, nullable, nearest))
        assert nearest[8]["NextTradeDate"] == "2025-01-03"
        assert empty[0]["NextTradeDate"] == "2025-01-04"
        assert ',142,""\n' in (output_dir / "balance_window_empty.csv").read_text(encoding="utf-8")
        assert _records(output_dir / "stress_adjusted_copy.csv")[0]["Shock_EndingBalance"] == "107.4453"
        assert _records(output_dir / "stress_adjusted_overwrite.csv")[0]["EndingBalance"] == "107.4453"
        assert any(row["Name"] == "Z\u00fcrich_Desk_EQ_" and row["Value"] == "80"
                   for row in _records(output_dir / "long_risk_sum.csv"))
        if amp:
            top, tied, *_ = _records(output_dir / "regional_exposure_rank.csv")
            assert top["StandardRanking"] == tied["StandardRanking"] == "1"
            assert top["ModifiedCompetitionRanking"] == tied["ModifiedCompetitionRanking"] == "2"
            assert [top["OrdinalRanking"], tied["OrdinalRanking"]] == ["1", "2"]


@pytest.mark.parametrize("level", [0, 2])
def test_join_embedded_select_cast_is_confined_to_join_output(scenarios, level, tmp_path):
    workflow = scenarios["trade_workflow"](False)
    for field in workflow.document.findall(".//SelectConfiguration/Configuration/SelectFields/SelectField"):
        if field.get("rename") == "BrokerNotional":
            field.set("type", "V_String")
            field.set("size", "2")
    source = tmp_path / "cast_join.yxmd"
    workflow.write(source)
    output = tmp_path / "output"
    _run(source, level, output, tmp_path)
    matched = _records(output / "matched_fills.csv")
    broker = _records(output / "broker_breaks.csv")
    assert next(row for row in matched if row["Right_Fill"] == "22")["BrokerNotional"] == "10"
    assert next(row for row in broker if row["Fill"] == "24")["Notional"] == "104"


def test_record_id_parser_reads_size_attribute():
    source = ET.fromstring("""<AlteryxDocument><Nodes><Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.RecordID.RecordID" />
      <Properties><Configuration><FieldType size="12">String</FieldType></Configuration></Properties>
      </Node></Nodes><Connections /></AlteryxDocument>""")
    ir = XmlWorkflowParser().parse_xml(ET.tostring(source), Path("record_id.yxmd"))
    assert ir.nodes[0].config["normalized"]["field_size"] == 12

