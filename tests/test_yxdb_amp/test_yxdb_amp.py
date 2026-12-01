"""Tests for alteryx2python.yxdb_amp (AMP / e2 YXDB decoder).

Fixture provenance - all native Alteryx Designer 2025.1.2, AMP engine, Db File Output
FileFormat="19", RunWithE2=True, produced 2026-12-01 (see NOTES.md for timestamps/hashes):

- amp_out.yxdb   <- src.csv   (5 rows, all V_String)
- delta_out.yxdb <- delta.csv (18 rows, V_String)
- types_out.yxdb <- types.yxmd: TextInput -> Select (16 typed columns, 16 rows, nulls)
- blob_out.yxdb  <- blob.yxmd:  TextInput -> BlobConvert(Hex->Blob) (Blob, Int32, V_String)
- delim_csv_out.yxdb / delim_tsv_out.yxdb <- delim.yxmd: DbFileInput with no <Delimeter>
- big_out.yxdb (9.4 MB, not in the repo; optional test) <- big.yxmd: 36 000 rows,
  3 packets, 5 indirect-value blocks
"""
from __future__ import annotations

import csv
import json
import struct
import tempfile
from datetime import datetime, time
from decimal import Decimal
from pathlib import Path

import pytest

from alteryx2python import yxdb_amp as amp

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
BIG_SAMPLE = Path(r"E:\tmp\amp_probe\yx\big_out.yxdb")
BIG_EXPECTED = Path(r"E:\tmp\amp_probe\yx\big_expected.json")


def test_native_fixed_width_strings_and_indirect_unicode():
    schema, rows = amp.read_amp_yxdb(FIXTURES / "fixed-and-long-text.yxdb")
    columns = {field["name"]: index for index, field in enumerate(schema)}
    assert schema[columns["String"]]["type"] == "String"
    assert schema[columns["WString"]]["type"] == "WString"
    assert rows[0][columns["String"]] == "latin"
    assert rows[0][columns["WString"]] == "日本語"
    assert rows[0][columns["V_WString"]] == "日本語" + "x" * 39997
    assert all(rows[1][columns[name]] is None for name in ("String", "WString", "V_WString"))


def _csv_rows(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.reader(stream))[1:]


def _f32(value: float) -> float:
    return struct.unpack("<f", struct.pack("<f", value))[0]


# ----------------------------------------------------------------- synthetic container builder
def _snappy_literals(payload: bytes) -> bytes:
    """Minimal Snappy stream: varint length + literal runs only (max 60 bytes each)."""
    out = bytearray()
    n = len(payload)
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            break
    pos = 0
    while pos < len(payload):
        chunk = payload[pos:pos + 60]
        out.append((len(chunk) - 1) << 2)
        out += chunk
        pos += len(chunk)
    return bytes(out)


def _packet(records: list[bytes]) -> bytes:
    body = b"".join(records)
    return len(body).to_bytes(3, "little") + b"\x00" + struct.pack("<I", len(records)) + body


def _record(body: bytes, flags: int = 0) -> bytes:
    return len(body).to_bytes(3, "little") + bytes([flags]) + body


def _block(btype: int, comp: int, payload: bytes) -> bytes:
    return bytes([btype]) + struct.pack("<I", 1 + len(payload)) + bytes([comp]) + payload


def _indirect_block(value: bytes) -> bytes:
    """Type-1 block with an uncompressed payload: 25-byte header + comp id + value."""
    return bytes([1]) + struct.pack("<II", 1 + len(value), len(value)) + b"\x11" * 16 + bytes([amp.COMPRESSION_NONE]) + value


def _container(xml: str, blocks: list[bytes], *, version: int = 8, packet_index: list[tuple[int, int]] | None = None,
               spatial: int = -1, trailer: bytes = amp.AMP_FOOTER) -> bytes:
    """Assemble a synthetic AMP YXDB (version 7 or 8) from pre-built blocks."""
    xml_bytes = xml.encode("utf-8")
    header = amp.AMP_SIGNATURE.ljust(0x40, b" ") + bytes([version, 0x02, 0x44, 0x00, 0x01]) + struct.pack("<I", 0x00400000)
    header += b"\x00" * 23 + struct.pack("<I", len(xml_bytes)) + xml_bytes
    out = bytearray(header)
    offsets = []
    for block in blocks:
        offsets.append(len(out))
        out += block
    out += b"\x00"
    if packet_index is None:
        # one entry per record-packet block; the count comes from the (uncompressed) packet header
        packet_index = [(offsets[i], struct.unpack_from("<I", b, 10)[0] if b[5] == amp.COMPRESSION_NONE else 1)
                        for i, b in enumerate(blocks) if b[0] == amp.BLOCK_RECORD_PACKET]
    if version >= 8:
        out += struct.pack("<q", spatial)
    total = 0
    for offset, count in packet_index:
        out += struct.pack("<qI", offset, count)
        total += count
    out += struct.pack("<qq", len(packet_index), total)
    out += trailer
    return bytes(out)


