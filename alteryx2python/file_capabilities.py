"""Directional format identity and preflight for normalized workflow file nodes."""
from __future__ import annotations

from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import PureWindowsPath
import re
from typing import Literal


Direction = Literal["input", "output"]
EXCEL_SUFFIXES = (".xlsx", ".xlsm")
_FORMATS = {
    "0": ("csv", "csv", ".csv"),
    "7": ("excel", "xls95", ".xls"),
    "8": ("excel", "xls97", ".xls"),
    "19": ("yxdb", "yxdb", ".yxdb"),
    "21": ("flat", "flat", ".flat"),
    "25": ("excel", "xlsx", ".xlsx"),
    "37": ("xml", "xml", ".xml"),
    "54": ("json", "json", ".json"),
    "56": ("excel", "xlsm", ".xlsm"),
    "79": ("parquet", "parquet", ".parquet"),
}
_CODES_BY_NAME = {subtype: code for code, (_, subtype, _) in _FORMATS.items()}
_CODES_BY_SUFFIX = {suffix: code for code, (_, _, suffix) in _FORMATS.items()}
_CODES_BY_SUFFIX.update(dict.fromkeys((".tsv", ".txt", ".data", ".eml"), "0"))
_CODES_BY_SUFFIX[".pqt"] = "79"
FILE_FORMATS = {code: family for code, (family, _, _) in _FORMATS.items()}
SUFFIX_FORMATS = {suffix: FILE_FORMATS[code] for suffix, code in _CODES_BY_SUFFIX.items()}


@dataclass(frozen=True)
class FileCapabilitySpec:
    """Canonical format family and subtype, saved options, and any preflight blocker."""

    direction: Direction
    format_id: str
    format_name: str | None
    subtype: str | None
    suffix: str
    selector: str | None
    options: dict[str, object]
    supported: bool
    reason_code: str | None = None
    reason_detail: str | None = None


def table_format(code, suffix):
    """Return registered family, without implying directional support."""
    code = str(code or "").strip().casefold()
    return FILE_FORMATS.get(_CODES_BY_NAME.get(code, code)) if code else SUFFIX_FORMATS.get(suffix.lower())


def option_text(option, default=""):
    if isinstance(option, dict):
        return str(option.get("text") or option.get("attributes", {}).get("value", default))
    return str(option) if option is not None else default


def option_has_content(option):
    """An option can contain SQL or mappings in XML attributes or children."""
    if isinstance(option, dict):
        return any(
            bool(str(value).strip()) if key == "text" else
            any(str(item).strip() for item in value.values()) if key == "attributes" else True
            for key, value in option.items()
        )
    return bool(str(option).strip()) if option is not None else False


