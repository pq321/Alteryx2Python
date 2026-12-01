# Browse Everywhere in Designer 2025.1.2.165

Designer runs the original workflow and publishes a native cache file through
its engine callback. AMP uses `.yxbe2` and Classic uses `.yxbe`. The containers
use different formats from ordinary `.yxdb` files. For the same file, the
native DataWrap selector for Filter tool 2's True output is `path|2True`.

## Evidence from REA

| Component | Observed behavior |
| --- | --- |
| `AlteryxGuiToolkit.BrowseEverywhere.BrowseEverywhereEx` | Selects `yxbe2` for `.yxbe2` and `yxbe` for `.yxbe`. Concatenates the tool ID and anchor name in its selector. |
| `AlteryxGuiToolkit.BrowseEverywhere.BrowseEverywhereDataSource` | Reads the native row total via `ReturnHitLimit=True` and compares it with the number of stored rows. Flags display strings at least 254 UTF-16 units long that end with `...`. |
| `AlteryxE2.dll` `0x180157780` | `AddBrowseEverywhereImpl` is gated by `Engine.GuiInteraction` and `DisableBrowse`. |
| `AlteryxE2.dll` `0x180134c20`, `0x180134b10` | Reads the per-anchor limit in KiB and requests a temporary `.yxbe2` file. The installed RuntimeSettings default is 1,024 KiB. |
| AMP `SendFileNameToGUI` and Designer `RunEngine.CallbackMessage` | Status `70` publishes the common cache path. Designer also handles `71` for a tool-specific path. |
| `AlteryxE2.dll` `0x1801348c0` | When free space can be measured, the per-anchor byte limit times the anchor count must be below 25% of free disk space, or the engine skips cache creation. |
| `AlteryxEngine.dll` `0x18008b7e9`, `0x18008b908`, `0x18008b959` | Classic reads `TestBE`, `AnchorLimit`, and `BEFilePath` from the invocation XML. The local Engine API and EngineCmd rejected independent invocation with `The Feature "API or FlowChartMode" is not licensed.` |

```powershell
node E:/Automation/rea/scripts/rea.mjs inspect-managed-members D:/Alteryx/bin/AlteryxGuiToolkit.dll --type AlteryxGuiToolkit.BrowseEverywhere.BrowseEverywhereEx --type AlteryxGuiToolkit.BrowseEverywhere.BrowseEverywhereDataSource --json
node E:/Automation/rea/scripts/rea.mjs inspect-managed-members D:/Alteryx/bin/SrcUtils_DotNet.dll --type SrcUtils_DotNet.DataWrapC --type FieldInfo --json
node E:/Automation/rea/scripts/rea.mjs decompile D:/Alteryx/bin/AlteryxE2.dll 0x180134c20 --provider ghidra --json
```

## Original-workflow replay

The native AMP and Classic runs each used the original three-node workflow.
Text Input emitted 3 rows. Filter emitted 2 on True and 1 on False, including
the disconnected False anchor. Native row totals agreed with stored row counts,
and Phase 1 matched every selected value. In an AMP limit test, 4,461 of 14,000
rows were stored, and the comparison returned `incomplete`.
[AMP](../../reports/browse-everywhere-20261201/amp/comparison.json) ·
[Classic](../../reports/browse-everywhere-20261201/classic/comparison.json) ·
[Limit test](../../reports/browse-everywhere-20261201/limit/comparison.json)

```powershell
python -m alteryx2python.parity compare-browse original.yxmd run.yxbe2 --install-bin D:/Alteryx/bin --anchor 1:Output --anchor 2:True --anchor 2:False --output browse-comparison.json
```

The command compares with a standalone Python package generated at `-O0`.
`--phase-one` selects the historical interpreter for replay. The offline
reader supplies text, Boolean and integer values. The raw scalar decoder
preserves binary Float and Double, decimal digits, and typed temporal values.
The comparator aligns the target compiler's ISO date/time representation and
compares numeric values without floating-point tolerances.

## Hybrid capture

Run the original workflow once for complete anchors. If a row limit, potential
field truncation, missing cache, Blob, SpatialObj, or unverified format prevents
exact extraction, the report lists affected anchors under `probe_targets`.
`--prepare-probes <directory>` builds a Designer plan for those anchors.
Run that plan with `designer_click_run.ps1` and name the receipt
`designer-run.json` within the case directory. Repeat the comparison with
`--probe-directory <directory>` and a fresh report path. The comparator
checks the workflow and probe hashes and reads the YXDB directly in Python.
It retains the original cache diagnostic. Any remaining gaps stay incomplete.
The AMP Blob fixture matched after one targeted probe. The Hex-to-Blob
target preserves a null field as null. AMP SpatialObj decoding remains
unsupported by the direct YXDB reader and produces incomplete evidence.

