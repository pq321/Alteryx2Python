"""Value contracts exercised through isolated -O0/-O2 target packages."""
from datetime import date, datetime, time
from decimal import Decimal
import json
import math
from pathlib import Path
import subprocess
import sys
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils.datetime import MAC_EPOCH
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from alteryx2python.cli import main
from alteryx2python.comparison.fast_xlsx import diff_delimited_files, diff_workbooks, fast_workbook_digest
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parity.migration import prepare_migration
from alteryx2python.parity.runner import verify_manifest, write_json
from alteryx2python.parity.target_delivery import verify_target_receipt
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.tools.csv_input import read_delimited_file
from alteryx2python.tools.dbfileinput import read_excel_data
from alteryx2python.tools.dbfileoutput import write_delimited_table, write_xlsx
from alteryx2python.tools.table_files import read_structured_file
from alteryx2python.workflow_generator import WorkflowBuilder
from alteryx2python.yxdb_file import read_yxdb_records
from alteryx2python.yxdb_writer import write_yxdb_table


TEXT_VALUES = (
    "123456789012345678", "000345", "1E5", "NA", "N/A", "NULL", "null", "NaN",
    "None", "True", "False", "Zürich € 中文", ' quotes " and ,\t|  ',
    "first\r\nsecond\nthird", "#N/A", "#DIV/0!", "#VALUE!", "#REF!", "=1+2", "", None,
)
LARGE_INTEGER = 2**53 + 1
AMOUNTS = (24992001.38, 50033509.39)
RAW_AMOUNTS = ("24992001.379999999", "50033509.390000001")
SHEET_XML = "xl/worksheets/sheet1.xml"
VBA = "xl/vbaProject.bin"


def _rewrite(source, target, changes, extra=None):
    with ZipFile(source) as original, ZipFile(target, "w") as updated:
        for member in original.infolist():
            content = original.read(member)
            if member.filename in changes:
                content = changes[member.filename](content)
            updated.writestr(member, content)
        for name, content in (extra or {}).items():
            updated.writestr(name, content)


def _workbook(path, rows, *, epoch=None, title="Sheet1"):
    book = Workbook()
    if epoch is not None:
        book.epoch = epoch
    book.active.title = title
    for row in rows:
        book.active.append(row)
    book.save(path)
    book.close()


def _copy_table(builder, stem, suffix, code, *, input_options="", output_options=""):
    selector = "|||Sheet1$" if suffix in {".xlsx", ".xlsm"} else ""
    src = builder._node(
        "DbFileInput", f'<File FileFormat="{code}">{stem}{suffix}{selector}</File>'
        f"<FormatSpecificOptions>{input_options}</FormatSpecificOptions>", (100, 100),
    )
    dst = builder._node(
        "DbFileOutput", f'<File FileFormat="{code}">out-{stem}{suffix}{selector}</File>'
        f"<FormatSpecificOptions>{output_options}</FormatSpecificOptions>", (300, 100),
    )
    builder.connect(src, dst)
    return str(dst)


def _workflow(builder, path, *, amp=True):
    root = ET.fromstring(builder.render())
    ET.SubElement(root.find("Properties"), "RunWithE2", value=str(amp))
    path.write_text(ET.tostring(root, encoding="unicode"), encoding="utf-8")
    return XmlWorkflowParser().parse(path)


