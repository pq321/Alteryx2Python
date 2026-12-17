"""Name the package boundary without baking replay paths or answers into Python."""

from __future__ import annotations

import re
from pathlib import PureWindowsPath

from .stage_names import _annotation_name, _field_name, _ident

TARGETS = ("portable", "local", "fabric", "databricks")
_OPERATIONS = {
    "BlobInput": ("blob_input", "files"),
    "DynamicInput": ("dynamic_input", "files"),
    "RunCommand": ("command", "external"),
    "Directory": ("directory", "listing"),
}


def table_name(node, section, *, path="", sheet=None, parameter=None, dynamic=False):
    annotation = _annotation_name(node)
    if annotation:
        return annotation[:72]
    if section == "references":
        fields = [_field_name(str(field)) for field in node.normalized_config.get("fields", [])[:2]]
        return ("lookup_" + "_".join(fields))[:72]
    if parameter:
        return parameter
    if not dynamic:
        filename = str(path or "").split("|||")[0]
        stem = PureWindowsPath(filename).stem
        if stem and not re.fullmatch(r"(?:input|output|node|tool)[-_]?\d+", stem, flags=re.I):
            return (f"{stem}_{sheet}" if isinstance(sheet, str) and sheet else stem)[:72]
    return "source" if section == "inputs" else "report"


def binding_key(value, fallback):
    """Keep keys valid as Python names, TOML keys and Windows reference filenames."""
    name = _ident(value, fallback)
    if re.fullmatch(r"con|prn|aux|nul|com[1-9]|lpt[1-9]", name):
        return f"{fallback}_{name}"
    return name


def unique_key(stem: str, used: set[str], fallback: str) -> str:
    base = binding_key(stem, fallback)
    candidate, idx = base, 1
    while candidate in used:
        idx += 1
        candidate = f"{base}_{idx}"
    used.add(candidate)
    return candidate


def parameter_name(parameter):
    """Prefer a saved label to the automatically numbered name of a question."""
    name = str(parameter["name"]).strip()
    match = re.fullmatch(r"(.+?)\s*\(\d+\)", name)
    if match and re.sub(r"\W", "", match[1]).casefold() == str(parameter.get("kind", "")).casefold():
        label = str(parameter.get("description") or "").strip()
        return _field_name((label or match[1])[:64])
    return parameter.get("python_name") or name


def operation_name(node):
    prefix, fallback = _OPERATIONS[node.tool_type]
    detail = _annotation_name(node) or node.normalized_config.get("read_list_field") or fallback
    return f"{prefix}_{_field_name(detail[:60])}"
