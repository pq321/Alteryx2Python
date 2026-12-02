from __future__ import annotations

from typing import Any

from alteryx2python.parser.tool_parsers.common import ToolParserResult, as_list, attributes, child, text


def parse_join_config(raw_config: dict[str, Any]) -> ToolParserResult:
    join_info_nodes = as_list(raw_config.get("JoinInfo", []))
    joins = [
        {
            "connection": attributes(join_info).get("connection", ""),
            "field": attributes(field).get("field", ""),
        }
        for join_info in join_info_nodes
        for field in as_list(child(join_info, "Field"))
    ]
    select_config_node = child(raw_config, "SelectConfiguration")
    select_config = child(select_config_node, "Configuration")
    normalized = {
        "join_by_record_pos": str(attributes(raw_config).get("joinByRecordPos", "False")).lower() == "true",
        "joins": joins,
        "output_connection": attributes(select_config).get("outputConnection", ""),
        "order_changed": str(attributes(child(select_config, "OrderChanged")).get("value", "False")).lower() == "true",
        "select_fields": [
            {
                "source": attributes(select_field).get("field", ""),
                "rename": attributes(select_field).get(
                    "rename",
                    _default_join_output_name(
                        attributes(select_field).get("field", ""),
                        attributes(select_field).get("input", ""),
                    ),
                ),
                "input": attributes(select_field).get("input", ""),
                "selected": str(attributes(select_field).get("selected", "True")).lower() == "true",
                **({
                    "dtype": attributes(select_field)["type"],
                    "size": attributes(select_field).get("size"),
                } if "type" in attributes(select_field) else {}),
            }
            for select_field in as_list(child(child(select_config_node, "Configuration"), "SelectFields").get("SelectField", []))
        ],
    }
    return ToolParserResult(normalized_config=normalized)


def _default_join_output_name(field: str, input_prefix: str) -> str:
    if input_prefix and field.startswith(input_prefix):
        return field.removeprefix(input_prefix)
    for prefix in ("Left_", "Right_"):
        if field.startswith(prefix):
            return field.removeprefix(prefix)
    return field
