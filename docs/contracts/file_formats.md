# Alteryx 2025.1 file formats

M3.2 calibrates the same target backend at `-O0` and `-O2`. The [machine-readable contract](file_formats.json) includes the numeric registry, GUI option declarations and the scoped rules verified against Designer. The [offline replay](../../scripts/compare_file_formats.py) retains each outcome and evidence hash.

## REA evidence

| Binary | SHA-256 | Procedures |
| --- | --- | --- |
| `AyxData.dll` | `5c082256569f77a940407924a894b2bb1e98d778350a170c07573f06d07e7724` | `FormatToLegacyInt` at `0x18008c7c0`, `FileFormat(int)` at `0x18008c9d0`, `DataWrapGetFileFormatId` at `0x18008e270`. [REA evidence](../../reports/rea_evidence/m3_file_formats/AyxData-decompile.json) |
| `SrcLib.dll` | `f9e2beb4037d373f7e733300d4cf2051c270919a12bc48cea27b50ce839253a5` | `DWC_GetFFI3` at `0x1800320d0`, named option lookup at `0x180032630`, legacy conversions at `0x180034430` and `0x1800344b0`. [REA evidence](../../reports/rea_evidence/m3_file_formats/SrcLib-decompile.json) |
| `SrcDataWrap2.dll` | `4e26ef79cdddd6c17124312a6b652dfec7f192d6595fdd7316ede84351c1597b` | `GetFormatSpecificOptions` at `0x180430590`, extended lookup at `0x18042c8a0`, format dispatch at `0x18042ba70`. [REA evidence](../../reports/rea_evidence/m3_file_formats/SrcDataWrap2-decompile.json) |

The legacy name lookup round-trips codes `0` through `83`. The constructor has a separate `1000–1999` DataWrap3 namespace. The named registry returned by `DWC_GetFFI3` is a separate inventory. Numeric `6` selects FoxPro, `8` selects Excel 97, `59` selects Databricks CSV, and `79` selects Parquet. The registry entries carry `static_only` unless a rule below cites Designer separately. [Native API receipt](../../reports/rea_evidence/m3_file_formats/native-registry-api.json)

The wide-character file browser enumerates matches in `DoFindFilesInFolder` (`0x18008ff80`) and delegates recursive traversal to `FindFilesInSubFolder` (`0x180090380`). The ordering difference is measured from Designer. [REA evidence](../../reports/rea_evidence/m3_file_formats/SrcLib-file-browser-decompile.json)

Of the 34 file-backed named entries probed, 28 returned option declarations. The other six retain their API outcomes as unresolved. [Local named-format declarations](../../reports/rea_evidence/m3_file_formats/local-named-format-options.json)

## Calibrated behavior

| Area | Designer and target observations |
| --- | --- |
| Delimited files | Code `0` handles CSV, TSV and TXT. The matrix exercises CP1252 text, comma, tab and pipe. For explicit UTF-8, Classic includes a BOM and AMP omits it when `WriteBOM` is absent. Explicit `WriteBOM=True` and `False` behave consistently. With an empty `FormatSpecificOptions` element, the ASCII sample writes single-byte CSV in Classic and BOM-less UTF-16LE in AMP. |
| Wildcards | For the tested recursive tree, Classic orders by basename and then path. AMP emits the current directory before descending into subdirectories. `FileName` emits the stem and `Path` emits the absolute path. |
| Excel | Both engines read XLSX, XLSM and the installed Excel 97 sample. The seeded cases cover `Create`, `Overwrite`, `Append`, `RemoveFile` and `SkipFieldNames`. Whole-sheet overwrite rebuilt the sheet even with `PreserveFormat=True`. Append retained the seeded row's style. The VBA project in the seeded XLSM remained byte-identical. |
| JSON | Explicit UTF-8 with `SingleField=True` emits name and string columns. `False` adds separate integer, float and boolean columns. Both engines wrote the tested JSON record array. Classic emitted a conversion error and an empty result for the omitted-`CodePage` input. AMP read the same input. |
| XML | The tested `XmlElement=row` input with scalar child elements yielded two records in both engines. FileFormat `37` has no declared output options. Both engines reported an error on Output Data, and the target explicitly rejects the sink. [Binary diagnostic](../../reports/rea_evidence/m3_file_formats/xml-output-rejection-literals.json) |
| YXDB | Native default output uses Classic version 4 in Classic and AMP version 8 in AMP. `WriteCompatibleVersion=True` in AMP writes a Classic container with the AMP schema. Both Designer engines opened all three generated container variants and reproduced the ordinary text, integer and null values. |

[Native receipts and outputs](../../reports/rea_evidence/m3_file_formats/native-v2/) · [Native readback of generated YXDB](../../reports/rea_evidence/m3_file_formats/writer-roundtrip/) · [Standalone comparison](../../reports/rea_evidence/m3_file_formats/target-matrix.json)

## M3.2 acceptance

The M3.2 gate is closed. The raw matrix retains 126 exact comparisons, six target compile errors and four missing native artifacts across both optimization levels. The 63 exact cases include two successful Excel 97 background cases. The accepted scope has 61 exact in-scope cases, two expected XML rejections and one Classic JSON safety boundary. Four Excel 97 cases remain as background.

- XML output with `FileFormat=37` is an `expected_rejection`. Both native engines reject the write, the format declares no output options, and the target rejects the sink at compilation.
- Classic JSON requires an explicit `CodePage` as a safety boundary. Classic reported a conversion error and wrote zero rows when the option was absent. Explicit UTF-8 passed in both engines.
- Excel 97 `.xls` remains out of the default migration scope. Convert inputs to `.xlsx` or explicitly set `allow_legacy_xls=True` for read-only BIFF97 input through `xlrd`. `.xls` output is unsupported.

## Python target file capabilities

- A declared format ID takes precedence over the filename suffix. XLSM (`56`) needs a `.xlsm` destination. A runtime path binding is checked when used, rather than rejected because the saved placeholder has no extension.
- Excel append and delete-and-append accept `ByName`, `ByPos`, and explicit source-to-destination field pairs. Empty `AppendMap`, `PreSQL`, and `PostSQL` are no-ops. Nonempty SQL is rejected. Delete-and-append clears values within the data columns (or explicit range), preserves the header when enabled and retains cell formatting, other sheets, and the VBA project. Supply a range if the target sheet has adjacent data with no separator. The writer stages the workbook before replacing the destination.
- Flat ASCII (`21`) is read-only. A `.flat` input descriptor specifies its payload path relative to the descriptor. For a data file selected directly, `FlatFileXML` can contain an inline layout or a version 1 `<flatfile external="layout.flat"/>` layout reference. Resolve relative layout references from the workflow directory or the configured input directory. Widths default to bytes and `widthUnits="characters"` declares character widths. Line endings, trim policy, short/long line flags, and decimal scale come from the layout. [Designer Flat ASCII file structure](https://help.alteryx.com/current/en/designer/file-types-support/flat--ascii--files.html)

## Coverage limits

- The YXDB writer is limited to supported field encodings. Wider AMP types, indirect payload writes and spatial indexes require further evidence. The matrix certifies the reported scalar fixtures.
- The full GUI option lists remain `static_only` wherever the engine behavior or a boundary value lacks a calibration case. This includes `ReadStructured`, XML configurations beyond the tested row selector, and Excel range styling in this matrix.
