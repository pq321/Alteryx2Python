import json
from datetime import date
from zipfile import ZipFile

from openpyxl import Workbook
import pytest

from alteryx2python.cli import main
from alteryx2python.comparison import fast_xlsx
from alteryx2python.parity.migration import prepare_migration
from alteryx2python.parity.runner import verify_manifest, write_json
from alteryx2python.workflow_generator import WorkflowBuilder


def _write_book(path, rows, *, headers=("ID", "Price"), extra_sheet=False):
    book = Workbook()
    book.active.append(headers)
    for row in rows:
        book.active.append(row)
    if extra_sheet:
        sheet = book.create_sheet("ConSupRep_Data")
        sheet.append(("ID", "Value"))
        sheet.append(("unchanged", 1))
    book.save(path)


@pytest.mark.parametrize("extension", [".xlsx", ".csv"])
def test_preserved_text_requires_declared_boundary_and_unchanged_other_values(tmp_path, extension):
    expected, actual = (tmp_path / (name + extension) for name in ("native", "python"))

    def write(path, text, price):
        if extension == ".xlsx":
            _write_book(path, [(text, price)])
        else:
            path.write_text(f"ID,Price\n{text},{price}\n", encoding="utf-8")

    def accepted(widths=None):
        return fast_xlsx.describe_file_difference(expected, actual, legacy_widths=widths)["coarse_match_eligible"]

    write(expected, "AB", 10)
    write(actual, "ABCD", 10)
    assert not accepted()
    assert not accepted({"ID": 3})
    assert accepted({"ID": 2})
    write(actual, "ABCD", 11)
    assert not accepted({"ID": 2})
    write(actual, "ACCD", 10)
    assert not accepted({"ID": 2})


def test_workbook_exact_row_multiset(tmp_path):
    expected, actual = (tmp_path / name for name in ("native.xlsx", "python.xlsx"))
    _write_book(expected, [("A", 1), ("A", 1), ("B", 2)])
    _write_book(actual, [("B", 2), ("A", 1), ("A", 1)])

    result = fast_xlsx.describe_file_difference(expected, actual)

    assert result["coarse_match_eligible"]
    assert result["primary_reason"] == "row order differs (identical rows and values)"
    assert result["categories"] == {"row_order": 1}
    assert result["total_diff_cells"] == 0
    assert result["samples"] == []
    sheet, = result["sheets"]
    assert sheet["row_order_diff"] and sheet["categories"] == {"row_order": 1}
    assert sheet["diff_cells"] == 0 and sheet["columns_with_diffs"] == []


def test_workbook_row_order_retains_only_production_roundoff(tmp_path, monkeypatch):
    seed, expected, actual = (tmp_path / name for name in ("seed.xlsx", "native.xlsx", "python.xlsx"))
    _write_book(seed, [("A", -11111), ("B", -22222), ("C", 99)], extra_sheet=True)
    with ZipFile(seed) as original, ZipFile(expected, "w") as rewritten:
        for member in original.infolist():
            content = original.read(member)
            if member.filename == "xl/worksheets/sheet1.xml":
                # openpyxl rounds numeric cell serialization to 16 significant digits.
                content = content.replace(b"<v>-11111</v>", b"<v>12.924198669999999</v>")
                content = content.replace(b"<v>-22222</v>", b"<v>35.574956040000004</v>")
            rewritten.writestr(member, content)
    _write_book(actual, [("C", 99), ("B", 35.57495604), ("A", 12.92419867)], extra_sheet=True)
    read_sheet = fast_xlsx._iter_sheet_rows
    reads = []

    def track_reads(archive, member, **kwargs):
        reads.append(member)
        return read_sheet(archive, member, **kwargs)

    monkeypatch.setattr(fast_xlsx, "_iter_sheet_rows", track_reads)
    result = fast_xlsx.diff_workbooks(expected, actual, max_samples=2)

    assert result["coarse_match_eligible"]
    assert result["primary_reason"] == "row order differs and floating-point precision roundoff (absolute 1e-6 or relative 1e-9)"
    assert result["categories"] == {"row_order": 1, "numeric_roundoff": 2}
    assert result["total_diff_cells"] == 2
    sheet, exact = result["sheets"]
    assert sheet["row_order_diff"] and sheet["diff_cells"] == 2
    assert sheet["columns_with_diffs"] == [
        {"column": "Price", "diff_rows": 2, "first_row": 2, "categories": {"numeric_roundoff": 2}},
    ]
    assert exact["diff_cells"] == 0 and not exact.get("row_order_diff")
    assert reads.count("xl/worksheets/sheet1.xml") == 4
    assert reads.count("xl/worksheets/sheet2.xml") == 2
    assert {(s["cell"], s["category"], s["alteryx"], s["python"]) for s in result["samples"]} == {
        ("B2", "numeric_roundoff", "('n', 12.924198669999999)", "('n', 12.92419867)"),
        ("B3", "numeric_roundoff", "('n', 35.574956040000004)", "('n', 35.57495604)"),
    }


