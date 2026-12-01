"""Decode scalar records in the Designer 2025.1 Browse Everywhere cache."""

import ctypes
from decimal import Decimal
import mmap
import os
import struct

from alteryx2python.yxdb_amp import YxdbAmpError, _FieldDecoder, _parse_record_info

from .runner import file_hash


_HASH_ABI = {
    True: ("AlteryxE2.dll", "781a7d02bb71335fed674a48cd4aa50723120342b8e7721f591c453106c170b7",
           "?GetHashAnchorID@BrowseEverywhere@e2@@YA_KAEBVUString@SRC@@@Z", "utf-8", 13),
    False: ("SrcDataWrap2.dll", "4e26ef79cdddd6c17124312a6b652dfec7f192d6595fdd7316ede84351c1597b",
            "?GetHashAnchorID@BrowseEverywhere@SRC@@YA_KAEBV?$Tstr@_W@2@@Z", "utf-16-le", 14),
}
_FILE_HEADER = struct.Struct("<QQ")
_BLOCK_HEADERS = {True: struct.Struct("<QQQIB"), False: struct.Struct("<QQQIQ")}


def _anchor_hash_function(install_bin, amp):
    library, digest, name, encoding, payload_offset = _HASH_ABI[amp]
    dll = install_bin.resolve() / library
    if file_hash(dll) != digest:
        raise ValueError(f"Raw cache decoding is unverified for this build of {library}")
    with os.add_dll_directory(str(dll.parent)):
        native = ctypes.WinDLL(str(dll))[name]
    native.argtypes = (ctypes.POINTER(ctypes.c_void_p),)
    native.restype = ctypes.c_uint64

    def hash_anchor(anchor):
        raw = anchor.encode(encoding)
        units = len(raw) if amp else len(raw) // 2
        buffer = ctypes.create_string_buffer(payload_offset + len(raw) + 2)
        struct.pack_into("<IIi", buffer, 0, units, units, 1)
        buffer[payload_offset:payload_offset + len(raw)] = raw
        ref = ctypes.c_void_p(ctypes.addressof(buffer))
        return native(ctypes.byref(ref))

    return hash_anchor


def read_scalar_anchors(cache, install_bin, anchors):
    """Read validated scalar anchors without converting numeric values to display strings."""
    amp = cache.suffix.casefold() == ".yxbe2"
    hash_anchor = _anchor_hash_function(install_bin, amp)
    header = _BLOCK_HEADERS[amp]
    with cache.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        capacity, count = _FILE_HEADER.unpack_from(data)
        directory_end = _FILE_HEADER.size + 8 * count
        stride = capacity + header.size
        if not capacity or directory_end + count * stride != len(data):
            raise ValueError("Unverified Browse Everywhere cache directory layout")
        keys = struct.unpack_from(f"<{count}Q", data, _FILE_HEADER.size)
        slots = {}
        for index, key in enumerate(keys):
            start = directory_end + index * stride
            if not key and not any(data[start:start + header.size]):
                # Classic reserves zero-filled blocks for outputs which never wrote a schema.
                continue
            if key in slots:
                raise ValueError("Browse Everywhere cache has duplicate populated anchor keys")
            slots[key] = index
        for item in anchors:
            try:
                key = hash_anchor(item["node_id"] + item["anchor"])
                if key not in slots:
                    raise ValueError("The requested anchor has no raw cache block")
                offset = directory_end + slots[key] * stride
                stored, length, total, meta_length, flag = header.unpack_from(data, offset)
                if not amp:
                    meta_length, flag = flag, meta_length
                if (stored != total or stored != item["stored_rows"] or total != item["total_rows"]
                        or flag or not 0 < meta_length <= length <= capacity):
                    raise ValueError("Raw block header disagrees with the native reader")
                start = offset + header.size
                encoding = "utf-8" if amp else "utf-16-le"
                schema = _parse_record_info(data[start:start + meta_length].decode(encoding).rstrip("\0"))
                if [(f["name"], f["type"]) for f in schema] != [
                    (f["name"], f["type"]) for f in item["schema"]
                ]:
                    raise ValueError("Raw block schema disagrees with the native reader")
                payload = data[start + meta_length:start + length]
                yield item, (_read_amp(payload, schema, stored) if amp else _read_classic(payload, schema, stored))
            except (ValueError, struct.error, ArithmeticError, NotImplementedError, YxdbAmpError) as error:
                yield item, error


def _read_amp(payload, schema, count):
    class InlineRecords:
        def indirect_value(self, offset):
            raise NotImplementedError("Indirect Browse Everywhere scalar values are unverified")

    view = memoryview(payload)
    position = 0
    rows = []
    try:
        decoder = _FieldDecoder(schema, InlineRecords(), allow_unverified=True)
        for _ in range(count):
            length, = struct.unpack_from("<I", view, position)
            position += 4
            rows.append(decoder.decode_record(view[position:position + length]))
            position += length
    except YxdbAmpError as error:
        raise ValueError(str(error)) from error
    if position != len(view):
        raise ValueError("AMP Browse Everywhere records disagree with the declared block size")
    return rows


def _read_classic(payload, schema, count):
    from yxdb._metainfo_field import MetaInfoField
    from yxdb._yxdb_record import YxdbRecord

    fields = [
        MetaInfoField(field["name"],
                      "String" if field["type"] in {"FixedDecimal", "Time"} else field["type"],
                      int(field["size"] or (8 if field["type"] == "Time" else 0)), int(field["scale"] or 0))
        for field in schema
    ]
    record = YxdbRecord(fields)
    rows = []
    position = 0
    view = memoryview(payload)
    for _ in range(count):
        end = position + record.fixed_size
        if record.has_var:
            length, = struct.unpack_from("<I", view, end)
            end += 4 + length
        if end > len(view):
            raise ValueError("Classic Browse Everywhere record exceeds its block")
        values = [record.extract_from_index(index, view[position:end]) for index in range(len(fields))]
        for index, field in enumerate(schema):
            if field["type"] == "FixedDecimal" and values[index] is not None:
                values[index] = Decimal(values[index])
        rows.append(values)
        position = end
    if position != len(view):
        raise ValueError("Classic Browse Everywhere records disagree with the declared block size")
    return rows