def _decode_bytes(blob: bytes, **kwargs):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "synthetic.yxdb"
        path.write_bytes(blob)
        return amp.read_amp_yxdb(path, **kwargs)


def _xml(*fields: str) -> str:
    return "<RecordInfo>" + "".join(fields) + "</RecordInfo>"


S = '<Field name="S" type="V_String" size="254" />'
XML_ONE_STRING = _xml(S)


# ----------------------------------------------------------------- container rules
class TestContainer:
    def test_header_fields(self):
        data = (FIXTURES / "amp_out.yxdb").read_bytes()
        info = amp.inspect_amp_yxdb(FIXTURES / "amp_out.yxdb")
        assert data[:0x40] == amp.AMP_SIGNATURE.ljust(0x40, b" ")
        assert data[0x40] == 8 and data[0x41] == 2 and data[0x42] == 0x44 and data[0x43] == 0
        assert data[0x44] == 1
        assert struct.unpack_from("<I", data, 0x45)[0] == 0x00400000
        assert data[0x49:0x60] == b"\x00" * 23
        xml_len = struct.unpack_from("<I", data, 0x60)[0]
        assert xml_len == 383
        assert data[0x64:0x64 + xml_len].decode("utf-8").startswith("<RecordInfo>")
        assert info["version"] == 8 and info["xml_length"] == 383 and info["data_start"] == 0x64 + 383
        assert info["spatial_index_offset"] == -1 and info["terminator_offset"] == 639

    def test_footer_layout(self):
        data = (FIXTURES / "amp_out.yxdb").read_bytes()
        size = len(data)
        assert data[-4:] == b"YXE2"
        assert struct.unpack_from("<q", data, size - 12)[0] == 5          # records
        assert struct.unpack_from("<q", data, size - 20)[0] == 1          # packets
        assert struct.unpack_from("<q", data, size - 28 - 12)[0] == -1    # no spatial index (before the index)
        assert data[size - 29 - 12] == 0                                  # terminator byte
        offset, count = struct.unpack_from("<qI", data, size - 20 - 12)   # the single index entry
        assert (offset, count) == (0x1E3, 5)
        assert offset == 0x64 + struct.unpack_from("<I", data, 0x60)[0]   # first block follows the XML

    def test_block_framing_and_snappy_payload(self):
        data = (FIXTURES / "amp_out.yxdb").read_bytes()
        block = 0x1E3
        assert data[block] == amp.BLOCK_RECORD_PACKET
        size = struct.unpack_from("<I", data, block + 1)[0]
        assert size == 0x97 and data[block + 5] == amp.COMPRESSION_SNAPPY
        raw = amp.snappy_decompress(data[block + 6:block + 5 + size])
        assert len(raw) == 160
        assert raw[:8] == b"\x98\x00\x00\x00\x05\x00\x00\x00"      # u24 record-area size 152, u8 flags 0, u32 5 records
        assert raw[8:12] == b"\x17\x00\x00\x00"                         # record 1: 23-byte body, no flags
        assert raw[12:] == b"\x85Alpha\x811\x832.5\x8a2024-01-15\x18\x00\x00\x00\x84Beta\x8222\x843.25" \
            b"\x8a2024-02-29\x1b\x00\x00\x00\x85Gamma\x83333\x854.125\x8a2024-12-31" \
            b"\x1d\x00\x00\x00\x85Delta\x844444\x865.0625\x8a1999-06-30" \
            b"\x1d\x00\x00\x00\x87Epsilon\x8555555\x830.5\x8a2000-02-29"

    def test_snappy_copy_semantics(self):
        # literal "abcdef" then copy1 of 5 bytes from offset 6 -> "abcdefabcde" (overlapping copy)
        assert amp.snappy_decompress(b"\x0b" + b"\x14abcdef" + b"\x05\x06") == b"abcdefabcde"
        # copy with a 2-byte offset beyond the output is corrupt
        with pytest.raises(amp.YxdbAmpFormatError):
            amp.snappy_decompress(b"\x03" + b"\x00a" + b"\x0a\x02\x01")
        with pytest.raises(amp.YxdbAmpFormatError):
            amp.snappy_decompress(b"\x05\x02abc")          # declared 5, produced 3

    def test_version_7_footer_has_no_spatial_slot(self):
        blob = _container(XML_ONE_STRING, [_block(2, amp.COMPRESSION_NONE, _packet([_record(b"\x81a")]))], version=7)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v7.yxdb"
            path.write_bytes(blob)
            info = amp.inspect_amp_yxdb(path)
            assert info["version"] == 7 and info["spatial_index_offset"] is None
            assert amp.read_amp_yxdb(path) == (
                [{"name": "S", "type": "V_String", "size": "254", "scale": None, "source": None, "description": None}],
                [["a"]])

    def test_rejects_non_amp_and_corrupt(self):
        classic = b"Alteryx Database file  (C) 2026 Alteryx\r\n" + b"\x00" * 600
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "classic.yxdb"
            path.write_bytes(classic)
            with pytest.raises(amp.YxdbAmpFormatError):
                amp.read_amp_yxdb(path)
            assert amp.is_amp_yxdb(path) is False
            data = bytearray((FIXTURES / "amp_out.yxdb").read_bytes())
            data[-1] ^= 1
            path.write_bytes(data)
            with pytest.raises(amp.YxdbAmpFormatError, match="YXE2"):
                amp.read_amp_yxdb(path)
            data = bytearray((FIXTURES / "amp_out.yxdb").read_bytes())
            data[0x40] = 9
            path.write_bytes(data)
            with pytest.raises(amp.UnsupportedAmpFeature, match="version"):
                amp.read_amp_yxdb(path)
            data = bytearray((FIXTURES / "amp_out.yxdb").read_bytes())
            data[0x1E3 + 5] = 0x07
            path.write_bytes(data)
            with pytest.raises(amp.UnsupportedAmpFeature, match="compression"):
                amp.read_amp_yxdb(path)
            data = bytearray((FIXTURES / "amp_out.yxdb").read_bytes())
            data[0x45] |= 0x01
            path.write_bytes(data)
            with pytest.raises(amp.UnsupportedAmpFeature, match="flags"):
                amp.read_amp_yxdb(path)


