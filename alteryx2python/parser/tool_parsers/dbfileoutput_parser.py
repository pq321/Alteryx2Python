from __future__ import annotations

from typing import Any

from alteryx2python.parser.tool_parsers.common import ToolParserResult, attributes, child, text


def parse_dbfileoutput_config(raw_config: dict[str, Any]) -> ToolParserResult:
    file_node = child(raw_config, "File")
    format_options = child(raw_config, "FormatSpecificOptions")
    disable = child(raw_config, "Disable")
    normalized = {
        "disabled": str(attributes(disable).get("value", text(disable, ""))).strip().casefold() in {"true", "1"},
        "file": text(file_node, ""),
        "file_attributes": attributes(file_node),
        "format_specific_options": format_options,
        "output_option": text(format_options.get("OutputOption"), ""),
        "multi_file": attributes(child(raw_config, "MultiFile")).get("value", "").casefold() in {"true", "1"},
        "multi_file_type": text(child(raw_config, "MultiFileType"), ""),
        "multi_file_field": text(child(raw_config, "MultiFileField"), ""),
        "keep_file_field": attributes(child(raw_config, "KeepField")).get("value", "").casefold() in {"true", "1"},
    }
    return ToolParserResult(normalized_config=normalized)
