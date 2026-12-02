"""Python target operations for XML and JSON carried in table fields."""
from __future__ import annotations

import json
import warnings
from collections import Counter
from copy import copy
from xml.etree import ElementTree

import pandas as pd

from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.tools.jsonparse import _flatten_json
from alteryx2python.tools.xmlparse import _local_name


def json_source_fields(frame, field, include_source):
    if field not in frame.columns:
        raise ValueError(f"JSONParse field is unavailable: {field}")
    return [name for name in frame.columns if include_source or name != field]


def json_result_frame(frame, columns, result_fields, rows):
    result_columns = [name for name, _, _ in result_fields]
    if len(set(result_columns)) != len(result_columns) or set(columns).intersection(result_columns):
        raise ValueError("JSONParse output fields conflict with existing fields")
    output = pd.DataFrame(rows, columns=[*columns, *result_columns], dtype=object)
    schema = {item["name"]: item for item in frame.attrs.get("alteryx_schema", [])}
    output.attrs["alteryx_schema"] = [
        *(schema[name] for name in columns if name in schema),
        *({"name": name, "type": kind, "size": size} for name, kind, size in result_fields),
    ]
    return output


def parse_json_field(frame, field, include_source, *, single_field):
    columns = json_source_fields(frame, field, include_source)
    result_fields = [("JSON_Name", "V_WString", 1073741823), ("JSON_ValueString", "V_WString", 1073741823)]
    if not single_field:
        result_fields.extend([
            ("JSON_ValueInt", "Int64", 8), ("JSON_ValueFloat", "Double", 8), ("JSON_ValueBool", "Bool", 1),
        ])
    scalar_columns = {str: 0, int: 1, float: 2, bool: 3}
    rows = []
    for row in frame.to_dict("records"):
        payload = row[field]
        if pd.isna(payload) or (isinstance(payload, str) and not payload.strip()):
            continue
        source_values = [row[name] for name in columns]
        for name, value in _flatten_json(json.loads(payload)):
            if single_field:
                if isinstance(value, bool):
                    value = str(int(value))
                elif value is not None:
                    value = str(value)
                cells = [value]
            else:
                cells = [None, None, None, None]
                if value is not None:
                    cells[scalar_columns[type(value)]] = value
            rows.append([*source_values, name, *cells])
    return json_result_frame(frame, columns, result_fields, rows)


def json_compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def flatten_json_arrays(frame, field, include_source):
    columns = json_source_fields(frame, field, include_source)
    rows = []
    for row in frame.to_dict("records"):
        parsed = json.loads(row[field])
        values = parsed if isinstance(parsed, list) and parsed else [None]
        source_values = [row[name] for name in columns]
        for index, value in enumerate(values, 1):
            if value is not None and not isinstance(value, str):
                value = json_compact(value)
            rows.append([*source_values, value, index])
    result_fields = [
        (f"{field}_flatten", "V_WString", 1073741823), (f"{field}_idx", "Int32", 4),
    ]
    return json_result_frame(frame, columns, result_fields, rows)


def unnest_json_objects(frame, field, include_source):
    columns = json_source_fields(frame, field, include_source)
    scalar_types = {int: ("Int64", 8), float: ("Double", 8), bool: ("Bool", 1)}
    text_type = ("V_WString", 1073741823)
    observed_types = {}
    records = []
    for row in frame.to_dict("records"):
        parsed = json.loads(row[field])
        if not isinstance(parsed, dict):
            raise ValueError("JSONParse Unnest requires a JSON object in each record")
        for name, value in parsed.items():
            previous = observed_types.setdefault(name, None)
            if value is not None:
                current = scalar_types.get(type(value), text_type)
                if previous is not None and previous != current:
                    raise ValueError(f"JSONParse Unnest column {name!r} has mixed value types")
                observed_types[name] = current
            if isinstance(value, (dict, list)):
                parsed[name] = json_compact(value)
        records.append(([row[name] for name in columns], parsed))
    rows = [[*source, *(record.get(name) for name in observed_types)] for source, record in records]
    result_fields = [(f"{field}.{name}", *(kind or text_type)) for name, kind in observed_types.items()]
    return json_result_frame(frame, columns, result_fields, rows)


def xml_without_tail(element):
    detached = copy(element)
    detached.tail = None
    return ElementTree.tostring(detached, encoding="unicode", short_empty_elements=True).replace(" />", "/>")


def xml_direct_text(element):
    return (element.text or "") + "".join(child.tail or "" for child in element)


def xml_auto_element(root):
    descendants = list(root.iter())[1:]
    counts = Counter(_local_name(element.tag) for element in descendants)
    candidates = {_local_name(element.tag) for element in descendants
                  if len(element) and counts[_local_name(element.tag)] > 1}
    if len(candidates) != 1:
        raise NotImplementedError("XMLParse Auto Detect Child requires one verified repeated parent element")
    return next(iter(candidates))


