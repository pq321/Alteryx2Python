from __future__ import annotations

from typing import Any

from alteryx2python.parser.tool_parsers.common import ToolParserResult, as_list, attributes, child
from alteryx2python.tools.field_contracts import DEFAULT_SIZES


_TYPE_NAMES = {name.casefold(): name for name in DEFAULT_SIZES}


def parse_select_config(raw_config: dict[str, Any], *, default_rename: bool = True) -> ToolParserResult:
    select_fields_node = child(raw_config, "SelectFields")
    select_fields = as_list(select_fields_node.get("SelectField", []))
    parsed_fields: list[dict[str, Any]] = []
    warnings: list[str] = []

    for field in select_fields:
        field_attrs = attributes(field)
        source = field_attrs.get("field", "")
        rename = field_attrs.get("rename", source if default_rename else None)
        dtype = field_attrs.get("type")
        if dtype and dtype not in {"string", "int64", "bool"}:
            dtype = _TYPE_NAMES.get(dtype.casefold(), dtype)
        parsed_fields.append(
            {
                "source": source,
                "rename": rename,
                "selected": str(field_attrs.get("selected", "True")).lower() == "true",
                "dtype": dtype,
                "forced": str(field_attrs.get("forced", "False")).lower() == "true",
                "size": field_attrs.get("size"),
            }
        )

    if not parsed_fields:
        warnings.append("Select config contains no SelectField entries")

    return ToolParserResult(
        normalized_config={
            "select_fields": parsed_fields,
            "order_changed": _bool_attribute(child(raw_config, "OrderChanged"), "value"),
        },
        warnings=warnings,
    )


def _bool_attribute(node: Any, name: str) -> bool | None:
    raw_value = attributes(node).get(name)
    if raw_value in (None, ""):
        return None
    return str(raw_value).lower() == "true"