# ----------------------------------------------------------------- known-plaintext samples
class TestKnownPlaintextSamples:
    def test_amp_out_matches_csv(self):
        schema, rows = amp.read_amp_yxdb(FIXTURES / "amp_out.yxdb")
        assert [f["name"] for f in schema] == ["Name", "Qty", "Price", "When"]
        assert {f["type"] for f in schema} == {"V_String"}
        assert rows == _csv_rows(FIXTURES / "src.csv")

    def test_delta_out_matches_csv(self):
        schema, rows = amp.read_amp_yxdb(FIXTURES / "delta_out.yxdb")
        assert [f["name"] for f in schema] == ["Key", "Val"]
        assert len(rows) == 18 and rows == _csv_rows(FIXTURES / "delta.csv")
        # the "delta/dictionary" the earlier black-box probe saw was Snappy back-references
        info = amp.inspect_amp_yxdb(FIXTURES / "delta_out.yxdb")
        assert info["num_packets"] == 1 and info["packets"][0]["compression"] == amp.COMPRESSION_SNAPPY

    def test_blob_probe(self):
        schema, rows = amp.read_amp_yxdb(FIXTURES / "blob_out.yxdb")
        assert [(f["name"], f["type"]) for f in schema] == [("Id", "Int32"), ("HexStr", "Blob"), ("B64", "V_String")]
        assert rows == [
            [1, b"\x00", "AAEC"],
            [2, b"\x00\xff\x10\xaa\xbb", "AAEC"],
            [3, None, None],                       # empty hex string -> NULL blob; empty cell -> NULL string
            [4, bytes.fromhex("0123456789abcdef") * 4, "AQIDBA=="],
            [5, b"\xde\xad\xbe\xef", None],
            [None, b"\xff", "AA=="],
        ]

    def test_delimiter_default_is_comma_even_for_tsv(self):
        schema, rows = amp.read_amp_yxdb(FIXTURES / "delim_csv_out.yxdb")
        assert [f["name"] for f in schema] == ["A", "B", "C"]
        assert rows == [["x", "y", "1"], ["p,q", "2", "3"], ["r\ts", "4", None]]
        schema, rows = amp.read_amp_yxdb(FIXTURES / "delim_tsv_out.yxdb")
        assert [f["name"] for f in schema] == ["A B C"]           # comma default: the whole line is one field
        assert rows == [["x\ty\t1"]]                              # (the engine spaces out tabs in field names only)