def xml_partial_root(source):
    parser = ElementTree.XMLPullParser(events=("start",))
    try:
        parser.feed(source)
        return next((element for _, element in parser.read_events()), None)
    except ElementTree.ParseError:
        return None


def xml_values(element, child_values, outer_xml):
    tag = _local_name(element.tag)
    values = {tag: xml_direct_text(element)}
    values.update((_local_name(name), value) for name, value in element.attrib.items())
    if child_values:
        occurrences = Counter()
        for child in element:
            base = _local_name(child.tag)
            occurrences[base] += 1
            position = occurrences[base]
            name = base if position == 1 else f"{base}_{position}"
            values[name] = xml_direct_text(child)
            values.update((f"{name}_{_local_name(attr)}", value) for attr, value in child.attrib.items())
            if outer_xml:
                values[f"{name}_OuterXML"] = xml_without_tail(child)
    if outer_xml:
        values[f"{tag}_OuterXML"] = xml_without_tail(element)
    return values


def parse_xml_field(frame, config):
    field = config["xml_field"]
    selector = config["xml_element"]
    parse_root = config["parse_root"]
    child_values = config["child_values"]
    outer_xml = config["outer_xml"]
    original_columns = list(frame.columns)
    widths = {}
    matched = False
    rows = []
    for row in frame.to_dict("records"):
        source = "" if pd.isna(row[field]) else str(row[field])
        malformed = False
        try:
            root = ElementTree.fromstring(source)
        except ElementTree.ParseError as error:
            if not config["ignore_errors"]:
                raise ValueError(f"XMLParse failed to parse field {field}") from error
            malformed = True
            root = xml_partial_root(source)
        if root is None:
            rows.append(row)
            continue
        if not parse_root and not selector and not malformed:
            selector = xml_auto_element(root)
        elements = [root] if parse_root else [element for element in root.iter()
                                             if _local_name(element.tag) == selector]
        for element in elements:
            extracted = xml_values(element, child_values, outer_xml)
            for name, value in extracted.items():
                if name in original_columns:
                    raise NotImplementedError(f"XMLParse generated field collides with input field: {name}")
                widths[name] = max(widths.get(name, 1), len(value) if not malformed else 0)
            if not malformed:
                rows.append({**row, **extracted})
                matched = True
        if malformed or not elements:
            rows.append(row)
    schema = {item["name"]: item for item in frame.attrs.get("alteryx_schema", [])}
    if not matched and selector and not parse_root:
        warnings.warn(f'No XML Elements named "{selector}" were found.', RuntimeWarning, stacklevel=2)
        widths.setdefault(selector, 0)
    output = pd.DataFrame(rows, columns=[*original_columns, *widths], dtype=object)
    output.attrs["alteryx_schema"] = [
        *(schema[name] for name in original_columns if name in schema),
        *({"name": name, "type": "V_String", "size": width} if width
          else {"name": name, "type": "V_WString", "size": 1073741823}
          for name, width in widths.items()),
    ]
    return output


def lower_document(compiler, kind, config, frame):
    if kind == "JSONParse":
        mode = config.get("mode", "")
        if not (field := config.get("json_field")):
            raise UnsupportedLowering("JSONParse requires a source field")
        include = config.get("include_in_output", False)
        if compiler.amp_engine:
            mode = mode.casefold()
            special = {"flatten": flatten_json_arrays, "unnest": unnest_json_objects}.get(mode)
            if special is not None:
                parse = compiler.linker.function(special)
                return [f"return {parse}({frame}, {field!r}, {include!r})"]
        elif mode in {"Flatten", "Unnest"}:
            raise UnsupportedLowering(f"JSONParse {mode} requires AMP")
        legacy_multi = not config.get("single_field", True)
        multi = mode == ("multifield" if compiler.amp_engine else "MultiField") or (
            legacy_multi and (not compiler.amp_engine or mode != "singlefield")
        )
        parse = compiler.linker.function(parse_json_field)
        return [f"return {parse}({frame}, {field!r}, {include!r}, single_field={not multi!r})"]

    if not config.get("xml_field"):
        raise UnsupportedLowering("XMLParse requires a source field")
    options = {
        "xml_field": config["xml_field"],
        "xml_element": config.get("xml_element", ""),
        "parse_root": config.get("parse_root", False),
        "child_values": config.get("child_values", True),
        "outer_xml": config.get("outer_xml", False),
        "ignore_errors": config.get("ignore_errors", False),
    }
    parse = compiler.linker.function(parse_xml_field)
    return [f"return {parse}({frame}, {options!r})"]
