from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime
import os
from pathlib import Path
import stat
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.table_files import casefold_entries


def _resolve_directory(config: dict[str, Any]) -> Path:
    directory = Path(str(config.get("directory", ".")))
    if not directory.is_absolute():
        base_dir = Path(str(config.get("base_dir", ".")))
        directory = base_dir / directory
    return directory.resolve()


def _windows_entries(directory, pattern):
    class FindData(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("created", wintypes.FILETIME),
            ("accessed", wintypes.FILETIME),
            ("written", wintypes.FILETIME),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("reserved_0", wintypes.DWORD),
            ("reserved_1", wintypes.DWORD),
            ("name", wintypes.WCHAR * 260),
            ("short_name", wintypes.WCHAR * 14),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    find = kernel.FindFirstFileW
    find.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(FindData))
    find.restype = wintypes.HANDLE
    advance = kernel.FindNextFileW
    advance.argtypes = (wintypes.HANDLE, ctypes.POINTER(FindData))
    advance.restype = wintypes.BOOL
    close = kernel.FindClose
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL

    def seconds(filetime):
        ticks = (filetime.dwHighDateTime << 32) | filetime.dwLowDateTime
        return (ticks - 116444736000000000) // 10000000 if ticks else None

    record = FindData()
    handle = find(str(directory / pattern), ctypes.byref(record))
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        if error == 2:
            return
        raise ctypes.WinError(error)
    try:
        while True:
            if record.name not in {".", ".."}:
                yield (
                    record.name, record.short_name, record.attributes,
                    (record.size_high << 32) | record.size_low,
                    (seconds(record.created), seconds(record.accessed), seconds(record.written)),
                )
            if not advance(handle, ctypes.byref(record)):
                error = ctypes.get_last_error()
                if error != 18:
                    raise ctypes.WinError(error)
                return
    finally:
        close(handle)


def _portable_entries(directory, pattern):
    for path in casefold_entries(directory, "*" if pattern == "*.*" else pattern):
        metadata = path.stat()
        attributes = stat.FILE_ATTRIBUTE_DIRECTORY if path.is_dir() else 0
        if path.is_symlink():
            attributes |= stat.FILE_ATTRIBUTE_REPARSE_POINT
        yield path.name, "", attributes, metadata.st_size, (
            getattr(metadata, "st_birthtime", None), metadata.st_atime, metadata.st_mtime,
        )


def directory_frame(directory, file_spec, include_subdirs):
    if not directory.is_dir():
        raise FileNotFoundError(f"Directory tool path does not exist: {directory}")
    columns = [
        ("FullPath", "V_WString", 32767), ("Directory", "V_WString", 32767),
        ("FileName", "V_WString", 260), ("ShortFileName", "V_WString", 14),
        ("CreationTime", "DateTime", 19), ("LastAccessTime", "DateTime", 19),
        ("LastWriteTime", "DateTime", 19), ("Size", "Int64", 8),
    ]
    attributes = {
        "AttributeArchive": stat.FILE_ATTRIBUTE_ARCHIVE,
        "AttributeCompressed": stat.FILE_ATTRIBUTE_COMPRESSED,
        "AttributeEncrypted": stat.FILE_ATTRIBUTE_ENCRYPTED,
        "AttributeHidden": stat.FILE_ATTRIBUTE_HIDDEN,
        "AttributeNormal": stat.FILE_ATTRIBUTE_NORMAL,
        "AttributeOffline": stat.FILE_ATTRIBUTE_OFFLINE,
        "AttributeReadonly": stat.FILE_ATTRIBUTE_READONLY,
        "AttributeReparsePoint": stat.FILE_ATTRIBUTE_REPARSE_POINT,
        "AttributeSparseFile": stat.FILE_ATTRIBUTE_SPARSE_FILE,
        "AttributeSystem": stat.FILE_ATTRIBUTE_SYSTEM,
        "AttributeTemporary": stat.FILE_ATTRIBUTE_TEMPORARY,
    }
    columns.extend((name, "Bool", 1) for name in attributes)
    read_entries = _windows_entries if os.name == "nt" else _portable_entries
    rows = []
    pending = [directory]
    file_spec = file_spec or "*.*"
    while pending:
        parent = pending.pop()
        for filename, alternate, file_attributes, size, timestamps in read_entries(parent, file_spec):
            if file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
                continue
            rendered_times = [
                datetime.fromtimestamp(seconds).isoformat(sep=" ", timespec="seconds") if seconds is not None else None
                for seconds in timestamps
            ]
            rows.append([
                str(parent / filename), str(parent).rstrip(os.sep) + os.sep,
                filename, alternate, *rendered_times, size,
                *(bool(file_attributes & flag) if os.name == "nt" else None for flag in attributes.values()),
            ])
        if include_subdirs:
            subdirectories = [
                parent / name
                for name, _, flags, _, _ in read_entries(parent, "*")
                if flags & stat.FILE_ATTRIBUTE_DIRECTORY and not flags & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ]
            pending.extend(reversed(subdirectories))
    frame = pd.DataFrame(rows, columns=[name for name, _, _ in columns], dtype=object)
    frame["Size"] = frame["Size"].astype("Int64")
    for name in attributes:
        frame[name] = frame[name].astype("boolean")
    frame.attrs["alteryx_schema"] = [{"name": name, "type": kind, "size": width} for name, kind, width in columns]
    return frame


def directory_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    directory = _resolve_directory(config)
    file_spec = str(config.get("file_spec", "*.*"))
    include_subdirs = bool(config.get("include_subdirs", False))
    output = directory_frame(directory, file_spec, include_subdirs)
    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="Directory",
        source_tool_id=config.get("source_tool_id"),
        inputs=inputs,
        outputs=outputs,
        status="success",
        config={
            "directory": str(directory),
            "file_spec": file_spec,
            "include_subdirs": include_subdirs,
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class DirectoryTool(BaseTool):
    tool_type = "Directory"
    input_anchors = ()
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return directory_tool(inputs, config, context)
