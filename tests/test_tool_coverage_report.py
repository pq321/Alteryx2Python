"""Track P4 report contract and representative regressions."""

from codecs import BOM_UTF8
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest

import alteryx2python
from alteryx2python.parser.tool_catalog import CATALOG
from alteryx2python.tools.registry import TOOL_REGISTRY


ROOT = Path(__file__).resolve().parents[1]
GENERATOR = ROOT / "scripts/generate_tool_coverage_csv.py"
REPORT = ROOT / "docs/tool_coverage_report.csv"


@pytest.fixture(scope="module")
def rows():
    with REPORT.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def test_cli_regenerates_the_checked_in_excel_csv():
    assert Path(alteryx2python.__file__).resolve().is_relative_to(ROOT)
    expected = REPORT.read_bytes()
    assert expected.startswith(BOM_UTF8)
    environment = {**os.environ, "PYTHONPATH": ROOT.as_posix(), "PYTHONDONTWRITEBYTECODE": "1"}
    with TemporaryDirectory(prefix="alteryx-tool-coverage-") as directory:
        destination = Path(directory) / REPORT.name
        command = [sys.executable, str(GENERATOR), "--output", str(destination)]
        for _ in range(2):
            result = subprocess.run(
                command, cwd=ROOT, env=environment, capture_output=True, text=True, check=True,
            )
            assert "Overall status" in result.stdout
            assert "Top core_common gaps" in result.stdout
            assert "Top enterprise_common gaps" in result.stdout
            assert destination.read_bytes() == expected


def test_unique_sorted_inventory_covers_every_registration_and_alias(rows):
    fields = (
        "tool_type", "category", "plugin_or_macro", "common_tier", "parser_status",
        "phase1_runtime_status", "phase2_compiler_status", "designer_capture_adapter",
        "native_parity_evidence", "overall_status", "completed_details",
        "missing_or_gap_details", "priority", "has_gap",
    )
    assert tuple(rows[0]) == fields
    by_kind = {row["tool_type"]: row for row in rows}
    assert len(rows) == len(by_kind)
    assert rows == sorted(rows, key=lambda row: (row["category"], row["tool_type"]))
    assert set(TOOL_REGISTRY.list_tool_types()) <= by_kind.keys()
    for entry in CATALOG:
        aliases = by_kind[entry.tool_type]["plugin_or_macro"].split(" | ")
        assert entry.plugin_id in aliases
        if entry.engine_macro:
            assert entry.engine_macro in aliases
    official = json.loads((ROOT / "docs/tools/official_inventory.json").read_text(encoding="utf-8"))
    aliases = {alias for row in rows for alias in row["plugin_or_macro"].split(" | ")}
    assert {entry["plugin_id"] for entry in official["tools"]} <= aliases


@pytest.mark.parametrize(("tool", "implemented", "gap"), [
    ("DbFileInput", "wildcard matches", "local stageable files"),
    ("DbFileOutput", "seeds existing Excel", "MultiFile is rejected"),
    ("Select", "reorders, renames and casts", "Duplicate output names"),
    ("Formula", "expression order", "Expression functions outside"),
    ("Join", "Join, Left and Right", "Physical schema parity"),
    ("Union", "saved manual mapping", "connected input"),
    ("Sort", "configured sort keys", "requires Windows locale collation"),
    ("Summarize", "configured aggregations", "SpatialObjConvexHull"),
    ("BlobInput", "supports chunked output", "empty/None modify_method"),
    ("BlobOutput", "Writes binary rows", "empty/None modify_method"),
    ("DynamicInput", "ReadList file actions", "preflight bindings"),
    ("Directory", "FileSpec and IncludeSubDirs", "filesystem timestamps"),
    ("CrossTab", "Pivots configured headers", "aggregation is unsupported"),
    ("Transpose", "Name/Value rows", "Warn diagnostic"),
    ("RegEx", "Match, Parse, Replace", "streaming failure boundaries"),
    ("MultiRowFormula", "grouped row windows", "OtherRows values outside"),
    ("RunCommand", "allowlisted executables", "case-relative command files"),
    ("PortfolioComposerRender", "one basic XLSX Render", "explicit XLSX isolation"),
])
def test_key_tool_has_layer_specific_completed_and_gap_details(rows, tool, implemented, gap):
    row = next(row for row in rows if row["tool_type"] == tool)
    assert row["parser_status"] == "dedicated"
    assert row["phase2_compiler_status"] == "native_lowered"
    assert row["overall_status"] == "partial_gap"
    assert row["has_gap"] == "True"
    assert row["priority"] in {"P0", "P1"}
    assert implemented in row["completed_details"]
    assert gap in row["missing_or_gap_details"]


def test_capture_and_evidence_statuses_are_independent(rows):
    indexed = {row["tool_type"]: row for row in rows}
    for tool in ("DbFileInput", "DbFileOutput", "BlobInput", "BlobOutput", "DynamicInput",
                 "RunCommand", "PortfolioComposerRender"):
        assert indexed[tool]["designer_capture_adapter"] == "partial_fixed_only"
    assert indexed["Join"]["designer_capture_adapter"] == "supported"
    assert indexed["Join"]["native_parity_evidence"] == "verified"
    assert indexed["Sort"]["native_parity_evidence"] == "fixture_recorded"
    assert indexed["BlobOutput"]["native_parity_evidence"] == "unit_tested_only"
    assert indexed["ToolContainer"]["designer_capture_adapter"] == "gui_noop"
    assert indexed["LockInInput"]["common_tier"] == "in_db_or_cloud"
    assert indexed["LockInInput"]["phase1_runtime_status"] == "partial"
