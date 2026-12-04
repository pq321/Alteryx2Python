from __future__ import annotations

import re
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, snapshot_schema
from alteryx2python.expressions.functions import _datetime_format
from alteryx2python.expressions.verified_functions import datetime_parse
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool


FORMAT_MAP = {
    "Month dd, yyyy": "%B %d, %Y",
    "day, dd Month, yyyy": "%A, %d %B, %Y",
    "day, Month dd, yyyy": "%A, %B %d, %Y",
    "MM-dd/yyyy": "%m-%d/%Y",
    "HH:mm:ss": "%H:%M:%S",
}


def datetime_tool_format(format_name: str) -> str:
    format_name = (format_name or "").strip()
    if not format_name:
        return "%Y-%m-%d %H:%M:%S"
    if format_name in FORMAT_MAP:
        return FORMAT_MAP[format_name]
    if format_name.startswith("%"):
        return format_name
    tokens = {
        "yyyy": "%Y", "yy": "%y", "Month": "%B", "Mon": "%b",
        "mmmm": "%B", "MMMM": "%B", "mmm": "%b", "MMM": "%b", "MM": "%m",
        "day": "%A", "dy": "%a", "dd": "%d", "HH": "%H", "hh": "%H",
        "mm": "%m", "ss": "%S", "d": "%~d", "M": "%~m",
    }

    def directive(match):
        if match[0] == "mm" and (format_name[:match.start()].endswith(":") or format_name[match.end():].startswith(":ss")):
            return "%M"
        return tokens[match[0]]

    pattern = re.sub("|".join(tokens), directive, format_name)
    if not re.fullmatch(r"(?:%[a-zA-Z]|%~[dm]|[^a-zA-Z%]|[TZ])+", pattern):
        raise ValueError(f"Unsupported DateTime format: {format_name}")
    return pattern


def format_datetime_pattern(formatter, pattern):
    if "%~" not in pattern:
        return formatter(pattern)
    # Mark just the unpadded directives so other fields keep their leading zeros.
    marked = re.sub(r"%%|%~([dm])", lambda match: f"\x01%{match[1]}\x02" if match[1] else match[0], pattern)
    formatted = formatter(marked)
    return None if formatted is None else re.sub(r"\x010?([0-9]{1,2})\x02", r"\1", formatted)


def convert_datetime_series(values, pattern, is_from):
    if is_from:
        return values.map(lambda value: format_datetime_pattern(lambda fmt: _datetime_format(value, fmt), pattern))
    pattern = re.sub(r"%%|%~([dm])", lambda match: f"%{match[1]}" if match[1] else match[0], pattern)
    return values.map(lambda value: datetime_parse(value, pattern))


def datetime_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("DateTime tool requires an Input anchor")
    input_frame = inputs["Input"]
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")
    input_field = str(config.get("input_field_name", ""))
    output_field = str(config.get("output_field_name", input_field))
    format_name = str(config.get("format", ""))
    ensure_fields_exist(input_frame, [input_field])

    output = input_frame.copy()
    output[output_field] = convert_datetime_series(
        input_frame[input_field], datetime_tool_format(format_name), bool(config.get("is_from")),
    )

    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="DateTime",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={
            "input_field_name": input_field,
            "output_field_name": output_field,
            "format": format_name,
            "input_schema": snapshot_schema(input_frame),
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class DateTimeTool(BaseTool):
    tool_type = "DateTime"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return datetime_tool(inputs, config, context)