def _excel_fixture(directory, suffix):
    source = directory / "seed.xlsx"
    book = Workbook()
    if suffix == ".xlsm":
        book.epoch = MAC_EPOCH
    sheet = book.active
    sheet.title = "Sheet1"
    sheet.append([
        "Literal", "Date and str", "Date and int", "Datetime and str", "Time and str",
        "Bool and str", "Int and str", "Float and str", "Pure date", "Pure number",
        "Error", "All null", None, "Literal", "Cached number", "Cached string",
        "Cached date", "Cached bool", "Negative zero", "Empty",
    ])
    for idx, literal in enumerate(TEXT_VALUES):
        sheet.append(["explicit-empty" if literal == "" else literal])
        cell = sheet.cell(idx + 2, 1)
        if literal is not None:
            cell.data_type = "s"
    first = (
        date(2024, 9, 20), date(2024, 9, 20), datetime(2024, 9, 20, 14, 5, 6, 123000),
        time(9, 15, 7, 250000), True, 35, AMOUNTS[0], date(1900, 1, 1), 4.25,
    )
    second = (
        "case", 20240921, "case", "case", "case", "case", "case", date(1900, 3, 1), 2,
    )
    for row, values in enumerate((first, second), 2):
        for column, value in enumerate(values, 2):
            sheet.cell(row, column, value)
    for row, value in enumerate(("#N/A", "#DIV/0!", "#VALUE!", "#REF!"), 2):
        sheet.cell(row, 11, value)
    sheet["M2"] = "blank header"
    sheet["N2"] = "duplicate header"
    for address in ("O2", "P2", "Q2", "R2"):
        sheet[address] = "=1"
    sheet["Q2"].number_format = "yyyy-mm-dd"
    sheet["S2"] = -0.0
    sheet["T2"] = "explicit-empty"
    book.save(source)
    book.close()

    def cache(xml):
        root = ET.fromstring(xml)
        ns = root.tag.split("}")[0] + "}"
        root.find(ns + "dimension").set("ref", "A1:A1")
        for address, kind, value in (
            ("O2", "n", "8.125"), ("P2", "str", "cached"), ("Q2", "n", "45555"),
            ("R2", "b", "1"), ("S2", "n", "-0"), ("H2", "n", RAW_AMOUNTS[0]),
        ):
            cell = root.find(f".//{ns}c[@r='{address}']")
            cell.set("t", kind)
            cell.find(ns + "v").text = value
        for element in root.iter(ns + "t"):
            if element.text == "explicit-empty":
                element.text = ""
            elif element.text and element.text.startswith("first"):
                element.text = "explicit-linebreaks"
        return ET.tostring(root, encoding="utf-8").replace(
            b"explicit-linebreaks", b"first&#13;&#10;second&#10;third",
        )

    target = directory / f"excel{suffix}"
    _rewrite(source, target, {SHEET_XML: cache})
    source.unlink()
    return target


def _assert_excel_output(path, source):
    frame = read_excel_data(path)
    assert frame.columns.tolist()[11:14] == ["All null", "F13", "Literal2"]
    assert frame["All null"].isna().all()
    assert frame["Literal"].tolist() == [
        value.replace("\r\n", "\n") if isinstance(value, str) else value for value in TEXT_VALUES[:-1]
    ]
    assert frame.iloc[:2, 1:8].to_numpy().tolist() == [
        ["2024-09-20", "2024-09-20", "2024-09-20 14:05:06.123000", "09:15:07.250000", "True", "35", "24992001.38"],
        ["case", "20240921", "case", "case", "case", "case", "case"],
    ]
    with path.open("rb") as stream, source.open("rb") as input_stream:
        output_book = load_workbook(stream, data_only=True)
        source_book = load_workbook(input_stream, data_only=True)
        sheet = output_book.active
        assert sheet["I2"].value == datetime(1900, 1, 1)
        assert sheet["I3"].value == datetime(1900, 3, 1)
        assert sheet["J2"].value == 4.25 and sheet["J2"].data_type == "n"
        assert [(sheet[f"K{i}"].data_type, sheet[f"K{i}"].value) for i in range(2, 6)] == [
            ("e", value) for value in ("#N/A", "#DIV/0!", "#VALUE!", "#REF!")
        ]
        assert [sheet[f"A{i}"].data_type for i in range(16, 21)] == ["s"] * 5
        assert [sheet[f"{col}2"].value for col in "OPQR"] == [
            8.125, "cached", source_book.active["Q2"].value, True,
        ]
        assert sheet["R2"].data_type == "b"
        assert sheet["S2"].value == 0 and math.copysign(1, sheet["S2"].value) < 0
        assert sheet["T2"].value == ""
        output_book.close()
        source_book.close()


