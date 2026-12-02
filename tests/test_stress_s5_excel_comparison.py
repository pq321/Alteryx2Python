"""Session 5 stress tests: corporate Excel mixed types, dates/formulas, fast XML digest, and built-in diff reports."""
from __future__ import annotations

from datetime import date, datetime, time
import json
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

from openpyxl import Workbook
import pandas as pd
import pytest

from alteryx2python.cli import main
from alteryx2python.comparison.fast_xlsx import (
    describe_file_difference,
    diff_workbooks,
    fast_workbook_digest,
)
from alteryx2python.comparison.workbook import workbook_snapshot
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parity.migration import prepare_migration
from alteryx2python.parity.runner import verify_manifest, write_json
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.tools.dbfileinput import read_excel_data
from alteryx2python.tools.dbfileoutput import write_xlsx


def _make_mixed_trade_xlsx(path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["OrderRef", "Trade Dat", "Settlemen", "Account", "GCRS", "Amount"])
    ws.append(["TC-AT4549-c36cda2a-ff5d-40d1-bf2f-fa9c83", datetime(2024, 9, 20), datetime(2024, 9, 24), "000345", "GC01", 1250.5])
    ws.append(["TC-0002", datetime(2024, 12, 6), datetime(2024, 12, 10), "000999", "GC99", -42.25])
    ws.append(["TC-0003", "TBD", None, "000001", "GC01", 0.0])
    wb.save(path)
    wb.close()


