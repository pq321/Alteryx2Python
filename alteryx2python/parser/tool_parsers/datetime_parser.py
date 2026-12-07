from __future__ import annotations

from typing import Any

from alteryx2python.parser.tool_parsers.common import ToolParserResult, attributes, text


def parse_datetime_config(raw_config: dict[str, Any]) -> ToolParserResult:
    format_choice = text(raw_config.get("Format"))
    format_name = format_choice
    custom_format = text(raw_config.get("CustomFormat"))
    if not format_name or format_name.casefold() == "custom":
        format_name = custom_format or format_name
    return ToolParserResult(
        normalized_config={
            "is_from": str(attributes(raw_config.get("IsFrom", {})).get("value", "False")).lower() == "true",
            "input_field_name": text(raw_config.get("InputFieldName")),
            "language": text(raw_config.get("Language"), "English"),
            "format": format_name,
            "format_choice": format_choice,
            "custom_format": custom_format,
            "output_field_name": text(raw_config.get("OutputFieldName")),
        }
    )
