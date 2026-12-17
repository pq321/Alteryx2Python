"""Regression tests for the standalone financial I/O packages."""
from __future__ import annotations

import codecs
import csv
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tomllib
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from openpyxl import load_workbook
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parity.loopback_services import HttpResponse, LocalHttpTestServer
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.yxdb_amp import read_amp_yxdb
from alteryx2python.yxdb_file import read_yxdb_records


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "stress_s1"
BENCHMARKS = ROOT / "examples" / "ubs_trading_benchmarks"
COOKIE = 'session="settlement-ledger=42"; desk=CHF'
VBA_PART = "xl/vbaProject.bin"


def _call(*args):
    return subprocess.run(
        [sys.executable, *map(str, args)], cwd=ROOT, capture_output=True, text=True, timeout=45,
    )


def _run_package(workflow, tmp_path, level, input_dir, *flags):
    artifact = ModularPackageGenerator().generate(workflow, optimization_level=level)
    artifact.write(tmp_path / "package")
    config = tmp_path / "case.json"
    config.write_text(json.dumps({"outputs": {
        key: {"initial_workbook": "seed/close.xlsm"}
        for key, entry in artifact.config_spec.outputs.items() if entry.get("filename") == "close.xlsm"
    }}), encoding="utf-8")
    output = tmp_path / "out"
    result = _call(tmp_path / "package/cli.py", "--input-dir", input_dir, "--output-dir", output,
                   "--config", config, "--log-level", "OFF", *flags)
    assert result.returncode == 0, result.stderr
    return output


def _workflow(case, amp):
    source = case / f"{case.name}.yxmd"
    root = ET.parse(source).getroot()
    root.find("Properties/RunWithE2").set("value", str(amp))
    return XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), source)


@pytest.mark.parametrize("amp", [False, True])
@pytest.mark.parametrize("level", [0, 2])
def test_settlement_wildcard_csv_yxdb_and_blank_outputs(tmp_path, amp, level):
    pytest.importorskip("yxdb")
    case = FIXTURES / "settlement_wildcard_drop"
    output = _run_package(_workflow(case, amp), tmp_path, level, case)
    assert {f.name for f in output.iterdir()} == {
        "settled.csv", "settled.yxdb", "empty_with_header.csv", "custodian_path.csv", "reference.csv",
    }

    raw = (output / "settled.csv").read_bytes()
    assert b"\r" not in raw and not raw.startswith(codecs.BOM_UTF8)
    header = b'"AccountID","TradeID","Region","Amount","Notes","FileName","Direction"\n'
    assert raw.startswith(header)
    assert (output / "empty_with_header.csv").read_bytes() == header
    assert b'"Client, desk ""ZRH""  "' in raw
    _, *rows = csv.reader(StringIO(raw.decode("utf-8"), newline=""))
    by_trade = {row[1]: row for row in rows}
    assert len(rows) == len(by_trade) == 6
    assert by_trade["00001"] == [
        "00048291", "00001", "Zürich", "1300503.1250", 'Client, desk "ZRH"  ', "trades_20261101", "Credit",
    ]
    assert by_trade["00002"] == [
        "00048292", "00002", "München", "-5.0150", "Two settlement legs\nFollow up", "trades_20261101", "Debit",
    ]
    assert by_trade["00003"] == [
        "00000019", "00003", "Paris", "0.0001", "François", "trades_20261031", "Credit",
    ]
    for trade in ("10000", "10001", "10002"):
        assert by_trade[trade][2:] == ["Tokyo", "1201.1250", "Matched", "trades_20261102", "Credit"]

    reader = read_amp_yxdb if amp else read_yxdb_records
    fields, records = reader(output / "settled.yxdb")
    assert fields[0]["type"] == fields[1]["type"] == "V_String"
    assert int(fields[0]["size"]) == int(fields[1]["size"]) == 12
    assert fields[3]["type"] == "FixedDecimal"
    assert int(fields[3]["size"]) == 19 and int(fields[3]["scale"]) == 4
    assert [list(row[:3]) + [Decimal(row[3]), *row[4:]] for row in rows] == records
    assert (output / "reference.csv").read_text(encoding="utf-8") == '"Desk","Currency"\n"München","EUR"\n'
    with (output / "custodian_path.csv").open(encoding="utf-8", newline="") as stream:
        header, custodian = csv.reader(stream)
    assert header == ["Desk", "Currency", "FileName"]
    assert custodian[:2] == ["Zürich", "CHF"]
    assert Path(custodian[2]) == (case / "drop/custodian.tsv").resolve()


