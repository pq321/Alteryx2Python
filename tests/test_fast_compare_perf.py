"""Focused Excel parity tests and a reproducible 50,000-row benchmark."""

from datetime import date, datetime, time, timedelta
import json
import math
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter

from openpyxl import load_workbook
import pandas as pd
import pytest

from alteryx2python.cli import main
from alteryx2python.comparison.fast_xlsx import diff_workbooks, fast_workbook_digest
from alteryx2python.comparison.workbook import workbook_snapshot
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parity import target_delivery
from alteryx2python.parity.migration import prepare_migration
from alteryx2python.parity.runner import verify_manifest
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.tools import dbfileoutput
from alteryx2python.tools.dbfileinput import _ExcelError, read_excel_data
from alteryx2python.tools.dbfileoutput import write_xlsx
from alteryx2python.workflow_generator import WorkflowBuilder


def test_bulk_output_matches_reference_writer(tmp_path, monkeypatch):
    row = [
        " Z\u00fcrich & <>\r\n\t ", "", None, "=1+2", "#N/A", _ExcelError("#N/A"),
        2**53 + 1, -0.0, 24992001.379999999, float("inf"), True, date(2024, 2, 29),
        datetime(2024, 2, 29, 12, 30, 3, 123000), time(4, 5, 6), pd.NaT, float("nan"),
    ]
    frame = pd.DataFrame([row] * 5000, dtype=object)
    output = tmp_path / "bulk.xlsx"
    legacy = tmp_path / "openpyxl.xlsx"
    write_xlsx(output, frame, sheet="Z\u00fcrich & London", header=False, native_integer_style=True)

    def use_legacy_writer(*args):
        return False

    monkeypatch.setattr(dbfileoutput, "_write_bulk_xlsx", use_legacy_writer)
    write_xlsx(legacy, frame, sheet="Z\u00fcrich & London", header=False, native_integer_style=True)

    assert workbook_snapshot(output) == workbook_snapshot(legacy)
    assert fast_workbook_digest(output) == fast_workbook_digest(legacy)
    assert diff_workbooks(legacy, output)["total_diff_cells"] == 0
    read = read_excel_data(output, header=None, dtype=object)
    assert isinstance(read.iat[0, 5], _ExcelError)
    assert math.copysign(1, read.iat[0, 7]) < 0
    book = load_workbook(output, read_only=True)
    try:
        assert book.active["G1"].number_format == "0"
        assert book.active["L1"].number_format == "yyyy-mm-dd"
        assert book.active["M1"].number_format == "yyyy-mm-dd h:mm:ss"
    finally:
        book.close()


