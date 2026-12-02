"""Fast streaming OOXML (.xlsx/.xlsm) content hasher and structured diff engine.

Uses stdlib ``zipfile`` + C-accelerated ``xml.etree.ElementTree.iterparse`` for ~2.5x+ faster
single-pass hashing and streaming cell comparison on large (100k-500k row) corporate workbooks without
requiring third-party accelerator binaries.
"""
from __future__ import annotations

from collections import Counter
import codecs
import csv
from datetime import date, datetime, time, timedelta
import hashlib
from io import StringIO
from itertools import zip_longest
import json
import math
from pathlib import Path
import posixpath
import re
from typing import Any, Iterator
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from alteryx2python.parity.snapshot import encode_value
from alteryx2python.tools.csv_input import detect_legacy_encoding, protect_quoted_empty_fields
from alteryx2python.tools.table_files import excel_calendar_format, excel_number_format_tokens

_BUILTIN_DATE_FMTS = frozenset({14, 15, 16, 17, 18, 19, 20, 21, 22, 45, 46, 47})
_BUILTIN_TIME_FMTS = frozenset({18, 19, 20, 21, 45, 47})
_DATE_FMT_TOKEN = re.compile(r"[ymdhs]")
_CELL_REF_RE = re.compile(r"^([A-Za-z]+)(\d+)$")
_EXCEL_EPOCH_1900 = datetime(1899, 12, 30)
_EXCEL_EPOCH_1904 = datetime(1904, 1, 1)
_NUMERIC_DIFFS = {"numeric_roundoff", "numeric_string_roundoff"}
_COARSE_DIFFS = _NUMERIC_DIFFS | {"date_cell_representation", "cell_type_representation"}
_NUMERIC_REASON = "only floating-point precision roundoff (absolute 1e-6 or relative 1e-9)"
_COARSE_REASON = "coarse_match: values equivalent; only numeric roundoff / cell representation differs"
_NUMERIC_TEXT = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
_PADDED_NUMBER = re.compile(r"[+-]?0[0-9]")


def _is_date_format_code(code: str | None) -> bool:
    return bool(code and _DATE_FMT_TOKEN.search(excel_number_format_tokens(code)))


def _col_to_index(letters: str) -> int:
    index = 0
    for ch in letters.upper():
        index = index * 26 + (ord(ch) - 64)
    return index - 1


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
    num = float(raw)
    if raw == "-0":
        return num
    if math.isfinite(num) and num.is_integer() and "." not in raw and "e" not in raw.lower():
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
    shared_strings: list[str] = []
    if "xl/sharedStrings.xml" in names:
        with archive.open("xl/sharedStrings.xml") as stream:
            in_rph = False
            chunks: list[str] = []
            for event, elem in ET.iterparse(stream, events=("start", "end")):
                tag = _local(elem.tag)
                if event == "start":
                    if tag == "rPh":
                        in_rph = True
                    elif tag == "si":
                        chunks = []
                else:
                    if tag == "rPh":
                        in_rph = False
                    elif tag == "t" and not in_rph:
                        chunks.append(elem.text or "")
                    elif tag == "si":
                        shared_strings.append("".join(chunks))
                        elem.clear()

    return sheets, epoch_1904, date_styles, shared_strings


def _col_index_from_ref(ref: str) -> int:
    index = 0
    for ch in ref:
        code = ord(ch)
        if 65 <= code <= 90:
            index = index * 26 + (code - 64)
        elif 97 <= code <= 122:
            index = index * 26 + (code - 96)
        else:
            break
    return index - 1