@pytest.mark.parametrize("level", [0, 2])
def test_standalone_file_value_matrix(tmp_path, level):
    builder = WorkflowBuilder()
    excel_paths = [_excel_fixture(tmp_path, suffix) for suffix in (".xlsx", ".xlsm")]
    for source in excel_paths:
        _copy_table(builder, "excel", source.suffix, "25")
    _workbook(tmp_path / "empty.xlsx", [("Empty",)])
    _copy_table(builder, "empty", ".xlsx", "25")

    for suffix, delimiter in ((".csv", ","), (".tsv", "\t")):
        source = tmp_path / f"text{suffix}"
        lines = [f"Literal{delimiter}{delimiter}Literal{delimiter}All null"]
        for i, value in enumerate(TEXT_VALUES):
            text = "" if value is None else '"' + value.replace('"', '""') + '"'
            lines.append(delimiter.join((text, f"R{i}", "", "")))
        source.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8-sig"))
        configured_delimiter = r"\t" if delimiter == "\t" else delimiter
        options = f"<Delimeter>{configured_delimiter}</Delimeter><CodePage>65001</CodePage>"
        _copy_table(builder, "text", suffix, "0", input_options=options, output_options=options)
        (tmp_path / f"empty{suffix}").write_text(f"Empty{delimiter}Empty\n", encoding="utf-8")
        _copy_table(builder, "empty", suffix, "0", input_options=options, output_options=options)

    records = [
        {"Literal": value, "Exact": LARGE_INTEGER if i == 0 else None, "Round": AMOUNTS[0] if i == 0 else None,
         "Zero": -0.0 if i == 0 else None, "Bool": (True, False, None)[i % 3], "All null": None}
        for i, value in enumerate(TEXT_VALUES)
    ]
    (tmp_path / "values.json").write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "empty.json").write_text("[]", encoding="utf-8")
    for stem in ("values", "empty"):
        _copy_table(builder, stem, ".json", "54", input_options="<ReadStructured>True</ReadStructured>")

    parquet_records = [dict(record, Day=date(1900, 1, 1), Clock=time(18, 30, 5),
                            Infinite=math.inf, NullFloat=None) for record in records]
    table = pa.Table.from_pylist(parquet_records)
    null_index = table.column_names.index("NullFloat")
    table = table.set_column(null_index, "NullFloat", pa.nulls(len(records), type=pa.float64()))
    table = table.append_column("NaN", pa.array([math.nan, *([None] * (len(records) - 1))]))
    pq.write_table(table, tmp_path / "values.parquet")
    pq.write_table(table.slice(0, 0), tmp_path / "empty.parquet")
    for stem in ("values", "empty"):
        _copy_table(builder, stem, ".parquet", "79")

    yxdb = pd.DataFrame.from_records(records).astype(object)
    yxdb["Exact"] = pd.Series([record["Exact"] for record in records], dtype=object)
    yxdb["Day"] = date(1900, 3, 1)
    yxdb["Clock"] = time(18, 30, 5)
    yxdb["Fixed"] = Decimal("123456789012345.6789")
    yxdb["Infinite"] = -math.inf
    kinds = {
        "Literal": ("V_WString", 100), "Exact": ("Int64", 8), "Round": ("Double", 8),
        "Zero": ("Double", 8), "Bool": ("Bool", 1), "All null": ("V_WString", 10),
        "Day": ("Date", 10), "Clock": ("Time", 8), "Fixed": ("FixedDecimal", 21),
        "Infinite": ("Double", 8),
    }
    yxdb.attrs["alteryx_schema"] = [
        {"name": name, "type": kind, "size": size, **({"scale": 4} if name == "Fixed" else {})}
        for name, (kind, size) in kinds.items()
    ]
    write_yxdb_table(tmp_path / "values.yxdb", yxdb)
    write_yxdb_table(tmp_path / "empty.yxdb", yxdb.iloc[:0])
    for stem in ("values", "empty"):
        _copy_table(builder, stem, ".yxdb", "19", output_options="<WriteCompatibleVersion>True</WriteCompatibleVersion>")

    workflow = _workflow(builder, tmp_path / "matrix.yxmd")
    package = tmp_path / "package"
    ModularPackageGenerator().generate(workflow, optimization_level=level).write(package)
    output = tmp_path / "out"
    entry = (
        "import runpy, sys\n"
        "sys.path.insert(0, sys.argv.pop(1))\n"
        "runpy.run_module('package', run_name='__main__', alter_sys=True)\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", entry, str(tmp_path), "--input-dir", str(tmp_path),
         "--output-dir", str(output), "--log-level", "OFF"],
        cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stderr
    for source in excel_paths:
        _assert_excel_output(output / f"out-excel{source.suffix}", source)
    empty_excel = read_excel_data(output / "out-empty.xlsx")
    assert empty_excel.empty and empty_excel.columns.tolist() == ["Empty"]
    for suffix, delimiter in ((".csv", ","), (".tsv", "\t")):
        text = read_delimited_file(output / f"out-text{suffix}", delimiter=delimiter, dtype=str)
        assert text.columns.tolist() == ["Literal", "Field_2", "Literal2", "All null"]
        literals = text["Literal"].astype(object)
        assert literals.where(literals.notna(), None).tolist() == list(TEXT_VALUES)
        assert text["All null"].isna().all()
        empty = read_delimited_file(output / f"out-empty{suffix}", delimiter=delimiter)
        assert empty.empty and empty.columns.tolist() == ["Empty", "Empty2"]
    actual_json = json.loads((output / "out-values.json").read_bytes())
    assert actual_json == records and math.copysign(1, actual_json[0]["Zero"]) < 0
    assert json.loads((output / "out-empty.json").read_bytes()) == []
    actual_table = pq.read_table(output / "out-values.parquet")
    for field in ("Exact", "NullFloat", "NaN"):
        assert actual_table.schema.field(field).type == table.schema.field(field).type
    assert math.isnan(actual_table["NaN"][0].as_py()) and actual_table["NaN"].null_count == len(records) - 1
    actual_parquet = actual_table.drop(["NaN"]).to_pylist()
    assert actual_parquet == parquet_records and math.copysign(1, actual_parquet[0]["Zero"]) < 0
    empty_parquet = pq.read_table(output / "out-empty.parquet")
    assert empty_parquet.num_rows == 0 and empty_parquet.schema.equals(table.schema, check_metadata=False)
    schema, actual_yxdb = read_yxdb_records(output / "out-values.yxdb")
    assert len(actual_yxdb) == len(records)
    assert [row[0] for row in actual_yxdb] == list(TEXT_VALUES)
    assert [field["name"] for field in schema] == list(yxdb.columns)
    assert actual_yxdb[0][1:] == [
        LARGE_INTEGER, AMOUNTS[0], -0.0, True, None, datetime(1900, 3, 1), "18:30:05",
        Decimal("123456789012345.6789"), -math.inf,
    ]
    assert math.copysign(1, actual_yxdb[0][3]) < 0
    assert read_yxdb_records(output / "out-empty.yxdb") == (schema, [])


