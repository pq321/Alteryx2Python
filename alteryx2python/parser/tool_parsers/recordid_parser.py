from __future__ import annotations

from typing import Any

from alteryx2python.parser.tool_parsers.common import ToolParserResult, as_list, attributes, child, text


def parse_recordid_config(raw_config: dict[str, Any]) -> ToolParserResult:
    field_type = raw_config.get("FieldType")
    group_fields = [
        str(attributes(field).get("name", ""))
        for field in as_list(child(raw_config, "GroupFields").get("Field", []))
        if attributes(field).get("name")
    ]
    normalized = {
        "field_name": text(raw_config.get("FieldName"), "RecordID"),
        "start_value": int(text(raw_config.get("StartValue"), "1")),
        "field_type": text(field_type, "Int32"),
        "field_size": int(text(raw_config.get("FieldSize"), attributes(field_type).get("size", "6"))),
        "position": int(text(raw_config.get("Position"), "0")),
        "group_fields": group_fields,
    }
    return ToolParserResult(normalized_config=normalized)
