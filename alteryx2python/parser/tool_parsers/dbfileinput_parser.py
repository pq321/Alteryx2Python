from __future__ import annotations

from typing import Any

from alteryx2python.parser.tool_parsers.common import ToolParserResult, attributes, child, text


def parse_dbfileinput_config(raw_config: dict[str, Any]) -> ToolParserResult:
    file_node = child(raw_config, "File")
    normalized = {
        "file": text(file_node, ""),
        "file_attributes": attributes(file_node),
        "format_specific_options": child(raw_config, "FormatSpecificOptions"),
    }
    if "FlatFileXML" in raw_config:
        normalized["flat_file_xml"] = child(raw_config, "FlatFileXML")
    if "AllowLegacyXls" in raw_config:
        flag = child(raw_config, "AllowLegacyXls")
        normalized["allow_legacy_xls"] = str(attributes(flag).get("value", text(flag))).casefold() in {"true", "1"}
    return ToolParserResult(normalized_config=normalized)
