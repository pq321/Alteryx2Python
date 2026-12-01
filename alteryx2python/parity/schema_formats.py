"""Read the same local file format declarations that Designer uses for its UI."""

import json
from pathlib import Path
import subprocess
import sys
from xml.etree import ElementTree as ET

from .runner import file_hash


# Designer treats TXT and TSV as variants of FileFormat 0 (CSV).
FORMATS = {"csv": "csv", "xlsx": "xlsx", "xlsm": "xlsm", "xls": "",
           "yxdb": "yxdb", "json": "json", "xml": "xml"}
FORMAT_CONTROLS = {
    "DbFileInput": {"InputOptions": "Configuration"},
    "DbFileOutput": {"OutputOptions": "Configuration"},
    "DynamicInput": {"InputOptions": "Configuration/InputConfiguration/Configuration"},
    "RunCommand": {
        "InputOptions": "Configuration/InputConfiguration/Configuration",
        "OutputOptions": "Configuration/OutputConfiguration/Configuration",
    },
}


def parse_format_options(xml):
    root = ET.fromstring(xml)
    if root.tag != "FormatSpecificOptions":
        raise ValueError(f"Unexpected format configuration root: {root.tag}")
    controls = {}
    for direction in ("InputOptions", "OutputOptions"):
        options = {}
        for element in root.findall(f"{direction}/Option"):
            kind = element.attrib["type"]
            values = [item.attrib["name"] for item in element.findall("Value")]
            if kind.casefold() == "bool":
                values = ["False", "True"]
            record = {"type": kind, "default": element.get("defaultValue", ""), "declared": values,
                      "confidence": "static_only"}
            if element.get("desc", "").startswith("AMP Only:"):
                record["engine"] = "amp"
            options[element.attrib["name"]] = record
        if root.find(direction) is not None:
            controls[direction] = options
    return controls


def collect_file_formats(root, schemas):
    library = root / "bin" / "SrcLib.dll"
    if sys.platform != "win32" or not library.is_file() or not schemas.keys() & FORMAT_CONTROLS.keys():
        return
    try:
        result = subprocess.run(
            [sys.executable, "-m", __name__, str(library)], capture_output=True,
            encoding="utf-8", timeout=25, check=False,
        )
        if result.returncode != 0:
            return
        formats = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return
    evidence = {"source": "designer_format_api", "path": library.relative_to(root).as_posix(),
                "sha256": file_hash(library), "symbol": "DWC_GetNamedFormatSpecificOptions"}
    for tool, directions in FORMAT_CONTROLS.items():
        if schema := schemas.get(tool):
            for name, declarations in formats.items():
                for direction, prefix in directions.items():
                    if direction not in declarations:
                        continue
                    if name == "xls" and direction == "OutputOptions":
                        continue
                    options = {f"{prefix}/FormatSpecificOptions/{key}": value
                               for key, value in declarations[direction].items()}
                    schema.format_domains.setdefault(name, {"evidence": evidence, "axes": {}})["axes"].update(options)
                    for axis in options:
                        schema.observe(axis, "")
            if schema.format_domains:
                schema.sources.add(evidence["path"])


def _read_installed_formats(library):
    from ctypes import WinDLL, c_int, c_wchar_p, create_unicode_buffer
    from os import add_dll_directory

    formats = {}
    with add_dll_directory(str(library.parent)):
        api = WinDLL(str(library)).DWC_GetNamedFormatSpecificOptions
        api.argtypes = [c_wchar_p, c_int, c_wchar_p, c_wchar_p, c_wchar_p, c_wchar_p]
        api.restype = c_int
        for name, format_id in FORMATS.items():
            buffer = create_unicode_buffer(65536)
            size = api(buffer, len(buffer), "schema-probe." + name, format_id, "", "unknown")
            if 0 < size < len(buffer):
                formats[name] = parse_format_options(buffer.value)
    return formats


if __name__ == "__main__":
    print(json.dumps(_read_installed_formats(Path(sys.argv[1]))))
