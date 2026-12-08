"""Directional format identity and preflight for normalized workflow file nodes."""
from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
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


def split_table_reference(reference, file_format=None):
    """Return the filename, saved separator and selector for a table reference."""
    value = str(reference or "")
    if value.casefold().startswith(("odbc:", "oledb:", "dcm:", "oci:", "aka:")):
        return value, "", ""
    filename, marker, selector = value.partition("|")
    code = str(file_format or "").strip().casefold()
    excel = code in {
        "7", "8", "25", "56", "excel", "xls95", "xls97", "xlsx", "xlsm",
    }
    if not code:
        excel = bool(re.search(r"\.xls(?:x|m)?[?*]*$", filename, re.IGNORECASE))
    if excel and marker:
        if selector.startswith("||"):
            marker, selector = "|||", selector[2:]
        return filename, marker, selector.strip()
    return value.partition("|||")


def split_file_selection(reference, file_format=None):
    path, marker, selector = split_table_reference(reference, file_format)
    return path, selector.strip() if marker else None


def xlsx_replacement_reference(reference):
    """Point an XLS reference at an XLSX sibling while keeping the sheet selector."""
    path, separator, selector = split_table_reference(reference, "8")
    path = re.sub(r"\.xls\*?$", ".xlsx", path, flags=re.IGNORECASE)
    return path + separator + selector


def use_xlsx_for_biff97(tool, config):
    """Apply the Python migration policy to a normalized file tool configuration."""
    if tool == "DynamicInput":
        template = config.get("input_configuration") or {}
        if config.get("allow_legacy_xls"):
            return config
        replacement = use_xlsx_for_biff97("DbFileInput", template)
        return {**config, "input_configuration": replacement} if replacement is not template else config
    if tool not in {"DbFileInput", "DbFileOutput"} or config.get("allow_legacy_xls"):
        return config
    attributes = config.get("file_attributes") or {}
    if str(attributes.get("FileFormat") or "").strip() != "8":
        return config
    saved = config.get("file") or ""
    return {**config, "file": xlsx_replacement_reference(saved), "_saved_biff97_file": saved,
            "file_attributes": {**attributes, "FileFormat": "25"}}


def restore_biff97_input(config):
    if "_saved_biff97_file" not in config:
        return config
    config = dict(config)
    config["file"] = config.pop("_saved_biff97_file")
    config["file_attributes"] = {**config["file_attributes"], "FileFormat": "8"}
    return config


def resolve_file_capability(tool, config=None, *, file=None, parameterized=False, allow_legacy_xls=None):
    """Resolve the format and return the first error for compiler and runtime callers."""
    spec, _ = inspect_file_capability(tool, config, file=file, parameterized=parameterized,
                                      allow_legacy_xls=allow_legacy_xls, first_only=True)
    return spec


def inspect_file_capability(tool, config=None, *, file=None, parameterized=False, allow_legacy_xls=None,
                            first_only=False):
    """Return the format and its independently diagnosable configuration errors."""
    if not isinstance(tool, str):
        config = tool.config
        tool = tool.tool_type
    config = config or {}
    config = config.get("normalized", config)
    if allow_legacy_xls is None:
        allow_legacy_xls = option_text(config.get("allow_legacy_xls")).casefold() in {"true", "1"}
    row_input = tool == "DynamicInput" and config.get("read_list_type") == "Path"
    if tool == "DynamicInput":
        config = config.get("input_configuration", {})
        allow_legacy_xls = allow_legacy_xls or option_text(config.get("allow_legacy_xls")).casefold() in {"true", "1"}
    elif tool not in {"DbFileInput", "DbFileOutput"}:
        raise ValueError(f"Not a file capability tool: {tool}")
    direction = "output" if tool == "DbFileOutput" else "input"
    reference = str(config.get("file", "") if file is None else file)
    options = dict(config.get("format_specific_options") or {})
    if "flat_file_xml" in config:
        options.setdefault("FlatFileXML", config["flat_file_xml"])
    code = str(config.get("file_attributes", {}).get("FileFormat") or
               options.get("attributes", {}).get("FileFormat") or "").strip().casefold()
    raw, _, selector = split_table_reference(reference, code)
    suffix = PureWindowsPath(raw).suffix.casefold()
    selector = selector.strip()
    format_id = _CODES_BY_NAME.get(code, code) if code else _CODES_BY_SUFFIX.get(suffix, "")
    family, subtype, expected = _FORMATS.get(format_id, (None, None, ""))
    # The OOXML driver also saves ID 25 for macro-enabled workbooks. Only
    # the declared macro format (56) strictly requires an .xlsm path.
    if format_id == "25" and suffix == ".xlsm":
        subtype, expected = "xlsm", ".xlsm"
    parameterized = parameterized or any(config.get(key) for key in ("_file_parameter", "_input_path_parameter", "_output_path_parameter"))
    # A saved token is not a literal destination. Phase 1 validates again after substitution.
    parameterized = parameterized or bool(re.search(r"%(?:User|Question|Engine|Global)\.[^%]+%", raw, re.I))
    mode = str(config.get("multi_file_type") or "").casefold()
    row_path = direction == "output" and config.get("multi_file") and mode == "path"
    errors = _file_capability_errors(tool, config, direction, format_id, family, subtype,
                                     suffix, expected, selector, options,
                                     parameterized or row_path or (tool == "DynamicInput" and row_input), allow_legacy_xls)
    if first_only:
        first = next(errors, None)
        problems = (first,) if first is not None else ()
    else:
        problems = tuple(errors)
    reason, detail, _ = problems[0] if problems else (None, None, None)
    effective_suffix = expected if (parameterized or row_path) and family in {"excel", "yxdb"} else suffix or expected
    spec = FileCapabilitySpec(direction, format_id, family, subtype, effective_suffix,
                              selector or None, options, not problems, reason, detail)
    return spec, problems