# ----------------------------------------------------------------- typed probe: every value rule
def _types_rows():
    D, T = Decimal, time
    y127, y128, z200 = "y" * 128, "y" * 128, "z" * 200
    return [
        [0, 1, 1, 0, 1.5, 1.5, D("1.5"), D("1.5"), datetime(2024, 1, 15), datetime(2024, 1, 15, 10, 20, 30),
         datetime(2024, 1, 15, 10, 20, 30, 123456), T(10, 20, 30), T(10, 20, 30, 123456), True, None, None],
        [1, -5, -1, 1, -2.25, 3.141592653589793, D("-2.25"), D("-2.25"), datetime(1900, 1, 1),
         datetime(2024, 1, 15, 10, 20, 30), datetime(2024, 1, 15, 10, 20, 30, 1), T(0, 0), T(0, 0, 0, 1), False, "a", "a"],
        [-1, 2147483647, 32767, 254, _f32(3.14159), 1e300, None, None, datetime(1899, 12, 31),
         datetime(1899, 12, 31, 23, 59, 59), datetime(1899, 12, 31, 23, 59, 59, 999999), T(23, 59, 59),
         T(23, 59, 59, 999999), True, "ab", "ab"],
        [127, -2147483648, -32768, 255, 1e10, -1e-300, D("-0.0001"), D("-0.01"), datetime(2000, 2, 29),
         datetime(2024, 6, 1), datetime(2024, 6, 1, 0, 0, 0, 100000), T(10, 20, 30), T(10, 20, 30, 100000), False, "alpha", "alpha"],
        [128, 65536, 255, 100, _f32(-1e-10), 0.1, D("0"), D("0"), datetime(2100, 12, 31), datetime(1900, 1, 1, 0, 0, 1),
         None, None, None, True, "Alpha", "Alpha"],
        [32767, 0, 0, None, _f32(0.1), 123456789.123456789, None, D("12.35"), None, None, None, None, None, None, "x" * 127, "x" * 127],
        [32768, None, None, None, None, None, None, None, None, None, None, None, None, None, y127, y128],
        [2147483647, None, None, None, None, None, None, None, None, None, None, None, None, None, z200, z200],
        [-2147483648, None, None, None, None, None, None, None, None, None, None, None, None, None,
         "h\u00e9llo w\u00f6rld ? ???", "h\u00e9llo w\u00f6rld \u2713 \u65e5\u672c\u8a9e"],
        [9223372036854775807, None, None, None, None, None, None, None, None, None, None, None, None, None, "caf\u00e9", "caf\u00e9"],
        [-9223372036854775808, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None],
        [1000000007, None, None, None, None, None, None, None, None, None, None, None, None, None, "lead", "lead"],
        [None, None, None, None, None, None, None, None, None, None, None, None, None, None, "trail  ", "trail  "],
        [None, None, None, None, None, None, None, None, None, None, None, None, None, None, "0", "0"],
        [None, None, None, None, None, None, None, None, None, None, None, None, None, None, "1", "1"],
        [None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None],
    ]


def _split_fields(body: bytes) -> list[bytes]:
    """Split a native record body into raw field slices using the proven tag sizes."""
    sizes = {amp.TAG_INT_ZERO: 0, amp.TAG_INT_U8: 1, amp.TAG_INT16: 2, amp.TAG_INT32: 4, amp.TAG_INT64: 8,
             amp.TAG_FLOAT: 4, amp.TAG_DOUBLE: 8, amp.TAG_DATE: 3, amp.TAG_DATETIME: 6, amp.TAG_TIME: 3,
             amp.TAG_BOOL_FALSE: 0, amp.TAG_BOOL_TRUE: 0}
    hires = {amp.TAG_DATETIME_HIRES: 8, amp.TAG_TIME_HIRES: 5}
    fields = []
    pos = 0
    while pos < len(body):
        start = pos
        tag = body[pos]
        if tag & 0x80:
            pos += 1 + (tag & 0x7F)
        elif tag in sizes:
            pos += 1 + sizes[tag]
        elif tag & 0x40:
            pos += 1
        elif tag in (amp.TAG_STRING, amp.TAG_BLOB, amp.TAG_SPATIAL_OBJ):
            pos += 3 + (body[pos + 1] | body[pos + 2] << 8)
        elif tag in hires:
            digits = body[pos + 1] & 0x1F
            pos += hires[tag] + amp.HIRES_LENGTH_TABLE[digits]
        elif tag == amp.TAG_FIXED_DECIMAL:
            pos += 1 + 2 + ((body[pos + 1] + 2) >> 1)
        else:
            raise AssertionError(f"unexpected tag 0x{tag:02x}")
        fields.append(body[start:pos])
    return fields


