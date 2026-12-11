"""File families and wildcard input rules shared by runtime and delivery."""

from __future__ import annotations

import os
import posixpath
import re
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath


from alteryx2python.file_capabilities import EXCEL_SUFFIXES, FILE_FORMATS, SUFFIX_FORMATS, table_format


def source_path_key(value):
    path = posixpath.normpath(value.replace("\\", "/"))
    return path.casefold()


def logical_file_key(value, base=None):
    """Identify a whole file independently of its mount and table selector."""
    if not isinstance(value, str) or not value.strip():
        return None
    filename = value.partition("|||")[0].replace("\\", "/")
    if not filename or "://" in filename:
        return None
    windows = PureWindowsPath(filename)
    if not (filename.startswith("/") or windows.is_absolute()):
        if not base or windows.anchor:
            return None
        folder = str(base).replace("\\", "/")
        if not (folder.startswith("/") or PureWindowsPath(folder).is_absolute()):
            return None
        filename = posixpath.join(folder, filename)
    return source_path_key(filename)


def canonical_destination(destination):
    text = str(destination)
    if "://" in text:
        return text
    path = Path(text)
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):
        return path.absolute()


def mark_consumed_destination(runtime, destination):
    if runtime and runtime.get("_written_destinations"):
        identity = canonical_destination(destination)
        if identity in runtime["_written_destinations"]:
            runtime["_consumed_destinations"].add(identity)


def completed_file(value, runtime=None, base=None, *, consume=False):
    """Look up a relocated write, with optional consumption after a successful read."""
    runtime = runtime or {}
    key = logical_file_key(value, base or runtime.get("original_input_dir"))
    destination = runtime.get("_written_db_files", {}).get(key) if key else None
    if consume and destination is not None:
        mark_consumed_destination(runtime, destination)
    return destination


def record_output_write(runtime, destination, fmt, *, kind="file", frame=None, sheet_name=None, table=None):
    if runtime is None or "_output_records" not in runtime:
        return
    identity = canonical_destination(destination)
    runtime["_written_destinations"].add(identity)
    records = runtime["_output_records"]
    record = {"destination": str(destination), "format": fmt, "kind": kind, "_identity": identity}
    if sheet_name is not None:
        record["sheet_name"] = sheet_name
    if table is not None:
        record["table"] = str(table)
    if frame is not None:
        record["rows"], record["cols"] = frame.shape
        if runtime.get("return_frames"):
            frame_key = str(len(records))
            runtime["_output_frames"][frame_key] = frame
            record["frame_key"] = frame_key
    records.append(record)


def record_completed_file(runtime, value, base, destination):
    key = logical_file_key(value, base)
    if key and runtime is not None and "_written_db_files" in runtime:
        runtime["_written_db_files"][key] = str(destination)


def output_file_reference(entry, parameters, *, logical=False):
    answer = parameters.get(entry.get("parameter"))
    if logical and "mounted_parameter_default" in entry and answer == entry["mounted_parameter_default"]:
        answer = entry["logical_parameter_default"]
    path = entry.get("logical_path", entry["path"]) if logical else entry["path"]
    if answer and "parameter_prefix" in entry:
        return entry["parameter_prefix"] + str(answer) + entry["parameter_suffix"]
    return str(answer or path)


