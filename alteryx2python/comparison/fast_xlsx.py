"""Fast streaming OOXML (.xlsx/.xlsm) content hasher and structured diff engine.

Streams worksheet values with stdlib ZIP and Expat parsing.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
import codecs
import csv
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from functools import lru_cache
import hashlib
from io import StringIO
from itertools import islice, repeat, zip_longest
import json
from json.encoder import encode_basestring
import math
from pathlib import Path
import posixpath
import re
from typing import Any, Iterator
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from alteryx2python.parity.snapshot import encode_value
from alteryx2python.tools.csv_input import detect_legacy_encoding, protect_quoted_empty_fields
from alteryx2python.tools.dbfileinput import _iter_ooxml_cells, _ooxml_shared_strings
from alteryx2python.tools.table_files import excel_calendar_format, excel_number_format_tokens

_BUILTIN_DATE_FMTS = frozenset({14, 15, 16, 17, 18, 19, 20, 21, 22, 45, 46, 47})
_BUILTIN_TIME_FMTS = frozenset({18, 19, 20, 21, 45, 47})
_DATE_FMT_TOKEN = re.compile(r"[ymdhs]")
_EXCEL_EPOCH_1900 = datetime(1899, 12, 30)
_EXCEL_EPOCH_1904 = datetime(1904, 1, 1)
_NUMERIC_DIFFS = {"numeric_roundoff", "numeric_string_roundoff"}
_WIDTH_REASON = "Python preserved text beyond the declared Alteryx field width"
_COARSE_DIFFS = _NUMERIC_DIFFS | {"date_cell_representation", "cell_type_representation"}
# Preserve the ordered null/empty verdict, but allow the representation difference after reordering.
_ROW_ORDER_COARSE_DIFFS = _COARSE_DIFFS | {"null_vs_empty_string"}
_NUMERIC_REASON = "only floating-point precision roundoff (absolute 1e-6 or relative 1e-9)"
_COARSE_REASON = "coarse_match: values equivalent; only numeric roundoff / cell representation differs"
_NUMERIC_TEXT = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
_PADDED_NUMBER = re.compile(r"[+-]?0[0-9]")
_NAN_CELL = ("n", math.nan)


def _is_date_format_code(code: str | None) -> bool:
    return bool(code and _DATE_FMT_TOKEN.search(excel_number_format_tokens(code)))


def _index_to_col(index: int) -> str:
    n = index + 1
    out = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def _excel_serial_to_temporal(value: float, epoch_1904: bool, style: str) -> datetime | time | timedelta:
    if style == "elapsed":
        return timedelta(milliseconds=round(value * 86_400_000))
    epoch = _EXCEL_EPOCH_1904 if epoch_1904 else _EXCEL_EPOCH_1900
    days, frac = divmod(value, 1)
    fraction = timedelta(milliseconds=round(frac * 86_400_000))
    if 0 <= value < 1 and fraction.days == 0 and (not epoch_1904 or style == "clock"):
        return (epoch + fraction).time()
    if not epoch_1904 and 0 < value < 60:
        # The 1900 calendar reserves a serial for the nonexistent February 29.
        days += 1
    return epoch + timedelta(days=days) + fraction


def _parse_iso_temporal(raw: str) -> datetime | date | time | str:
    text = raw.strip()
    try:
        if "T" in text or " " in text:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        if "-" in text:
            d = date.fromisoformat(text)
            return datetime(d.year, d.month, d.day)
        if ":" in text:
            return time.fromisoformat(text)
    except ValueError:
        pass
    return raw


def _parse_number(raw: str) -> int | float:
    if raw != "-0" and len(raw) < 309 and "." not in raw and "e" not in raw and "E" not in raw:
        try:
            return int(raw)
        except ValueError:
            pass
    num = float(raw)
    if raw != "-0" and math.isfinite(num) and num.is_integer() and "." not in raw and "e" not in raw.lower():
        return int(raw)
    return num


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _load_workbook_meta(archive: ZipFile) -> tuple[list[tuple[str, str]], bool, list[str | None], list[str]]:
    names = set(archive.namelist())
    # 1. Workbook sheets & 1904 epoch
    wb_root = ET.fromstring(archive.read("xl/workbook.xml"))
    epoch_1904 = False
    for elem in wb_root.iter():
        if _local(elem.tag) == "workbookPr":
            epoch_1904 = elem.attrib.get("date1904", "").lower() in {"1", "true"}
            break

    rels: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in names:
        rel_root = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        for elem in rel_root:
            if _local(elem.tag) == "Relationship":
                rid = elem.attrib.get("Id")
                target = elem.attrib.get("Target", "")
                if rid and target:
                    target_clean = posixpath.normpath(target.lstrip("/") if target.startswith("/") else "xl/" + target)
                    rels[rid] = target_clean

    sheets: list[tuple[str, str]] = []
    for elem in wb_root.iter():
        if _local(elem.tag) == "sheet":
            title = elem.attrib.get("name", "")
            rid = None
            for k, v in elem.attrib.items():
                if _local(k) == "id":
                    rid = v
                    break
            target = rels.get(rid or "", "")
            if target not in names:
                raise ValueError(f"Missing worksheet part for {title!r}")
            sheets.append((title, target))

    # 2. Styles -> date style index lookup
    date_styles: list[str | None] = []
    if "xl/styles.xml" in names:
        style_root = ET.fromstring(archive.read("xl/styles.xml"))
        custom_fmts: dict[int, str] = {}
        for elem in style_root.iter():
            tag = _local(elem.tag)
            if tag == "numFmt":
                try:
                    fid = int(elem.attrib["numFmtId"])
                except (KeyError, ValueError):
                    continue
                code = elem.attrib.get("formatCode", "")
                if _is_date_format_code(code):
                    custom_fmts[fid] = "calendar" if excel_calendar_format(code) else "clock"
                if re.search(r"\[(?:h+|m+|s+)\]", code, re.IGNORECASE):
                    custom_fmts[fid] = "elapsed"
        for elem in style_root.iter():
            if _local(elem.tag) == "cellXfs":
                for xf in elem:
                    if _local(xf.tag) == "xf":
                        try:
                            fid = int(xf.attrib.get("numFmtId", "0"))
                        except ValueError:
                            fid = 0
                        if fid == 46:
                            date_styles.append("elapsed")
                        elif fid in _BUILTIN_TIME_FMTS:
                            date_styles.append("clock")
                        else:
                            date_styles.append("calendar" if fid in _BUILTIN_DATE_FMTS else custom_fmts.get(fid))
                break

    # 3. Shared strings
    shared_strings = _ooxml_shared_strings(archive, "xl/sharedStrings.xml") if "xl/sharedStrings.xml" in names else []
    return sheets, epoch_1904, date_styles, shared_strings


def _iter_sheet_rows(
    archive: ZipFile,
    member: str,
    *,
    epoch_1904: bool,
    date_styles: list[str | None],
    shared_strings: list[str],
    compare: bool = False,
) -> Iterator[tuple[int, list[tuple[str, Any] | None], int]]:
    """Stream dense rows and, for diffs, the numeric distinctions Python equality ignores."""
    expected_row = 1
    styles = {str(index): kind for index, kind in enumerate(date_styles) if kind}
    n_strings = len(shared_strings)
    for number, cells in _iter_ooxml_cells(archive, member, formulas=True):
        while expected_row < number:
            yield expected_row, [], 0
            expected_row += 1
        dense: list[tuple[str, Any] | None] = []
        numeric_repr = 0
        for index, kind, style, raw, formula in cells:
            parsed = None
            if raw is not None:
                if kind == "n" or kind not in {"s", "inlineStr", "str", "b", "e", "d"}:
                    value = _parse_number(raw)
                    style = style or "0"
                    if len(style) > 1 and style[0] == "0" and style.isdigit():
                        style = style.lstrip("0") or "0"
                    temporal_style = styles.get(style)
                    if temporal_style and math.isfinite(value):
                        parsed = ("d", _excel_serial_to_temporal(float(value), epoch_1904, temporal_style))
                    else:
                        parsed = ("n", value)
                        if compare and type(value) is float:
                            flags = 2 if value == 0 and raw.lstrip().startswith("-") else 1
                            numeric_repr |= flags << (index * 2)
                elif kind == "s":
                    string_index = int(raw)
                    parsed = ("s", shared_strings[string_index] if 0 <= string_index < n_strings else "")
                elif kind in {"inlineStr", "str"}:
                    parsed = ("s", raw)
                elif kind == "b":
                    parsed = ("b", raw in {"1", "true"})
                elif kind == "e":
                    parsed = ("e", raw)
                else:
                    parsed = ("d", _parse_iso_temporal(raw))
            if formula is not None:
                parsed = ("f", ("=" + formula, parsed)) if parsed is not None else ("f", "=" + formula)
            if index < len(dense):
                dense[index] = parsed
            else:
                if index > len(dense):
                    dense.extend([None] * (index - len(dense)))
                dense.append(parsed)
        yield number, dense, numeric_repr
        expected_row = number + 1


def _fast_encode_value(value: Any) -> dict[str, Any]:
    """Exact type-switched fast path for ``encode_value`` avoiding ABC isinstance checks."""
    t = type(value)
    if t is str:
        return {"kind": "string", "value": value}
    if t is int:
        return {"kind": "int", "value": str(value)}
    if t is float:
        return {"kind": "float", "value": "nan" if math.isnan(value) else value.hex()}
    if t is bool:
        return {"kind": "bool", "value": value}
    if t is tuple:
        formula, (kind, cached) = value
        return {"kind": "formula", "value": [formula, kind, _fast_encode_value(cached)]}
    return encode_value(value)


@lru_cache(maxsize=4096)
def _string_digest_token(kind: str, value: str) -> str:
    return f'["{kind}", {{"kind": "string", "value": {encode_basestring(value)}}}]'


def _cell_digest_token(cell: tuple[str, Any] | None) -> str:
    # Use exactly the separators, escaping and value tags of the original JSON digest.
    if cell is None:
        return "null"
    kind, value = cell
    value_type = type(value)
    if value_type is int:
        return f'["{kind}", {{"kind": "int", "value": "{value}"}}]'
    if value_type is float:
        token = value.hex()
        return f'["{kind}", {{"kind": "float", "value": "{token}"}}]'
    if value_type is str:
        if len(value) < 128:
            return _string_digest_token(kind, value)
        return f'["{kind}", {{"kind": "string", "value": {encode_basestring(value)}}}]'
    if value_type is bool:
        token = "true" if value else "false"
        return f'["{kind}", {{"kind": "bool", "value": {token}}}]'
    return json.dumps([kind, _fast_encode_value(value)], ensure_ascii=False)


def fast_workbook_digest(path: Path) -> str:
    """Compute a deterministic streaming SHA-256 of worksheet cell content (ignoring ZIP/label metadata)."""
    digest = hashlib.sha256()
    dumps = json.dumps
    with ZipFile(path, "r") as archive:
        sheets, epoch_1904, date_styles, shared_strings = _load_workbook_meta(archive)
        for title, member in sheets:
            digest.update(dumps(["SHEET", title], ensure_ascii=False).encode("utf-8"))
            digest.update(b"\n")
            pending_empty = 0
            for _, row, _ in _iter_sheet_rows(
                archive, member, epoch_1904=epoch_1904, date_styles=date_styles, shared_strings=shared_strings
            ):
                if not row:
                    pending_empty += 1
                    continue
                if pending_empty:
                    digest.update(f"EMPTY:{pending_empty}\n".encode("utf-8"))
                    pending_empty = 0
                encoded = ", ".join(map(_cell_digest_token, row))
                digest.update(f"[{encoded}]\n".encode("utf-8"))
        if path.suffix.lower() == ".xlsm" and "xl/vbaProject.bin" in archive.namelist():
            digest.update(b"VBA:")
            digest.update(hashlib.sha256(archive.read("xl/vbaProject.bin")).digest())
    return digest.hexdigest()


def _date_iso(cell: tuple[str, Any] | None) -> str | None:
    if cell is None:
        return None
    kind, val = cell
    if kind == "d":
        if isinstance(val, datetime):
            if val.hour == 0 and val.minute == 0 and val.second == 0 and val.microsecond == 0:
                return val.date().isoformat()
            return val.isoformat(sep=" ")
        if isinstance(val, date):
            return val.isoformat()
        if isinstance(val, time):
            return val.isoformat()
        return str(val)
    if kind == "s":
        temporal = _parse_iso_temporal(val)
        if not isinstance(temporal, str):
            return _date_iso(("d", temporal))
    return None


def _numeric_values_close(a: Any, b: Any) -> bool:
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(a) and math.isfinite(b) and abs(a - b) <= max(1e-6, max(abs(a), abs(b)) * 1e-9)


def _numeric_text_roundoff(a: str, b: str) -> bool:
    return (
        any(mark in a or mark in b for mark in ".eE")
        and not (_PADDED_NUMBER.match(a) or _PADDED_NUMBER.match(b))
        and _NUMERIC_TEXT.fullmatch(a) is not None
        and _NUMERIC_TEXT.fullmatch(b) is not None
        and _numeric_values_close(a, b)
    )


def _classify_cell_diff(left: tuple[str, Any] | None, right: tuple[str, Any] | None) -> str:
    if (left is None and right == ("s", "")) or (right is None and left == ("s", "")):
        return "null_vs_empty_string"
    if left is None or right is None:
        return "value_mismatch"
    lk, lv = left
    rk, rv = right
    if "d" in {lk, rk} and {lk, rk} <= {"s", "d"} and _date_iso(left) == _date_iso(right):
        return "date_cell_representation"
    if lk == rk == "s" and _numeric_text_roundoff(lv, rv):
        return "numeric_string_roundoff"
    if lk == rk == "n" and (type(lv) is float or type(rv) is float) and _numeric_values_close(lv, rv):
        return "numeric_roundoff"
    if "s" in {lk, rk} and {lk, rk} <= {"s", "n", "b"} and lk != rk and str(lv) == str(rv):
        return "cell_type_representation"
    return "value_mismatch"


def _fmt_cell(cell: tuple[str, Any] | None) -> str:
    if cell is None:
        return "None"
    kind, val = cell
    if isinstance(val, (datetime, date, time)):
        return f"({kind!r}, {val.isoformat()!r})"
    text = repr(val)
    if len(text) > 64:
        text = text[:61] + "..."
    return f"({kind!r}, {text})"


def _same_cell(left: tuple[str, Any] | None, right: tuple[str, Any] | None) -> bool:
    if left is None or right is None:
        return left is right
    lk, lv = left
    rk, rv = right
    if lk != rk or type(lv) is not type(rv):
        return False
    if lk == "n" and type(lv) is float:
        if lv == rv == 0:
            return math.copysign(1, lv) == math.copysign(1, rv)
        return lv == rv or (math.isnan(lv) and math.isnan(rv))
    if lk == "f" and isinstance(lv, tuple):
        return lv[0] == rv[0] and _same_cell(lv[1], rv[1])
    return lv == rv


@dataclass(frozen=True, slots=True)
class _IndexedRow:
    cells: tuple[tuple[str, Any] | None, ...]
    number: int = field(compare=False)


def _workbook_data_rows(
    rows: Iterator[tuple[int, list[tuple[str, Any] | None], int]], last_row: int,
) -> Iterator[_IndexedRow]:
    # Tuple equality gives equal int/float values the same key without casting large integers.
    # Use one NaN object across both sides so equal NaN cells also cancel.
    for number, cells, _ in islice(rows, 1, last_row):
        while cells and cells[-1] is None:
            cells.pop()
        for index, cell in enumerate(cells):
            if cell is None:
                continue
            kind, value = cell
            if kind == "n" and type(value) is float and math.isnan(value):
                cells[index] = _NAN_CELL
            elif kind == "f":
                # Cached formula results keep their exact types and numeric representations.
                cells[index] = ("f", _cell_digest_token(cell))
        yield _IndexedRow(tuple(cells), number)


def _coarse_row_sort_key(row: _IndexedRow) -> tuple:
    stable = []
    numeric = []
    for cell in row.cells:
        if cell is None or cell == ("s", ""):
            stable.append(("s", ""))
            continue
        kind, value = cell
        if kind == "n" or (kind == "s" and _NUMERIC_TEXT.fullmatch(value) and not _PADDED_NUMBER.match(value)):
            number = float(value)
            if math.isfinite(number):
                stable.append(("n", ""))
                numeric.append(number)
                continue
        temporal = _date_iso(cell)
        stable.append(("s", temporal if temporal is not None else str(value)))
    while stable and stable[-1] == ("s", ""):
        stable.pop()
    # Group stable identifiers first, even when a numeric field precedes them in the file.
    return tuple(stable), tuple(round(number, 5) for number in numeric), tuple(numeric), repr(row.cells)


def _row_order_diff(
    expected: Iterable[_IndexedRow],
    actual: Iterable[_IndexedRow],
    headers: list[Any],
    max_samples: int,
    *,
    sheet: str | None = None,
) -> dict[str, Any] | None:
    counts_expected, counts_actual = Counter(expected), Counter(actual)
    only_expected = counts_expected - counts_actual
    only_actual = counts_actual - counts_expected
    del counts_expected, counts_actual
    if only_expected.total() != only_actual.total():
        return None

    def sorted_rows(counts: Counter[_IndexedRow]) -> Iterator[_IndexedRow]:
        for row in sorted(counts, key=_coarse_row_sort_key):
            yield from repeat(row, counts[row])

    categories: Counter[str] = Counter()
    columns: dict[str, Counter[str]] = {}
    first_rows: dict[str, int] = {}
    samples: list[dict[str, Any]] = []
    for left, right in zip(sorted_rows(only_expected), sorted_rows(only_actual)):
        if sheet is None and len(left.cells) != len(right.cells):
            return None
        for index, (ce, ca) in enumerate(zip_longest(left.cells, right.cells)):
            if _same_cell(ce, ca):
                continue
            category = _classify_cell_diff(ce, ca)
            if category not in _ROW_ORDER_COARSE_DIFFS:
                return None
            col = str(headers[index]) if index < len(headers) and headers[index] is not None else f"Col{index + 1}"
            categories[category] += 1
            columns.setdefault(col, Counter())[category] += 1
            first_rows[col] = min(first_rows.get(col, left.number), left.number)
            if len(samples) < max_samples:
                sample = {"row": left.number, "column": col, "category": category}
                if sheet is None:
                    sample.update(alteryx=repr(ce[1] if ce is not None else None), python=repr(ca[1] if ca is not None else None))
                else:
                    sample.update(sheet=sheet, cell=f"{_index_to_col(index)}{left.number}",
                                  alteryx=_fmt_cell(ce), python=_fmt_cell(ca))
                samples.append(sample)

    return {
        "row_order_diff": True,
        "diff_cells": categories.total(),
        "categories": {"row_order": 1, **categories},
        "columns_with_diffs": [
            {"column": col, "diff_rows": counts.total(), "first_row": first_rows[col], "categories": dict(counts)}
            for col, counts in sorted(columns.items(), key=lambda item: (-item[1].total(), item[0]))
        ],
        "samples": samples,
    }


def _row_order_reason(categories: set[str]) -> str:
    if not categories:
        return "row order differs (identical rows and values)"
    if categories <= _NUMERIC_DIFFS:
        return "row order differs and " + _NUMERIC_REASON.removeprefix("only ")
    return "row order differs and formatting/precision representation differences"


def _widths_by_column(headers, widths):
    if not widths:
        return {}
    counts = Counter(headers)
    return {i: widths[name] for i, name in enumerate(headers) if name in widths and counts[name] == 1}


def _preserved_text(expected, actual, width):
    """Require the exact legacy boundary. A shared prefix alone proves nothing."""
    return (isinstance(expected, str) and isinstance(actual, str)
            and bool(expected) and str(len(expected)) == str(width)
            and len(actual) > len(expected) and actual.startswith(expected))


def diff_workbooks(
    expected_path: Path,
    actual_path: Path,
    *,
    max_samples: int = 15,
    legacy_widths: dict | None = None,
) -> dict[str, Any]:
    """Stream-compare two ``.xlsx``/``.xlsm`` workbooks and produce an actionable diagnostic summary."""
    with ZipFile(expected_path, "r") as z_exp, ZipFile(actual_path, "r") as z_act:
        s_exp, e1904_exp, ds_exp, ss_exp = _load_workbook_meta(z_exp)
        s_act, e1904_act, ds_act, ss_act = _load_workbook_meta(z_act)

        exp_names = [name for name, _ in s_exp]
        act_names = [name for name, _ in s_act]
        summary: dict[str, Any] = {
            "sheets_expected": exp_names,
            "sheets_actual": act_names,
            "sheets_match": exp_names == act_names,
            "vba_match": True,
            "sheets": [],
            "total_diff_cells": 0,
            "categories": {},
            "samples": [],
            "coarse_match_eligible": False,
            "coarse_match_reason": None,
        }
        if expected_path.suffix.lower() == ".xlsm" or actual_path.suffix.lower() == ".xlsm":
            vba_exp = z_exp.read("xl/vbaProject.bin") if "xl/vbaProject.bin" in z_exp.namelist() else None
            vba_act = z_act.read("xl/vbaProject.bin") if "xl/vbaProject.bin" in z_act.namelist() else None
            summary["vba_match"] = vba_exp == vba_act

        if exp_names != act_names:
            summary["primary_reason"] = f"sheets differ: Alteryx={exp_names} vs Python={act_names}"
            return summary

        total_categories: Counter[str] = Counter()
        samples: list[dict[str, Any]] = []
        all_coarse = True

        for (title, m_exp), (_, m_act) in zip(s_exp, s_act):
            it_exp = _iter_sheet_rows(z_exp, m_exp, epoch_1904=e1904_exp, date_styles=ds_exp, shared_strings=ss_exp, compare=True)
            it_act = _iter_sheet_rows(z_act, m_act, epoch_1904=e1904_act, date_styles=ds_act, shared_strings=ss_act, compare=True)

            exp_nonempty_last = 0
            act_nonempty_last = 0
            headers_exp: list[Any] = []
            headers_act: list[Any] = []
            headers_match = True
            widths = {}
            col_diffs: dict[str, Counter[str]] = {}
            col_first_row: dict[str, int] = {}
            sheet_diff_cells = 0
            sheet_categories: Counter[str] = Counter()
            sheet_samples: list[dict[str, Any]] = []
            sample_budget = max_samples - len(samples)

            for idx, (item_e, item_a) in enumerate(zip_longest(it_exp, it_act), 1):
                row_e = item_e[1] if item_e is not None else []
                row_a = item_a[1] if item_a is not None else []
                if row_e:
                    exp_nonempty_last = idx
                if row_a:
                    act_nonempty_last = idx
                if idx == 1:
                    headers_exp = [c[1] if c is not None else None for c in row_e]
                    headers_act = [c[1] if c is not None else None for c in row_a]
                    if len(s_exp) == 1:
                        widths = _widths_by_column(headers_exp, legacy_widths)
                    headers_match = len(row_e) == len(row_a) and all(
                        _same_cell(ce, ca) for ce, ca in zip(row_e, row_a)
                    )
                    if not headers_match:
                        sheet_diff_cells += 1
                        sheet_categories["header_mismatch"] += 1
                        if len(sheet_samples) < sample_budget:
                            sheet_samples.append({
                                "sheet": title,
                                "row": 1,
                                "column": "<header>",
                                "category": "header_mismatch",
                                "alteryx": headers_exp,
                                "python": headers_act,
                            })
                    continue
                repr_match = (item_e[2] if item_e else 0) == (item_a[2] if item_a else 0)
                if repr_match and row_e == row_a:
                    continue
                for c_idx, (ce, ca) in enumerate(zip_longest(row_e, row_a)):
                    if (repr_match and ce == ca) or _same_cell(ce, ca):
                        continue
                    sheet_diff_cells += 1
                    col_name = (
                        str(headers_exp[c_idx])
                        if c_idx < len(headers_exp) and headers_exp[c_idx] is not None
                        else f"Col{c_idx + 1}"
                    )
                    cat = _classify_cell_diff(ce, ca)
                    if (c_idx in widths and ce and ca and ce[0] == ca[0] == "s"
                            and _preserved_text(ce[1], ca[1], widths[c_idx])):
                        cat = "preserved_text"
                    sheet_categories[cat] += 1
                    col_diffs.setdefault(col_name, Counter())[cat] += 1
                    col_first_row.setdefault(col_name, idx)
                    if len(sheet_samples) < sample_budget:
                        sheet_samples.append({
                            "sheet": title,
                            "row": idx,
                            "cell": f"{_index_to_col(c_idx)}{idx}",
                            "column": col_name,
                            "category": cat,
                            "alteryx": _fmt_cell(ce),
                            "python": _fmt_cell(ca),
                        })

            sheet = {
                "sheet": title,
                "rows_alteryx": exp_nonempty_last,
                "rows_python": act_nonempty_last,
                "headers_match": headers_match,
                "column_count_alteryx": len(headers_exp),
                "column_count_python": len(headers_act),
                "diff_cells": sheet_diff_cells,
                "columns_with_diffs": [
                    {
                        "column": col,
                        "diff_rows": sum(counts.values()),
                        "first_row": col_first_row[col],
                        "categories": dict(counts),
                    }
                    for col, counts in sorted(col_diffs.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))
                ],
            }
            row_order = None
            if (headers_match and exp_nonempty_last == act_nonempty_last
                    and not sheet_categories.keys() <= _ROW_ORDER_COARSE_DIFFS):
                re_exp = _iter_sheet_rows(z_exp, m_exp, epoch_1904=e1904_exp, date_styles=ds_exp, shared_strings=ss_exp)
                re_act = _iter_sheet_rows(z_act, m_act, epoch_1904=e1904_act, date_styles=ds_act, shared_strings=ss_act)
                row_order = _row_order_diff(
                    _workbook_data_rows(re_exp, exp_nonempty_last),
                    _workbook_data_rows(re_act, act_nonempty_last),
                    headers_exp, sample_budget, sheet=title,
                )
            if row_order is not None:
                sheet_samples = row_order.pop("samples")
                sheet_categories = Counter(row_order["categories"])
                sheet.update(row_order)
            else:
                all_coarse &= sheet_categories.keys() <= _COARSE_DIFFS | {"preserved_text"}
            summary["sheets"].append(sheet)
            summary["total_diff_cells"] += sheet["diff_cells"]
            total_categories.update(sheet_categories)
            samples.extend(sheet_samples)

        summary["categories"] = dict(total_categories)
        summary["samples"] = samples
        cats = set(total_categories)
        row_counts_match = all(sheet["rows_alteryx"] == sheet["rows_python"] for sheet in summary["sheets"])
        if (summary["sheets_match"] and summary["vba_match"] and row_counts_match
                and all(sheet["headers_match"] for sheet in summary["sheets"])
                and cats and all_coarse):
            summary["coarse_match_eligible"] = True
            if "preserved_text" in cats:
                summary["coarse_match_reason"] = _WIDTH_REASON
            elif "row_order" in cats:
                summary["coarse_match_reason"] = _row_order_reason(cats - {"row_order"})
            else:
                summary["coarse_match_reason"] = _NUMERIC_REASON if cats <= _NUMERIC_DIFFS else _COARSE_REASON
        if not summary["vba_match"]:
            summary["primary_reason"] = "xl/vbaProject.bin differs"
        elif not row_counts_match:
            summary["primary_reason"] = "worksheet row counts differ"
        elif summary["coarse_match_eligible"]:
            summary["primary_reason"] = summary["coarse_match_reason"]
        elif total_categories:
            top_cat, top_n = next((cat, count) for cat, count in total_categories.most_common() if cat != "row_order")
            diff_col_count = sum(len(s["columns_with_diffs"]) for s in summary["sheets"])
            if diff_col_count:
                summary["primary_reason"] = f"{top_cat} ({top_n} cells across {diff_col_count} column(s))"
            else:
                summary["primary_reason"] = f"{top_cat} ({top_n})"
        else:
            summary["primary_reason"] = "identical"
        return summary


def _decode_delimited_file(data: bytes, path: Path) -> str:
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return data.decode("utf-32")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return data.decode(detect_legacy_encoding(data[:65536], exc, path))


def _delimited_rows(text: str, delimiter: str) -> list[list[str | None]]:
    text, empty_token = protect_quoted_empty_fields(text, delimiter)
    return [
        ["" if cell == empty_token else cell or None for cell in row]
        for row in csv.reader(StringIO(text, newline=""), delimiter=delimiter, strict=True)
    ]


def _delimited_data_rows(rows: list[list[str | None]]) -> Iterator[_IndexedRow]:
    for number, row in enumerate(islice(rows, 1, None), 2):
        yield _IndexedRow(tuple(("s", cell) if cell is not None else None for cell in row), number)


def diff_delimited_files(expected_path: Path, actual_path: Path, *, max_samples: int = 15,
                         legacy_widths: dict | None = None) -> dict[str, Any]:
    """Compare parsed delimited records, retaining line breaks inside quoted fields."""
    expected_bytes, actual_bytes = expected_path.read_bytes(), actual_path.read_bytes()
    expected_text = _decode_delimited_file(expected_bytes, expected_path)
    actual_text = _decode_delimited_file(actual_bytes, actual_path)
    delimiter = "\t" if expected_path.suffix.lower() == ".tsv" else ","
    if expected_path.suffix.lower() != ".tsv":
        candidates = (",", "\t", "|", ";")
        delimiter = max(candidates, key=lambda candidate: len(next(
            csv.reader(StringIO(expected_text, newline=""), delimiter=candidate), (),
        )))
    exp_rows = _delimited_rows(expected_text, delimiter)
    act_rows = _delimited_rows(actual_text, delimiter)
    headers_e = exp_rows[0] if exp_rows else []
    headers_a = act_rows[0] if act_rows else []
    widths = _widths_by_column(headers_e, legacy_widths)
    samples: list[dict[str, Any]] = []
    categories: Counter[str] = Counter()
    col_counts: dict[str, Counter[str]] = {}
    col_first_row: dict[str, int] = {}
    diff_cells = 0
    if headers_e != headers_a:
        diff_cells += 1
        categories["header_mismatch"] += 1
        if max_samples > 0:
            samples.append({
                "row": 1,
                "column": "<header>",
                "category": "header_mismatch",
                "alteryx": headers_e,
                "python": headers_a,
            })
    for r_idx, (re_row, ra_row) in enumerate(zip_longest(islice(exp_rows, 1, None), islice(act_rows, 1, None)), 2):
        if re_row == ra_row:
            continue
        exp_fields, act_fields = re_row or (), ra_row or ()
        for c_idx, (ve, va) in enumerate(zip_longest(exp_fields, act_fields)):
            missing_field = c_idx >= min(len(exp_fields), len(act_fields))
            if ve == va and not missing_field:
                continue
            diff_cells += 1
            col = (headers_e[c_idx] if c_idx < len(headers_e) else None) or f"Col{c_idx + 1}"
            category = (
                "value_mismatch" if missing_field else
                _classify_cell_diff(("s", ve) if ve is not None else None, ("s", va) if va is not None else None)
            )
            if c_idx in widths and _preserved_text(ve, va, widths[c_idx]):
                category = "preserved_text"
            categories[category] += 1
            col_counts.setdefault(col, Counter())[category] += 1
            col_first_row.setdefault(col, r_idx)
            if len(samples) < max_samples:
                samples.append({
                    "row": r_idx,
                    "column": col,
                    "category": category,
                    "alteryx": repr(ve),
                    "python": repr(va),
                })
    if headers_e == headers_a and len(exp_rows) == len(act_rows) and not categories.keys() <= _ROW_ORDER_COARSE_DIFFS:
        row_order = _row_order_diff(_delimited_data_rows(exp_rows), _delimited_data_rows(act_rows), headers_e, max_samples)
        if row_order is not None:
            reason = _row_order_reason(set(row_order["categories"]) - {"row_order"})
            return {
                "kind": "delimited",
                "rows_alteryx": len(exp_rows),
                "rows_python": len(act_rows),
                "headers_match": True,
                "total_diff_cells": row_order["diff_cells"],
                "coarse_match_eligible": True,
                "coarse_match_reason": reason,
                "primary_reason": reason,
                **row_order,
            }
    coarse_reason = None
    if len(exp_rows) != len(act_rows):
        reason = f"row count differs (Alteryx={len(exp_rows)} vs Python={len(act_rows)}, {diff_cells} diff cells)"
    elif diff_cells == 0:
        coarse_reason = "parsed rows match; line endings, BOM, or quoting differ"
        reason = "identical" if expected_bytes == actual_bytes else coarse_reason
    elif headers_e == headers_a and "preserved_text" in categories and set(categories) <= _NUMERIC_DIFFS | {"preserved_text"}:
        reason = coarse_reason = _WIDTH_REASON
    elif headers_e == headers_a and set(categories) == {"numeric_string_roundoff"}:
        reason = coarse_reason = _NUMERIC_REASON
    else:
        reason = f"{diff_cells} differing cell(s) across {len(col_counts)} column(s)"
    return {
        "kind": "delimited",
        "rows_alteryx": len(exp_rows),
        "rows_python": len(act_rows),
        "headers_match": headers_e == headers_a,
        "total_diff_cells": diff_cells,
        "categories": dict(categories),
        "coarse_match_eligible": coarse_reason is not None,
        "coarse_match_reason": coarse_reason,
        "columns_with_diffs": [
            {"column": col, "diff_rows": sum(counts.values()), "first_row": col_first_row[col],
             "categories": dict(counts)}
            for col, counts in sorted(col_counts.items(), key=lambda item: -sum(item[1].values()))
        ],
        "samples": samples,
        "primary_reason": reason,
    }


def describe_file_difference(expected_path: Path, actual_path: Path, *, max_samples: int = 15,
                             legacy_widths: dict | None = None) -> dict[str, Any]:
    """Return a structured, user-readable diff summary when two output artifacts mismatch."""
    suffix = expected_path.suffix.lower()
    if suffix in {".xlsx", ".xlsm"}:
        return {"kind": "workbook", **diff_workbooks(expected_path, actual_path, max_samples=max_samples, legacy_widths=legacy_widths)}
    if suffix in {".csv", ".tsv", ".txt"}:
        return diff_delimited_files(expected_path, actual_path, max_samples=max_samples, legacy_widths=legacy_widths)
    return {
        "kind": "binary",
        "size_alteryx": expected_path.stat().st_size if expected_path.is_file() else None,
        "size_python": actual_path.stat().st_size if actual_path.is_file() else None,
        "primary_reason": f"binary/format content differs ({suffix or 'file'})",
        "samples": [],
    }