@pytest.mark.parametrize("level", [0, 2])
def test_corporate_confirm_suppression_excel_join_union_sort_mixed_dates(tmp_path, level):
    """Mirror real UBS ConfirmSuppressionReport Excel -> RecordID -> Select -> Join -> Union -> Sort -> Select -> Excel."""
    src_xlsx = tmp_path / "ConfirmSuppressionReport.xlsx"
    _make_mixed_trade_xlsx(src_xlsx)
    gcrs_csv = tmp_path / "GCRS CODES.CSV"
    gcrs_csv.write_text("GCRS,Introducing Entity\nGC01,UBS Zurich\n", encoding="utf-8")

    workflow = tmp_path / "confirm_42028.yxmd"
    workflow.write_text(
        f"""<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput" />
      <Properties><Configuration><File FileFormat="25">{src_xlsx.name}|||Sheet1$</File></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileInput" />
    </Node>
    <Node ToolID="10">
      <GuiSettings Plugin="AlteryxBasePluginsGui.RecordID.RecordID" />
      <Properties><Configuration><FieldName>RecordID</FieldName><StartValue>1</StartValue><FieldType>Int64</FieldType><Position>0</Position></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxRecordID" />
    </Node>
    <Node ToolID="3">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput" />
      <Properties><Configuration><File FileFormat="0">{gcrs_csv.name}</File><FormatSpecificOptions><CodePage>65001</CodePage></FormatSpecificOptions></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileInput" />
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxBasePluginsGui.Join.Join" />
      <Properties>
        <Configuration joinByRecordPos="False">
          <JoinInfo connection="Left"><Field field="GCRS" /></JoinInfo>
          <JoinInfo connection="Right"><Field field="GCRS" /></JoinInfo>
          <SelectConfiguration>
            <Configuration outputConnection="Join">
              <OrderChanged value="False" />
              <CommaDecimal value="False" />
              <SelectFields>
                <SelectField field="Right_GCRS" selected="False" input="Right_" />
                <SelectField field="*Unknown" selected="True" />
              </SelectFields>
            </Configuration>
          </SelectConfiguration>
        </Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxJoin" />
    </Node>
    <Node ToolID="4">
      <GuiSettings Plugin="AlteryxBasePluginsGui.Union.Union" />
      <Properties>
        <Configuration>
          <ByName_ErrorMode>Warning</ByName_ErrorMode>
          <ByName_OutputMode>All</ByName_OutputMode>
          <Mode>ByName</Mode>
          <SetOutputOrder value="True" />
          <OutputOrder><Connection>#1</Connection><Connection>#2</Connection></OutputOrder>
        </Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxUnion" />
    </Node>
    <Node ToolID="5">
      <GuiSettings Plugin="AlteryxBasePluginsGui.Sort.Sort" />
      <Properties><Configuration><SortInfo locale="1033"><Field field="RecordID" order="Ascending" /></SortInfo></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxSort" />
    </Node>
    <Node ToolID="7">
      <GuiSettings Plugin="AlteryxBasePluginsGui.AlteryxSelect.AlteryxSelect" />
      <Properties>
        <Configuration>
          <OrderChanged value="False" />
          <CommaDecimal value="False" />
          <SelectFields>
            <SelectField field="RecordID" selected="False" />
            <SelectField field="OrderRef" selected="True" type="V_WString" size="19" />
            <SelectField field="*Unknown" selected="True" />
          </SelectFields>
        </Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxSelect" />
    </Node>
    <Node ToolID="12">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput" />
      <Properties><Configuration><File FileFormat="25">test1.xlsx|||Sheet1</File></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileOutput" />
    </Node>
  </Nodes>
  <Connections>
    <Connection><Origin ToolID="1" Connection="Output" /><Destination ToolID="10" Connection="Input" /></Connection>
    <Connection><Origin ToolID="10" Connection="Output" /><Destination ToolID="2" Connection="Left" /></Connection>
    <Connection><Origin ToolID="3" Connection="Output" /><Destination ToolID="2" Connection="Right" /></Connection>
    <Connection name="#1"><Origin ToolID="2" Connection="Join" /><Destination ToolID="4" Connection="Input" /></Connection>
    <Connection name="#2"><Origin ToolID="2" Connection="Left" /><Destination ToolID="4" Connection="Input" /></Connection>
    <Connection><Origin ToolID="4" Connection="Output" /><Destination ToolID="5" Connection="Input" /></Connection>
    <Connection><Origin ToolID="5" Connection="Output" /><Destination ToolID="7" Connection="Input" /></Connection>
    <Connection><Origin ToolID="7" Connection="Output" /><Destination ToolID="12" Connection="Input" /></Connection>
  </Connections>
</AlteryxDocument>
""",
        encoding="utf-8",
    )

    ir = XmlWorkflowParser().parse(workflow)
    pkg_dir = tmp_path / f"pkg_o{level}"
    out_dir = tmp_path / f"out_o{level}"
    ModularPackageGenerator().generate(ir, optimization_level=level).write(pkg_dir)
    proc = subprocess.run(
        [sys.executable, "-I", str(pkg_dir / "cli.py"), "--input-dir", str(tmp_path), "--output-dir", str(out_dir)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr

    snap = workbook_snapshot(out_dir / "test1.xlsx")["Sheet1"]
    headers = [c[1] for c in snap[0]]
    td_idx = headers.index("Trade Dat")
    st_idx = headers.index("Settlemen")
    or_idx = headers.index("OrderRef")
    ie_idx = headers.index("Introducing Entity")
    acc_idx = headers.index("Account")

    # Mixed Excel date + text column promoted to ISO string ('2024-09-20', NOT datetime with 00:00:00)!
    assert snap[1][td_idx] == ("s", "2024-09-20")
    assert snap[2][td_idx] == ("s", "2024-12-06")
    assert snap[3][td_idx] == ("s", "TBD")
    # Pure date column stays Excel date cell ('d', datetime)
    assert snap[1][st_idx] == ("d", datetime(2024, 9, 24))
    assert snap[2][st_idx] == ("d", datetime(2024, 12, 10))
    assert snap[3][st_idx] == (None, None)
    # OrderRef truncated to 19 chars in strict mode; Account retains leading zeros; Union fills missing column with None
    assert snap[1][or_idx] == ("s", "TC-AT4549-c36cda2a-")
    assert snap[1][acc_idx] == ("s", "000345")
    assert snap[1][ie_idx] == ("s", "UBS Zurich")
    assert snap[2][ie_idx] == (None, None)


def test_demo_compare_automatically_emits_structured_diff_report_on_mismatch(tmp_path, capsys):
    """When native vs Python outputs differ, demo compare MUST automatically report columns, categories, and samples."""
    src_xlsx = tmp_path / "src.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["ID", "Trade Dat", "Amount"])
    ws.append(["R1", datetime(2024, 9, 20), 10.5])
    ws.append(["R2", datetime(2024, 12, 6), 20.0])
    wb.save(src_xlsx)
    wb.close()

    wf = tmp_path / "flow.yxmd"
    wf.write_text(
        f"""<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput" />
      <Properties><Configuration><File FileFormat="25">{src_xlsx.name}|||Sheet1$</File></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileInput" />
    </Node>
    <Node ToolID="12">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput" />
      <Properties><Configuration><File FileFormat="25">out.xlsx|||Sheet1</File></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileOutput" />
    </Node>
  </Nodes>
  <Connections><Connection><Origin ToolID="1" Connection="Output" /><Destination ToolID="12" Connection="Input" /></Connection></Connections>
</AlteryxDocument>
""",
        encoding="utf-8",
    )

    case = tmp_path / "case"
    prepare_migration(wf, case, include_probes=False, target_backend=True)
    native = case / "native"
    manifest = verify_manifest(native)
    native_sink = native / manifest["sink_files"]["12"]
    # Simulate Alteryx writing string dates while Python writes Excel date cells!
    write_xlsx(
        native_sink,
        pd.DataFrame({"ID": ["R1", "R2"], "Trade Dat": ["2024-09-20", "2024-12-06"], "Amount": [10.5, 20.0]}),
        sheet="Sheet1",
    )
    write_json(
        case / "designer-run.json",
        [{"workflow": str(native / manifest["instrumented_file"]), "status": "outputs_ready", "output_files": [str(native_sink)]}],
    )

    rc = main(["demo", "compare", "--case", str(case), "--verbose"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "Designer / Target: coarse_match" in captured.out
    assert "only numeric roundoff / cell representation differs" in captured.out
    assert "Affected columns: Trade Dat (2 rows: date_cell_representation=2)" in captured.out
    assert "-O0 vs -O2 identical" in captured.out
    assert "-O0 vs -O2 content: identical" in captured.err

    result_meta = json.loads((case / "presentation-result.json").read_text(encoding="utf-8"))
    report_path = Path(result_meta["report"])
    acceptance = json.loads(report_path.read_text(encoding="utf-8"))
    assert acceptance["status"] == "coarse_match"
    sink = acceptance["sinks"][0]
    assert sink["o0_vs_o2_match"] is True
    assert sink["targets"]["o2"]["diff"]["categories"] == {"date_cell_representation": 2}
    summary_md = (report_path.parent / "comparison-summary.md").read_text(encoding="utf-8")
    assert "## Tool 12 differences" in summary_md
    assert "date_cell_representation=2" in summary_md
    assert "Sample differing cells" in summary_md


def test_diff_workbooks_and_delimited_classifies_all_error_categories(tmp_path):
    p_exp = tmp_path / "exp.xlsx"
    p_act = tmp_path / "act.xlsx"
    wb1 = Workbook()
    ws1 = wb1.active
    ws1.title = "Data"
    ws1.append(["DateCol", "FloatCol", "NullCol", "ValCol", "TypeCol"])
    ws1.append(["2024-09-20", 1.23456789, None, "BUY", "42"])
    wb1.save(p_exp)
    wb1.close()

    p_act_raw = tmp_path / "act_raw.xlsx"
    wb2 = Workbook()
    ws2 = wb2.active
    ws2.title = "Data"
    ws2.append(["DateCol", "FloatCol", "NullCol", "ValCol", "TypeCol"])
    ws2.append([datetime(2024, 9, 20), 1.23456788, "PLACEHOLDER_EMPTY", "SELL", 42])
    wb2.save(p_act_raw)
    wb2.close()
    # Replace placeholder with Alteryx-style explicit empty inlineStr (<is><t></t></is>)
    with ZipFile(p_act_raw, "r") as z_in, ZipFile(p_act, "w") as z_out:
        for info in z_in.infolist():
            raw = z_in.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                raw = raw.replace(b"<is><t>PLACEHOLDER_EMPTY</t></is>", b"<is><t></t></is>")
            z_out.writestr(info, raw)

    diff = diff_workbooks(p_exp, p_act)
    assert diff["categories"] == {
        "date_cell_representation": 1,
        "numeric_roundoff": 1,
        "null_vs_empty_string": 1,
        "value_mismatch": 1,
        "cell_type_representation": 1,
    }
    assert len(diff["samples"]) == 5

    # CSV and pipe-delimited TXT diff helpers
    c1 = tmp_path / "a.csv"
    c2 = tmp_path / "b.csv"
    c1.write_text("ID,Amt\n1,100\n2,200\n", encoding="utf-8")
    c2.write_text("ID,Amt\n1,100\n2,999\n", encoding="utf-8")
    cdiff = describe_file_difference(c1, c2)
    assert cdiff["kind"] == "delimited"
    assert cdiff["total_diff_cells"] == 1
    assert cdiff["samples"][0]["column"] == "Amt"

    t1 = tmp_path / "a.txt"
    t2 = tmp_path / "b.txt"
    t1.write_text("ID|Desk\n1|FX\n2|EQ\n", encoding="utf-8")
    t2.write_text("ID|Desk\n1|FX\n2|FI\n", encoding="utf-8")
    tdiff = describe_file_difference(t1, t2)
    assert tdiff["kind"] == "delimited"
    assert tdiff["total_diff_cells"] == 1
    assert tdiff["samples"][0]["column"] == "Desk"


def test_fast_workbook_digest_handles_rich_types_sparse_rows_and_10k_scale(tmp_path):
    p_rich = tmp_path / "rich.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "Types"
    ws["A1"] = "Text"
    ws["B1"] = "Int"
    ws["C1"] = "Float"
    ws["D1"] = "Bool"
    ws["E1"] = "Date"
    ws["F1"] = "DateTime"
    ws["G1"] = "Time"
    ws["H1"] = "Formula"
    ws["A2"] = "Zürich €"
    ws["B2"] = 42
    ws["C2"] = 3.14159
    ws["D2"] = True
    ws["E2"] = date(2024, 2, 29)
    ws["F2"] = datetime(2024, 2, 29, 14, 30, 5)
    ws["G2"] = time(9, 15, 0)
    ws["H2"] = "=B2*2"
    # Sparse row 5 (skipping empty rows 3 and 4)
    ws["C5"] = 99
    wb.save(p_rich)
    wb.close()

    # Exact match between fast XML digest and openpyxl snapshot digest
    import hashlib
    from alteryx2python.comparison.workbook import trim_workbook_padding
    from alteryx2python.parity.snapshot import encode_value

    h_fast = fast_workbook_digest(p_rich)
    h_ref = hashlib.sha256()
    for sheet, rows in trim_workbook_padding(workbook_snapshot(p_rich)).items():
        h_ref.update(json.dumps(["SHEET", sheet], ensure_ascii=False).encode("utf-8") + b"\n")
        pending = 0
        for row in rows:
            trimmed = [[k, encode_value(v)] if v is not None else None for k, v in row]
            while trimmed and trimmed[-1] is None:
                trimmed.pop()
            if not trimmed:
                pending += 1
                continue
            if pending:
                h_ref.update(f"EMPTY:{pending}\n".encode("utf-8"))
                pending = 0
            h_ref.update(json.dumps(trimmed, ensure_ascii=False).encode("utf-8") + b"\n")
    assert h_fast == h_ref.hexdigest()

    # 10,000-row streaming smoke + Sensitivity Label invariance
    p_big = tmp_path / "big10k.xlsx"
    write_xlsx(
        p_big,
        pd.DataFrame({
            "ID": [f"ORD-{i:06d}" for i in range(10000)],
            "Dt": ["2024-09-20"] * 10000,
            "Val": [float(i) / 4.0 for i in range(10000)],
        }),
        sheet="Sheet1",
    )
    d1 = fast_workbook_digest(p_big)
    p_labeled = tmp_path / "big10k_labeled.xlsx"
    with ZipFile(p_big, "r") as src, ZipFile(p_labeled, "w") as dst:
        for info in src.infolist():
            dst.writestr(info, src.read(info.filename))
        dst.writestr("docProps/custom.xml", "<Properties/>")
    assert fast_workbook_digest(p_labeled) == d1


def test_excel_cached_formulas_mixed_date_numbers_and_ooxml_empty_cell_parity(tmp_path):
    """Cover cached Excel formula reads, mixed date+int promotion, and all 7 OOXML empty-string encodings."""
    # 1. Cached formula value + mixed datetime/integer column
    p_formula_raw = tmp_path / "formula_mixed_raw.xlsx"
    p_formula = tmp_path / "formula_mixed.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["A", "B", "Sum", "MixedDateNum"])
    ws.append([10, 20, "=A2+B2", datetime(2024, 9, 20)])
    ws.append([5, 7, "=A3+B3", 20240921])
    wb.save(p_formula_raw)
    wb.close()
    with ZipFile(p_formula_raw, "r") as z_in, ZipFile(p_formula, "w") as z_out:
        for info in z_in.infolist():
            raw = z_in.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                raw = raw.replace(b"<f>A2+B2</f><v />", b"<f>A2+B2</f><v>30</v>")
                raw = raw.replace(b"<f>A3+B3</f><v />", b"<f>A3+B3</f><v>12</v>")
            z_out.writestr(info, raw)

    df = read_excel_data(p_formula, sheet_name="Sheet1")
    assert df["Sum"].tolist() == [30, 12]
    assert df["MixedDateNum"].tolist() == ["2024-09-20", "20240921"]

    # 2. All 7 OOXML empty-string encodings match openpyxl workbook_snapshot exactly
    import hashlib
    from alteryx2python.comparison.workbook import trim_workbook_padding
    from alteryx2python.parity.snapshot import encode_value

    p_empty_raw = tmp_path / "empty_variants_raw.xlsx"
    p_empty = tmp_path / "empty_variants.xlsx"
    wb2 = Workbook()
    wb2.active.append(["H"])
    wb2.save(p_empty_raw)
    wb2.close()
    with ZipFile(p_empty_raw, "r") as z_in, ZipFile(p_empty, "w") as z_out:
        for info in z_in.infolist():
            raw = z_in.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                row2 = (
                    b'<row r="2">'
                    b'<c r="A2" t="inlineStr"/>'
                    b'<c r="B2" t="inlineStr"><is/></c>'
                    b'<c r="C2" t="inlineStr"><is><t/></is></c>'
                    b'<c r="D2" t="str"><v/></c>'
                    b'<c r="E2" t="str"/>'
                    b'<c r="F2" t="s"><v>0</v></c>'
                    b'<c r="G2" t="s"/>'
                    b'</row></sheetData>'
                )
                raw = raw.replace(b"</sheetData>", row2)
            elif info.filename == "[Content_Types].xml":
                raw = raw.replace(
                    b"</Types>",
                    b'<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/></Types>',
                )
            elif info.filename == "xl/_rels/workbook.xml.rels":
                raw = raw.replace(
                    b"</Relationships>",
                    b'<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/></Relationships>',
                )
            z_out.writestr(info, raw)
        z_out.writestr(
            "xl/sharedStrings.xml",
            b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="1" uniqueCount="1"><si><t/></si></sst>',
        )

    h_fast = fast_workbook_digest(p_empty)
    h_ref = hashlib.sha256()
    for sheet, rows in trim_workbook_padding(workbook_snapshot(p_empty)).items():
        h_ref.update(json.dumps(["SHEET", sheet], ensure_ascii=False).encode("utf-8") + b"\n")
        for row in rows:
            trimmed = [[k, encode_value(v)] if v is not None else None for k, v in row]
            while trimmed and trimmed[-1] is None:
                trimmed.pop()
            h_ref.update(json.dumps(trimmed, ensure_ascii=False).encode("utf-8") + b"\n")
    assert h_fast == h_ref.hexdigest()
