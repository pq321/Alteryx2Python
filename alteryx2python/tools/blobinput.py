from __future__ import annotations

from pathlib import Path, PureWindowsPath
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.table_files import completed_file, mark_consumed_destination, mounted_input_path


def resolve_blob_path(path_text: str, base_dir: str | Path, *, fallback_to_input_dir: bool = False, input_map=None) -> Path:
    path = Path(path_text.replace("\\", "/"))
    absolute = path.is_absolute() or PureWindowsPath(path_text).is_absolute()
    source = path if absolute else Path(base_dir) / path
    if fallback_to_input_dir:
        resolved = mounted_input_path(path_text, source, base_dir, input_map)
        return resolved if resolved == source and absolute else resolved.resolve()
    return source if absolute else source.resolve()


def blob_filename_options(config, *, implicit_field=False):
    field = str(config.get("modify_filename_field") or config.get("modify_field") or "")
    method = str(config.get("modify_method") or "").strip().casefold()
    replace_path = str(config.get("replace_entire_path", "")).casefold() in {"true", "1"}
    modify = str(config.get("modify_filename", "")).casefold() in {"true", "1"}
    if replace_path or (not method and modify):
        method = "path"
    elif not method and implicit_field and field:
        # Legacy direct callers supplied only a filename field and could use
        # the configured name when that field was null.
        return "", field
    aliases = {
        "": "none", "none": "none",
        "append": "suffix", "suffix": "suffix", "appendsuffix": "suffix",
        "prepend": "prefix", "prefix": "prefix", "prependprefix": "prefix",
        "filename": "filename", "changefilename": "filename", "replacefilename": "filename",
        "directory": "directory", "changepath": "directory", "replacefilepath": "directory",
        "path": "path", "replacepath": "path", "replaceentirepath": "path",
        "changeentirepath": "path", "changeentirefilepath": "path",
    }
    if method not in aliases:
        raise NotImplementedError(f"Unsupported Blob filename mode: {method}")
    return aliases[method], field


def blob_modified_path(file_name, value, method):
    if method in {"", "none"}:
        return file_name
    if method == "path":
        return value
    path = PureWindowsPath(file_name)
    if method == "directory":
        return str(PureWindowsPath(value) / path.name)
    if any(char in value for char in '/\\:'):
        raise ValueError("Blob filename modifier must be a filename component")
    if method == "prefix":
        stem = value + path.stem
    elif method == "suffix":
        stem = path.stem + value
    else:
        stem = value
    return str(path.with_name(stem + path.suffix))


def _read_blob(path: Path, stop_on_error: bool, runtime=None) -> bytes:
    try:
        blob = path.read_bytes()
    except OSError:
        if stop_on_error:
            raise
        return b""
    mark_consumed_destination(runtime, path)
    return blob


def _chunks(blob: bytes, chunk_size: int) -> list[bytes]:
    if chunk_size <= 0:
        return [blob]
    return [blob[index : index + chunk_size] for index in range(0, len(blob), chunk_size)] or [b""]


def blob_input_options(config):
    method, field = blob_filename_options(config, implicit_field=True)
    native_output = bool(config.get("native_output"))
    split = bool(config.get("split_blobs"))
    raw_size = config.get("blob_chunk_size")
    default_size = 1024 if native_output else 0
    chunk_size = int(default_size if raw_size in (None, "") else raw_size) if split else 0
    if native_output and split and not 1 <= chunk_size <= 1_048_576:
        raise ValueError("Blob Input chunk size must be between 1 and 1,048,576 KiB")
    return (
        str(config.get("file_name") or ""), field, method,
        bool(config.get("stop_on_error", True)), split, chunk_size * (1024 if native_output else 1),
        native_output,
    )


