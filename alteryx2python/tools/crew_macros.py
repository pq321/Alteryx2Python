"""Native implementations of the standard CReW utility macros."""
from __future__ import annotations

import csv
from pathlib import PureWindowsPath
import re
from xml.etree import ElementTree as ET

from alteryx2python.parser.tool_parsers.common import ToolParserResult, attributes, text


BARRIER_TYPES = {"CReWParallelBlockUntilDone", "CReWLabelledBlockUntilDone"}
_MACRO_TYPES = {
    "crew_waitasecond.yxmc": "CReWWaitASecond",
    "crew_parallelblockuntildone.yxmc": "CReWParallelBlockUntilDone",
    "crew_labelledblockuntildone.yxmc": "CReWLabelledBlockUntilDone",
    "crew_ensurefields.yxmc": "CReWEnsureFields",
}


def crew_macro_type(path):
    return _MACRO_TYPES.get(PureWindowsPath(path).name.casefold())


def _anchor_number(name):
    match = re.search(r"\d+$", name)
    return int(match[0]) if match else None


def ordered_anchors(anchors):
    def key(name):
        number = _anchor_number(name)
        return (number is not None, number or 0, name.casefold(), name)

    return sorted(anchors, key=key)


def barrier_routes(inputs, outputs):
    ordered_inputs = ordered_anchors(inputs)
    ordered_outputs = ordered_anchors(outputs)
    if not ordered_inputs:
        raise ValueError("CReW barrier requires an input")
    if len(ordered_inputs) == 1:
        return dict.fromkeys(ordered_outputs, ordered_inputs[0])
    numbered = {_anchor_number(name): name for name in ordered_inputs if _anchor_number(name) is not None}
    routes = {}
    for index, output in enumerate(ordered_outputs):
        source = numbered.get(_anchor_number(output))
        if source is None:
            if index >= len(ordered_inputs):
                raise ValueError(f"CReW barrier has no input for {output}")
            source = ordered_inputs[index]
        routes[output] = source
    return routes


def barrier_tool(inputs, config, context):
    outputs = config.get("node_output_anchors") or ("Output",)
    return {output: inputs[source].copy() for output, source in barrier_routes(inputs, outputs).items()}


def ensure_fields(frame, fields):
    out = frame.copy()
    for field in fields:
        if field not in out.columns:
            out[field] = None
    return out


def ensure_fields_tool(inputs, config, context):
    if len(inputs) != 1:
        raise ValueError("CReW Ensure Fields requires one input")
    outputs = config.get("node_output_anchors") or ("Output",)
    out = ensure_fields(next(iter(inputs.values())), config.get("fields", ()))
    return {output: out.copy() for output in outputs}


def parse_ensure_fields(raw):
    values = raw.get("Value", [])
    values = values if isinstance(values, list) else [values]
    fields = []

    def collect_entries(node):
        name = node.get("name") or node.get("field")
        if name and node.tag in {"Field", "SelectField"} and node.get("selected", "true").casefold() == "true":
            fields.append(name)

    for value in values:
        attrs = attributes(value)
        name = " ".join(attrs.get("name", "").split()).casefold()
        if name not in {"", "fields", "field names", "fieldnames", "field list", "fieldlist"} and not re.fullmatch(
            r"text\s*box(?:\s*\(\d+\))?", name
        ):
            continue
        payload = text(value, attrs.get("value", "")).strip()
        if payload.startswith("<"):
            for node in ET.fromstring("<Fields>" + payload + "</Fields>").iter():
                collect_entries(node)
        elif payload:
            for row in csv.reader(payload.splitlines()):
                for entry in row:
                    name, sep, selected = entry.strip().rpartition("=")
                    if sep and selected.casefold() in {"true", "false"}:
                        if selected.casefold() == "true":
                            fields.append(name.strip())
                    else:
                        fields.append(entry.strip())
        if isinstance(value, dict):
            for tag in ("Field", "SelectField"):
                entries = value.get(tag, [])
                for entry in entries if isinstance(entries, list) else [entries]:
                    collect_entries(ET.Element(tag, attributes(entry)))
    return ToolParserResult({"fields": list(dict.fromkeys(field for field in fields if field))})


IMPLEMENTATIONS = {**dict.fromkeys(BARRIER_TYPES, barrier_tool), "CReWEnsureFields": ensure_fields_tool}
ANCHORS = {}
PARSERS = {"CReWEnsureFields": parse_ensure_fields}