@pytest.mark.parametrize("finding", ["roundoff", "id", "amount", "empty", "rows", "headers"])
def test_demo_compare_preserves_target_diff_evidence(tmp_path, capsys, finding):
    columns = ("Key", "Value")
    if finding == "roundoff":
        columns = ("Key", "Amount text", "Float", "Day")
        target_rows = [("R1", str(AMOUNTS[0]), 1.25000000001, datetime(2024, 9, 20)),
                       ("R2", str(AMOUNTS[1]), 3.25, datetime(2024, 12, 6))]
        native_rows = [("R1", RAW_AMOUNTS[0], 1.25, "2024-09-20"),
                       ("R2", RAW_AMOUNTS[1], 3.25, "2024-12-06")]
        status = "coarse_match"
        categories = {"numeric_string_roundoff": 2, "numeric_roundoff": 1, "date_cell_representation": 2}
    else:
        target_rows, native_rows, category = {
            "id": ([("R1", "123")], [("R1", "00123")], "value_mismatch"),
            "amount": ([("R1", 100.50)], [("R1", 100.00)], "value_mismatch"),
            "empty": ([("R1", None)], [("R1", "")], "null_vs_empty_string"),
            "rows": ([("R1", 100)], [("R1", 100), ("R2", 100)], "value_mismatch"),
            "headers": ([("R1", 100)], [("R1", 100)], "header_mismatch"),
        }[finding]
        status = "mismatch"
        categories = {category: 2 if finding == "rows" else 1}

    _workbook(tmp_path / "source.xlsx", [columns, *target_rows])
    builder = WorkflowBuilder()
    sink = _copy_table(builder, "source", ".xlsx", "25")
    flow = tmp_path / "comparison.yxmd"
    _workflow(builder, flow, amp=False)
    case = tmp_path / "case"
    prepare_migration(flow, case, include_probes=False, target_backend=True)
    native = case / "native"
    manifest = verify_manifest(native)
    native_path = native / manifest["sink_files"][sink]
    write_xlsx(native_path, pd.DataFrame(
        native_rows, columns=("Key", "Other") if finding == "headers" else columns, dtype=object,
    ))
    write_json(case / "designer-run.json", [{
        "status": "outputs_ready", "workflow": str(native / manifest["instrumented_file"]),
        "output_files": [str(native_path)],
    }])
    assert main(["demo", "compare", "--case", str(case)]) == 1
    assert f"[3/4 COMPARE] {status.replace('_', ' ').upper()}" in capsys.readouterr().out
    report_path = Path(json.loads((case / "presentation-result.json").read_bytes())["report"])
    report = json.loads(report_path.read_bytes())
    assert report["status"] == status
    row, = report["sinks"]
    assert set(row["targets"]) == {"o2"}
    for target in row["targets"].values():
        assert target["status"] == status
        assert target["diff"]["categories"] == categories
        assert target["diff"]["coarse_match_eligible"] is (finding == "roundoff")
        if finding == "roundoff":
            assert target["reason"] == target["diff"]["coarse_match_reason"]
            samples = target["diff"]["samples"]
            assert RAW_AMOUNTS[0] in samples[0]["alteryx"] and str(AMOUNTS[0]) in samples[0]["python"]
    if finding == "roundoff":
        verify_target_receipt(case, report)
        write_xlsx(Path(row["targets"]["o2"]["path"]), pd.DataFrame({"Different": [1]}))
        with pytest.raises(ValueError, match="Target output changed"):
            verify_target_receipt(case, report)


