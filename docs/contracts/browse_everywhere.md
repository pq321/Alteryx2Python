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

The command uses the installed Designer reader for cache records and field
metadata. Supported value extraction covers text, Boolean, and integer fields.
The report retains the input hashes and identifies the workflow/cache pairing
as caller-supplied. Unreadable anchors, missing totals, suspected text
truncation, and unsupported value types are incomplete evidence. Automatic
cache attribution, nested macro output addressing, and exact extraction for
other field types require additional evidence before using Browse Everywhere as
the sole native comparison source.
The native DataWrap table-list API returned an empty list for both test caches,
even though all three named anchors were readable in each file.
