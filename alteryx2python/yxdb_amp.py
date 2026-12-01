"""Pure-Python decoder for AMP-engine YXDB files (Alteryx "e2" / DataWrap3 format).

Target: files whose first bytes are the ASCII signature "Alteryx e2 Database file"
(written by Designer's AMP engine through Db File Output with FileFormat="19" and
RunWithE2=True).  The classic (non-AMP) YXDB reader lives in alteryx2python.yxdb_file
and is unrelated on disk.

Every rule implemented here is derived from Alteryx Designer 2025.1.2's
D:/Alteryx/bin/AlteryxE2.dll (strings, export names and disassembly) and from
native samples with known plaintext.  The full evidence table is in
docs/contracts/yxdb_amp_format.md.  Rules that are implemented from static evidence
only (no native sample yet) are gated: by default they raise UnsupportedAmpFeature
unless allow_unverified=True is passed.

Container layout (version 8)::

    0x00  "Alteryx e2 Database file" padded with spaces to 0x40
    0x40  u8 version (8; 7 also accepted)   0x41 u8 = 0x02   0x42 u8 'D'   0x43 u8 0
    0x44  u8 compression scheme (must be 1) 0x45 u32 flags (only bit 22 may be set)
    0x49  23 zero bytes
    0x60  u32 xmlLen, then UTF-8 RecordInfo XML (xmlLen bytes)
    ...   blocks:  u8 type, u32 size, u8 compressionId, payload (size-1 bytes)
                   type 1 = indirect (large) value, type 2 = record packet, 0 = end
    ...   u8 0x00 terminator
          u64 spatial index offset (-1 = none)      [version 8 only]
          N x { u64 packet offset, u32 record count }
          u64 N (packets)   u64 total records   "YXE2"
"""
from __future__ import annotations

import struct
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

__all__ = [
    "YxdbAmpError", "YxdbAmpFormatError", "UnsupportedAmpFeature",
    "read_amp_yxdb", "inspect_amp_yxdb", "is_amp_yxdb",
    "AMP_SIGNATURE", "AMP_FOOTER",
]


class YxdbAmpError(Exception):
    """Base class for AMP YXDB decoding problems."""


class YxdbAmpFormatError(YxdbAmpError):
    """The file is not an AMP YXDB or violates the container invariants."""


class UnsupportedAmpFeature(YxdbAmpError):
    """The file uses a feature this decoder does not (yet) support.

    Raised instead of returning data that may be wrong: unknown block types,
    unrecognised field tags, or value encodings that are only proven from
    disassembly and have not yet been confirmed with a native sample.
    """


AMP_SIGNATURE = b"Alteryx e2 Database file"
AMP_FOOTER = b"YXE2"
SUPPORTED_VERSIONS = (7, 8)
HEADER_SIZE = 0x60
XML_LENGTH_OFFSET = 0x60

COMPRESSION_NONE = 0x00
COMPRESSION_SNAPPY = 0x0A
BLOCK_INDIRECT_VALUE = 1
BLOCK_RECORD_PACKET = 2
BLOCK_TERMINATOR = 0

# Raw field tags (first byte of every field value).  AlteryxE2.dll DecodeField.hpp
# jump table at 0x1801c8c64 (see docs).
TAG_STRING = 1            # V_String / V_WString: 0x80|len short form or [01][u16 len], UTF-8 bytes
TAG_BLOB = 2              # [02][u16 len][bytes]
TAG_SPATIAL_OBJ = 3       # [03][u16 len][bytes]
TAG_FIXED_DECIMAL = 4     # [04][u8 n][u8 sign|scale][packed BCD digits]
TAG_BOOL = 5              # logical Bool; on disk only as the null tag 0x45
TAG_INT_ZERO = 6          # [06]  integer 0 for any integer column (no payload)
TAG_INT_U8 = 7            # [07][u8]   unsigned 0..255 (Byte and small ints)
TAG_INT16 = 8             # [08][i16]
TAG_INT32 = 9             # [09][i32]
TAG_INT64 = 10            # [0a][i64]
TAG_FLOAT = 11            # [0b][f32]
TAG_DOUBLE = 12           # [0c][f64]
TAG_DATE = 13             # [0d][i24 day number]
TAG_DATETIME = 14         # [0e][u24 centi-seconds of day][i24 day number]
TAG_TIME = 15             # [0f][u24 centi-seconds of day]
TAG_IFV_STRING = 17       # [11][u64 offset of a type-1 (indirect value) block]
TAG_IFV_BLOB = 18         # [12][u64 block offset]
TAG_IFV_SPATIAL = 19      # [13][u64 block offset]
TAG_BOOL_FALSE = 20       # [14]
TAG_BOOL_TRUE = 21        # [15]
TAG_DATETIME_HIRES = 22   # [16][hdr][u24 csec][i24 day][fraction bytes]
TAG_TIME_HIRES = 23       # [17][hdr][u24 csec][fraction bytes]
TAG_NULL_FLAG = 0x40      # canonical tag | 0x40 => null, one byte, no payload