def _iter_sheet_rows(
    archive: ZipFile,
    member: str,
    *,
    epoch_1904: bool,
    date_styles: list[str | None],
    shared_strings: list[str],
) -> Iterator[tuple[int, list[tuple[str, Any] | None]]]:
    """Stream non-trailing rows as ``(1-based row_number, trimmed_cells)``."""
    with archive.open(member) as stream:
        expected_row = 1
        n_styles = len(date_styles)
        n_strings = len(shared_strings)
        ns: str | None = None
        row_tag = c_tag = v_tag = f_tag = is_tag = t_tag = ""
        col_cache: dict[str, int] = {}
        for _, elem in ET.iterparse(stream, events=("end",)):
            tag = elem.tag
            if ns is None:
                ns = tag[: tag.rfind("}") + 1] if "}" in tag else ""
                row_tag = ns + "row"
                c_tag = ns + "c"
                v_tag = ns + "v"
                f_tag = ns + "f"
                is_tag = ns + "is"
                t_tag = ns + "t"
            if tag != row_tag:
                continue
            r_attr = elem.attrib.get("r")
            current_row_num = int(r_attr) if r_attr and r_attr.isdigit() else expected_row
            while expected_row < current_row_num:
                yield expected_row, []
                expected_row += 1

            dense: list[tuple[str, Any] | None] = []
            max_col = -1
            for cell_el in elem:
                if cell_el.tag != c_tag:
                    continue
                attrib = cell_el.attrib
                ref = attrib.get("r")
                if ref:
                    # Extract column letters prefix with memoized lookup
                    i = 0
                    while i < len(ref) and ref[i] >= "A":
                        i += 1
                    col_key = ref[:i]
                    col_idx = col_cache.get(col_key)
                    if col_idx is None:
                        col_idx = _col_index_from_ref(col_key)
                        col_cache[col_key] = col_idx
                else:
                    col_idx = max_col + 1
                cell_type = attrib.get("t")
                style_raw = attrib.get("s", "0")
                temporal_style = None
                if style_raw and style_raw.isdigit():
                    s_i = int(style_raw)
                    temporal_style = date_styles[s_i] if s_i < n_styles else None

                formula_text = None
                val_text = None
                inline_text: str | None = None
                for child in cell_el:
                    ch_tag = child.tag
                    if ch_tag == v_tag:
                        val_text = child.text
                    elif ch_tag == f_tag:
                        formula_text = child.text or ""
                    elif ch_tag == is_tag:
                        if len(child) == 1 and child[0].tag == t_tag:
                            inline_text = child[0].text or ""
                        else:
                            inline_text = "".join(
                                sub.text or "" for sub in [
                                    *child.findall(t_tag), *child.findall(f"{ns}r/{t_tag}"),
                                ]
                            )

                parsed: tuple[str, Any] | None = None
                if cell_type == "s":
                    if val_text is not None:
                        s_idx = int(val_text)
                        parsed = ("s", shared_strings[s_idx] if 0 <= s_idx < n_strings else "")
                elif cell_type == "inlineStr":
                    if inline_text is not None:
                        parsed = ("s", inline_text)
                elif cell_type == "str":
                    if val_text is not None:
                        parsed = ("s", val_text)
                elif cell_type == "b":
                    if val_text is not None:
                        parsed = ("b", val_text in {"1", "true"})
                elif cell_type == "e":
                    if val_text is not None:
                        parsed = ("e", val_text)
                elif cell_type == "d":
                    if val_text is not None:
                        parsed = ("d", _parse_iso_temporal(val_text))
                elif val_text is not None:
                    num = _parse_number(val_text)
                    if temporal_style and math.isfinite(float(num)):
                        parsed = ("d", _excel_serial_to_temporal(float(num), epoch_1904, temporal_style))
                    else:
                        parsed = ("n", num)
                if formula_text is not None:
                    parsed = ("f", ("=" + formula_text, parsed)) if parsed is not None else ("f", "=" + formula_text)

                if parsed is not None:
                    if col_idx == len(dense):
                        dense.append(parsed)
                    elif col_idx > len(dense):
                        dense.extend([None] * (col_idx - len(dense)))
                        dense.append(parsed)
                    else:
                        dense[col_idx] = parsed
                    if col_idx > max_col:
                        max_col = col_idx

            while dense and dense[-1] is None:
                dense.pop()
            yield current_row_num, dense
            expected_row = current_row_num + 1
            elem.clear()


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


def fast_workbook_digest(path: Path) -> str:
    """Compute a deterministic streaming SHA-256 of worksheet cell content (ignoring ZIP/label metadata)."""
    digest = hashlib.sha256()
    dumps = json.dumps
    fast_enc = _fast_encode_value
    with ZipFile(path, "r") as archive:
        sheets, epoch_1904, date_styles, shared_strings = _load_workbook_meta(archive)
        for title, member in sheets:
            digest.update(dumps(["SHEET", title], ensure_ascii=False).encode("utf-8"))
            digest.update(b"\n")
            pending_empty = 0
            for _, row in _iter_sheet_rows(
                archive, member, epoch_1904=epoch_1904, date_styles=date_styles, shared_strings=shared_strings
            ):
                if not row:
                    pending_empty += 1
                    continue
                if pending_empty:
                    digest.update(f"EMPTY:{pending_empty}\n".encode("utf-8"))
                    pending_empty = 0
                encoded = [[cell[0], fast_enc(cell[1])] if cell is not None else None for cell in row]
                digest.update(dumps(encoded, ensure_ascii=False).encode("utf-8"))
                digest.update(b"\n")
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


