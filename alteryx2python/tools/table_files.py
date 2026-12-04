"""File families and wildcard input rules shared by runtime and delivery."""

from __future__ import annotations

import os
import re
from pathlib import Path, PureWindowsPath


EXCEL_SUFFIXES = (".xlsx", ".xlsm")
FILE_FORMATS = {
    "0": "csv", "6": "excel", "8": "excel", "19": "yxdb", "25": "excel",
    "54": "json", "56": "excel", "59": "parquet",
}
SUFFIX_FORMATS = {
    ".csv": "csv", ".tsv": "csv", ".txt": "csv", ".data": "csv", ".eml": "csv",
    ".xlsx": "excel", ".xlsm": "excel", ".xls": "excel",
    ".yxdb": "yxdb", ".json": "json", ".parquet": "parquet",
}


def table_format(code, suffix):
    return FILE_FORMATS.get(code) or SUFFIX_FORMATS.get(suffix.lower())


def mounted_input_path(path_text: str, source: Path, input_dir: str | Path) -> Path:
    """Resolve a saved or staged filename on a mounted input folder when needed."""
    windows_path = PureWindowsPath(path_text)
    windows_absolute = windows_path.is_absolute()
    staged = re.match(r"^inputs[\\/]\d+[\\/]", path_text, re.IGNORECASE)
    if not windows_path.name or not (windows_absolute or Path(path_text).is_absolute() or staged):
        return source
    if not windows_absolute or os.name == "nt":
        try:
            if source.exists():
                return source
        except OSError:
            # An unavailable Windows share can raise during the existence check.
            pass
    return Path(input_dir) / windows_path.name


def excel_number_format_tokens(code):
    import re

    return re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", code.split(";", 1)[0]).lower()


def excel_calendar_format(code):
    tokens = excel_number_format_tokens(code)
    return "y" in tokens or "d" in tokens or ("m" in tokens and not any(mark in tokens for mark in "hs:"))


def wildcard_files(path, recursive=False, *, directory_order=False):
    """Expand a filename pattern using deterministic filename and path order."""
    if not any(char in path.name for char in "*?"):
        return [path]
    if any(char in str(path.parent) for char in "*?"):
        raise ValueError(f"Wildcards must be in the input filename: {path}")
    matches = path.parent.rglob(path.name) if recursive else path.parent.glob(path.name)
    files = [item for item in matches if item.is_file()]
    if directory_order:
        files.sort(key=lambda item: (
            tuple(part.casefold() for part in item.relative_to(path.parent).parent.parts),
            item.name.casefold(), str(item),
        ))
    else:
        files.sort(key=lambda item: (item.name.casefold(), str(item).casefold(), str(item)))
    if not files:
        raise FileNotFoundError(f"No input files match {path}")
    return files


def add_input_filename(frame, path, mode):
    if mode == "none":
        return frame
    if "FileName" in frame.columns:
        raise ValueError("Input already has a FileName field")
    value = {"name": path.name, "path": str(path.resolve()), "stem": path.stem}[mode]
    output = frame.assign(FileName=value)
    schema = output.attrs.get("alteryx_schema")
    if schema is not None:
        output.attrs["alteryx_schema"] = [*schema, {"name": "FileName", "type": "V_WString", "size": "254"}]
    return output


def read_structured_file(path, kind, limit):
    import pandas as pd

    if kind == "json":
        import json

        with path.open(encoding="utf-8-sig") as stream:
            records = json.load(stream)
        if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
            raise ValueError("Structured JSON input requires an array of objects")
        columns = list(dict.fromkeys(key for record in records for key in record))
        return pd.DataFrame(records[:limit], columns=columns, dtype=object)

    from pyarrow import null, types
    from pyarrow.compute import any as any_value, is_nan
    from pyarrow.parquet import read_table

    table = read_table(path)
    if limit is not None:
        table = table.slice(0, limit)
    frame = table.to_pandas(integer_object_nulls=True)
    for index, column in enumerate(table.columns):
        # Keep Arrow's type on empty/all-null fields and distinguish a valid NaN from null.
        typed_nulls = column.type != null() and column.null_count == table.num_rows
        has_nan = types.is_floating(column.type) and any_value(is_nan(column)).as_py() is True
        if typed_nulls or has_nan:
            frame.isetitem(index, pd.arrays.ArrowExtensionArray(column))
    return frame


def write_structured_file(path, frame, kind):
    from uuid import uuid4

    path.parent.mkdir(parents=True, exist_ok=True)
    # Create sibling temp file directly in path.parent so Windows preserves folder ACL inheritance.
    scratch = path.with_name(f".{path.stem}.{uuid4().hex}.tmp{path.suffix}")
    try:
        if kind == "json":
            _write_json_records(scratch, frame)
        else:
            frame.to_parquet(scratch, engine="pyarrow", index=False)
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)


def _write_json_records(path, frame):
    from datetime import date, datetime, time, timedelta
    from decimal import Decimal
    import json
    import math
    import pandas as pd

    def cell(value):
        if value is pd.NA or value is pd.NaT:
            return None
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, Decimal):
            return cell(float(value))
        return value

    def encode_extra(value):
        if isinstance(value, datetime):
            return value.isoformat(timespec="microseconds" if value.microsecond % 1000 else "milliseconds")
        if isinstance(value, date):
            return value.isoformat() + "T00:00:00.000"
        if isinstance(value, time):
            return value.isoformat()
        if isinstance(value, timedelta):
            return pd.Timedelta(value).isoformat()
        if hasattr(value, "tolist"):
            return cell(value.tolist())
        raise TypeError(f"Unsupported JSON value of type {type(value).__name__}")

    columns = [str(column) for column in frame.columns]
    if len(set(columns)) != len(columns):
        raise ValueError("JSON records require unique field names")
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=encode_extra)
    with path.open("w", encoding="utf-8") as stream:
        stream.write("[")
        separator = ""
        for row in frame.itertuples(index=False, name=None):
            stream.write(separator + encoder.encode(dict(zip(columns, map(cell, row)))))
            separator = ","
        stream.write("]")