SHORT_STRING_FLAG = 0x80
INLINE_LIMIT = 0x8000     # values >= 32768 bytes may become indirect (IFV) values
HIRES_LENGTH_TABLE = (0, 0, 0, 0, 1, 1, 2, 2, 3, 3, 3, 4, 4, 5, 5, 5, 6, 6, 7)
FIXED_SIZE = {TAG_INT_ZERO: 0, TAG_INT_U8: 1, TAG_INT16: 2, TAG_INT32: 4, TAG_INT64: 8,
              TAG_FLOAT: 4, TAG_DOUBLE: 8, TAG_DATE: 3, TAG_DATETIME: 6, TAG_TIME: 3}

# RecordInfo "type" -> (value tags accepted, tag used for null).
TYPE_TAGS = {
    "V_String": (frozenset({TAG_STRING, TAG_IFV_STRING}), TAG_STRING),
    "V_WString": (frozenset({TAG_STRING, TAG_IFV_STRING}), TAG_STRING),   # stored UTF-8 (unicode optimisation)
    "String": (frozenset({TAG_STRING, TAG_IFV_STRING}), TAG_STRING),
    "WString": (frozenset({TAG_STRING, TAG_IFV_STRING}), TAG_STRING),
    "Blob": (frozenset({TAG_BLOB, TAG_IFV_BLOB}), TAG_BLOB),
    "SpatialObj": (frozenset({TAG_SPATIAL_OBJ, TAG_IFV_SPATIAL}), TAG_SPATIAL_OBJ),
    "FixedDecimal": (frozenset({TAG_FIXED_DECIMAL}), TAG_FIXED_DECIMAL),
    "Bool": (frozenset({TAG_BOOL_FALSE, TAG_BOOL_TRUE}), TAG_BOOL),
    "Byte": (frozenset({TAG_INT_ZERO, TAG_INT_U8}), TAG_INT_U8),
    "Int16": (frozenset({TAG_INT_ZERO, TAG_INT_U8, TAG_INT16}), TAG_INT16),
    "Int32": (frozenset({TAG_INT_ZERO, TAG_INT_U8, TAG_INT16, TAG_INT32}), TAG_INT32),
    "Int64": (frozenset({TAG_INT_ZERO, TAG_INT_U8, TAG_INT16, TAG_INT32, TAG_INT64}), TAG_INT64),
    "Float": (frozenset({TAG_FLOAT}), TAG_FLOAT),
    "Double": (frozenset({TAG_DOUBLE}), TAG_DOUBLE),
    "Date": (frozenset({TAG_DATE}), TAG_DATE),
    "DateTime": (frozenset({TAG_DATETIME, TAG_DATETIME_HIRES}), TAG_DATETIME),
    "Time": (frozenset({TAG_TIME, TAG_TIME_HIRES}), TAG_TIME),
}

# Column types whose value decoding is proven by a native sample with known plaintext
# (tests/test_yxdb_amp/fixtures, produced by Designer 2025.1.2 on 2026-12-01).
VERIFIED_TYPES = frozenset({
    "V_String", "V_WString", "Blob", "Byte", "Int16", "Int32", "Int64", "Float", "Double",
    "FixedDecimal", "Date", "DateTime", "Time", "Bool",
})
# Column types implemented from disassembly but not yet confirmed by a sample: the fixed-width
# Alteryx string types are assumed to be stored like V_String (the e2 engine has no fixed strings).
UNVERIFIED_TYPES = frozenset({"String", "WString"})

