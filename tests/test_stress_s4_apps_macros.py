"""Regression fixtures for dynamic Apps, nested controls and static portfolio scans."""

import csv
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from alteryx2python.cli import main
from alteryx2python.generator.macro_sources import resolve_macro_path
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


FIXTURES = Path(__file__).with_name("fixtures") / "stress_s4"
ROOT = FIXTURES.parents[2]
APP = "regulatory_app_stress.yxwz"
CONTROL = "nested_macro_control_stress.yxmd"
CLASSIC = "nested_macro_control_stress_classic.yxmd"
GOLDEN = json.loads((FIXTURES / "golden.json").read_text(encoding="utf-8"))


def generate(source, package, level):
    ir = XmlWorkflowParser().parse(source)
    ModularPackageGenerator().generate(ir, optimization_level=level).write(package)


def standalone(package, *args):
    return subprocess.run(
        [sys.executable, str(package / "__main__.py"), *map(str, args)],
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True, text=True, timeout=120,
    )


def csv_files(directory):
    result = {}
    for path in sorted(directory.glob("*.csv")):
        with path.open(newline="", encoding="utf-8-sig") as stream:
            result[path.name] = list(csv.reader(stream))
    return result


@pytest.mark.parametrize("level", [0, 2])
@pytest.mark.parametrize("amp", [False, True], ids=["classic", "amp"])
def test_regulatory_app_switches_answers_without_recompiling(tmp_path, level, amp):
    src = tmp_path / APP
    root = ET.parse(FIXTURES / APP).getroot()
    for xpath in ("Properties/RunWithE2", "Properties/RuntimeProperties/EnableEngine2"):
        root.find(xpath).set("value", str(amp))
    ET.ElementTree(root).write(src, encoding="utf-8")
    package = tmp_path / "generated"
    generate(src, package, level)
    for case in ("default", "alternate", "empty"):
        config = FIXTURES / f"{case}.json"
        parameters = json.loads(config.read_text(encoding="utf-8"))["parameters"]
        for mode in ("config", "set"):
            output = tmp_path / f"{case}_{mode}"
            args = ["--config", config] if mode == "config" else []
            if mode == "set":
                for name, value in parameters.items():
                    value = ",".join(value) if isinstance(value, list) else str(value)
                    args.extend(("--set", f"{name}={value}"))
            result = standalone(package, "--output-dir", output, *args)
            assert result.returncode == 0, result.stderr
            assert csv_files(output) == GOLDEN["app"][case]
    result = standalone(package, "--set", "columns=Trade=True,Trade=False")
    assert result.returncode != 0
    assert "Invalid UpdateSelect field state" in result.stderr


    if level == 0:
        # The Browse comparison hook must receive the selected zero-row frame
        # and omit the disconnected route even when both anchors are requested.
        capture = """
import json
import sys
from generated.io_utils import load_config
from generated.runner import run_pipeline
frames = {}
def trace(node, anchor, frame):
    if node == "4":
        frames[anchor] = len(frame)
cfg = load_config(sys.argv[1], output_dir=sys.argv[2], overrides={"logging": {"enabled": False}})
run_pipeline(cfg, trace_hook=trace)
print(json.dumps(frames))
"""
        traced = subprocess.run(
            [sys.executable, "-c", capture, str(FIXTURES / "empty.json"), str(tmp_path / "trace")],
            cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(ROOT)},
            capture_output=True, text=True, timeout=120,
        )
        assert traced.returncode == 0, traced.stderr
        assert json.loads(traced.stdout) == {"Left": 0}


@pytest.mark.parametrize("level", [0, 2])
@pytest.mark.parametrize("source", [CONTROL, CLASSIC, "generic"])
def test_nested_macros_and_effect_order(tmp_path, level, source):
    installed = ("Cleanse", "SelectRecords", "WeightedAvg", "CountRecords")
    if not all(resolve_macro_path(f"{name}.yxmc", FIXTURES) for name in installed):
        pytest.skip("The official Alteryx RuntimeData macros are required")
    workflow_path = FIXTURES / source
    if source == "generic":
        from scripts.macro_calibration import copy_macro_graph

        # Rename copies of the same installed definitions to exercise graph expansion.
        shutil.copytree(FIXTURES / "_externals", tmp_path / "_externals")
        root = ET.parse(FIXTURES / CONTROL).getroot()
        copies, inventory = {}, []
        names = {f"{name}.yxmc" for name in installed}
        for node in root.iter("Node"):
            settings = node.find("EngineSettings")
            if settings is not None and (macro := settings.get("Macro")) in names:
                if macro == "Cleanse.yxmc":
                    # A text-only field selection with numeric defaults can
                    # yield an empty name in the nested SelectFields payload.
                    config = node.find("Properties/Configuration")
                    for choice in ("Check Box (84)", "Check Box (117)"):
                        config.remove(config.find(f"Value[@name='{choice}']"))
                original = resolve_macro_path(macro, FIXTURES)
                renamed = copy_macro_graph(original, tmp_path / "_externals" / "installed", inventory, copies)
                settings.set("Macro", str(renamed.relative_to(tmp_path)))
        assert names <= {item["source"] for item in inventory}
        workflow_path = tmp_path / CONTROL
        ET.ElementTree(root).write(workflow_path, encoding="utf-8")

    package = tmp_path / "generated"
    generate(workflow_path, package, level)
    output, audit = tmp_path / "outputs", tmp_path / "audit.jsonl"
    result = standalone(package, "--output-dir", output, "--log-format", "jsonl", "--audit-log", audit)
    assert result.returncode == 0, result.stderr
    expected = dict(GOLDEN["control"])
    if source != CLASSIC:
        expected["stage.csv"] = [row[:-1] for row in expected["desk_detail.csv"]]
        expected["reloaded.csv"] = expected["stage.csv"]
    else:
        header, *rows = expected["desk_summary.csv"]
        expected["desk_summary.csv"] = [header, *sorted(rows)]
    actual = csv_files(output)
    # The installed macro and the direct lowering can serialize the same sum at different precision.
    assert actual["weighted.csv"][0] == expected["weighted.csv"][0]
    assert len(actual["weighted.csv"]) == len(expected["weighted.csv"]) == 2
    actual_weighted, = actual.pop("weighted.csv")[1]
    expected_weighted, = expected.pop("weighted.csv")[1]
    assert format(float(actual_weighted), ".15g") == format(float(expected_weighted), ".15g")
    assert actual == expected  # Also rejects inactive.csv and disabled.csv.
    entries = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    steps = {entry["tool"]: entry["step_index"] for entry in entries if "tool" in entry}
    assert steps["DbFileOutput #12"] < steps["DbFileOutput #14"]
    if source != CLASSIC:
        assert steps["DbFileOutput #20"] < steps["DbFileInput #21"]


