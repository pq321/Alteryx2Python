"""Compare Excel sheet structure, cell values and formula text."""

import math

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter


def workbook_snapshot(path):
    workbook = load_workbook(path, read_only=True, data_only=False)
    try:
        sheets = {}
        for sheet in workbook.worksheets:
            # Designer's range overwrite can add cells without updating the dimension.
            sheet.reset_dimensions()
            rows = [
                [(cell.data_type, cell.value) if cell.value is not None else (None, None) for cell in row]
                for row in sheet.iter_rows()
            ]
            width = max(map(len, rows), default=0)
            for row in rows:
                row.extend([(None, None)] * (width - len(row)))
            sheets[sheet.title] = rows
        return sheets
    finally:
        workbook.close()

def trim_workbook_padding(sheets):
    # Excel writers omit different amounts of trailing padding in sparse sheets.
    for rows in sheets.values():
        for row in rows:
            while row and row[-1] == (None, None):
                row.pop()
        while rows and not rows[-1]:
            rows.pop()
    return sheets


def _excel_numeric_roundoff(left, right, *, abs_tol=1e-6, rel_tol=1e-9):
    if left[0] != "n" or right[0] != "n":
        return False
    a, b = left[1], right[1]
    if not isinstance(a, float) and not isinstance(b, float):
        return False
    if not math.isfinite(a) or not math.isfinite(b):
        return False
    diff = abs(a - b)
    if diff <= max(math.ulp(a), math.ulp(b)) and format(a, ".15g") == format(b, ".15g"):
        return True
    return diff <= max(abs_tol, max(abs(a), abs(b)) * rel_tol)


def workbook_roundoff_summary(expected_path, actual_path, *, abs_tol=1e-6, rel_tol=1e-9):
    """Count floating-point cells within roundoff tolerance when no material difference exists."""
    expected = trim_workbook_padding(workbook_snapshot(expected_path))
    actual = trim_workbook_padding(workbook_snapshot(actual_path))
    if list(expected) != list(actual):
        return None
    roundoff_cells = 0
    max_abs_diff = 0.0
    roundoff_sheets: list[str] = []
    sample_cells: list[str] = []
    for sheet, before in expected.items():
        after = actual[sheet]
        if len(before) != len(after):
            return None
        header_row = before[0] if before else []
        sheet_had_diff = False
        for row_number, (left, right) in enumerate(zip(before, after), 1):
            if left == right:
                continue
            for index in range(max(len(left), len(right))):
                one = left[index] if index < len(left) else (None, None)
                two = right[index] if index < len(right) else (None, None)
                if one == two:
                    continue
                if not _excel_numeric_roundoff(one, two, abs_tol=abs_tol, rel_tol=rel_tol):
                    return None
                roundoff_cells += 1
                sheet_had_diff = True
                max_abs_diff = max(max_abs_diff, abs(float(one[1]) - float(two[1])))
                if len(sample_cells) < 10:
                    coord = f"{sheet}!{get_column_letter(index + 1)}{row_number}"
                    if row_number > 1 and index < len(header_row) and header_row[index][1]:
                        coord = f"{coord} ({header_row[index][1]})"
                    sample_cells.append(coord)
        if sheet_had_diff:
            roundoff_sheets.append(sheet)
    return {
        "roundoff_cells": roundoff_cells,
        "max_abs_diff": max_abs_diff,
        "roundoff_sheets": roundoff_sheets,
        "sample_cells": sample_cells,
    }


def first_workbook_difference(expected_path, actual_path, *, allow_excel_roundoff=False):
    expected = trim_workbook_padding(workbook_snapshot(expected_path))
    actual = trim_workbook_padding(workbook_snapshot(actual_path))
    if list(expected) != list(actual):
        return {"dimension": "sheets", "expected": list(expected), "actual": list(actual)}
    for sheet, before in expected.items():
        after = actual[sheet]
        if len(before) != len(after):
            return {"dimension": "sheet_rows", "sheet": sheet, "expected": len(before), "actual": len(after)}
        for row_number, (left, right) in enumerate(zip(before, after), 1):
            if left == right:
                continue
            for index in range(max(len(left), len(right))):
                one = left[index] if index < len(left) else (None, None)
                two = right[index] if index < len(right) else (None, None)
                if one != two and not (allow_excel_roundoff and _excel_numeric_roundoff(one, two)):
                    return {
                        "dimension": "cell", "sheet": sheet,
                        "cell": f"{get_column_letter(index + 1)}{row_number}",
                        "expected": {"type": one[0], "value": repr(one[1])},
                        "actual": {"type": two[0], "value": repr(two[1])},
                    }
    return None