def resolve_file_capability(tool, config=None, *, file=None, parameterized=False, allow_legacy_xls=None):
    """Resolve a tool name and normalized config (or a NodeIR) to one preflight result."""
    if not isinstance(tool, str):
        config = tool.config
        tool = tool.tool_type
    config = config or {}
    config = config.get("normalized", config)
    if allow_legacy_xls is None:
        allow_legacy_xls = option_text(config.get("allow_legacy_xls")).casefold() in {"true", "1"}
    if tool == "DynamicInput":
        config = config.get("input_configuration", {})
        allow_legacy_xls = allow_legacy_xls or option_text(config.get("allow_legacy_xls")).casefold() in {"true", "1"}
    elif tool not in {"DbFileInput", "DbFileOutput"}:
        raise ValueError(f"Not a file capability tool: {tool}")
    direction = "output" if tool == "DbFileOutput" else "input"
    reference = str(config.get("file", "") if file is None else file)
    raw, _, selector = reference.partition("|||")
    suffix = PureWindowsPath(raw).suffix.casefold()
    selector = selector.strip()
    options = dict(config.get("format_specific_options") or {})
    if "flat_file_xml" in config:
        options.setdefault("FlatFileXML", config["flat_file_xml"])
    code = str(config.get("file_attributes", {}).get("FileFormat") or
               options.get("attributes", {}).get("FileFormat") or "").strip().casefold()
    format_id = _CODES_BY_NAME.get(code, code) if code else _CODES_BY_SUFFIX.get(suffix, "")
    family, subtype, expected = _FORMATS.get(format_id, (None, None, ""))
    # The OOXML driver also saves ID 25 for macro-enabled workbooks. Only
    # the declared macro format (56) strictly requires an .xlsm path.
    if format_id == "25" and suffix == ".xlsm":
        subtype, expected = "xlsm", ".xlsm"
    parameterized = parameterized or any(config.get(key) for key in ("_file_parameter", "_input_path_parameter", "_output_path_parameter"))
    # A saved token is not a literal destination. Phase 1 validates again after substitution.
    parameterized = parameterized or bool(re.search(r"%(?:User|Question|Engine|Global)\.[^%]+%", raw, re.I))
    reason = detail = None
    if not family:
        reason, detail = "unsupported_file_format", f"Unsupported {tool} FileFormat: {code or suffix}"
    elif subtype in {"xls95", "xls97"}:
        if direction == "output" or subtype == "xls95" or not allow_legacy_xls:
            reason, detail = "legacy_xls", "Legacy .xls is blocked by default; convert to .xlsx or opt in to BIFF97 input (allow_legacy_xls). .xls writes are unsupported."
        elif find_spec("xlrd") is None:
            reason, detail = "missing_xlrd", "BIFF97 .xls input requires the optional xlrd dependency"
    elif direction == "output" and family in {"flat", "xml"}:
        reason, detail = f"{family}_output", f"Alteryx FileFormat {format_id} does not support {family.upper()} output"
    if not reason and direction == "output" and config.get("multi_file"):
        mode = str(config.get("multi_file_type", "")).casefold()
        if mode not in {"path", "suffix"} or family not in {"csv", "excel"}:
            reason = "unsupported_multi_file_output"
            detail = f"Unsupported MultiFile mode/format: {mode}/{format_id}"
        elif not config.get("multi_file_field"):
            reason, detail = "missing_multi_file_field", "MultiFile output requires a destination field"
        elif mode == "path":
            parameterized = True
    if not reason and tool == "DynamicInput" and family not in {"csv", "excel", "flat", "yxdb"}:
        reason, detail = "unsupported_dynamic_format", f"Dynamic Input template format is unsupported: {suffix or code}"
    if not reason and selector and family in {"yxdb", "flat"}:
        reason, detail = "invalid_file_selector", f"{family.upper()} {direction} does not support a sheet or range selector"
    if not reason and not parameterized:
        matching_suffix = _CODES_BY_SUFFIX.get(suffix) == format_id
        if (family in {"excel", "yxdb"} and suffix != expected) or (
            family not in {"excel", "flat", "yxdb"} and suffix in SUFFIX_FORMATS and not matching_suffix
        ):
            reason, detail = "file_extension_mismatch", f"{tool} FileFormat {format_id} ({subtype}) requires a {expected} {('destination' if direction == 'output' else 'source')}"
    if not reason and family == "flat" and suffix != ".flat" and not option_has_content(options.get("FlatFileXML")):
        reason, detail = "missing_flat_layout", "Flat ASCII input requires a .flat descriptor or embedded FlatFileXML layout"
    if not reason and family == "flat" and option_has_content(options.get("FlatFileXML")):
        from xml.etree.ElementTree import ParseError

        from alteryx2python.tools.flat_ascii import flat_layout_xml, parse_flat_layout

        try:
            parse_flat_layout(flat_layout_xml(options["FlatFileXML"]))
        except (ValueError, ParseError, NotImplementedError) as exc:
            reason, detail = "invalid_flat_layout", f"Invalid embedded Flat ASCII layout: {exc}"
    if not reason and family == "excel" and direction == "output":
        sql = [name for name in ("PreSQL", "PostSQL") if option_has_content(options.get(name))]
        if sql:
            reason, detail = "unsupported_excel_sql", f"Excel output does not support nonempty {' / '.join(sql)}"
        else:
            from alteryx2python.tools.dbfileoutput import excel_append_map, excel_output_mode

            try:
                mode = excel_output_mode(config)
            except NotImplementedError as exc:
                reason, detail = "unsupported_excel_output_mode", str(exc)
            else:
                try:
                    mapping, _ = excel_append_map(config)
                    if mapping and mode not in {"append", "delete_and_append"}:
                        raise ValueError("Excel AppendMap requires Append or Delete output mode")
                except ValueError as exc:
                    reason, detail = "unsupported_excel_append_map", str(exc)
    effective_suffix = expected if parameterized and family in {"excel", "yxdb"} else suffix or expected
    return FileCapabilitySpec(direction, format_id, family, subtype, effective_suffix,
                              selector or None, options, not reason, reason, detail)