def test_portfolio_dedup_and_outbound_safety(tmp_path, monkeypatch):
    root = tmp_path / "S4_PRIVATE_PORTFOLIO"
    root.mkdir()
    app = (FIXTURES / APP).read_bytes()
    (root / APP).write_bytes(app)
    inner = io.BytesIO()
    with ZipFile(inner, "w") as archive:
        archive.writestr("desk/" + APP, app)
        archive.writestr("_externals/DeskBatchProcessor.yxmc",
                         (FIXTURES / "_externals/DeskBatchProcessor.yxmc").read_bytes())
        archive.writestr("_externals/S4_PRIVATE_POSITIONS.xlsx", b"S4_PRIVATE_LEDGER_CELL")
        archive.writestr("_externals/S4_PRIVATE_POSITIONS.csv", b"S4_PRIVATE_LEDGER_COLUMN\nS4_PRIVATE_LEDGER_VALUE")
    with ZipFile(root / "package.yxzp", "w") as archive:
        archive.writestr("nested/delivery.zip", inner.getvalue())
    with ZipFile(root / "traversal.zip", "w") as archive:
        archive.writestr(APP, app)
        archive.writestr("../../evil.txt", "outside")
    (root / "corrupted.yxzp").write_bytes(b"truncated")
    (root / "malformed.yxmd").write_text("<AlteryxDocument><Nodes>", encoding="utf-8")

    canvas = WorkflowBuilder()
    canvas.add_text_input(["S4_PRIVATE_PREVIEW_FIELD"], [["S4_PRIVATE_PREVIEW_LITERAL"]])
    (root / "desk_review.yxmd").write_text(canvas.render(), encoding="utf-8")
    ready = WorkflowBuilder()
    source = ready.add_text_input(["S4_PRIVATE_LIMIT"], [["S4_PRIVATE_LIMIT_VALUE"]])
    ready.connect(source, ready.add_csv_output("desk_limits.csv"))
    (root / "desk_limits.yxmd").write_text(ready.render(), encoding="utf-8")
    original_open = ZipFile.open
    opened = []

    def track_open(archive, member, *args, **kwargs):
        name = member.filename if hasattr(member, "filename") else member
        opened.append(name)
        assert not name.endswith((".csv", ".xlsx", "evil.txt"))
        return original_open(archive, member, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "open", track_open)
    output = tmp_path / "scan"
    assert main(["scan-portfolio", str(root), "--workers", "4", "--output-dir", str(output)]) == 1
    assert any(name.endswith(".yxwz") for name in opened)
    assert not (tmp_path / "evil.txt").exists()
    rows = json.loads((output / "portfolio-scan.json").read_bytes())["rows"]
    app_rows = [row for row in rows if row["kind"] == "workflow" and
                any(APP in item["source"] or any(APP in member for member in item["members"])
                    for item in row["occurrences"])]
    assert len(app_rows) == 1
    assert {item["kind"] for item in app_rows[0]["occurrences"]} == {"archive", "unpacked"}
    assert "app_configuration_failed" not in {finding["code"] for finding in app_rows[0]["findings"]}
    assert {row["findings"][0]["code"] for row in rows if row["kind"] == "scan_error"} == {
        "archive_unreadable", "invalid_workflow",
    }
    canaries = ("S4_PRIVATE_", "S4_TRADE_ZQ", "S4_BANK_CONTROL_ZQ", "EMPTY_TEST",
                APP, "DeskBatchProcessor", "desk_review", "DeskTag", "Notional", str(tmp_path), "evil.txt")
    for report in output.glob("portfolio-aggregate-summary.*"):
        data = report.read_text(encoding="utf-8")
        assert all(canary not in data for canary in canaries), report
    summary = json.loads((output / "portfolio-aggregate-summary.json").read_bytes())
    assert summary["workflow_count"] == 3
    assert summary["scan_errors"] == 3
    assert summary["waves"] == {"wave_1": 2, "wave_2": 1, "wave_3": 0}
    assert summary["unlock_curve"][-1]["cumulative_candidates"] == summary["workflow_count"]
    assert (output / "portfolio-scan.md").is_file()
    assert len(csv_files(output)["workflows.csv"]) == 8