@pytest.mark.parametrize("suffix,delimiter", [(".csv", ","), (".tsv", "\t"), (".txt", "|")])
def test_delimited_coarse_and_material_differences(tmp_path, suffix, delimiter):
    expected = tmp_path / f"native{suffix}"
    actual = tmp_path / f"target{suffix}"
    header = f"ID{delimiter}Value{delimiter}Note"
    expected.write_bytes((f'{header}\r\n00123{delimiter}{RAW_AMOUNTS[0]}{delimiter}"two\r\nlines"\r\n').encode("utf-8-sig"))
    equivalent = f'{header}\n"00123"{delimiter}{RAW_AMOUNTS[0]}{delimiter}"two\r\nlines"\n'
    actual.write_bytes(equivalent.encode())
    result = diff_delimited_files(expected, actual)
    assert result["total_diff_cells"] == 0 and result["coarse_match_eligible"]
    clean = equivalent.replace(RAW_AMOUNTS[0], str(AMOUNTS[0]))
    actual.write_bytes(clean.encode())
    result = diff_delimited_files(expected, actual)
    assert result["categories"] == {"numeric_string_roundoff": 1} and result["coarse_match_eligible"]
    for changed in (
        clean.replace("00123", "123"), clean.replace("two\r\nlines", "twolines"),
        clean.replace("Value", "New value"), clean + "\n",
        clean.replace(str(AMOUNTS[0]), "100.50"),
    ):
        actual.write_bytes(changed.encode())
        assert not diff_delimited_files(expected, actual)["coarse_match_eligible"]
    expected.write_bytes(f"ID{delimiter}Value\nR1{delimiter}\n".encode())
    actual.write_bytes(f'ID{delimiter}Value\nR1{delimiter}""\n'.encode())
    assert diff_delimited_files(expected, actual)["categories"] == {"null_vs_empty_string": 1}


def test_roundoff_guardrails_on_raw_numeric_cells(tmp_path):
    left, right = tmp_path / "left.xlsx", tmp_path / "right.xlsx"
    _workbook(left, [("ID", "Number", "Numeric text"), ("00123", 3, "3")])
    _rewrite(left, right, {SHEET_XML: lambda data: data.replace(b"<v>3</v>", b"<v>3.0</v>")
                           .replace(b">3</t>", b">3.0</t>")})
    diff = diff_workbooks(left, right)
    assert diff["coarse_match_eligible"] and diff["categories"] == {
        "numeric_roundoff": 1, "numeric_string_roundoff": 1,
    }
    assert "floating-point precision roundoff" in diff["primary_reason"]


