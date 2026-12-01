# AMP YXDB on-disk format (Alteryx "e2" / DataWrap3, "Alteryx e2 Database file")

Status: **proven by native samples + disassembly** for everything marked ✓; items marked ✗ are
implemented from disassembly only and gated in the decoder until a native sample confirms them.
Decoder: `alteryx2python/yxdb_amp.py`. Tests: `tests/test_yxdb_amp/` (fixtures produced by Designer 2025.1.2,
timestamps and SHA-256 prefixes in `tests/test_yxdb_amp/NOTES.md`).

Target binary: `D:\Alteryx\bin\AlteryxE2.dll` (6,184,360 bytes, x64, PDB path `S:\Alteryx\bin_x64\Release\AlteryxE2.pdb`).
Relevant source files named by assert strings inside the DLL:
`S:\e2\e2lib\DataWrap3\Yxdb\dw3YxdbWriter.cpp`, `dw3YxdbReader.cpp`, `CachedPacket.cpp`, `Yxe2IFV.cpp`,
`SpatialIndex.cpp`, `S:\e2\e2lib\e2RecordLib\Impl\PacketWriterStreamer.cpp`, `e2RecordLib\FieldCreatorStorage.cpp`,
`e2RecordLib\DecodeField.hpp`, `e2RecordLib\FieldReader.cpp`, `e2RecordLib\Types\DateTime.cpp`.
Tooling used: string/export harvest + capstone disassembly of the functions below (Ghidra auto-analysis of this DLL never completes).
Function addresses are image-base-relative VAs (ImageBase 0x180000000) in the 2025.1.2 file.

## 1. File layout (version 8) ✓

```
 0x00  64 bytes  "Alteryx e2 Database file" padded with spaces (0x20) to 0x40
 0x40  u8        version = 8  (7 = older footer, see 1.4; 2..6 = classic YXDB, not this format)
 0x41  u8        0x02                       (writer constant; meaning unknown)
 0x42  u8        'D' (0x44)                 (must be 0x44, else "not a YXDB file")
 0x43  u8        0x00
 0x44  u8        compression scheme = 1     (else "not a recognized YXDB compression")
 0x45  u32       flags, observed 0x00400000 (reader rejects any other bit: "unsupported packet size")
 0x49  23 bytes  zero
 0x60  u32       xmlLen
 0x64  xmlLen    RecordInfo XML, UTF-8 (no BOM, LF line ends, TAB indents)
 ...   blocks (see 2), back to back
 ...   u8 0x00   terminator (reader requires 0x00 right before the index: "seeking to the footer")
 ...   u64       spatial index offset, -1 = none            [version 8 only]
 ...   N x {u64 packetOffset, u32 recordCount}   packet index, 12 bytes per packet
 ...   u64       N (number of packets)
 ...   u64       total number of records
 ...   4 bytes   "YXE2"  (last 4 bytes of the file; else "footer does not match")
```

Evidence:
* Writer header: `dw3YxdbWriter::WriteHeader` @0x1800fa6a0 writes the 0x40-byte signature string @0x180447860, the
  constant `08 02 44 00` @0x18042797c, the constant `01` @0x18042784a, `00 00 40 00`, 23 zeros, then `u32 len` and
  the UTF-8 result of `e2::RecordInfo::GetRecordXmlMetaData(true)`.