class TestTypedProbe:
    NAMES = ["I64", "I32", "I16", "I8", "F32", "F64", "FD", "FD2", "D", "DT", "DT6", "T", "T6", "B", "S", "WS"]

    def test_schema(self):
        schema, _ = amp.read_amp_yxdb(FIXTURES / "types_out.yxdb")
        assert [(f["name"], f["type"]) for f in schema] == [
            ("I64", "Int64"), ("I32", "Int32"), ("I16", "Int16"), ("I8", "Byte"), ("F32", "Float"), ("F64", "Double"),
            ("FD", "FixedDecimal"), ("FD2", "FixedDecimal"), ("D", "Date"), ("DT", "DateTime"), ("DT6", "DateTime"),
            ("T", "Time"), ("T6", "Time"), ("B", "Bool"), ("S", "V_String"), ("WS", "V_WString")]
        assert (schema[6]["size"], schema[6]["scale"]) == ("19", "4")
        assert (schema[7]["size"], schema[7]["scale"]) == ("6", "2")

    def test_all_16x16_values(self):
        schema, rows = amp.read_amp_yxdb(FIXTURES / "types_out.yxdb")
        assert [f["name"] for f in schema] == self.NAMES
        assert rows == _types_rows()

    def _record_bodies(self):
        c = amp._Container((FIXTURES / "types_out.yxdb").read_bytes())
        raw = c.packet(c.packets[0][0])
        bodies = []
        pos = 8
        for _ in range(16):
            length = raw[pos] | raw[pos + 1] << 8 | raw[pos + 2] << 16
            bodies.append(raw[pos + 4:pos + 4 + length])
            pos += 4 + length
        return bodies

    def test_integer_width_tags_and_nulls(self):
        bodies = self._record_bodies()
        # tag 6 = 0, tag 7 = u8, tag 8 = i16, tag 9 = i32, tag 10 = i64; nulls use the declared type's tag | 0x40
        assert bodies[0][:6] == b"\x06\x07\x01\x07\x01\x06"                     # 0, 1, 1, 0
        assert bodies[1][:9] == b"\x07\x01\x08\xfb\xff\x08\xff\xff\x07\x01"[:9]  # 1, -5, -1, 1
        assert bodies[9][:9] == b"\x0a\xff\xff\xff\xff\xff\xff\xff\x7f"       # Int64 max
        assert bodies[10][:9] == b"\x0a\x00\x00\x00\x00\x00\x00\x00\x80"       # Int64 min
        assert bodies[11][:5] == b"\x09\x07\xca\x9a\x3b"                           # 1000000007 as i32
        assert bodies[15][:16] == bytes.fromhex("4a4948474b4c44444d4e4e4f4f454141")     # all null
        assert bodies[6][:5] == b"\x09\x00\x80\x00\x00"                           # 32768 as i32
        assert bodies[6][5] == 0x49                                                     # Int32 null

    def test_fixed_decimal_raw_layout(self):
        rows = [_split_fields(b) for b in self._record_bodies()]
        # [04][n][sign|scale][BCD digits, high nibble first, n+1 digits]; 2 + ((n+2)>>1) bytes after the tag
        assert rows[0][6] == b"\x04\x04\x04\x15\x00\x00"       # 1.5000  (n=4, scale 4, digits 1 5 0 0 0 0)
        assert rows[0][7] == b"\x04\x02\x02\x15\x00"           # 1.50    (n=2, scale 2, digits 1 5 0 0)
        assert rows[1][6] == b"\x04\x04\x84\x22\x50\x00"       # -2.2500 (bit 7 of the scale byte = negative)
        assert rows[1][7] == b"\x04\x02\x82\x22\x50"           # -2.25
        assert rows[3][6] == b"\x04\x04\x84\x00\x00\x10"       # -0.0001 (digits 0 0 0 0 1 0 -> "000010")
        assert rows[3][7] == b"\x04\x02\x82\x00\x10"           # -0.01
        assert rows[4][6] == b"\x04\x04\x04\x00\x00\x00"       # 0
        assert rows[5][7] == b"\x04\x03\x02\x12\x35"           # 12.35   (n=3: 4 digits "1235", scale 2)

    def test_datetime_hires_raw_layout(self):
        rows = [_split_fields(b) for b in self._record_bodies()]
        # Date 2024-01-15 = day 45306 (days since 1899-12-30); 10:20:30 = 3723000 centi-seconds (unsigned)
        assert rows[0][8] == b"\x0d\xfa\xb0\x00"
        assert rows[0][9] == b"\x0e\xf8\xce\x38\xfa\xb0\x00"
        # hi-res .123456: hdr 0x06 (6 digits), csec%100 = 12 hundredths, 2 extra bytes = 3456
        assert rows[0][10] == b"\x16\x06\x04\xcf\x38\xfa\xb0\x00\x80\x0d"
        assert rows[0][11] == b"\x0f\xf8\xce\x38"
        assert rows[0][12] == b"\x17\x06\x04\xcf\x38\x80\x0d"
        assert rows[0][13:16] == [b"\x15", b"\x41", b"\x41"]      # true, null, null
        assert rows[2][9] == b"\x0e\x9c\xd5\x83\x01\x00\x00"  # 1899-12-31 23:59:59: csec has bit 23 set
        assert rows[1][10] == b"\x16\x06\xf8\xce\x38\xfa\xb0\x00\x01\x00"  # .000001
        assert rows[3][12] == b"\x17\x06\x02\xcf\x38\x00\x00"  # 10:20:30.10


