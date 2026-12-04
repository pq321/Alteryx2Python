"""Worksheet ZIP replacement through the runtime and standalone compiler."""

import ast
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
from time import perf_counter
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import numpy as np
import openpyxl
from openpyxl.chart import BarChart, Reference
from openpyxl.utils.datetime import MAC_EPOCH
from openpyxl.workbook.defined_name import DefinedName
import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.tools import dbfileoutput
from alteryx2python.tools.dbfileinput import _ExcelError
from alteryx2python.tools.dbfileoutput import write_xlsx
from alteryx2python.workflow_generator import WorkflowBuilder


MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
VBA = "xl/vbaProject.bin"
CHAIN = "xl/calcChain.xml"
MACRO_WORKBOOK = "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
VBA_SEED = Path(__file__).parent / "fixtures/stress_s1/monthly_close_xlsm_pack/seed/close.xlsm"


def _no_workbook_load(*args, **kwargs):
    pytest.fail("The surgical ZIP writer called openpyxl.load_workbook")


def _seed_workbook(path, *, calc_chain=False):
    book = openpyxl.Workbook()
    book.epoch = MAC_EPOCH
    book.calculation.fullCalcOnLoad = False
    summary = book.active
    summary.title = "Summary"
    summary["A1"] = "=SUM(Data!A2:A25)"
    summary["A2"] = 2
    summary["A2"].number_format = '0.00000" units"'
    chart = BarChart()
    chart.add_data(Reference(summary, min_col=1, min_row=2))
    summary.add_chart(chart, "D1")
    data = book.create_sheet("Data")
    data["A1"] = "old data"
    data.sheet_properties.codeName = "SheetData"
    data.defined_names.add(DefinedName("LocalInput", attr_text="Data!$A$1"))
    base = path.with_name("base.xlsx")
    book.save(base)
    book.close()

    with ZipFile(base) as source, ZipFile(path, "w", compression=ZIP_DEFLATED) as target:
        target.comment = b"fixture comment"
        for member in source.infolist():
            payload = source.read(member)
            if member.filename == "xl/workbook.xml":
                payload = payload.replace(
                    b"<workbook ",
                    b'<workbook xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
                    b' xmlns:xr="http://schemas.microsoft.com/office/spreadsheetml/2014/revision" mc:Ignorable="xr" ',
                    1,
                )
            elif member.filename == "xl/_rels/workbook.xml.rels":
                if path.suffix == ".xlsm":
                    vba_rel = ('<Relationship Id="rId51" Target="vbaProject.bin"'
                               ' Type="http://schemas.microsoft.com/office/2006/relationships/vbaProject"/>')
                    payload = payload.replace(b"</Relationships>", (vba_rel + "</Relationships>").encode())
                    # Exercise both workbook-relative and root-relative worksheet relationship targets.
                    payload = payload.replace(b'Target="/xl/worksheets/sheet2.xml"', b'Target="worksheets/sheet2.xml"')
                if calc_chain:
                    chain_rel = f'<Relationship Id="rId50" Target="calcChain.xml" Type="{REL}/calcChain"/>'
                    payload = payload.replace(b"</Relationships>", (chain_rel + "</Relationships>").encode())
            elif member.filename == "[Content_Types].xml":
                if path.suffix == ".xlsm":
                    payload = payload.replace(
                        b"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
                        MACRO_WORKBOOK.encode(),
                    ).replace(
                        b"</Types>",
                        b'<Default Extension="bin" ContentType="application/vnd.ms-office.vbaProject"/></Types>',
                    )
                if calc_chain:
                    override = (f'<Override PartName="/{CHAIN}" ContentType="application/vnd.openxmlformats-'
                                'officedocument.spreadsheetml.calcChain+xml"/>')
                    payload = payload.replace(b"</Types>", (override + "</Types>").encode())
            target.writestr(member, payload)
        target.writestr("customXml/item1.xml", b"<audit>untouched</audit>", compress_type=ZIP_STORED)
        if path.suffix == ".xlsm":
            with ZipFile(VBA_SEED) as macro_sample:
                target.writestr(VBA, macro_sample.read(VBA), compress_type=ZIP_STORED)
        if calc_chain:
            target.writestr(CHAIN, f'<calcChain xmlns="{MAIN[1:-1]}"><c r="A1" i="1"/></calcChain>')