def casefold_entries(directory, pattern="*"):
    matches = {}
    try:
        entries = list(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    for item in entries:
        name = item.name.casefold()
        if fnmatchcase(name, pattern.casefold()):
            if name in matches:
                raise RuntimeError(f"Ambiguous filename casing in {directory}: {matches[name].name!r}, {item.name!r}")
            matches[name] = item
    return [matches[name] for name in sorted(matches)]


def casefold_path(path, *, base=None):
    """Resolve casing below a known root when the path comes from a mount."""
    path = Path(path)
    validate_wildcard_pattern(path)
    wildcard = any(char in path.name for char in "*?")
    concrete = path.parent if wildcard else path
    if base is None:
        candidate = Path(concrete.anchor)
        parts = concrete.parts[bool(concrete.anchor):]
    else:
        candidate = Path(base).absolute()
        relative = concrete.absolute().relative_to(candidate)
        if ".." in relative.parts:
            relative = Path(os.path.abspath(concrete)).relative_to(candidate)
        parts = relative.parts
    for part in parts:
        if part == "..":
            candidate /= part
            continue
        # A literal name may contain glob syntax. Compare it literally here.
        pattern = "".join(f"[{char}]" if char in "*?[" else char for char in part)
        matches = casefold_entries(candidate, pattern)
        candidate = matches[0] if matches else candidate / part
    return candidate / path.name if wildcard else candidate


def resolve_input_pattern(path):
    """Resolve a path without sending wildcard names to the filesystem."""
    validate_wildcard_pattern(path)
    if any(char in path.name for char in "*?"):
        return path.parent.resolve() / path.name
    return path.resolve()


def mounted_path_bounds(candidate, roots):
    """Match a mount root and keep it in the same spelling as the candidate."""
    absolute = candidate.absolute()
    roots = sorted((root.absolute() for root in roots), key=lambda root: len(root.parts), reverse=True)
    for root in roots:
        if absolute.is_relative_to(root):
            return candidate, root

    resolved_roots = []
    for root in roots:
        try:
            resolved_roots.append(root.resolve(strict=False))
        except (OSError, RuntimeError):
            continue
    resolved_roots.sort(key=lambda root: len(root.parts), reverse=True)
    for root in resolved_roots:
        if absolute.is_relative_to(root):
            return candidate, root

    if resolved_roots:
        validate_wildcard_pattern(candidate)
        try:
            parent = candidate.parent.resolve(strict=False)
        except (OSError, RuntimeError):
            return candidate, None
        for root in resolved_roots:
            if parent.is_relative_to(root):
                return parent / candidate.name, root
    return candidate, None


def mounted_input_path(path_text: str, source: Path, input_dir: str | Path, input_map=None,
                       *, preserve_live=True) -> Path:
    """Resolve a saved input through its source mapping and portable mount."""
    root = Path(input_dir)
    windows_path = PureWindowsPath(path_text)
    validate_wildcard_pattern(windows_path)
    wildcard = any(char in windows_path.name for char in "*?")
    absolute = windows_path.is_absolute() or Path(path_text).is_absolute()
    key = source_path_key(path_text)
    input_map = input_map or {}
    if mapped := input_map.get("files", {}).get(key):
        return casefold_path(root / mapped, base=root)
    # Directory aliases also cover row-supplied names and recursive members.
    directory = key
    relative = path_text.replace("\\", "/").rstrip("/")
    directories = input_map.get("directories", {})
    if not wildcard and not absolute and ".." not in Path(relative).parts:
        mounted = casefold_path(root / relative, base=root)
        if mounted.exists():
            return mounted
    suffix = []
    while directory:
        if directory in directories:
            return casefold_path(root.joinpath(directories[directory], *reversed(suffix)), base=root)
        directory, separator, _ = directory.rpartition("/")
        relative, _, name = relative.rpartition("/")
        if not separator:
            if "." in directories and not absolute and ".." not in Path(key).parts:
                return casefold_path(root.joinpath(directories["."], name, *reversed(suffix)), base=root)
            break
        suffix.append(name)
    if preserve_live and absolute and (not windows_path.is_absolute() or os.name == "nt"):
        live_path, live_base = mounted_path_bounds(source, (root,))
        if wildcard:
            live = casefold_path(live_path, base=live_base)
            if live.parent.is_dir():
                return live
        else:
            try:
                live = casefold_path(live_path, base=live_base)
                if live.exists():
                    return live
            except OSError:
                pass
    if not absolute:
        parts = [part for part in PureWindowsPath(path_text).parts if part not in (".", "..")]
        if parts and not re.match(r"^inputs[\\/]\d+[\\/]", path_text, re.IGNORECASE):
            nested = casefold_path(root.joinpath(*parts), base=root)
            found = nested.parent.is_dir() if wildcard else nested.exists()
            if found:
                return nested
    flat = casefold_path(root / windows_path.name, base=root)
    if wildcard or not windows_path.name or flat.exists():
        return flat
    matches = [path for path in root.rglob("*") if path.name.casefold() == windows_path.name.casefold()]
    if len(matches) > 1:
        raise RuntimeError(f"Ambiguous mounted basename {windows_path.name!r}. Supply its source folder or mounted path.")
    return matches[0] if matches else flat


def excel_number_format_tokens(code):
    import re

    return re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", code.split(";", 1)[0]).lower()


def excel_calendar_format(code):
    tokens = excel_number_format_tokens(code)
    return "y" in tokens or "d" in tokens or ("m" in tokens and not any(mark in tokens for mark in "hs:"))


def validate_wildcard_pattern(path):
    directories = path.parts[1:-1] if path.anchor else path.parts[:-1]
    if any("*" in directory or "?" in directory for directory in directories):
        raise ValueError(f"Wildcards must be in the input filename: {path}")


def wildcard_files(path, recursive=False, *, directory_order=False, base=None):
    """Expand a filename pattern using deterministic filename and path order."""
    validate_wildcard_pattern(path)
    if not any(char in path.name for char in "*?"):
        return [path]
    parent = casefold_path(path.parent, base=base)
    pending = [parent]
    files = []
    while pending:
        directory = pending.pop()
        files.extend(item for item in casefold_entries(directory, path.name) if item.is_file())
        if recursive:
            pending.extend(item for item in casefold_entries(directory) if item.is_dir() and not item.is_symlink())
    if directory_order:
        files.sort(key=lambda item: (
            tuple(part.casefold() for part in item.relative_to(parent).parent.parts),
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
