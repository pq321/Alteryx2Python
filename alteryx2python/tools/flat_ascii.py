"""Explicit-layout Flat ASCII input (no inferred widths)."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from xml.etree import ElementTree as ET

import pandas as pd


def _xml_element(tag, node):
    if not isinstance(node, dict):
        element = ET.Element(tag)
        element.text = str(node)
        return element
    element = ET.Element(tag, {key: str(value) for key, value in node.get("attributes", {}).items()})
    element.text = node.get("text")
    for name, values in node.items():
        if name not in {"text", "attributes"}:
            for value in values if isinstance(values, list) else [values]:
                element.append(_xml_element(name, value))
    return element


def flat_layout_xml(layout):
    """Serialize an embedded workflow XML node or XML fragment for delivery."""
    if isinstance(layout, dict):
        element = _xml_element("FlatFileXML", layout)
        if not len(element) and (element.text or "").strip():
            return element.text.strip()
        return ET.tostring(element, encoding="unicode")
    return str(layout or "").strip()


def _flat_bool(value):
    token = value.casefold()
    if token in {"true", "t", "1", "yes"}:
        return True
    if token in {"false", "f", "0", "no"}:
        return False
    raise ValueError(f"Invalid Flat ASCII boolean: {value!r}")


def _flat_layout_root(xml):
    root = ET.fromstring(xml)
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1].casefold()
        for key, value in list(element.attrib.items()):
            if key != key.casefold():
                element.attrib.pop(key)
                element.set(key.casefold(), value)
    if root.tag == "flatfilexml":
        nested = root.find("flatfile")
        if nested is not None:
            root = nested
        elif not len(root) and (root.text or "").strip():
            return _flat_layout_root(root.text.strip())
    if root.tag not in {"flatfile", "flatfilexml"} or root.get("version", "1") != "1":
        raise ValueError("Flat ASCII requires a version 1 flatfile layout")
    return root


def flat_layout_reference(xml):
    """Return the external layout path stored by the Designer layout wizard."""
    root = _flat_layout_root(xml)
    return root.get("external", "").strip() if root.tag == "flatfile" else ""


def parse_flat_layout(xml):
    """Parse a concrete layout descriptor or an embedded FlatFileXML wrapper."""
    root = _flat_layout_root(xml)
    settings = dict(root.attrib)
    file_node = root.find("file")
    if file_node is not None:
        settings.update(file_node.attrib)
        if (file_node.text or "").strip():
            settings.setdefault("path", file_node.text.strip())
    for child in root:
        if child.tag not in {"file", "fields", "field"} and not len(child):
            settings.setdefault(child.tag, child.get("value", (child.text or "").strip()))
    eol = next((settings[key] for key in ("eoltype", "eol", "linetype") if key in settings), "crlf").casefold()
    if eol not in {"none", "crlf", "lf", "cr"}:
        raise ValueError(f"Unsupported Flat ASCII EOL mode: {eol!r}")
    units = settings.get("widthunits", settings.get("units", "bytes")).casefold()
    if units not in {"byte", "bytes", "char", "chars", "characters", "character"}:
        raise ValueError(f"Unsupported Flat ASCII width units: {units!r}")
    fields = []
    names = set()
    for field in root.iter("field"):
        name = field.get("name")
        kind = field.get("type", "string").casefold()
        width = int(field.get("length", "0"))
        scale = int(field.get("scale", "0"))
        if not name or name in names or width <= 0 or scale < 0 or scale > width:
            raise ValueError(f"Invalid Flat ASCII field name, width or scale: {name!r}")
        if kind not in {"string", "v_string", "wstring", "v_wstring", "bool", "byte", "int16",
                        "int32", "int64", "fixeddecimal", "float", "double"} or "binary" in field.attrib:
            raise NotImplementedError(f"Unsupported Flat ASCII field representation: {name!r} ({kind})")
        names.add(name)
        trim = field.get("trimwhitespace")
        fields.append((name, kind, width, scale, field.get("nullvalue", settings.get("nullvalue")),
                       _flat_bool(trim) if trim is not None else None))
    if not fields:
        raise ValueError("Flat ASCII layout requires declared fields")
    return settings, eol, units in {"byte", "bytes"}, fields


def _flat_value(value, kind, scale, null_value, trim):
    value = value.strip() if trim else value
    if null_value is not None and value == null_value:
        return None
    if kind in {"string", "v_string", "wstring", "v_wstring"}:
        return value
    value = value.strip()
    if not value:
        return None
    if kind == "fixeddecimal":
        with localcontext() as context:
            context.prec = max(context.prec, len(value) + scale)
            number = Decimal(value)
            rounded = number.quantize(Decimal(1).scaleb(-scale))
            if not number.is_finite() or rounded != number:
                raise ValueError("value does not fit declared decimal scale")
            return rounded
    if kind in {"float", "double"}:
        return float(value)
    if kind == "bool":
        return _flat_bool(value)
    bounds = {"byte": (0, 255), "int16": (-2**15, 2**15 - 1),
              "int32": (-2**31, 2**31 - 1), "int64": (-2**63, 2**63 - 1)}
    number = int(value)
    lo, hi = bounds[kind]
    if not lo <= number <= hi:
        raise ValueError("integer does not fit declared field type")
    return number


def _flat_records(stream, width, separator):
    if separator is None:
        yield from iter(lambda: stream.read(width), stream.read(0))
        return
    pending = stream.read(0)
    for chunk in iter(lambda: stream.read(65536), pending):
        parts = (pending + chunk).split(separator)
        pending = parts.pop()
        yield from parts
    if pending:
        yield pending


def _flat_rows(records, payload, width, fields, *, short, long, trim, encoding, nrows, skiprows):
    from itertools import islice

    end = None if nrows is None else skiprows + nrows
    for index, record in enumerate(islice(records, skiprows, end), skiprows + 1):
        if (len(record) < width and not short) or (len(record) > width and not long):
            raise ValueError(f"Flat ASCII record {index} in {payload} has width {len(record)}; expected {width}")
        offset = 0
        row = []
        for name, kind, length, scale, null_value, field_trim in fields:
            data = record[offset:offset + length]
            offset += length
            if len(data) < length:
                row.append(None)
                continue
            try:
                value = data.decode(encoding) if encoding else data
                row.append(_flat_value(value, kind, scale, null_value, trim if field_trim is None else field_trim))
            except (ValueError, InvalidOperation) as exc:
                raise ValueError(f"Invalid Flat ASCII value in {payload}, record {index}, field {name!r}: {exc}") from exc
        yield row


def read_flat_ascii(path, *, layout_xml="", layout_base_dir=None, encoding=None, nrows=None, skiprows=0):
    """Read fixed-width records with an inline or external Designer layout."""
    path = Path(path)
    descriptor = path if not layout_xml else None
    reference = flat_layout_reference(layout_xml) if layout_xml else ""
    if reference:
        descriptor = Path(layout_base_dir or path.parent) / reference.replace("\\", "/")
    if descriptor is not None:
        if not descriptor.is_file():
            raise FileNotFoundError(f"Flat ASCII descriptor not found: {descriptor}")
        layout_xml = descriptor.read_bytes()
    settings, eol, byte_width, fields = parse_flat_layout(layout_xml)
    payload = path
    if not reference and (descriptor is not None or path.suffix.casefold() == ".flat"):
        if not settings.get("path"):
            raise ValueError("Flat ASCII descriptor must specify its data payload path")
        payload = path.parent / settings["path"].replace("\\", "/")
    if not payload.is_file():
        raise FileNotFoundError(f"Flat ASCII data payload not found: {payload}")
    encoding = encoding or settings.get("encoding") or "ascii"
    short = _flat_bool(settings.get("allowshortlines", "false")) and eol != "none"
    long = _flat_bool(settings.get("allowlonglines", "false"))
    trim = _flat_bool(settings.get("trimwhitespace", "false"))
    width = sum(field[2] for field in fields)
    separator = {"none": None, "lf": "\n", "cr": "\r", "crlf": "\r\n"}[eol]
    stream = payload.open("rb") if byte_width else payload.open("r", encoding=encoding, newline="")
    with stream:
        if byte_width:
            if encoding == "utf-8-sig":
                encoding = "utf-8"
                if stream.read(3) != b"\xef\xbb\xbf":
                    stream.seek(0)
            elif encoding == "utf-16":
                bom = stream.read(2)
                if bom not in {b"\xff\xfe", b"\xfe\xff"}:
                    raise ValueError(f"Flat ASCII UTF-16 data requires a BOM: {payload}")
                encoding = "utf-16-le" if bom == b"\xff\xfe" else "utf-16-be"
            if separator is not None:
                separator = separator.encode(encoding)
        records = _flat_records(stream, width, separator)
        rows = list(_flat_rows(records, payload, width, fields, short=short, long=long, trim=trim,
                               encoding=encoding if byte_width else None, nrows=nrows, skiprows=skiprows))
    frame = pd.DataFrame(rows, columns=[field[0] for field in fields], dtype=object)
    types = {"string": "String", "v_string": "V_String", "wstring": "WString", "v_wstring": "V_WString",
             "bool": "Bool", "byte": "Byte", "int16": "Int16", "int32": "Int32", "int64": "Int64",
             "fixeddecimal": "FixedDecimal", "float": "Float", "double": "Double"}
    frame.attrs["alteryx_schema"] = [
        {"name": name, "type": types[kind], "size": length if kind in {"string", "v_string", "wstring", "v_wstring", "fixeddecimal"} else None,
         **({"scale": scale} if kind == "fixeddecimal" else {})}
        for name, kind, length, scale, _, _ in fields
    ]
    return frame