def test_macro_workbook_replaces_only_target_and_required_metadata(tmp_path, monkeypatch):
    path = tmp_path / "report.xlsm"
    _seed_workbook(path, calc_chain=True)
    with ZipFile(path) as archive:
        original = {name: archive.read(name) for name in archive.namelist()}
    frame = pd.DataFrame({
        "integer": [17],
        "number": [1.2345678901234567],
        "numpy": pd.Series([np.float64(-0.0)], dtype=object),
        "boolean": [True],
        "text": [' \t<&>\r\nline\r'],
        "date": [date(2026, 5, 6)],
        "datetime": [datetime(2026, 5, 6, 12, 34, 56, 123000)],
        "time": [time(4, 5, 6)],
        "duration": [timedelta(days=1, seconds=30)],
        "null": [None],
        "nan": [np.nan],
        "empty": [""],
        "error": pd.Series([_ExcelError("#N/A")], dtype=object),
        "literal": ["=SUM(A1)"],
        "infinity": [float("inf")],
        "long text": ["x" * 33000],
    })
    with monkeypatch.context() as guard:
        guard.setattr(openpyxl, "load_workbook", _no_workbook_load)
        write_xlsx(path, frame, "Data", mode="overwrite_sheet", native_integer_style=True)

    changed = {CHAIN, "xl/worksheets/sheet2.xml", "xl/styles.xml", "xl/workbook.xml",
               "xl/_rels/workbook.xml.rels", "[Content_Types].xml"}
    with ZipFile(path) as archive:
        assert set(archive.namelist()) == original.keys() - {CHAIN}
        assert archive.comment == b"fixture comment"
        for name in original.keys() - changed:
            assert archive.read(name) == original[name], name
        assert archive.getinfo(VBA).compress_type == ZIP_STORED
        assert archive.getinfo("customXml/item1.xml").compress_type == ZIP_STORED
        assert archive.read(VBA).startswith(bytes.fromhex("d0cf11e0a1b11ae1"))
        workbook = archive.read("xl/workbook.xml")
        assert b"xmlns:xr=" in workbook and b'mc:Ignorable="xr"' in workbook
        assert ET.fromstring(workbook).find(MAIN + "calcPr").get("fullCalcOnLoad") == "1"
        assert b"calcChain" not in archive.read("xl/_rels/workbook.xml.rels")
        assert b"calcChain" not in archive.read("[Content_Types].xml")
        overrides = ET.fromstring(archive.read("[Content_Types].xml")).findall(f"{{{TYPES}}}Override")
        workbook_type = next(part.get("ContentType") for part in overrides if part.get("PartName") == "/xl/workbook.xml")
        assert workbook_type == MACRO_WORKBOOK
        styles = ET.fromstring(archive.read("xl/styles.xml"))
        formats = {item.get("numFmtId"): item.get("formatCode") for item in styles.find(MAIN + "numFmts")}
        assert formats["164"] == '0.00000" units"'
        assert {"yyyy-mm-dd", "yyyy-mm-dd h:mm:ss"} <= set(formats.values())
        target = archive.read("xl/worksheets/sheet2.xml")
        assert b'<dimension ref="A1:P2"/>' in target
        assert b"<v>-0.0</v>" in target
        assert b'xml:space="preserve"' in target

    result = openpyxl.load_workbook(path, keep_vba=True)
    try:
        assert result.sheetnames == ["Summary", "Data"]
        page = result["Data"]
        assert page.sheet_properties.codeName == "SheetData"
        assert result["Summary"]["A1"].value == "=SUM(Data!A2:A25)"
        assert result["Summary"]["A2"].number_format == '0.00000" units"'
        assert list(page.values) == [
            tuple(frame.columns),
            (17, 1.2345678901234567, -0.0, True, ' \t<&>\nline\r', datetime(2026, 5, 6),
             frame.iat[0, 6], time(4, 5, 6), timedelta(days=1, seconds=30), None, None, "",
             "#N/A", "=SUM(A1)", "inf", "x" * 32767),
        ]
        assert page["A2"].number_format == "0"
        assert [cell.data_type for cell in page[2]] == [
            "n", "n", "n", "b", "s", "d", "d", "d", "d", "n", "n", "s", "e", "s", "s", "s",
        ]
        assert result.vba_archive.read(VBA) == original[VBA]
    finally:
        result.vba_archive.close()
        result.close()


