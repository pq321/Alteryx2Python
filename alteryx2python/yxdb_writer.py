"""Write scalar records in the Classic and AMP YXDB containers."""

from pathlib import Path

import pandas as pd


def _output_fields(frame, amp, text_input):
    from pandas.api.types import is_bool_dtype, is_integer_dtype, is_float_dtype

    declared = {field["name"]: field for field in frame.attrs.get("alteryx_schema", [])}
    fields = []
    for name, series in frame.items():
        field = dict(declared.get(name, {}), name=str(name))
        if not field.get("type"):
            values = series.dropna().tolist()
            if is_bool_dtype(series.dtype) or values and all(isinstance(value, bool) for value in values):
                field["type"] = "Bool"
            elif is_integer_dtype(series.dtype) or values and all(type(value) is int for value in values):
                lo, hi = min(values, default=0), max(values, default=0)
                if not amp and 0 <= lo <= hi <= 255:
                    field["type"] = "Byte"
                elif -(2 ** 31) <= lo <= hi < 2 ** 31:
                    field["type"] = "Int32"
                else:
                    field["type"] = "Int64"
            elif is_float_dtype(series.dtype) or values and all(isinstance(value, float) for value in values):
                field["type"] = "Double"
            elif all(isinstance(value, str) for value in values):
                field.update(type="V_WString", size=1073741823)
            else:
                raise NotImplementedError(f"YXDB requires a supported Alteryx type for {name!r}")
        if text_input and field["type"] == "V_String":
            if amp:
                field["size"] = 2147483647
            else:
                field["type"] = "String"
        if text_input:
            field.setdefault("source", "TextInput:")
        fields.append(field)
    return fields


def _record_xml(fields, classic):
    from xml.etree import ElementTree as ET

    record = ET.Element("RecordInfo")
    for field in fields:
        attributes = {key: str(field[key]) for key in ("name", "type", "size", "scale", "source", "description")
                      if field.get(key) is not None}
        ET.SubElement(record, "Field", attributes)
    if not classic:
        return ET.tostring(record, encoding="utf-8")
    meta = ET.Element("MetaInfo", connection="Output")
    meta.append(record)
    return (ET.tostring(meta, encoding="unicode") + "\0").encode("utf-16-le")


def _classic_record(values, fields):
    from struct import pack

    numeric = {"Byte": "B", "Int16": "h", "Int32": "i", "Int64": "q", "Float": "f", "Double": "d"}
    fixed = bytearray()
    variable = bytearray()
    has_variable = False
    fixed_size = 0
    for field in fields:
        kind = field["type"]
        if kind in numeric:
            fixed_size += {"B": 2, "h": 3, "i": 5, "q": 9, "f": 5, "d": 9}[numeric[kind]]
        elif kind == "Bool":
            fixed_size += 1
        elif kind.startswith("V_") or kind == "Blob":
            fixed_size += 4
            has_variable = True
        elif kind in {"Date", "Time", "DateTime"}:
            fixed_size += {"Date": 10, "Time": 8, "DateTime": 19}[kind] + 1
        elif kind in {"String", "WString", "FixedDecimal"}:
            fixed_size += int(field["size"]) * (2 if kind == "WString" else 1) + 1
        else:
            raise NotImplementedError(f"Classic YXDB cannot write {kind}")
    for value, field in zip(values, fields, strict=True):
        kind = field["type"]
        null = pd.isna(value)
        if kind == "Bool":
            fixed.append(2 if null else int(bool(value)))
        elif kind in numeric:
            fixed.extend(pack("<" + numeric[kind], 0 if null else value))
            fixed.append(int(null))
        elif kind.startswith("V_") or kind == "Blob":
            if null:
                fixed.extend(pack("<I", 1))
                continue
            data = bytes(value) if kind == "Blob" else value.encode("utf-16-le" if kind == "V_WString" else "latin-1")
            if not data:
                fixed.extend(pack("<I", 0))
            else:
                fixed.extend(pack("<I", fixed_size + 4 + len(variable) - len(fixed)))
                variable.extend(pack("<I", len(data) * 2))
                variable.extend(data)
        else:
            width = {"Date": 10, "Time": 8, "DateTime": 19}.get(kind, field.get("size"))
            width = int(width) * (2 if kind == "WString" else 1)
            if not null and kind == "Date":
                value = pd.Timestamp(value).date().isoformat()
            data = b"" if null else str(value).encode("utf-16-le" if kind == "WString" else "latin-1")
            if len(data) > width:
                raise ValueError(f"Value exceeds Classic YXDB field width for {field['name']!r}")
            fixed.extend(data.ljust(width, b"\0"))
            fixed.append(int(null))
    if has_variable:
        fixed.extend(pack("<I", len(variable)))
        fixed.extend(variable)
    return fixed


