from __future__ import annotations

from typing import Any

from alteryx2python.parser.tool_parsers.common import ToolParserResult, attributes, child, text
from alteryx2python.parser.tool_parsers.dbfileinput_parser import parse_dbfileinput_config


def parse_dynamicinput_config(raw_config: dict[str, Any]) -> ToolParserResult:
    input_configuration = child(child(raw_config, "InputConfiguration"), "Configuration")
    flag = child(raw_config, "AllowLegacyXls")
    return ToolParserResult(
        {
            "input_configuration": parse_dbfileinput_config(input_configuration).normalized_config,
            "mode": text(child(raw_config, "Mode"), ""),
            "read_list_field": text(child(raw_config, "ReadList_Field"), ""),
            "read_list_type": text(child(raw_config, "ReadList_Type"), ""),
            "error_behaviour": text(child(raw_config, "ErrorBehaviour"), ""),
            "modifications": child(raw_config, "Modifications"),
            **({"allow_legacy_xls": str(attributes(flag).get("value", text(flag))).casefold() in {"true", "1"}}
               if "AllowLegacyXls" in raw_config else {}),
        }
    )