def diff_workbooks(
    expected_path: Path,
    actual_path: Path,
    *,
    max_samples: int = 15,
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

        for (title, m_exp), (_, m_act) in zip(s_exp, s_act):
            it_exp = _iter_sheet_rows(z_exp, m_exp, epoch_1904=e1904_exp, date_styles=ds_exp, shared_strings=ss_exp)
            it_act = _iter_sheet_rows(z_act, m_act, epoch_1904=e1904_act, date_styles=ds_act, shared_strings=ss_act)

            exp_nonempty_last = 0
            act_nonempty_last = 0
            headers_exp: list[Any] = []
            headers_act: list[Any] = []
            headers_match = True
            col_diffs: dict[str, Counter[str]] = {}
            col_first_row: dict[str, int] = {}
            sheet_diff_cells = 0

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
                    headers_match = len(row_e) == len(row_a) and all(
                        _same_cell(ce, ca) for ce, ca in zip(row_e, row_a)
                    )
                    if not headers_match:
                        sheet_diff_cells += 1
                        total_categories["header_mismatch"] += 1
                        if len(samples) < max_samples:
                            samples.append({
                                "sheet": title,
                                "row": 1,
                                "column": "<header>",
                                "category": "header_mismatch",
                                "alteryx": headers_exp,
                                "python": headers_act,
                            })
                    continue
                for c_idx, (ce, ca) in enumerate(zip_longest(row_e, row_a)):
                    if _same_cell(ce, ca):
                        continue
                    sheet_diff_cells += 1
                    col_name = (
                        str(headers_exp[c_idx])
                        if c_idx < len(headers_exp) and headers_exp[c_idx] is not None
                        else f"Col{c_idx + 1}"
                    )
                    cat = _classify_cell_diff(ce, ca)
                    total_categories[cat] += 1
                    col_diffs.setdefault(col_name, Counter())[cat] += 1
                    col_first_row.setdefault(col_name, idx)
                    if len(samples) < max_samples:
                        samples.append({
                            "sheet": title,
                            "row": idx,
                            "cell": f"{_index_to_col(c_idx)}{idx}",
                            "column": col_name,
                            "category": cat,
                            "alteryx": _fmt_cell(ce),
                            "python": _fmt_cell(ca),
                        })

            summary["sheets"].append({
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
            })
            summary["total_diff_cells"] += sheet_diff_cells

        summary["categories"] = dict(total_categories)
        summary["samples"] = samples
        cats = set(total_categories)
        row_counts_match = all(sheet["rows_alteryx"] == sheet["rows_python"] for sheet in summary["sheets"])
        if (summary["sheets_match"] and summary["vba_match"] and row_counts_match
                and all(sheet["headers_match"] for sheet in summary["sheets"])
                and summary["total_diff_cells"] > 0 and cats <= _COARSE_DIFFS):
            summary["coarse_match_eligible"] = True
            summary["coarse_match_reason"] = _NUMERIC_REASON if cats <= _NUMERIC_DIFFS else _COARSE_REASON
        if not summary["vba_match"]:
            summary["primary_reason"] = "xl/vbaProject.bin differs"
        elif not row_counts_match:
            summary["primary_reason"] = "worksheet row counts differ"
        elif summary["coarse_match_eligible"]:
            summary["primary_reason"] = summary["coarse_match_reason"]
        elif total_categories:
            top_cat, top_n = total_categories.most_common(1)[0]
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


def diff_delimited_files(expected_path: Path, actual_path: Path, *, max_samples: int = 15) -> dict[str, Any]:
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
    for r_idx, (re_row, ra_row) in enumerate(zip_longest(exp_rows[1:], act_rows[1:]), 2):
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
    coarse_reason = None
    if len(exp_rows) != len(act_rows):
        reason = f"row count differs (Alteryx={len(exp_rows)} vs Python={len(act_rows)}, {diff_cells} diff cells)"
    elif diff_cells == 0:
        coarse_reason = "parsed rows match; line endings, BOM, or quoting differ"
        reason = "identical" if expected_bytes == actual_bytes else coarse_reason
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


def describe_file_difference(expected_path: Path, actual_path: Path, *, max_samples: int = 15) -> dict[str, Any]:
    """Return a structured, user-readable diff summary when two output artifacts mismatch."""
    suffix = expected_path.suffix.lower()
    if suffix in {".xlsx", ".xlsm"}:
        return {"kind": "workbook", **diff_workbooks(expected_path, actual_path, max_samples=max_samples)}
    if suffix in {".csv", ".tsv", ".txt"}:
        return diff_delimited_files(expected_path, actual_path, max_samples=max_samples)
    return {
        "kind": "binary",
        "size_alteryx": expected_path.stat().st_size if expected_path.is_file() else None,
        "size_python": actual_path.stat().st_size if actual_path.is_file() else None,
        "primary_reason": f"binary/format content differs ({suffix or 'file'})",
        "samples": [],
    }