## M2 acceptance evidence

| Confidence | Evidence |
| --- | --- |
| `proven` | Both engines wrote 256 characters including the final `...` for the 500-character and 40,000-character fields in this fixture. The shortened strings occur in the cache bytes. The full values are present in the same workflows' final YXDB artifacts. The installed GUI reader detects the truncation pattern in its IL. The exact general cutoff across encodings and field shapes remains unverified. |
| `proven` | The AMP per-anchor byte limit reached the writer through `CreateII` at `0x180134de0`. The saved cache contained 4,461 of the 14,000 rows and comparison returned `DataLimitExceeded`. A separate run with one targeted YXDB output recovered all 14,000 rows and matched standalone Python. The Python reader consumed the AMP YXDB directly. |
| `proven` | AMP uses the UTF-8 anchor hash at `AlteryxE2.dll:0x18006afd0`. Classic uses the UTF-16LE hash at `SrcDataWrap2.dll:0x1802e5480`. Hashes resolved the named outputs and agreed with DataWrap's schema and counts. |
| `proven` | The nested AMP Macro fixture published exactly three keys for the top-level input, outer caller output, and downstream formula. The inner Macro node's output was absent. The standalone debug package preserved the outer caller boundary and matched every published output. |
| `static_only` | AMP constructs writers at `0x180134660` and publishes the main cache with callback 70 at `0x180134c90`. The tool-specific callback 71 address mapping still requires a native receipt containing an extended cache. |

The Classic and AMP captures expose Float and Double as display text. In
both engines, the fixture's Double value `1.2345678901234567` becomes
`1.23456789012346` through `GetFieldAsString`. The binary records contain
the original 64-bit pattern. The binary decoder reuses the existing AMP
record decoder and Classic YXDB field extractors. Each variant has an anchor
directory and per-anchor record blocks. The hash ABI is pinned to the two
verified DLL digests. Unknown versions and record layouts return incomplete.

With `designer_click_run.ps1 -CaptureBrowseCache`, fresh Classic and AMP
caches are copied before any tab cleanup. The receipt records workflow and
cache hashes, the run window, cache owner PID, and the observed Designer
process tree. `compare-browse --designer-receipt` verifies these fields.
The nested Macro receipt and the scalar AMP receipt validated worker-owned
caches. The typed workflow exposed a target limitation for
`DbFileOutput FileFormat=19`, tracked in M3.2.

The cached long-field values trigger targeted collection under the hybrid
policy. The exact decoder and standalone package matched on both engines
for the scalar fixture with nulls, Int64 maximum, Float, Double, a negative
FixedDecimal with scale 12, midnight Time, and dates from 1900 and 2100.
See the
[typed measurements](../../reports/rea_evidence/m2_browse_everywhere/typed-measurements.json),
[Classic scalar comparison](../../reports/rea_evidence/m2_browse_everywhere/classic/scalar-exact-parity.json),
[AMP scalar comparison](../../reports/rea_evidence/m2_browse_everywhere/amp/scalar-exact-parity.json),
[nested Macro comparison](../../reports/rea_evidence/m2_browse_everywhere/nested/exact-parity.json),
[AMP ControlContainer comparison](../../reports/rea_evidence/m2_browse_everywhere/control/exact-parity.json),
[40,000-character targeted comparison](../../reports/rea_evidence/m2_browse_everywhere/amp/long-text-hybrid-exact.json),
[Blob targeted comparison](../../reports/rea_evidence/m2_browse_everywhere/blob/hybrid-native-exact.json),
[REA AMP writer path](../../reports/rea_evidence/m2_browse_everywhere/browse-amp-diagnostic-decompile.json),
[REA Classic anchor hash](../../reports/rea_evidence/m2_browse_everywhere/classic-anchor-hash.json),
[GUI reader IL](../../reports/rea_evidence/m2_browse_everywhere/toolkit-browse-members.json),
[limit comparison](../../reports/rea_evidence/m2_browse_everywhere/limit-incomplete-parity.json)
and [targeted comparison](../../reports/rea_evidence/m2_browse_everywhere/limit-exact-parity.json).
The binaries analyzed are `AlteryxE2.dll`
(`781a7d02bb71335fed674a48cd4aa50723120342b8e7721f591c453106c170b7`),
`SrcDataWrap2.dll`
(`4e26ef79cdddd6c17124312a6b652dfec7f192d6595fdd7316ede84351c1597b`),
`AlteryxEngine.dll`
(`042b9ca868d947f6fd9dc80e35fbfd6084455a637e090400340d5384a42c63ee`) and
`AlteryxGuiToolkit.dll`
(`a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3`).