def read_blob_rows(frame, base_dir, file_name, field, method, stop_on_error, split, chunk_size, native_output,
                   *, path_aliases=None, fallback_to_input_dir: bool = False, input_map=None,
                   runtime=None, logical_base=None, logical_file_name=None):
    if frame is not None and not isinstance(frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")
    # Existing generated packages may supply the original short method names.
    method = {"append": "suffix", "prepend": "prefix"}.get(method, method)
    implicit_path = not method and bool(field)
    use_field = frame is not None and (implicit_path or method not in {"", "none"})
    if use_field and field not in frame.columns:
        raise KeyError(f"Blob Input requires filename field {field!r}")
    if not file_name and (not use_field or method not in {"", "path"}):
        raise ValueError("Blob Input requires a filename or a field replacing the entire path")
    source = pd.DataFrame(index=range(1)) if frame is None else frame
    paths = source[field].tolist() if use_field else [None] * len(source)
    chunk_field = "BlobNumber" if native_output else "BlobChunkID"
    indexes, names, full_paths, blobs, numbers = [], [], [], [], []
    for index, field_value in enumerate(paths):
        value = None if field_value is None or pd.isna(field_value) else str(field_value)
        if not use_field:
            path_text = file_name
        elif implicit_path:
            path_text = value if value is not None else file_name
        else:
            path_text = blob_modified_path(file_name, value, method) if value is not None else ""
        if not path_text and stop_on_error:
            raise ValueError(f"Blob Input observed an empty path in {field!r}")
        logical_path = path_text
        if logical_file_name is not None:
            if not use_field or (implicit_path and value is None):
                logical_path = logical_file_name
            elif not implicit_path and value is not None:
                logical_path = blob_modified_path(logical_file_name, value, method)
        written = completed_file(logical_path, runtime, logical_base)
        path = resolve_blob_path(path_text, base_dir, fallback_to_input_dir=fallback_to_input_dir,
                                 input_map=input_map) if path_text and (not written or not native_output) else None
        original = resolve_blob_path(logical_path, logical_base or base_dir) if path_aliases and logical_path else None
        read_path = Path(written) if written else (
            Path(path_aliases.get(str(original), path_aliases.get(str(path), path)))
            if path and path_aliases else path
        )
        blob = _read_blob(read_path, stop_on_error, runtime) if read_path else b""
        for chunk_index, chunk in enumerate(_chunks(blob, chunk_size) if split else [blob], 1):
            indexes.append(index)
            blobs.append(chunk)
            if not native_output:
                names.append(path_text)
                full_paths.append(str(path) if path else "")
            if split:
                numbers.append(chunk_index)
    output = source.iloc[indexes].reset_index(drop=True)
    if not native_output:
        output["FileName"] = pd.Series(names, dtype=object)
        output["FullPath"] = pd.Series(full_paths, dtype=object)
    output["Blob"] = pd.Series(blobs, dtype=object)
    if split:
        output[chunk_field] = pd.Series(numbers, dtype="int32" if native_output else "int64")
    if native_output:
        declarations = {field["name"]: field for field in output.attrs.get("alteryx_schema") or []}
        declarations["Blob"] = {"name": "Blob", "type": "Blob", "size": None, "scale": None}
        if split:
            declarations[chunk_field] = {"name": chunk_field, "type": "Int32", "size": 4, "scale": None}
        output.attrs["alteryx_schema"] = [declarations[name] for name in output.columns if name in declarations]
    return output


def blobinput_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    input_frame = inputs.get("Input")
    runtime = context.runtime_config or {}
    if path := runtime.get("blob_input_paths", {}).get(config.get("node_id")):
        config = {**config, "file_name": path}
    options = blob_input_options(config)
    base_dir = (context.runtime_config or {}).get("input_dir") or config.get("base_dir") or "."
    output = read_blob_rows(input_frame, base_dir, *options, path_aliases=runtime.get("input_path_aliases"),
                            runtime=runtime, logical_base=config.get("base_dir"))
    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="BlobInput",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame} if isinstance(input_frame, pd.DataFrame) else {},
        outputs=outputs,
        status="success",
        config={
            "file_name": config.get("file_name", ""),
            "modify_filename_field": config.get("modify_filename_field", ""),
            "split_blobs": config.get("split_blobs", False),
            "input_schema": snapshot_schema(input_frame) if isinstance(input_frame, pd.DataFrame) else {},
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class BlobInputTool(BaseTool):
    tool_type = "BlobInput"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return blobinput_tool(inputs, config, context)