@pytest.mark.parametrize("suffix", [".xlsx", ".xlsm"])
def test_insert_and_move_sheets_preserves_scoped_names(tmp_path, monkeypatch, suffix):
    path = tmp_path / ("order" + suffix)
    _seed_workbook(path)
    frame = pd.DataFrame({"value": [date(2026, 5, 6)]})
    with monkeypatch.context() as guard:
        guard.setattr(openpyxl, "load_workbook", _no_workbook_load)
        write_xlsx(path, frame, "New", mode="overwrite_sheet", sheet_index=0)
        write_xlsx(path, frame, "Data", mode="overwrite_sheet", sheet_index=1)
        write_xlsx(path, frame, "Last", mode="overwrite_sheet", sheet_index=99)
    with ZipFile(path) as archive:
        styles = ET.fromstring(archive.read("xl/styles.xml"))
        formats = styles.find(MAIN + "numFmts")
        xfs = styles.find(MAIN + "cellXfs")
        assert len(formats) == int(formats.get("count")) == 3
        assert len(xfs) == int(xfs.get("count")) == 6
    result = openpyxl.load_workbook(path, read_only=False)
    try:
        assert result.sheetnames == ["New", "Data", "Summary", "Last"]
        assert result.active.title == "Summary"
        assert result["Data"].defined_names["LocalInput"].attr_text == "Data!$A$1"
        for sheet in ("New", "Data", "Last"):
            assert list(result[sheet].values) == [("value",), (datetime(2026, 5, 6),)]
    finally:
        result.close()


@pytest.mark.parametrize("case", ["target_rels", "cell_range", "append", "unsupported_value"])
def test_unsupported_replacements_fall_back_to_openpyxl(tmp_path, monkeypatch, case):
    path = tmp_path / "fallback.xlsx"
    book = openpyxl.Workbook()
    page = book.active
    page.title = "Data"
    page.append(["value"])
    page.append([17])
    if case == "target_rels":
        page["A2"].hyperlink = "https://example.com/"
    book.save(path)
    book.close()
    if case == "target_rels":
        with ZipFile(path) as archive:
            assert "xl/worksheets/_rels/sheet1.xml.rels" in archive.namelist()

    load = openpyxl.load_workbook
    calls = []

    def observed_load(*args, **kwargs):
        calls.append(args[0])
        return load(*args, **kwargs)

    monkeypatch.setattr(openpyxl, "load_workbook", observed_load)
    options = {"cell_range": "A1:A2"} if case == "cell_range" else {}
    mode = "append" if case == "append" else "overwrite_sheet"
    value = Decimal("23.5") if case == "unsupported_value" else 23
    write_xlsx(path, pd.DataFrame({"value": [value]}), "Data", mode=mode, **options)
    assert calls == [path]
    result = load(path, read_only=True)
    try:
        expected = [("value",), (17,), (23,)] if case == "append" else [("value",), (float(value),)]
        assert list(result["Data"].values) == expected
    finally:
        result.close()
    assert list(tmp_path.iterdir()) == [path]


def test_worksheet_replacement_avoids_loading_large_untouched_sheet(tmp_path, monkeypatch, record_property):
    path = tmp_path / "large.xlsx"
    frame = pd.DataFrame(np.arange(20_000 * 15).reshape(20_000, 15))
    write_xlsx(path, frame, "Untouched")
    write_xlsx(path, pd.DataFrame({"value": [0]}), "Target", mode="overwrite_sheet")
    with ZipFile(path) as archive:
        original = archive.getinfo("xl/worksheets/sheet1.xml").CRC

    replacement = pd.DataFrame({"value": range(34)})
    with monkeypatch.context() as guard:
        guard.setattr(openpyxl, "load_workbook", _no_workbook_load)
        start = perf_counter()
        write_xlsx(path, replacement, "Target", mode="overwrite_sheet")
        elapsed = perf_counter() - start
    record_property("overwrite_seconds", elapsed)
    assert elapsed < 2, f"34-row replacement took {elapsed:.3f} seconds"
    with ZipFile(path) as archive:
        assert archive.getinfo("xl/worksheets/sheet1.xml").CRC == original
    book = openpyxl.load_workbook(path, read_only=True)
    try:
        assert list(book["Target"].values) == [("value",), *((value,) for value in range(34))]
    finally:
        book.close()