def test_fast_digest_covers_spreadsheet_value_and_container_parts(tmp_path):
    def save(path, epoch):
        book = Workbook()
        if epoch is not None:
            book.epoch = epoch
        sheet = book.active
        sheet["A1"] = "Zürich 中文"
        sheet["AA2"] = datetime(1900, 1, 1)
        sheet["BA2"] = datetime(1900, 3, 1)
        sheet["AA3"] = time(17, 15, 3, 132000)
        sheet["BA3"] = "#DIV/0!"
        sheet["C4"] = "=1"
        sheet["AA5"] = datetime(1904, 1, 1)
        sheet["BA5"] = time(0, 0)
        book.save(path)
        book.close()

    windows = tmp_path / "windows.xlsx"
    mac = tmp_path / "mac.xlsx"
    save(windows, None)
    save(mac, MAC_EPOCH)
    assert fast_workbook_digest(windows) == fast_workbook_digest(mac)
    mac_frame = read_excel_data(mac, header=None)
    assert mac_frame.iloc[4, 26] == datetime(1904, 1, 1)
    assert mac_frame.iloc[4, 52] == time(0, 0)

    def patch_sheet(data):
        root = ET.fromstring(data)
        namespace = root.tag.split("}")[0] + "}"
        root.find(namespace + "dimension").set("ref", "A1:A1")
        cell = root.find(f".//{namespace}c[@r='A1']")
        cell.set("t", "s")
        cell.remove(cell[0])
        ET.SubElement(cell, namespace + "v").text = "0"
        return ET.tostring(root, encoding="utf-8")

    rich = tmp_path / "shared.xlsx"
    sst = ('<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
           '<si><r><t xml:space="preserve">Zürich </t></r><r><t>中文</t></r>'
           '<rPh sb="7" eb="9"><t>zhongwen</t></rPh></si></sst>').encode()
    _rewrite(windows, rich, {SHEET_XML: patch_sheet}, {"xl/sharedStrings.xml": sst})
    assert fast_workbook_digest(windows) == fast_workbook_digest(rich)

    cache_a, cache_b = tmp_path / "cache-a.xlsx", tmp_path / "cache-b.xlsx"
    for path, cache in ((cache_a, b"1"), (cache_b, b"2")):
        _rewrite(windows, path, {SHEET_XML: lambda data: data.replace(
            b"<f>1</f><v></v>", b"<f>1</f><v>" + cache + b"</v>",
        ).replace(b"<f>1</f><v />", b"<f>1</f><v>" + cache + b"</v>")})
    assert fast_workbook_digest(cache_a) != fast_workbook_digest(cache_b)
    assert diff_workbooks(cache_a, cache_b)["categories"] == {"value_mismatch": 1}

    macro_a, macro_b = tmp_path / "macro-a.xlsm", tmp_path / "macro-b.xlsm"
    _rewrite(windows, macro_a, {}, {VBA: b"VBA A"})
    _rewrite(windows, macro_b, {}, {VBA: b"VBA B"})
    assert fast_workbook_digest(macro_a) != fast_workbook_digest(macro_b)
    assert diff_workbooks(macro_a, macro_b)["vba_match"] is False
    assert diff_workbooks(macro_a, macro_b)["coarse_match_eligible"] is False
    other_sheet = tmp_path / "other.xlsx"
    _workbook(other_sheet, [("Column",), (100,)], title="Other")
    assert diff_workbooks(windows, other_sheet)["coarse_match_eligible"] is False


def test_file_value_edge_policies(tmp_path):
    text_path = tmp_path / "headerless.csv"
    write_delimited_table(
        text_path, pd.DataFrame({"x": ['a,"b\r\nc"', "", None, -0.0, math.inf, math.nan]}),
        header=False, delimiter=",", line_ending="\r\n", encoding="utf-8",
    )
    parsed = read_delimited_file(text_path, header=None, dtype=str)[0].astype(object)
    assert parsed.where(parsed.notna(), None).tolist() == ['a,"b\r\nc"', "", None, "-0.0", "inf", None]
    text_path.write_bytes(b"ID,Decimal\r\n123456789012345678,1.2345678901234567\r\n,2.5\r\n")
    parsed = read_delimited_file(text_path)
    assert parsed.iloc[0].tolist() == ["123456789012345678", 1.2345678901234567]
    text_path.write_bytes(b"")
    assert read_delimited_file(text_path).empty

    workbook = tmp_path / "special.xlsx"
    write_xlsx(workbook, pd.DataFrame({"Key": ["a", "b", "c", "d"],
                                     "Value": [-0.0, math.inf, math.nan, -math.inf]}))
    sheet = load_workbook(workbook, data_only=True).active
    assert math.copysign(1, sheet["B2"].value) < 0
    assert [sheet[f"B{i}"].value for i in (3, 4, 5)] == ["inf", None, "-inf"]
    json_path = tmp_path / "values.json"
    json_path.write_text('[{"ID":"000345","N":9007199254740993},{"ID":"NaN","N":null}]', encoding="utf-8")
    structured = read_structured_file(json_path, "json", None)
    assert structured.values.tolist() == [["000345", LARGE_INTEGER], ["NaN", None]]
