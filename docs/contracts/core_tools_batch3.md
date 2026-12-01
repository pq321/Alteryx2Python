# M3.3 Batch 3 dynamic, binary, control and Macro calibration

The Designer 2025.1.2.165 inventory covers 18 tools, 267 recorded configuration paths, and ten shipped Macro graphs. The static index retains reader addresses, binary hashes, and evidence for the applicable Classic and AMP plug-ins. [Installed evidence](../../reports/rea_evidence/m3_tools/batch3/inventory.json) · [Engine readers](../../reports/rea_evidence/m3_tools/batch3/reader-findings.md)

| Scope | Verified target behavior |
| --- | --- |
| Dynamic Rename, Dynamic Select, Dynamic Input, Directory | Target artifact replay matched 22 Classic and 23 AMP grouped cases at both optimization levels. The Classic missing-file Dynamic Input warning branch remains outside these counts. The Directory anchor matrix independently covers attribute flags, timestamp precision and 19 field declarations on Windows. |
| Blob Output | All four naming modes and two FileName extension edges matched byte for byte in Classic and AMP at both optimization levels. |
| Blob Input | The four dynamic file names matched in both engines. Classic source and split cases matched. The AMP no-input Path case matched and the original explicit None configuration was confirmed to be an expected rejection. With a connected Path input, AMP split matched the binary data and blob field declarations. The inherited text field width differed. |
| Run Command | Four command cases, including `.bat`, `.cmd`, `.ps1` and a read-only command, matched both engines at both levels. The explicit WorkingDir case verifies a space in the subdirectory name, separate Write Source and Read Results file paths, and data with leading zeroes. |
| Select Records, Cleanse and Imputation | Each of the three official Macro wrappers matched Designer for all three saved configurations at both optimization levels, for 18 exact-value comparisons. Physical types and nested diagnostic parity remain separate checks. |

[Grouped I/O evidence](../../reports/rea_evidence/m3_tools/batch3/native-calibration.md) · [AMP Blob Input source receipt](../../reports/rea_evidence/m3_tools/batch3/amp-blob-source/designer-run.json) · [Official Macro replay](../../reports/rea_evidence/m3_tools/batch3/official-macros-integrated.json)

## General compiler rules

- Directory enumerates Windows files in native order, uses Windows wildcard matching and preserves available attributes and timestamps. Platform metadata unavailable on non-Windows systems remains null.
- Dynamic Select defaults to FieldTypes when Mode is absent.
- Relative Run Command file bindings resolve from the workflow directory. WorkingDir selects the external process directory.
- A bounded schema-valued Batch Action can supply a SelectFields payload or select fields for unary transformations guarded by a Detour. This lowering uses ControlParam identity, connections and the Action expression. Unknown structural changes remain explicit compiler errors.
- A numbered wireless Question connection binds a Formula field reference within the receiving node. Compile-time bindings and runtime parameters preserve the receiving node's scope.
- A saved Join uses the output names of the retained left fields to determine whether a right field needs its prefix. Select omits unavailable input fields even when their type was forced.

[Join Classic](../../reports/rea_evidence/m3_tools/batch3/join-projection-classic/designer-run.json) · [Join AMP](../../reports/rea_evidence/m3_tools/batch3/join-projection-amp/designer-run-unique.json) · [Select Classic](../../reports/rea_evidence/m3_tools/batch3/select-missing-classic/designer-run.json) · [Select AMP](../../reports/rea_evidence/m3_tools/batch3/select-missing-amp/designer-run.json)

## Remaining evidence boundaries

The installed inventory still contains configuration domains whose legal values or behavior need confirmation. The replay results apply to the captured variants. AMP Dynamic Select temporal values were also compared through the declared logical Date representation. Exact timestamp metadata for non-Windows Directory and exhaustive Run Command display flags remain unverified. Macro output parity does not certify all internal anchors.