@pytest.mark.parametrize("amp", [False, True])
@pytest.mark.parametrize("level", [0, 2])
def test_monthly_close_dynamic_excel_and_blob(tmp_path, amp, level):
    case = FIXTURES / "monthly_close_xlsm_pack"
    output = _run_package(_workflow(case, amp), tmp_path, level, case)
    assert {f.name for f in output.iterdir()} == {"close.xlsm", "review.xlsx", "approved-close.png"}
    expected_rows = [
        ("Region", "Submissions", "RateTotal"),
        ("APAC", 2, pytest.approx(.7477)),
        ("Americas", 1, pytest.approx(1.0)),
        ("Europe", 2, pytest.approx(1.9825)),
    ]
    with ZipFile(case / "seed/close.xlsm") as seed, ZipFile(output / "close.xlsm") as written:
        assert written.read(VBA_PART) == seed.read(VBA_PART)
        assert written.read(VBA_PART).startswith(bytes.fromhex("d0cf11e0a1b11ae1"))
    workbook = load_workbook(output / "close.xlsm")
    review = load_workbook(output / "review.xlsx")
    try:
        assert workbook.sheetnames == ["FX Summary", "Submission Ledger"]
        assert list(workbook["FX Summary"].values) == expected_rows
        ledger = workbook["Submission Ledger"]
        assert list(ledger.values) == [expected_rows[0], ("Prior close", 3, 2.5), *expected_rows[1:]]
        assert ledger["A2"].font.bold and ledger["A2"].fill.fgColor.rgb[-6:] == "FFD966"
        assert ledger["C2"].number_format == "0.0000"
        assert review.sheetnames == ["Review"]
        assert list(review["Review"].values) == expected_rows
    finally:
        workbook.close()
        review.close()
    assert (output / "approved-close.png").read_bytes() == (
        case / "attachments/202611-close-approval.png"
    ).read_bytes()


def test_audit_uses_package_compiler_and_keeps_unverified_inventory():
    source = BENCHMARKS / "04_mifid_ii_regulatory" / "MIFID II.yxwz"
    result = _call("-m", "alteryx2python", "audit", source)
    assert result.returncode == 2, result.stderr
    audit = json.loads(result.stdout)
    assert audit["phase_two"] == {"status": "compiled"}
    assert any(item["code"] == "unverified_configuration_path" and item["node_id"] == "16"
               for item in audit["inventory"])


@pytest.mark.parametrize("level", [0, 2])
def test_mifid_generated_cli_accepts_saved_default_and_quoted_cookie(tmp_path, level):
    directory = BENCHMARKS / "04_mifid_ii_regulatory"
    source = directory / "MIFID II.yxwz"
    answers = json.loads((directory / "omr_responses.json").read_text(encoding="utf-8"))

    def post_omr(request):
        trade_id = str(json.loads(request["body"])["tradeId"])
        return HttpResponse(body=json.dumps(answers[trade_id]).encode(), headers={"Content-Type": "application/json"})

    workflow = XmlWorkflowParser().parse(source)
    package_dir = tmp_path / "package"
    artifact = ModularPackageGenerator().generate(workflow, optimization_level=level)
    artifact.write(package_dir)
    assert artifact.config_spec.parameters["omr_cookie"] == "''"
    input_file = (directory / "ROB-102928 Input template - EQ.xlsx").relative_to(ROOT)
    with LocalHttpTestServer({("POST", "/omr"): post_omr}) as server:
        command = [package_dir / "cli.py", "--input-dir", directory.relative_to(ROOT),
                   "--select-input-template", input_file, "--user-omr-url", f"{server.url}/omr", "--log-level", "OFF"]
        for name, flags in [("default", []), ("cookie", ["--omr-cookie", COOKIE])]:
            output = tmp_path / name
            result = _call(*command, "--output-dir", output, *flags)
            assert result.returncode == 0, result.stderr
            assert list(output.glob("*.xlsx"))
        assert len(server.requests) == 24
        assert [request["headers"]["Cookie"] for request in server.requests[-12:]] == [COOKIE] * 12


def test_readable_cli_uses_saved_html_renderer_without_delivery_profile(tmp_path):
    source = BENCHMARKS / "01_equities_fx_recon" / "equities_fx_recon_pnl.yxmd"
    package = tmp_path / "pkg"
    result = _call("-m", "alteryx2python", "readable", source, "--format", "package", "--output", package)
    assert result.returncode == 0, result.stderr
    config = tomllib.loads((package / "config.toml").read_text(encoding="utf-8"))
    report, = [entry for entry in config["outputs"].values() if entry["format"] == "render_html"]
    assert report["path"] == "desk_pnl_daily_report.html"