# ----------------------------------------------------------------- synthetic per-rule tests
class TestFieldEncoding:
    def test_short_long_string_forms_and_null(self):
        long = "L" * 200
        body = b"\x81a" + b"\x01\xc8\x00" + long.encode() + b"\x41\x80"   # \x80 = empty string (length 0)
        xml = _xml(S, '<Field name="B" type="V_String" size="254" />', '<Field name="C" type="V_String" size="254" />',
                   '<Field name="D" type="V_WString" size="254" />')
        blob = _container(xml, [_block(2, amp.COMPRESSION_SNAPPY, _snappy_literals(_packet([_record(body)])))])
        assert _decode_bytes(blob)[1] == [["a", long, None, ""]]

    def test_long_form_below_128_is_rejected(self):
        blob = _container(XML_ONE_STRING, [_block(2, amp.COMPRESSION_NONE, _packet([_record(b"\x01\x05\x00hello")]))])
        with pytest.raises(amp.YxdbAmpFormatError, match="long string form"):
            _decode_bytes(blob)

    def test_indirect_value_block(self):
        big = "Q" * 40000
        data_start = 0x64 + len(XML_ONE_STRING.encode())       # first block starts right after the XML
        rec = _record(b"\x11" + struct.pack("<q", data_start), flags=0x80)
        packet = _packet([rec])
        packet = packet[:3] + b"\x80" + packet[4:]                 # packet flag bit 7: contains indirect references
        blob = _container(XML_ONE_STRING, [_indirect_block(big.encode()), _block(2, amp.COMPRESSION_NONE, packet)])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ifv.yxdb"
            path.write_bytes(blob)
            info = amp.inspect_amp_yxdb(path)
            assert info["data_start"] == data_start
            assert info["indirect_values"][hex(data_start)]["value_size"] == 40000
            assert info["packets"][0]["packet_flags"] == 0x80
            assert amp.read_amp_yxdb(path)[1] == [[big]]

    def test_indirect_reference_must_point_at_a_type_1_block(self):
        blob = _container(XML_ONE_STRING, [_block(2, amp.COMPRESSION_NONE, _packet([_record(b"\x11" + struct.pack("<q", 500))]))])
        with pytest.raises(amp.YxdbAmpFormatError, match="indirect"):
            _decode_bytes(blob)

    def test_integer_tags(self):
        xml = _xml('<Field name="A" type="Int64" size="19" />', '<Field name="B" type="Byte" size="1" />',
                   '<Field name="C" type="Int16" size="2" />')
        body = b"\x06" + b"\x07\xfe" + b"\x08\x00\x80"      # 0, 254, -32768
        blob = _container(xml, [_block(2, amp.COMPRESSION_NONE, _packet([_record(body)]))])
        assert _decode_bytes(blob)[1] == [[0, 254, -32768]]
        # a Byte column may not carry an i16 tag
        bad = _container(xml, [_block(2, amp.COMPRESSION_NONE, _packet([_record(b"\x06\x08\x00\x80\x06")]))])
        with pytest.raises(amp.UnsupportedAmpFeature, match="raw tag"):
            _decode_bytes(bad)

    def test_fixed_decimal_decoding(self):
        xml = _xml('<Field name="FD" type="FixedDecimal" size="19" scale="4" />')
        bodies = [bytes.fromhex(h) for h in ("0404 04150000", "0404 84225000", "0403 821050", "0402 020000", "0401 8050")]
        blob = _container(xml, [_block(2, amp.COMPRESSION_NONE, _packet([_record(b) for b in bodies]))])
        assert [r[0] for r in _decode_bytes(blob)[1]] == [
            Decimal("1.5000"), Decimal("-2.2500"), Decimal("-10.50"), Decimal("0.00"), Decimal("-50")]

    def test_time_and_datetime_decoding(self):
        xml = _xml('<Field name="D" type="Date" size="10" />', '<Field name="T" type="Time" size="15" />',
                   '<Field name="DT" type="DateTime" size="26" />')
        day = (45306).to_bytes(3, "little")
        body = b"\x0d" + day + b"\x17\x06" + (3723012).to_bytes(3, "little") + (3456).to_bytes(2, "little")
        body += b"\x16\x06" + (3723012).to_bytes(3, "little") + day + (3456).to_bytes(2, "little")
        blob = _container(xml, [_block(2, amp.COMPRESSION_NONE, _packet([_record(body)]))])
        assert _decode_bytes(blob)[1] == [[datetime(2024, 1, 15), time(10, 20, 30, 123456), datetime(2024, 1, 15, 10, 20, 30, 123456)]]

    def test_unverified_and_unknown_types_are_gated(self):
        xml = _xml('<Field name="G" type="SpatialObj" size="254" />')
        blob = _container(xml, [_block(2, amp.COMPRESSION_NONE, _packet([_record(b"\x03\x02\x00\x00\x00")]))])
        with pytest.raises(amp.UnsupportedAmpFeature, match="SpatialObj"):
            _decode_bytes(blob)
        with pytest.raises(amp.UnsupportedAmpFeature, match="SpatialObj"):
            _decode_bytes(blob, allow_unverified=True)
        xml = _xml('<Field name="X" type="Unknown" size="1" />')
        blob = _container(xml, [_block(2, amp.COMPRESSION_NONE, _packet([_record(b"\x06")]))])
        with pytest.raises(amp.UnsupportedAmpFeature, match="no known AMP encoding"):
            _decode_bytes(blob, allow_unverified=True)


