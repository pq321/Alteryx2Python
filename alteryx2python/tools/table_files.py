"""File families and wildcard input rules shared by runtime and delivery."""

from __future__ import annotations


EXCEL_SUFFIXES = frozenset({".xlsx", ".xlsm"})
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

    frame = (pd.read_json(path, orient="records", convert_dates=False)
             if kind == "json" else pd.read_parquet(path, engine="pyarrow"))
    return frame.head(limit) if limit is not None else frame


def write_structured_file(path, frame, kind):
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "json":
        frame.to_json(path, orient="records", date_format="iso", force_ascii=False)
    else:
        frame.to_parquet(path, engine="pyarrow", index=False)