@pytest.mark.parametrize("level", [0, 2])
def test_standalone_bulk_excel_without_converter_imports(tmp_path, level):
    source = tmp_path / "source.xlsx"
    write_xlsx(source, _benchmark_frame(5000))
    workflow_path = tmp_path / "copy.yxmd"
    workflow = WorkflowBuilder()
    reader = workflow._node(
        "DbFileInput", '<File FileFormat="25">source.xlsx|||Sheet1$</File>', (100, 100),
    )
    writer = workflow._node(
        "DbFileOutput", '<File FileFormat="25">output.xlsx|||Sheet1</File>', (200, 100),
    )
    workflow.connect(reader, writer)
    workflow_path.write_text(workflow.render(), encoding="utf-8")
    module = ModularPackageGenerator().generate(
        XmlWorkflowParser().parse(workflow_path), optimization_level=level,
    )
    package, output = tmp_path / "package", tmp_path / "out"
    module.write(package)
    isolated = """
import runpy
import sys

class RejectConverter:
    def find_spec(self, name, *args):
        if name.partition(".")[0] == "alteryx2python":
            raise AssertionError(f"Standalone package imported {name}")

sys.meta_path.insert(0, RejectConverter())
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", isolated, str(package / "cli.py"),
         "--input-dir", str(tmp_path), "--output-dir", str(output)],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert fast_workbook_digest(output / "output.xlsx") == fast_workbook_digest(source)


def test_office_hash_batch_overlaps_and_shares_identical_targets(tmp_path, monkeypatch):
    native, o0, o2 = (tmp_path / name for name in ("native.xlsx", "o0.xlsx", "o2.xlsx"))
    for path in (o0, o2):
        path.write_bytes(b"identical")
    started = Barrier(2, timeout=5)
    hashed = []

    def digest(path):
        hashed.append(path)
        started.wait()
        return path.stem

    monkeypatch.setattr(target_delivery, "content_stable_hash", digest)
    expected, raw, content = target_delivery._office_digest_batch(native, [o0, o2], None)
    assert expected.result() == "native"
    assert raw[o0].result() == raw[o2].result()
    assert content[o0] is content[o2]
    assert content[o0].result() == "o0"
    assert set(hashed) == {native, o0}


def test_compare_runs_only_optimized_target(tmp_path, monkeypatch):
    workflow = WorkflowBuilder()
    source = workflow.add_text_input(["Code"], [["sample"]])
    sink = workflow.add_csv_output("result.csv")
    workflow.connect(source, sink)
    path = tmp_path / "overlap.yxmd"
    path.write_text(workflow.render(), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(path, case, include_probes=False, target_backend=True)
    native = case / "native"
    manifest = verify_manifest(native)
    (native / manifest["sink_files"][str(sink)]).write_bytes(b"Code\r\nsample\r\n")
    levels = []
    run = target_delivery._run_target

    def record_level(*args, **kwargs):
        levels.append(kwargs["level"])
        return run(*args, **kwargs)

    monkeypatch.setattr(target_delivery, "_run_target", record_level)
    assert main(["demo", "compare", "--case", str(case), "--outcome", "success"]) == 0
    receipt = json.loads((case / "presentation-result.json").read_bytes())
    report = json.loads((case / receipt["report"]).read_bytes())
    assert levels == [2]
    assert list(report["targets"]) == ["o2"]
    assert report["status"] == "match"


def _benchmark_frame(size):
    return pd.DataFrame({
        "trade_id": [f"TR-{i:08d}" for i in range(size)],
        "account": [f"{i % 500:06d}" for i in range(size)],
        "desk": ["Zürich & London"] * size,
        "date": [datetime(2024, 1, 1) + timedelta(days=i % 365) for i in range(size)],
        "active": [i % 2 == 0 for i in range(size)],
        "quantity": range(size),
        **{f"amount_{j}": [i * 1.125 + j / 7 for i in range(size)] for j in range(10)},
        "memo": [None if i % 10 else "<note>\n " for i in range(size)],
        "currency": ["CHF"] * size,
    })


def _benchmark():
    def measure(name, operation, *args):
        started = perf_counter()
        result = operation(*args)
        print(f"{name}: {perf_counter() - started:.3f}s", flush=True)
        return result

    frame = _benchmark_frame(50_000)
    reference = frame.copy()
    reference["quantity"] = reference["quantity"].astype(str)
    with TemporaryDirectory() as temporary:
        output = Path(temporary) / "output.xlsx"
        native = Path(temporary) / "native.xlsx"
        measure("write", write_xlsx, output, frame)
        read = measure("read", read_excel_data, output)
        digest = measure("digest", fast_workbook_digest, output)
        write_xlsx(native, reference)
        diff = measure("diff", diff_workbooks, native, output)
        assert read.shape == (50_000, 18)
        assert digest == "b97308130c6746ac08b9fa7120904bb9ae2769e8d8c2d0e2449dc1e5f5c8b140"
        assert diff["categories"] == {"cell_type_representation": 50_000}, diff
        print(f"digest={digest}, diff_cells={diff['total_diff_cells']}", flush=True)


if __name__ == "__main__":
    _benchmark()