@pytest.mark.parametrize("suffix", [".xlsx", ".xlsm"])
def test_compiled_standalone_package_updates_two_sheets(tmp_path, suffix):
    seed = tmp_path / ("seed" + suffix)
    _seed_workbook(seed)
    builder = WorkflowBuilder()
    for sheet, value in (("Data", 23), ("New", 67)):
        source = builder.add_text_input(["value"], [[value]])
        sink = builder._node(
            "DbFileOutput", f'<File FileFormat="25">report{suffix}|||{sheet}</File>'
            "<FormatSpecificOptions><OutputOption>OverwriteSheet</OutputOption></FormatSpecificOptions>", (0, 0),
        )
        builder.connect(source, sink)
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "standalone.yxmd")
    artifact = ModularPackageGenerator().generate(workflow, optimization_level=2)
    package = tmp_path / "compiled_excel"
    artifact.write(package)
    for module in package.glob("*.py"):
        ast.parse(module.read_text(encoding="utf-8"), filename=str(module))
    io_source = (package / "io_utils.py").read_text(encoding="utf-8")
    assert "_replace_sheet_in_workbook_zip" in io_source
    overrides = {"outputs": {key: {"initial_workbook": seed.name} for key in artifact.config_spec.outputs}}

    script = """
import json
import sys
import openpyxl

def forbidden(*args, **kwargs):
    raise AssertionError("The generated writer fell back to openpyxl")

openpyxl.load_workbook = forbidden
sys.path.insert(0, sys.argv[1])
from compiled_excel import run_pipeline
from compiled_excel.io_utils import load_config

config = load_config(input_dir=sys.argv[1], output_dir=sys.argv[2], overrides=json.loads(sys.argv[3]))
run_pipeline(config)
assert not any(name == "alteryx2python" or name.startswith("alteryx2python.") for name in sys.modules)
"""
    output_dir = tmp_path / "output"
    process = subprocess.run(
        [sys.executable, "-I", "-c", script, str(tmp_path), str(output_dir), json.dumps(overrides)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    output = output_dir / ("report" + suffix)
    with ZipFile(seed) as original, ZipFile(output) as written:
        if suffix == ".xlsm":
            assert written.read(VBA) == original.read(VBA)
        assert written.read("xl/worksheets/sheet1.xml") == original.read("xl/worksheets/sheet1.xml")
    book = openpyxl.load_workbook(output, read_only=True)
    try:
        assert book.sheetnames == ["Summary", "Data", "New"]
        assert list(book["Data"].values) == [("value",), (23,)]
        assert list(book["New"].values) == [("value",), (67,)]
    finally:
        book.close()


def test_network_staging_publishes_completed_copy_and_cleans_up(tmp_path, monkeypatch):
    import shutil
    import tempfile

    path = tmp_path / "share" / "workbook.xlsx"
    path.parent.mkdir()
    path.write_bytes(b"original")
    monkeypatch.setattr(dbfileoutput, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    local_paths = []
    sibling_paths = []

    def write(local):
        assert local.parent.parent == tmp_path
        assert local.parent.name.startswith("a2p-xlsx-")
        local_paths.append(local)
        local.write_bytes(b"complete")

    def failed_copy(local, sibling):
        assert local == local_paths[-1]
        assert sibling.parent == path.parent and sibling != path
        assert path.read_bytes() == b"original"
        sibling_paths.append(sibling)
        sibling.write_bytes(b"partial")
        raise OSError("copy interrupted")

    with monkeypatch.context() as guard:
        guard.setattr(shutil, "copyfile", failed_copy)
        with pytest.raises(OSError, match="copy interrupted"):
            dbfileoutput._stage_excel_write(path, write)
    assert path.read_bytes() == b"original"
    assert not local_paths[0].parent.exists() and not sibling_paths[0].exists()
    dbfileoutput._stage_excel_write(path, write)
    assert path.read_bytes() == b"complete"
    assert not local_paths[1].parent.exists()
    assert list(path.parent.iterdir()) == [path]