_EDN_EPOCH = datetime(1899, 12, 30)   # SRC YMD::SetFromEdn day number epoch (hypothesis, see docs)


# --------------------------------------------------------------------------- snappy
def snappy_decompress(data: bytes, *, expected: int | None = None) -> bytes:
    """Decode one raw Snappy stream (varint length + literal/copy elements)."""
    pos = 0
    length = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise YxdbAmpFormatError("snappy: truncated length preamble")
        byte = data[pos]
        pos += 1
        length |= (byte & 0x7F) << shift
        if byte < 0x80:
            break
        shift += 7
        if shift > 35:
            raise YxdbAmpFormatError("snappy: length preamble too long")
    if expected is not None and length != expected:
        raise YxdbAmpFormatError(f"snappy: declared length {length} != expected {expected}")
    out = bytearray()
    end = len(data)
    while pos < end:
        tag = data[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:                                  # literal
            n = tag >> 2
            if n >= 60:
                nbytes = n - 59
                if pos + nbytes > end:
                    raise YxdbAmpFormatError("snappy: truncated literal length")
                n = int.from_bytes(data[pos:pos + nbytes], "little")
                pos += nbytes
            n += 1
            if pos + n > end:
                raise YxdbAmpFormatError("snappy: truncated literal")
            out += data[pos:pos + n]
            pos += n
            continue
        if kind == 1:                                  # copy, 1-byte offset
            n = 4 + ((tag >> 2) & 7)
            if pos >= end:
                raise YxdbAmpFormatError("snappy: truncated copy1")
            offset = ((tag >> 5) & 7) << 8 | data[pos]
            pos += 1
        else:
            nbytes = 2 if kind == 2 else 4
            n = (tag >> 2) + 1
            if pos + nbytes > end:
                raise YxdbAmpFormatError("snappy: truncated copy offset")
            offset = int.from_bytes(data[pos:pos + nbytes], "little")
            pos += nbytes
        start = len(out) - offset
        if offset == 0 or start < 0:
            raise YxdbAmpFormatError("snappy: invalid copy offset")
        for i in range(n):                             # overlapping copies allowed
            out.append(out[start + i])
        if len(out) > length:
            raise YxdbAmpFormatError("snappy: output longer than declared")
    if len(out) != length:
        raise YxdbAmpFormatError(f"snappy: produced {len(out)} bytes, declared {length}")
    return bytes(out)


# --------------------------------------------------------------------------- helpers
def _u24(buf, at: int) -> int:
    return buf[at] | buf[at + 1] << 8 | buf[at + 2] << 16


def _i24(value: int) -> int:
    return value - 0x1000000 if value & 0x800000 else value


def is_amp_yxdb(path) -> bool:
    with Path(path).open("rb") as stream:
        return stream.read(len(AMP_SIGNATURE)) == AMP_SIGNATURE


def _decode_utf8(raw: bytes, what: str) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise YxdbAmpFormatError(f"invalid UTF-8 in {what}: {exc}") from exc


def _time_from_csec(csec: int, micro: int) -> time:
    if csec < 0 or csec >= 8_640_000:
        raise YxdbAmpFormatError(f"time-of-day value {csec} out of range")
    return time(hour=csec // 360000, minute=(csec // 6000) % 60, second=(csec // 100) % 60, microsecond=micro)


def _edn_to_datetime(day: int, csec: int, micro: int) -> datetime:
    if csec < 0 or csec >= 8_640_000:
        raise YxdbAmpFormatError(f"time-of-day value {csec} out of range")
    try:
        base = _EDN_EPOCH + timedelta(days=day)
    except OverflowError as exc:
        raise YxdbAmpFormatError(f"day number {day} out of range") from exc
    return base.replace(hour=csec // 360000, minute=(csec // 6000) % 60,
                        second=(csec // 100) % 60, microsecond=micro)


def _fraction_micros(csec: int, digits: int, extra: bytes) -> int:
    """Sub-second part (microseconds) of a hi-res time: csec%100 hundredths plus extra digits."""
    if digits <= 0:
        return 0
    if digits == 1:
        return ((csec % 100) // 10) * 100_000
    units = (csec % 100) * 10 ** (digits - 2) + int.from_bytes(extra, "little")
    if digits <= 6:
        return units * 10 ** (6 - digits)
    return (units // 10 ** (digits - 6)) % 1_000_000


# --------------------------------------------------------------------------- container
class _Container:
    """Parsed container: header, blocks, packet index, footer."""

    def __init__(self, data: bytes):
        self.data = data
        self.size = len(data)
        if self.size < HEADER_SIZE + 4 or not data.startswith(AMP_SIGNATURE):
            raise YxdbAmpFormatError("not an AMP YXDB (missing 'Alteryx e2 Database file' signature)")
        self.version = data[0x40]
        if self.version not in SUPPORTED_VERSIONS:
            raise UnsupportedAmpFeature(f"AMP YXDB version {self.version} is not supported (known: {SUPPORTED_VERSIONS})")
        if data[0x42] != 0x44:
            raise YxdbAmpFormatError("not an AMP YXDB (byte 0x42 is not 'D')")
        self.flags41 = data[0x41]
        self.compression_version = data[0x44]
        if self.compression_version != 1:
            raise UnsupportedAmpFeature(f"unrecognised YXDB compression version {self.compression_version}")
        flags = struct.unpack_from("<I", data, 0x45)[0]
        if flags & ~0x00400000:
            raise UnsupportedAmpFeature(f"unsupported header flags 0x{flags:08x}")
        self.flags45 = flags
        self.xml_len = struct.unpack_from("<I", data, XML_LENGTH_OFFSET)[0]
        xml_end = HEADER_SIZE + 4 + self.xml_len
        if xml_end > self.size:
            raise YxdbAmpFormatError("RecordInfo XML runs past end of file")
        self.xml = _decode_utf8(data[HEADER_SIZE + 4:xml_end], "RecordInfo XML")
        self.data_start = xml_end
        self.packets: list[tuple[int, int]] = []        # (offset, record count) from the index
        self.indirect: dict[int, tuple[int, int, int, bytes]] = {}   # offset -> (payload pos, payload len, value size, hash)
        self.other_blocks: list[tuple[int, int, int]] = []           # (type, offset, size)
        self._packet_blocks: dict[int, tuple[int, memoryview, int]] = {}
        self.spatial_offset: int | None = None
        self.num_packets = 0
        self.num_records = 0
        self.terminator_offset = 0
        self._parse_footer()
        self._parse_blocks()

    def _parse_footer(self) -> None:
        data, size = self.data, self.size
        if data[-4:] != AMP_FOOTER:
            raise YxdbAmpFormatError("footer does not end with 'YXE2'")
        self.num_records = struct.unpack_from("<q", data, size - 12)[0]
        self.num_packets = struct.unpack_from("<q", data, size - 20)[0]
        if self.num_packets < 0 or self.num_records < 0:
            raise YxdbAmpFormatError("negative record/packet counts in footer")
        index_end = size - 20
        index_start = index_end - 12 * self.num_packets
        terminator_offset = index_start - (9 if self.version >= 8 else 1)
        if terminator_offset < self.data_start:
            raise YxdbAmpFormatError("packet index overlaps the data area")
        if self.version >= 8:
            self.spatial_offset = struct.unpack_from("<q", data, index_start - 8)[0]
        if data[terminator_offset] != BLOCK_TERMINATOR:
            raise YxdbAmpFormatError("block terminator byte missing before the packet index")
        self.terminator_offset = terminator_offset
        if self.spatial_offset not in (None, -1):
            if not self.data_start <= self.spatial_offset < self.terminator_offset:
                raise YxdbAmpFormatError("spatial index offset is outside the data area")
            raise UnsupportedAmpFeature("AMP YXDB spatial indices require a Classic export")
        for i in range(self.num_packets):
            offset = struct.unpack_from("<q", data, index_start + 12 * i)[0]
            count = struct.unpack_from("<I", data, index_start + 12 * i + 8)[0]
            if offset <= 0 or offset >= size or count == 0 or count > 0x400000:
                raise YxdbAmpFormatError(f"packet index entry {i} is out of range")
            self.packets.append((offset, count))
        if sum(count for _, count in self.packets) != self.num_records:
            raise YxdbAmpFormatError("packet index record counts do not add up to the footer total")

    def _parse_blocks(self) -> None:
        data = self.data
        pos = self.data_start
        end = self.terminator_offset
        while pos < end:
            btype = data[pos]
            if btype == BLOCK_TERMINATOR:
                raise YxdbAmpFormatError("block terminator inside the data area")
            if pos + 6 > end:
                raise YxdbAmpFormatError("truncated block header")
            bsize = struct.unpack_from("<I", data, pos + 1)[0]
            # type 1 carries a 25-byte header (type, size, value size, hash); every other block a 5-byte one
            header_len = 25 if btype == BLOCK_INDIRECT_VALUE else 5
            if bsize < 1 or pos + header_len + bsize > end:
                raise YxdbAmpFormatError(f"block at 0x{pos:x} has invalid size {bsize}")
            if btype == BLOCK_RECORD_PACKET:
                comp = data[pos + 5]
                self._packet_blocks[pos] = (comp, memoryview(data)[pos + 6:pos + 5 + bsize], bsize - 1)
            elif btype == BLOCK_INDIRECT_VALUE:
                if bsize - 1 < 24:
                    raise YxdbAmpFormatError("indirect value block shorter than its 25-byte header")
                value_size = struct.unpack_from("<I", data, pos + 5)[0]
                self.indirect[pos] = (pos + 26, bsize - 1, value_size, data[pos + 9:pos + 25])
            else:
                self.other_blocks.append((btype, pos, bsize))
            pos += header_len + bsize
        for offset, _count in self.packets:
            if offset not in self._packet_blocks:
                raise YxdbAmpFormatError(f"packet index points at 0x{offset:x}, which is not a record packet block")

    def decompress(self, comp: int, payload: memoryview, what: str) -> bytes:
        if comp == COMPRESSION_SNAPPY:
            return snappy_decompress(bytes(payload))
        if comp == COMPRESSION_NONE:
            return bytes(payload)
        raise UnsupportedAmpFeature(f"unknown compression type {comp} in {what}")

    def packet(self, offset: int) -> bytes:
        comp, payload, _ = self._packet_blocks[offset]
        return self.decompress(comp, payload, f"packet at 0x{offset:x}")

    def indirect_value(self, offset: int) -> bytes:
        if offset not in self.indirect:
            raise YxdbAmpFormatError(f"indirect value reference 0x{offset:x} does not point at an indirect value block")
        pos, length, value_size, _hash = self.indirect[offset]
        comp = self.data[pos - 1]
        raw = self.decompress(comp, memoryview(self.data)[pos:pos + length], f"indirect value at 0x{offset:x}")
        if len(raw) != value_size:
            raise YxdbAmpFormatError(
                f"indirect value at 0x{offset:x} decompressed to {len(raw)} bytes, header says {value_size}")
        return raw


# --------------------------------------------------------------------------- records
class _FieldDecoder:
    """Decodes one record body into Python values following the RecordInfo schema."""

    def __init__(self, schema: list[dict], container: _Container, allow_unverified: bool):
        self.schema = schema
        self.container = container
        self.allowed = []
        for field in schema:
            ftype = field.get("type") or ""
            spec = TYPE_TAGS.get(ftype)
            if spec is None:
                raise UnsupportedAmpFeature(
                    f"field type {ftype!r} (field {field.get('name')!r}) has no known AMP encoding")
            if ftype in UNVERIFIED_TYPES and not allow_unverified:
                raise UnsupportedAmpFeature(
                    f"field type {ftype!r} (field {field.get('name')!r}) is implemented from static evidence only; "
                    "pass allow_unverified=True to decode it anyway")
            self.allowed.append(spec)

    def decode_record(self, body: memoryview) -> list:
        values = []
        pos = 0
        for field, (allowed, null_tag) in zip(self.schema, self.allowed):
            if pos >= len(body):
                raise YxdbAmpFormatError(f"record ended before field {field.get('name')!r}")
            tag = body[pos]
            if tag == null_tag | TAG_NULL_FLAG:
                values.append(None)
                pos += 1
                continue
            if tag & TAG_NULL_FLAG and tag < SHORT_STRING_FLAG:
                raise UnsupportedAmpFeature(
                    f"null tag 0x{tag:02x} is not valid for field {field.get('name')!r} of type {field.get('type')!r}")
            base = TAG_STRING if tag & SHORT_STRING_FLAG else tag
            if base not in allowed:
                raise UnsupportedAmpFeature(
                    f"field {field.get('name')!r} ({field.get('type')!r}) has raw tag 0x{tag:02x}; expected one of "
                    f"{sorted(hex(t) for t in allowed)}")
            value, pos = self._decode_value(tag, body, pos, field)
            values.append(value)
        if pos != len(body):
            raise YxdbAmpFormatError(f"record has {len(body) - pos} trailing bytes after the last field")
        return values

    def _decode_value(self, tag: int, body: memoryview, pos: int, field: dict):
        name = field.get("name")
        if tag & SHORT_STRING_FLAG:
            length = tag & 0x7F
            raw = bytes(body[pos + 1:pos + 1 + length])
            if len(raw) != length:
                raise YxdbAmpFormatError(f"truncated string in field {name!r}")
            return _decode_utf8(raw, f"field {name!r}"), pos + 1 + length
        if tag in (TAG_STRING, TAG_BLOB, TAG_SPATIAL_OBJ):
            if pos + 3 > len(body):
                raise YxdbAmpFormatError(f"truncated length prefix in field {name!r}")
            length = body[pos + 1] | body[pos + 2] << 8
            if tag == TAG_STRING and length < SHORT_STRING_FLAG:
                raise YxdbAmpFormatError(f"long string form with length {length} < 128 in field {name!r}")
            raw = bytes(body[pos + 3:pos + 3 + length])
            if len(raw) != length:
                raise YxdbAmpFormatError(f"truncated value in field {name!r}")
            if tag == TAG_STRING:
                return _decode_utf8(raw, f"field {name!r}"), pos + 3 + length
            if tag == TAG_BLOB:
                return raw, pos + 3 + length
            raise UnsupportedAmpFeature(f"SpatialObj values are not supported (field {name!r})")
        if tag in (TAG_IFV_STRING, TAG_IFV_BLOB, TAG_IFV_SPATIAL):
            if pos + 9 > len(body):
                raise YxdbAmpFormatError(f"truncated indirect value reference in field {name!r}")
            offset = struct.unpack_from("<q", body, pos + 1)[0]
            raw = self.container.indirect_value(offset)
            if tag == TAG_IFV_STRING:
                return _decode_utf8(raw, f"indirect field {name!r}"), pos + 9
            if tag == TAG_IFV_BLOB:
                return raw, pos + 9
            raise UnsupportedAmpFeature(f"SpatialObj values are not supported (field {name!r})")
        if tag in (TAG_BOOL_FALSE, TAG_BOOL_TRUE):
            return tag == TAG_BOOL_TRUE, pos + 1
        if tag in FIXED_SIZE:
            size = FIXED_SIZE[tag]
            if pos + 1 + size > len(body):
                raise YxdbAmpFormatError(f"truncated value in field {name!r}")
            raw = bytes(body[pos + 1:pos + 1 + size])
            value = {TAG_INT_ZERO: lambda: 0,
                     TAG_INT_U8: lambda: raw[0],
                     TAG_INT16: lambda: struct.unpack("<h", raw)[0],
                     TAG_INT32: lambda: struct.unpack("<i", raw)[0],
                     TAG_INT64: lambda: struct.unpack("<q", raw)[0],
                     TAG_FLOAT: lambda: struct.unpack("<f", raw)[0],
                     TAG_DOUBLE: lambda: struct.unpack("<d", raw)[0],
                     TAG_DATE: lambda: _edn_to_datetime(_i24(_u24(raw, 0)), 0, 0),
                     TAG_DATETIME: lambda: _edn_to_datetime(_i24(_u24(raw, 3)), _u24(raw, 0), 0),
                     TAG_TIME: lambda: _time_from_csec(_u24(raw, 0), 0)}[tag]()
            return value, pos + 1 + size
        if tag == TAG_FLOAT:
            if pos + 5 > len(body):
                raise YxdbAmpFormatError(f"truncated Float in field {name!r}")
            return struct.unpack_from("<f", body, pos + 1)[0], pos + 5
        if tag == TAG_DOUBLE:
            if pos + 9 > len(body):
                raise YxdbAmpFormatError(f"truncated Double in field {name!r}")
            return struct.unpack_from("<d", body, pos + 1)[0], pos + 9
        if tag in (TAG_DATETIME_HIRES, TAG_TIME_HIRES):
            if pos + 1 >= len(body):
                raise YxdbAmpFormatError(f"missing hi-res time header in field {name!r}")
            header = body[pos + 1]
            digits = header & 0x1F
            if digits > 18:
                raise YxdbAmpFormatError(f"hi-res time header 0x{header:02x} has too many digits (field {name!r})")
            extra_len = HIRES_LENGTH_TABLE[digits]
            if tag == TAG_TIME_HIRES:
                total = 5 + extra_len
                if pos + total > len(body):
                    raise YxdbAmpFormatError(f"truncated hi-res Time in field {name!r}")
                csec = _u24(body, pos + 2)                 # unsigned: centi-seconds of day
                micro = _fraction_micros(csec, digits, bytes(body[pos + 5:pos + 5 + extra_len]))
                return _time_from_csec(csec, micro), pos + total
            if header & 0x20:
                raise UnsupportedAmpFeature(f"DateTime hi-res header flag 0x20 is not supported (field {name!r})")
            total = 8 + extra_len
            if pos + total > len(body):
                raise YxdbAmpFormatError(f"truncated hi-res DateTime in field {name!r}")
            csec = _u24(body, pos + 2)                     # unsigned: centi-seconds of day
            day = _i24(_u24(body, pos + 5))
            micro = _fraction_micros(csec, digits, bytes(body[pos + 8:pos + 8 + extra_len]))
            return _edn_to_datetime(day, csec, micro), pos + total
        if tag == TAG_FIXED_DECIMAL:
            return _decode_fixed_decimal(body, pos, name)
        raise UnsupportedAmpFeature(f"raw field tag 0x{tag:02x} (field {name!r}) is not supported")


def _decode_fixed_decimal(body: memoryview, pos: int, name: str) -> tuple[Decimal, int]:
    """[04][u8 n][u8 sign|scale][packed BCD, high nibble first, n+1 digits].

    Proven by e2::BCDHelpers::ToDouble (0x1801f3630): total digits = n+1, the decimal point
    sits after digit (n - scale + 1), bit 7 of the scale byte is the sign.
    """
    if pos + 2 >= len(body):
        raise YxdbAmpFormatError(f"truncated FixedDecimal in field {name!r}")
    n = body[pos + 1]
    sign_scale = body[pos + 2]
    digits_bytes = (n + 2) >> 1
    total = 1 + 2 + digits_bytes
    if pos + total > len(body):
        raise YxdbAmpFormatError(f"truncated FixedDecimal in field {name!r}")
    scale = sign_scale & 0x7F
    nibbles = []
    for byte in body[pos + 3:pos + 3 + digits_bytes]:
        nibbles.append((byte >> 4) & 0x0F)
        nibbles.append(byte & 0x0F)
    digits = nibbles[:n + 1]
    if any(d > 9 for d in digits):
        raise YxdbAmpFormatError(f"invalid BCD digit in field {name!r}")
    return Decimal((sign_scale >> 7, tuple(digits), -scale)), pos + total


def _parse_record_info(xml_text: str) -> list[dict]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise YxdbAmpFormatError(f"RecordInfo XML is not well-formed: {exc}") from exc
    record_info = root if root.tag == "RecordInfo" else root.find(".//RecordInfo")
    if record_info is None:
        raise YxdbAmpFormatError("metadata has no RecordInfo element")
    keys = ("name", "type", "size", "scale", "source", "description")
    schema = []
    for field in record_info.iter("Field"):
        entry = {key: field.get(key) for key in keys}
        if entry["name"] is None or entry["type"] is None:
            raise YxdbAmpFormatError("RecordInfo Field without name/type")
        schema.append(entry)
    return schema


# --------------------------------------------------------------------------- public API
def inspect_amp_yxdb(path) -> dict:
    """Return the container structure (no record decoding). Useful for diagnostics and tests."""
    data = Path(path).read_bytes()
    container = _Container(data)
    packets = []
    for offset, count in container.packets:
        comp, payload, plen = container._packet_blocks[offset]
        raw = container.packet(offset)
        packets.append({
            "offset": offset, "compression": comp, "compressed_size": plen, "uncompressed_size": len(raw),
            "record_count": count, "record_area_size": _u24(raw, 0), "packet_flags": raw[3],
            "declared_records": struct.unpack_from("<I", raw, 4)[0],
        })
    return {
        "path": str(path), "size": container.size, "version": container.version,
        "flags_0x41": container.flags41, "flags_0x45": container.flags45,
        "xml_length": container.xml_len, "xml": container.xml, "schema": _parse_record_info(container.xml),
        "data_start": container.data_start, "terminator_offset": container.terminator_offset,
        "spatial_index_offset": container.spatial_offset,
        "num_packets": container.num_packets, "num_records": container.num_records,
        "packets": packets,
        "indirect_values": {hex(k): {"value_size": v[2], "hash": v[3].hex()} for k, v in container.indirect.items()},
        "other_blocks": container.other_blocks,
    }


def read_amp_yxdb(path, *, allow_unverified: bool = False) -> tuple[list[dict], list[list]]:
    """Decode an AMP YXDB file.

    Returns (schema, rows): the RecordInfo fields as dicts (name, type, size, scale,
    source, description) in file order, and every record as a list of Python values
    (None for null).  Raises UnsupportedAmpFeature for anything this decoder cannot
    prove it decodes correctly, and YxdbAmpFormatError for corrupt or non-AMP input.
    """
    data = Path(path).read_bytes()
    container = _Container(data)
    schema = _parse_record_info(container.xml)
    decoder = _FieldDecoder(schema, container, allow_unverified)
    rows: list[list] = []
    for offset, count in container.packets:
        raw = container.packet(offset)
        if len(raw) < 8:
            raise YxdbAmpFormatError(f"packet at 0x{offset:x} is shorter than its 8-byte header")
        area = _u24(raw, 0)
        declared = struct.unpack_from("<I", raw, 4)[0]
        if declared != count:
            raise YxdbAmpFormatError(f"packet at 0x{offset:x} declares {declared} records, index says {count}")
        if 8 + area > len(raw):
            raise YxdbAmpFormatError(f"packet at 0x{offset:x} record area overruns the packet")
        pos = 8
        end = 8 + area
        body_view = memoryview(raw)
        for i in range(count):
            if pos + 4 > end:
                raise YxdbAmpFormatError(f"packet at 0x{offset:x} record {i} header overruns the record area")
            length = _u24(raw, pos)
            flags = raw[pos + 3]
            if flags & ~0x80:
                raise YxdbAmpFormatError(f"packet at 0x{offset:x} record {i} has unknown header flags 0x{flags:02x}")
            if pos + 4 + length > end:
                raise YxdbAmpFormatError(f"packet at 0x{offset:x} record {i} overruns the record area")
            rows.append(decoder.decode_record(body_view[pos + 4:pos + 4 + length]))
            pos += 4 + length
        if pos != end:
            raise YxdbAmpFormatError(f"packet at 0x{offset:x} has {end - pos} unparsed bytes in its record area")
    if len(rows) != container.num_records:
        raise YxdbAmpFormatError(f"decoded {len(rows)} records, footer says {container.num_records}")
    return schema, rows