def _amp_record(values, fields):
    from struct import pack

    numeric = {"Byte": (7, "B"), "Int16": (8, "h"), "Int32": (9, "i"), "Int64": (10, "q"),
               "Float": (11, "f"), "Double": (12, "d")}
    body = bytearray()
    for value, field in zip(values, fields, strict=True):
        kind = field["type"]
        null = pd.isna(value)
        if kind == "Bool":
            body.append(0x45 if null else 0x14 + bool(value))
        elif kind in numeric:
            tag, encoding = numeric[kind]
            if null:
                body.append(tag | 0x40)
            else:
                body.append(tag)
                body.extend(pack("<" + encoding, value))
        elif kind in {"V_String", "V_WString"}:
            if null:
                body.append(0x41)
                continue
            data = value.encode("utf-8")
            size = len(data)
            if size >= 32768:
                raise NotImplementedError("AMP YXDB indirect strings are not supported by the writer")
            body.extend(bytes([0x80 | size]) if size < 128 else pack("<BH", 1, size))
            body.extend(data)
        else:
            raise NotImplementedError(f"AMP YXDB cannot write {kind}")
    return body


def write_yxdb_table(path, frame, *, amp=False, compatible=False, save_source=True, text_input=False):
    from struct import pack, pack_into
    from uuid import uuid4

    fields = _output_fields(frame, amp, text_input)
    if not save_source:
        for field in fields:
            field.pop("source", None)
    if amp:
        for field in fields:
            field["type"] = {"String": "V_String", "WString": "V_WString"}.get(field["type"], field["type"])
    native_amp = amp and not compatible
    metadata = _record_xml(fields, classic=not native_amp)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create sibling temp file directly in path.parent so Windows preserves folder ACL inheritance.
    scratch = path.with_name(f".{path.stem}.{uuid4().hex}.tmp{path.suffix}")
    try:
        with scratch.open("wb") as stream:
            if native_amp:
                stream.write(b"Alteryx e2 Database file".ljust(64, b" "))
                stream.write(bytes.fromhex("080244000100004000") + bytes(23))
                stream.write(pack("<I", len(metadata)))
                stream.write(metadata)
                offsets = []
                records = bytearray()
                count = 0

                def flush_packet():
                    offsets.append((stream.tell(), count))
                    stream.write(pack("<BI", 2, 9 + len(records)))
                    stream.write(pack("<BII", 0, len(records), count))
                    stream.write(records)

                for values in frame.itertuples(index=False, name=None):
                    record = _amp_record(values, fields)
                    if records and len(records) + len(record) + 4 > 0x400000:
                        flush_packet()
                        records.clear()
                        count = 0
                    records.extend(pack("<I", len(record)))
                    records.extend(record)
                    count += 1
                if count:
                    flush_packet()
                stream.write(pack("<Bq", 0, -1))
                for offset, count in offsets:
                    stream.write(pack("<QI", offset, count))
                stream.write(pack("<QQ", len(offsets), len(frame)) + b"YXE2")
            else:
                header = bytearray(512)
                header[:21] = b"Alteryx Database File"
                header[64:68] = bytes.fromhex("04024400")
                pack_into("<I", header, 80, len(metadata) // 2)
                pack_into("<Q", header, 104, len(frame))
                stream.write(header)
                stream.write(metadata)
                offsets = []
                buffer = bytearray()

                def flush_block():
                    offsets.append(stream.tell())
                    stream.write(pack("<I", len(buffer) | 0x80000000))
                    stream.write(buffer)

                for values in frame.itertuples(index=False, name=None):
                    buffer.extend(_classic_record(values, fields))
                    while len(buffer) >= 262144:
                        block = buffer[262144:]
                        del buffer[262144:]
                        flush_block()
                        buffer = block
                if buffer:
                    flush_block()
                index_offset = stream.tell()
                stream.write(pack("<I", len(offsets)))
                for offset in offsets:
                    stream.write(pack("<Q", offset))
                stream.seek(96)
                stream.write(pack("<QQI", index_offset, len(frame), len(offsets)))
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)
