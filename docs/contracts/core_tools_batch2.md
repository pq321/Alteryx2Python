# M3.3 Batch 2 preparation and parsing tools

Designer 2025.1.2.165 calibration covers Unique, Sample, RecordID, MultiRowFormula, MultiFieldFormula, AutoField, GenerateRows, Tile, Rank, JoinMultiple, RegEx, TextToColumns, DateTime, JSONParse, XMLParse and RunningTotal. The installation inventory records 203 XML paths. Separate REA receipts identify each Classic and AMP reader or its rejection path. [Versioned rules](core_tools_batch2.json) · [Static evidence index](../../reports/rea_evidence/m3_tools/batch2/README.md)

| Canvas | Classic exact anchors | AMP exact anchors |
| --- | ---: | ---: |
| Core tool matrix | 31 | 33 |
| RegEx and DateTime | 8 | 8 |
| JSONParse and XMLParse, successful branches | 12 | 13 |
| JSON array and object shapes | | 4 |
| Total | 51 | 58 |

Each of the 109 anchors matched typed cell values at both `-O0` and `-O2`. Column order, null versus empty and record multiplicity are included. The comparator uses unordered rows only for tools with the AMP ordering exception. A raw scalar cache read recovered the DateTime anchor in each engine. Physical field metadata was captured on the Designer side and remains outside these exact-value totals. [Core Classic](../../reports/rea_evidence/m3_tools/batch2/canvas/classic/dual-anchor-integrated.json) · [Core AMP](../../reports/rea_evidence/m3_tools/batch2/canvas/amp/dual-anchor-integrated.json) · [Parse Classic](../../reports/rea_evidence/m3_tools/batch2/canvas/json-xml-classic/dual-anchor-integrated.json) · [Parse AMP](../../reports/rea_evidence/m3_tools/batch2/canvas/json-xml-amp/dual-anchor-integrated.json) · [Array and object shapes](../../reports/rea_evidence/m3_tools/batch2/canvas/json-shapes-amp/dual-anchor-integrated.json)

| Rule | Evidence scope |
| --- | --- |
| RegEx Match and Replace | Match requires a whole match. Replace expands all matches and the CopyUnmatched flag governs surrounding text. Null and empty remain distinct. [Classic](../../reports/rea_evidence/m3_tools/batch2/canvas/regex-datetime-classic/dual-anchor-integrated.json) · [AMP](../../reports/rea_evidence/m3_tools/batch2/canvas/regex-datetime-amp/dual-anchor-integrated.json) |
| DateTime direction | `IsFrom=True` formats a temporal field. False parses text into the temporal type represented by the mask. Failed parsing produces null in the tested English date and time cases. |
| MultiRowFormula, MultiFieldFormula and Tile | Grouped MultiRow uses ascending group order in the tested string grouping. AMP MultiField appends copy fields in input order when field order is unchanged. Sorted Tile UniqueValue emits both the tile and the per-tile sequence. [Ordering evidence](../../reports/rea_evidence/m3_tools/batch2/target-ordering-verification.json) |
| JSONParse | Omitted mode uses the legacy SingleField flag, which defaults to true. With explicit SingleField and legacy False, AMP uses the explicit mode and Classic uses the legacy flag. SingleField writes boolean text as 1 or 0. MultiField writes separate typed String, Int64, Double and Bool values. AMP Flatten expands arrays with 1-based indices. AMP Unnest emits typed fields for the tested object streams. |
| XMLParse | Omitted ChildValues defaults to true. Direct text preserves spacing and includes child tails. Repeated sibling fields receive a numbered suffix. Outer XML follows its corresponding extracted child field. Nonmatching records retain the input with null parsed cells. |

## Rejections and open boundaries

- Classic rejects Rank, JSONParse Flatten and JSONParse Unnest. The target emits explicit errors for these configurations. [Classic Rank receipt](../../reports/rea_evidence/m3_tools/batch2/rank-classic-boundary.json) · [Classic JSONParse reader](../../reports/rea_evidence/m3_tools/batch2/base-0x1800c2d70.txt#L106)
- AMP Unnest with mixed root kinds produced a run with errors. The target rejects nonobject inputs. Exact native diagnostics and mixed scalar type promotion remain open.
- RegEx `ErrorUnmatched=True`, non-English DateTime locales and ambiguous XML auto detection remain explicit target boundaries.
- The follow-up found writer or reader bindings for all 85 initial unresolved paths. It classifies 65 as static bindings, 19 with remaining domain or metadata gaps, and GenerateRows RecordCount as reader-only. [Path evidence](../../reports/rea_evidence/m3_tools/batch2/configuration-path-evidence.json)
- Additional managed analysis records the create-field type lists and the MultiRow GUI window range. The DateTime registry exposes eight languages and their installed date, time and combined masks. Their declarations are marked `static_only` where native data behavior is still open. [Versioned rules](core_tools_batch2.json)

The portable fixture preserves native typed snapshots with source workflow and cache hashes. [Native fixtures](../../tests/fixtures/native_contracts/core_tools_batch2_2025_1.json) · [Diagnostic receipts](../../reports/rea_evidence/m3_tools/batch2/canvas/json-xml-native-diagnostics.json)