def _file_capability_errors(tool, config, direction, format_id, family, subtype, suffix, expected,
                            selector, options, parameterized, allow_legacy_xls):
    if not family:
        yield "unsupported_file_format", f"Unsupported {tool} FileFormat: {format_id or suffix}", "File/@FileFormat"
        return
    if subtype in {"xls95", "xls97"}:
        if direction == "output" or subtype == "xls95" or not allow_legacy_xls:
            yield ("legacy_xls", "Legacy .xls is blocked by default; convert to .xlsx or opt in to BIFF97 input (allow_legacy_xls). .xls writes are unsupported.",
                   "File/@FileFormat")
        elif find_spec("xlrd") is None:
            yield "missing_xlrd", "BIFF97 .xls input requires the optional xlrd dependency", "File/@FileFormat"
    elif direction == "output" and family in {"flat", "xml"}:
        yield f"{family}_output", f"Alteryx FileFormat {format_id} does not support {family.upper()} output", "File/@FileFormat"
        return
    if direction == "output" and config.get("multi_file"):
        mode = str(config.get("multi_file_type", "")).casefold()
        if (mode not in {"path", "suffix"} and not (mode == "filename" and family == "excel" and format_id == "25")) or family not in {"csv", "excel"}:
            yield "unsupported_multi_file_output", f"Unsupported MultiFile mode/format: {mode}/{format_id}", "MultiFileType"
        if not config.get("multi_file_field"):
            yield "missing_multi_file_field", "MultiFile output requires a destination field", "MultiFileField"
    if tool == "DynamicInput" and family not in {"csv", "excel", "flat", "yxdb"}:
        yield "unsupported_dynamic_format", f"Dynamic Input template format is unsupported: {suffix or format_id}", "File/@FileFormat"
    if selector and family in {"yxdb", "flat"}:
        yield "invalid_file_selector", f"{family.upper()} {direction} does not support a sheet or range selector", "File"
    if not parameterized:
        matching_suffix = _CODES_BY_SUFFIX.get(suffix) == format_id
        matching_mask = direction == "input" and any(char in suffix for char in "*?") and fnmatchcase(expected, suffix)
        explicit_text_output = direction == "output" and format_id == "0" and suffix == ".xml"
        content_detected = direction == "input" and format_id == "25" and (suffix not in SUFFIX_FORMATS or suffix == ".xls")
        if (family in {"excel", "yxdb"} and suffix != expected and not matching_mask and not content_detected) or (
            family not in {"excel", "flat", "yxdb"} and suffix in SUFFIX_FORMATS and not matching_suffix
            and not explicit_text_output
        ):
            role = "destination" if direction == "output" else "source"
            yield "file_extension_mismatch", f"{tool} FileFormat {format_id} ({subtype}) requires a {expected} {role}", "File"
    if family == "flat" and suffix != ".flat" and not option_has_content(options.get("FlatFileXML")):
        yield "missing_flat_layout", "Flat ASCII input requires a .flat descriptor or a FlatFileXML layout", "FlatFileXML"
    if family == "flat" and option_has_content(options.get("FlatFileXML")):
        from xml.etree.ElementTree import ParseError

        from alteryx2python.tools.flat_ascii import flat_layout_reference, flat_layout_xml, parse_flat_layout

        try:
            xml = flat_layout_xml(options["FlatFileXML"])
            if not flat_layout_reference(xml):
                parse_flat_layout(xml)
        except (ValueError, ParseError, NotImplementedError) as exc:
            yield "invalid_flat_layout", f"Invalid Flat ASCII layout: {exc}", "FlatFileXML"
    if family == "excel" and direction == "output":
        sql = [name for name in ("PreSQL", "PostSQL") if option_has_content(options.get(name))]
        if sql:
            yield "unsupported_excel_sql", f"Excel output does not support nonempty {' / '.join(sql)}", "FormatSpecificOptions"

        from alteryx2python.tools.dbfileoutput import excel_append_map, excel_output_mode

        mode = None
        try:
            mode = excel_output_mode(config)
        except NotImplementedError as exc:
            yield "unsupported_excel_output_mode", str(exc), "FormatSpecificOptions/OutputOption"
        try:
            excel_append_map(config, mode=mode or "append")
        except ValueError as exc:
            yield "unsupported_excel_append_map", str(exc), "FormatSpecificOptions/AppendMap"