def test_workbook_row_order_with_date_representation(tmp_path):
    expected, actual = (tmp_path / name for name in ("native.xlsx", "python.xlsx"))
    _write_book(expected, [("A", date(2024, 9, 20)), ("B", date(2024, 12, 6))], headers=("ID", "Day"))
    _write_book(actual, [("B", "2024-12-06"), ("A", "2024-09-20")], headers=("ID", "Day"))

    result = fast_xlsx.diff_workbooks(expected, actual)

    assert result["coarse_match_eligible"]
    assert result["primary_reason"] == "row order differs and formatting/precision representation differences"
    assert result["categories"] == {"row_order": 1, "date_cell_representation": 2}


@pytest.mark.parametrize(
    "rows,headers",
    [
        ([("B", 20), ("A", 1), ("A", 1)], ("ID", "Price")),
        ([("B", 2), ("A", 1), ("B", 2)], ("ID", "Price")),
        ([("B", 2), ("A", 1), ("A", 1)], ("Price", "ID")),
        ([("B", 2), ("A", 1)], ("ID", "Price")),
    ],
    ids=["value", "duplicate-multiplicity", "header-order", "row-count"],
)
def test_workbook_rejects_material_difference(tmp_path, rows, headers):
    expected, actual = (tmp_path / name for name in ("native.xlsx", "python.xlsx"))
    _write_book(expected, [("A", 1), ("A", 1), ("B", 2)])
    _write_book(actual, rows, headers=headers)

    result = fast_xlsx.diff_workbooks(expected, actual)

    assert not result["coarse_match_eligible"]
    assert "row_order" not in result["categories"]
    assert result["total_diff_cells"] > 0
    assert not result["sheets"][0].get("row_order_diff")


@pytest.mark.parametrize(
    "value,category",
    [("12.924198669999999", None), ("12.92419867", "numeric_string_roundoff"), ("15", "value_mismatch")],
)
def test_delimited_row_order(tmp_path, value, category):
    expected, actual = (tmp_path / name for name in ("native.csv", "python.csv"))
    expected.write_bytes(b"ID,Price\nA,12.924198669999999\nB,99\n")
    actual.write_bytes(f"ID,Price\nB,99\nA,{value}\n".encode())

    result = fast_xlsx.diff_delimited_files(expected, actual)

    if category == "value_mismatch":
        assert not result["coarse_match_eligible"]
        assert "row_order" not in result["categories"]
        return
    assert result["coarse_match_eligible"] and result["row_order_diff"]
    assert result["primary_reason"].startswith("row order differs")
    categories = {"row_order": 1}
    if category:
        categories[category] = 1
    assert result["categories"] == categories
    assert result["total_diff_cells"] == int(category is not None)
    assert [s["category"] for s in result["samples"]] == ([category] if category else [])


def test_delimited_row_order_keeps_null_and_missing_field_distinct(tmp_path):
    expected, actual = (tmp_path / name for name in ("native.csv", "python.csv"))
    expected.write_bytes(b"ID,Value\nA,\nB,99\n")
    actual.write_bytes(b'ID,Value\nB,99\nA,""\n')

    result = fast_xlsx.diff_delimited_files(expected, actual)

    assert result["coarse_match_eligible"] and result["row_order_diff"]
    assert result["categories"] == {"row_order": 1, "null_vs_empty_string": 1}
    actual.write_bytes(b"ID,Value\nB,99\nA\n")
    assert not fast_xlsx.diff_delimited_files(expected, actual)["coarse_match_eligible"]
    actual.write_bytes(b'ID,Value\nA,""\nB,99\n')
    assert not fast_xlsx.diff_delimited_files(expected, actual)["coarse_match_eligible"]


def test_delimited_residual_rows_sort_by_value_within_rounding_bucket(tmp_path):
    expected, actual = (tmp_path / name for name in ("native.csv", "python.csv"))
    expected.write_bytes(b"Price\n1.000000\n1.000003\n")
    actual.write_bytes(b"Price\n1.00000301\n1000000.01e-6\n")

    result = fast_xlsx.diff_delimited_files(expected, actual)

    assert result["coarse_match_eligible"]
    assert result["categories"] == {"row_order": 1, "numeric_string_roundoff": 2}


def test_target_delivery_reports_row_order_coarse_match(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["ID", "Value"], [["A", "north"], ["B", "south"]])
    sink = builder._node("DbFileOutput", '<File FileFormat="25">result.xlsx|||Sheet$</File>', (300, 100))
    builder.connect(source, sink)
    workflow = tmp_path / "workflow.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(workflow, case, include_probes=False, target_backend=True)
    native = case / "native"
    manifest = verify_manifest(native)
    output = native / manifest["sink_files"][str(sink)]
    _write_book(output, [("B", "south"), ("A", "north")], headers=("ID", "Value"))
    write_json(case / "designer-run.json", [{
        "workflow": str(native / manifest["instrumented_file"]),
        "status": "outputs_ready",
        "output_files": [str(output)],
    }])

    assert main(["demo", "compare", "--case", str(case)]) == 0

    delivery = case / "compare"
    report = json.loads((delivery / "acceptance.json").read_bytes())
    assert report["status"] == "coarse_match"
    assert report["business_pass"] is True
    sink_report, = report["sinks"]
    assert {target["status"] for target in sink_report["targets"].values()} == {"coarse_match"}
    assert "row_order_diff=True" in (delivery / "comparison-summary.md").read_text(encoding="utf-8")
    assert main(["demo", "deliver", "--case", str(case), "--paths-only"]) == 0
    assert "Business result **PASSED**" in (delivery / "delivery-summary.md").read_text(encoding="utf-8")