@pytest.mark.skipif(not (BIG_SAMPLE.exists() and BIG_EXPECTED.exists()), reason="9.4 MB native sample not in the repo")
def test_big_sample_multi_packet_and_indirect_values():
    info = amp.inspect_amp_yxdb(BIG_SAMPLE)
    assert info["num_packets"] == 3 and info["num_records"] == 36000
    assert [p["record_count"] for p in info["packets"]] == [15745, 15827, 4428]
    assert all(p["uncompressed_size"] < 8_638_976 for p in info["packets"])       # PacketWriter::FullPacketThreshold
    assert info["packets"][0]["packet_flags"] == 0x80                              # packet 0 holds indirect references
    assert sorted(v["value_size"] for v in info["indirect_values"].values()) == [32768, 40000, 70000, 70000, 80000]
    schema, rows = amp.read_amp_yxdb(BIG_SAMPLE)
    expected = json.load(BIG_EXPECTED.open(encoding="utf-8"))["rows"]
    assert len(rows) == len(expected) == 36000
    for got, want in zip(rows, expected):
        assert [None if w == "" else (int(w) if i == 0 else w) for i, w in enumerate(want)] == got
    assert [len(r[2]) for r in rows[:3]] == [70000, 40000, 32768]                 # >= 32768 bytes -> indirect
    assert len(rows[2][3]) == 32767                                                 # 32767 bytes stays inline