* Reader checks: `dw3YxdbReader::Init` @0x1800f5290 - size >= 0x44, `[0x42]=='D'` (0x1800f54bb, "not a YXDB file"),
  version dispatch 0x1800f54c1 (2..6 -> classic reader 0x1800f8090; 7/8 continue; else "not a recognized YXDB version"
  @0x1800f5b9d), `[0x44]==1` (0x1800f5524, "not a recognized YXDB compression" @0x1800f5c23), `(u32@0x45 & ~0x00400000)==0`
  (0x1800f5540, "unsupported packet size" @0x1800f5ca9), length-prefixed UTF-8 XML at 0x60 (0x1800f5559, "invalid UTF-8
  character in metadata").
* Footer: reader 0x1800f5739..0x1800f59af: `u32 @ len-4 == 'YXE2'`, `u64 @ len-0x14` = packet count (index entries),
  `u64 @ len-0xC` = record count, index start = `len - 0x14 - 12*N` (version <= 7) or `len - 0x1C - 12*N` (version 8,
  after the 8-byte spatial offset), byte before it must be 0, each entry `{u64 offset (0 < off < len), u32 count (0 < c <= 0x400000)}`.
  Writer `dw3YxdbWriter::Close` @0x1800fb080: writes 0x00 (constant @0x180427849), then the u64 at writer+0xC8
  (initialised to -1 = no spatial index), then per packet `{u64 pos, u32 count}` (0x1800fb36e..0x1800fb39a), then
  `u64 m_nPacketCount`, `u64 total records`, and the 4 bytes "YXE2" (@0x180427cfc).
* Samples: amp_out.yxdb (680 B), types_out.yxdb (1,753 B), bulk_out.yxdb, big_out.yxdb (3 packets) all match exactly.

### 1.4 Version 7 ✗ (reader evidence only)
Same header/footer but the footer has no 8-byte spatial offset: index starts at `len - 20 - 12*N`, the 0x00 terminator sits at
`len - 21 - 12*N`. No version-7 sample was produced (2025.1.2 writes 8); the decoder accepts both layouts.

## 2. Blocks ✓

```
 u8  blockType   0 = terminator (followed by the index), 1 = indirect value, 2 = record packet,
                 3..? = spatial index blocks (c_YXE2PacketSpatialIndex / c_YXE2TopSpatialIndex, not decoded)
 u32 blockSize   bytes that follow the block header
 type 1:   [u8 1][u32 blockSize][u32 valueSize][16-byte content hash][u8 compId][compressed value]      (25-byte header)
 type 2:   [u8 2][u32 blockSize][u8 compId][compressed packet]                                          (5-byte header)
 compId    0x0A = Snappy (raw format: varint uncompressed length + literal/copy elements), 0x00 = stored
 blockSize counts the compId byte + compressed bytes.
```
Evidence:
* Packet writer `dw3YxdbWriter::WritePacket` @0x1800fadc0: reserves 5 bytes, sets `[0]=2`, writes `0x0A` then the Snappy
  stream of the raw packet (header + records), finishes, sets `[1..4] = bytesWritten - 5` (0x1800fafac), records
  `{position, recordCount}` in the packet table (`Post` @0x1800fab20).
* Indirect value writer `dw3YxdbWriter::WriteIndirectValue` @0x1800f9f40: reserves 25 bytes =
  `Yxe2::IndirectValueHeader`, `[0]=1`, `[5..8]=valueSize`, `[9..24]=Hash128(content)` (0x180402478), writes `0x0A` +
  Snappy(value), `[1..4] = written - 25`. Values are de-duplicated by content hash (lookup at 0x1800f9f85).
* Compressor factory @0x1800f8f40: first byte 0x00 -> identity, 0x0A -> `CompressionAlgorithmSnappy`, anything else ->
  "Unknown compression type @1".
* Snappy: decode of the amp_out.yxdb block at 0x1E8 (150 stream bytes -> 160 bytes) reproduces the packet byte-for-byte;
  the "delta/dictionary string encoding" seen by an earlier black-box probe is just Snappy copy elements.
* Samples: big_out.yxdb holds 5 type-1 blocks (valueSize 70000, 70000, 40000, 80000, 32768) followed by 3 packets.

## 3. Record packet ✓

```
 packet header (8 bytes): u24 recordAreaSize | u8 flags (bit 7 = packet contains indirect references) | u32 recordCount
 records:                u24 bodyLen | u8 flags (bit 7 = record contains indirect references) | body[bodyLen]
```
Evidence: `Yxe2Details::CachedPacket` ctor @0x1800f3cf0 - `(u32@pkt & 0xFFFFFF)` = record area size, `u32@pkt+4` =
record count, then per record `len = (u32@p & 0xFFFFFF)`, advance 4+len; asserts `m_recOffsets.size() == RecordCount()`
and `!m_recOffsets.empty() && m_recOffsets[0] == 8` (CachedPacket.cpp:19/21). Record header bit 31:
`PacketWriterStreamer::EndRecord` @0x1800f23a0 stores `(pos-4) | (hasIfv << 31)`; `AddIFV` @0x1800f12a0 sets bit 31
on the record being built; `dw3YxdbWriter::ResolveIFVs` @0x1800fa270 sets bit 31 on the on-disk packet copy
(0x1800fa355) and rewrites each indirect field as `[tag][u64 blockPosition]` (0x1800fa4b6..0x1800fa50d).
Sample: big_out.yxdb packet 0 has packet flags 0x80 and records 0..2 have header byte 0x80; packets 1 and 2 have 0.
Packet flush threshold: `PacketWriter::FullPacketThreshold` @0x180425450 = 8,638,976 bytes. All three packets are below it
(4.16 MB, 4.15 MB, 1.17 MB uncompressed); the exact flush policy is not proven.

## 4. Field values inside a record ✓

Every field starts with a one-byte tag. Field order = RecordInfo order; there is no per-field length or null bitmap.
The decoder is schema-driven: the tag must belong to the column's declared type, otherwise
`UnsupportedAmpFeature` is raised.

| tag | type(s) | encoding | proven by |
|-----|---------|----------|-----------|
| `0x80|len` | V_String, V_WString | short string: `len` UTF-8 bytes (len < 128) | amp_out, types, bulk |
| `01 u16 len` | V_String, V_WString | long string: `len` UTF-8 bytes (len >= 128, <= 32767 inline) | types rows 5-7 (128, 200 chars) |
| `02 u16 len` | Blob | raw bytes | blob_out |
| `03 u16 len` | SpatialObj | raw bytes (not decoded) | disassembly only |
| `04 u8 n u8 sign|scale BCD` | FixedDecimal | `(n+1)` BCD digits, high nibble first, point after digit `n-scale+1`, bit 7 of the scale byte = negative; total length `2 + ((n+2)>>1)` | types FD/FD2 + `BCDHelpers::ToDouble` @0x1801f3630 |
| `06` | Byte/Int16/Int32/Int64 | integer 0 (no payload) | types row 0 |
| `07 u8` | Byte/Int16/Int32/Int64 | unsigned 0..255 | types (Byte 254/255, Int16 255) |
| `08 i16` | Int16/Int32/Int64 | signed 16-bit | types |
| `09 i32` | Int32/Int64 | signed 32-bit | types |
| `0a i64` | Int64 | signed 64-bit | types rows 9-10 (min/max) |
| `0b f32` | Float | IEEE-754 little-endian | types |
| `0c f64` | Double | IEEE-754 little-endian | types |
| `0d i24` | Date | day number since **1899-12-30** (Excel-style, `YMD::SetFromEdn`), sign-extended 24-bit | types (2024-01-15 = 45306, 1900-01-01 = 2, 1899-12-31 = 1, 2000-02-29 = 36585, 2100-12-31 = 73447) |
| `0e u24 i24` | DateTime | centi-seconds of day (**unsigned** 24-bit; 23:59:59 = 8639900 has bit 23 set) + day number | types rows 0-4 |
| `0f u24` | Time | centi-seconds of day (whole seconds only) | types |
| `11 u64` | V_String (indirect) | file offset of a type-1 block holding the UTF-8 value (values >= 32768 bytes) | big_out |
| `12 u64` | Blob (indirect) | same for blobs | disassembly only (same code path) |
| `13 u64` | SpatialObj (indirect) | same | disassembly only |
| `14` / `15` | Bool | false / true (no payload) | types (`GetAsBool` @0x1801c6eb0: EncBoolFalse=0x14, EncBoolTrue=0x15) |
| `16 hdr u24 i24 [frac]` | DateTime hi-res | `hdr = digits (bits 0-4, 0..18) | 0x20 flag`; seconds in csec/100, hundredths in csec%100, remaining digits in `HIRES_LENGTH_TABLE[digits]` little-endian bytes; total 8 + table bytes | types DT6 (.123456 = csec 3723012 + 0x0D80) |
| `17 hdr u24 [frac]` | Time hi-res | same without the day; total 5 + table bytes | types T6 |
| `tag | 0x40` | any | NULL, one byte, uses the column's **canonical** tag: Int64 0x4A, Int32 0x49, Int16 0x48, Byte 0x47, Float 0x4B, Double 0x4C, FixedDecimal 0x44, Date 0x4D, DateTime 0x4E, Time 0x4F, Bool 0x45, V_String/V_WString 0x41, Blob 0x42 | types row 15, blob row 2/3 |

`HIRES_LENGTH_TABLE = (0,0,0,0,1,1,2,2,3,3,3,4,4,5,5,5,6,6,7)` (@0x180427f60; `DateTime::GetHighResLength` @0x1801f74a0,
`Time::GetHighResLength` @0x1801f6470). Sub-second microseconds = `(csec%100) * 10^(digits-2) + int(fracBytes)`
scaled to 10^-digits (`MakeHiResFromRaw` @0x1801f7380, `Time::ConvertRawTimeToString` @0x1801f5f90).
The DateTime hi-res header flag 0x20 adds one more byte (timezone) - not decoded (✗).

### 4.1 Tag selection rules (writer side) ✓
* `PacketWriterStreamer::WriteField` @0x1801f16c0: Bool -> `0x14 + (value != 0)` with no payload; Time -> tag 0x17 when
  the value has sub-second digits else 0x0F; DateTime -> 0x16 / 0x0E likewise; any value with `dlen >= 0x8000` becomes
  an indirect value (tag mapped by the table @0x180427e20: 1->17, 2->18, 3->19, 24->25, 26->27) with an 8-byte handle.
* `WriteNullField` @0x1801f2350 writes exactly one byte `type | 0x40`.
* `FieldCreatorStorage::GetTypeLengthBytes` @0x1801b36d0 / `WriteTypeLength` @0x1801b3780: tag 1 uses the one-byte
  `0x80|len` form when `len < 0x80`, otherwise `[tag][u16 len]`; tags {1,2,3,24,26} carry a u16 length (len <= 0xFFFF),
  all others just the tag. The reader rejects the long form for strings shorter than 128 (`DecodeField.hpp` assert
  @0x18044576e0).
* Integers: `FieldCreatorStorage::Set` chooses 0x06 for 0, 0x07 for 1..255, then the smallest signed width (observed);
  the raw accessors `FieldReader::GetRawUInt8/Int16/Int32/Int64` @0x1801c7230..0x1801c7267 read little-endian values.
* V_WString is stored as UTF-8 with the V_String tags when the engine's unicode optimisation is on
  (`e2RecordCreator::OptimizeWriteForUnicodeStringAndGetNext` @0x18006c440 writes tag 1; `CanOptimizeForUnicodeString`
  @0x18006c390). Observed in types_out (WS column, incl. "héllo wörld ✓ 日本語") and big_out (80000-byte indirect value).
  Tags 0x18/0x1A (and indirect 0x19/0x1B) exist in the code (length-prefixed, indirect-capable) but no sample produces
  them - hypothesised wide-string forms, not decoded (✗).

### 4.2 Observed engine behaviour worth knowing (not format rules)
* An empty TextInput cell (`<c></c>` or `<c/>`) becomes NULL (tag|0x40), not an empty string.
* Characters outside the engine's ANSI code page in a V_String TextInput column are replaced by '?' before reaching the
  file; the same text in a V_WString column is preserved.
* Select conversions that fail produce NULL (e.g. FixedDecimal(19,4) from "123456789012345.6789", Date from "0001-01-01").
* `DbFileInput` with no `<Delimeter>` element reads **comma-separated** data even for a .tsv file (delim_tsv_out.yxdb has
  one column "A B C"); tabs inside field names are replaced by spaces in the metadata.

## 5. What is not proven / not supported
* Version 7 files (footer without the spatial slot): reader-side evidence only.
* SpatialObj values, spatial index blocks (type 3/4), the DateTime hi-res 0x20 header flag, tags 0x18/0x1A/0x19/0x1B.
* Indirect Blob values (tag 0x12): same code path as strings (disassembly), no sample.
* Empty-string encoding for inline strings (a zero-length short form 0x80 is accepted by the decoder but never observed).
* Exact packet flush policy; only the 8,638,976-byte `FullPacketThreshold` constant and one 3-packet sample exist.

## 6. Decoding procedure (as implemented)
1. Validate the signature/header, read `xmlLen` and parse the RecordInfo XML (field order = storage order).
2. Parse the footer: counts, index entries, (v8) spatial offset; require the 0x00 terminator.
3. Walk blocks from the end of the XML to the terminator, indexing type-2 packets and type-1 indirect values.
4. For each index entry: Snappy-decompress the packet, check the 8-byte header, iterate records.
5. Decode each record field by field; resolve indirect references through the type-1 blocks; require the body to be
   consumed exactly; require the decoded row count to equal the footer total.
