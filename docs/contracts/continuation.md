# Alteryx 2025.1.2 evidence index

The original DeepSeek Harness records use `session.v4.jsonl.zstd` under `C:/Users/windows10/.dsh/sessions/--E-Automation--/<session ID>/`. The parent session is `session-77cbbc8d-8ae5-4ad5-b715-115ec53323d0`. Sequence numbers below refer to decoded JSONL records in that session unless a child is specified.

| Task | Child session ID | Original records and status |
| --- | --- | --- |
| 1. Tool configuration contracts | `77ca10c3-44f3-4f0f-9108-97b17f356499` | Assigned at 4941, marked completed at 5229, delivery at 5230 and child 1595. |
| 2. AMP YXDB format | `c549a2da-2c35-495d-9c97-27a37b198448` | Assigned at 4951, native delimiter report at 5280, agent exited with an error at 5302. Decoder, specification and tests are present. |
| 3. Formula and configuration resolution | `2b682603-676c-4133-9955-28031fd0ab0d` | Assigned at 4954, original smoke run at 5183 and 5204, default-delimiter probe handed over at 5213, agent exited with an error at 5307. |

## Reusable artifacts

- **Workflow frontend.** M1 records the supported Action order, Question declaration diagnostic, XPath selection, Macro scope, and container cases. The official multi-select UpdateSelect pattern agrees across both engines and the answer-bound Python package. The single-choice fixture remains an explicit unsupported configuration. [Contract](config_resolution_order.md) · [Machine-readable rules](config_resolution_order.json)

- **Configuration.** The JSON and Markdown cover 14 tools and 170 XML keys. The raw work directory contains IL extraction, 133 per-tool traces, resources and sample-shape scripts. The native option catalog records file offsets for 363 `Option` and 265 `Value` entries from `SrcDataWrap2.dll`. Other tools require their own schema and runtime verification. [Contract JSON](base_tools.json) · [Contract guide](base_tools.md) · [IL evidence](../../reports/rea_evidence/contracts_base_work/) · [Native option catalog](../../reports/rea_evidence/contracts_base_srctdw2_option_literals.json)
- **AMP YXDB.** Original samples are under `E:/tmp/amp_probe/yx/`, including typed, Blob, multiple-packet and delimiter cases. The input delimiter evidence uses an omitted `Delimeter` on both `.csv` and `.tsv`, with the native bytes and capture hashes recorded alongside the tests. [Decoder](../../alteryx2python/yxdb_amp.py) · [Format specification](yxdb_amp_format.md) · [Native fixture provenance](../../tests/test_yxdb_amp/NOTES.md)
- **Formula.** The original `E:/tmp/semantics_probe/` directory contains `manifest.json`, `gen_probe.py`, `make_probes.py`, `p01_core.yxmd` through `p05_misc.yxmd`, and small native smoke outputs in `out/smoke2/`. The planned `expression_semantics.json`, `expression_semantics.md`, `config_resolution_order.md` and durable native fixtures remained outstanding at the end of that session. A missing probe output or a compile-time error cannot establish a result value.

## Focused Formula calibration

The prepared plans cover 30 original expressions in eight workflows. Null arithmetic, integer division, two-argument rounding, FixedDecimal assignment and string comparisons each have a dedicated plan. One-argument rounding, zero increment and division by zero each have a separate plan so a failed expression can be attributed to its own case. The copied manifest retains the source expressions, output types and expected workflow outputs. [Run plans](../../reports/formula-calibration/20261201-135453/) · [Expression inventory](../../reports/formula-calibration/20261201-135453/manifest.json)

The durable fixture records the actual engine outputs and evidence status. The
four MultiRowFormula boundary cases confirm omitted `OtherRows` and `Empty`
fill the out-of-range row with zero for the tested integer expression, `NULL`
passes null, and `Nearest` repeats the boundary row. Existing in-range nulls
are preserved. [Native evidence](../../tests/fixtures/native_contracts/formula_2025_1.json) · [Comparison](../../reports/formula-calibration/20261201-135453/multirow-boundary/delivery-2/comparison-summary.md)

## Installation-wide contract extraction

The 2025.1.2.165 installation has 187 confirmed plugin IDs representing 186
normalized tools, plus 8 palette records pending confirmation. The schema
report spans 194 normalized tool types across both sets. It records 1,736
observed configuration paths whose legal domain remains unproven. Config
observations, serializer declarations, and native behavior carry independent
evidence in the report. [Installed inventory](../../reports/installed-contracts/inventory.json) · [Schema report](../../reports/installed-contracts/installed-contracts.json)

REA extracted CIL for 58 `Configure` classes across the three GUI assemblies.
The reports retain 870 method bodies or method declarations along with build
hashes and metadata tokens. These classes supplement the HTML, macro and
binary evidence for the full installation. [REA extraction index](../../reports/installed-contracts/rea/index.json)

FindReplace uses `Targets` and `Source` inputs. Nine Classic branches matched
Designer, Phase 1, and the standalone Phase 2 package. The engine selects
leftmost longest matches and uses the last duplicate lookup key in the tested
cases. A later append test matched the native collision suffix `alias3` and
confirmed the empty append list fails without output. [Classic truth table](../../tests/fixtures/native_contracts/findreplace_classic_2025_1.json) · [Acceptance](../../reports/findreplace-calibration/valid-64a2cefb/delivery-4/acceptance.json) · [Append captures](../../reports/findreplace-calibration/append-boundary/)

Browse Everywhere can supply native anchor records from an unchanged workflow.
The first AMP and Classic runs read through the installed Designer API, and
the limit test distinguishes a truncated cache from a complete capture.
[Browse Everywhere contract](browse_everywhere.md)

M2 uses the approved hybrid capture policy. An unchanged workflow supplies
complete anchors through Browse Everywhere. An incomplete anchor can use a
targeted YXDB receipt with the same exact-value comparison. Binary scalar
decoding preserves Float, Double and FixedDecimal. Both installed engines
matched the scalar fixture against the standalone `-O0` package. The AMP
worker cache is attributed to its Designer process tree. The nested Macro
fixture exposes the outer caller boundary and its downstream output. Its
three published anchors matched. [Capture contract](browse_everywhere.md)

The RegEx Tokenize case uses the installed HTML declaration for `ParseSimple`
and `ErrorHandling`, then reads the Classic cache from the original workflow.
Split-to-rows replaces the selected field, expands matches and emits a null
record for a value with no match. Split-to-columns preserves the input field,
fills missing columns with null and discards overflow tokens in `Warn` and
`Ignore`. The `Warn` case reported one warning and `Ignore` did not. The three
successful branches matched Phase 1 and the standalone Phase 2 package. The
`Error` run emitted a header-only file for the failing branch and completed
other outputs. Phase 1 reports overflow as unsupported in this mode. Phase 2
rejects its compilation until it can preserve those file effects.
[Node comparison](../../reports/browse-everywhere-20261201/regex/after.json) · [Package acceptance](../../reports/browse-everywhere-20261201/regex/delivery-case/delivery/acceptance.json)

## AppendFields CartesianMode calibration
The Classic Designer matrix uses `Allow`, `Warn` and `Error` at five Targets × Source sizes (`2×2`, `2×16`, `2×17`, `16×2` and `17×2`). Only `Warn` and `Error` with 17 Source records issue a diagnostic. The message is `There were more than 16 records in the source.` With `CancelOnError=False`, Designer writes all 34 rows for the error branch and reports a failed run. [Case matrix](../../reports/appendfields-cartesian-evidence-20261201/appendfields-original/cartesian-cases.json) · [Designer capture](../../reports/appendfields-cartesian-evidence-20261201/appendfields-original/native/designer-result.png)

In the installed Classic engine, `AlteryxBasePluginsEngine.dll` (SHA-256 `5eb07b83e3ee955ecfb211fe59ba58b27ba7098c26fea1c3dc0ce2ce1da33000`), the instruction at `0x180036f95` compares the Source count with 16. The branch near `0x180036fdf` emits the warning or error severity. The Phase 1 execution and both Phase 2 exports reproduce the 15 saved Classic CSV outputs in order, including the outputs written on the failed run. [Python comparison](../../reports/appendfields-cartesian-evidence-20261201/verified-python-20261201/comparisons.json)

## Formula2 offline calibration status

The versioned Formula2 registry and fixture are available in
[expression_semantics.md](expression_semantics.md) and
[formula_full_2025_1.json](../../tests/fixtures/native_contracts/formula_full_2025_1.json).
The offline comparator reuses the 94 captured batches. Deterministic outputs
have 1,160 Classic and 1,159 AMP matches at both optimization levels. The gate
records 20 distinct expressions with remaining differences or incomplete
implementations. It also retains 246 Classic and 247 AMP cases without
readable output anchors. [Gate report](../../reports/rea_evidence/m3_formula2/offline-gate.json)

M3.1 was accepted with the 20 documented exceptions and a full regression of 1,834 passed tests at 83.28% coverage. The next milestone is M3.2 file format and I/O calibration.

## M3.2 file format calibration

REA evidence covers the AyxData legacy registry, SrcLib adapters and file browser,
and SrcDataWrap2 option dispatch. The Classic and AMP fixtures were run in eight
grouped workflows. The standalone report records 126 exact comparisons across
`-O0` and `-O2`. Designer also read back the generated Classic, AMP and
compatible YXDB files in both engines. [Contract](file_formats.md) ·
[Matrix](../../reports/rea_evidence/m3_file_formats/target-matrix.json)

The full regression passed with 1,850 tests and 82.57% coverage.
[Regression log](../../reports/rea_evidence/m3_file_formats/pytest-final.log)

M3.2 is accepted. XML output is an expected rejection in both engines and in
the target. Classic JSON requires an explicit code page. Excel 97 `.xls` is
legacy and out of scope for business migration, which uses `.xlsx`. The raw
case outcomes are preserved. M3.3 begins with the 14 tools in the base contract.

## M3.3 Batch 1 core tools

Classic and AMP reader entry points have been traced for all 14 Batch 1 tools.
The GUI audit covers 89 inventory paths and records the disposition of five
legacy, format-specific, or metadata paths. The front end applies the observed
Filter and FindReplace rules using the saved engine setting. The target CSV
scan preserves text and the observed `V_WString` width. Twenty-eight output
comparisons across Classic, AMP, `-O0` and `-O2` matched byte for byte, including
leading-zero IDs and downstream numeric conversions. [Batch 1 report](core_tools_batch1.md)

The full regression passed with 1,857 tests and 82.59% coverage.
[Regression log](../../reports/rea_evidence/m3_tools/batch1/pytest-final.log)

## M3.3 Batch 2 preparation and parsing tools

The grouped matrix covers 16 tools, with 109 exact native anchor comparisons
at both target optimization levels. The calibration also records explicit
Classic Rank and JSONParse mode rejections. The static binding supplement
accounts for each of the 85 initially unresolved paths. Remaining field-size,
locale, and option combinations retain their scoped evidence status.
[Batch 2 report](core_tools_batch2.md)

The full regression passed with 1,885 tests and 82.31% coverage.
[Regression log](../../reports/rea_evidence/m3_tools/batch2/pytest-final.log)

## M3.3 Batch 3 dynamic, binary and Macro tools

Grouped Classic and AMP fixtures cover Dynamic Rename, Dynamic Select, Dynamic
Input, Directory, Blob Input, Blob Output and Run Command. Select Records,
Cleanse and Imputation each match all three archived Designer configurations
at both target optimization levels. The compiler resolves schema-valued
Batch Actions and scoped numbered Question connections from their structure.
The report records the remaining implementation and evidence boundaries.
[Batch 3 report](core_tools_batch3.md) · [Coverage matrix](../coverage/m33_target_calibration.csv)

The full regression passed with 1,916 tests and 82.15% coverage.
[Regression log](../../reports/rea_evidence/m3_tools/batch3/pytest-verified.log)

## M4 single compiler and Designer delivery

The Python compiler emits a versioned canonical operator plan with declared
column types and bound Formula2 trees, alongside the standalone package. The
package separates computation, orchestration and configurable table I/O.
The Local FS adapter is executable. The OneLake adapter defines the interface
for a later backend integration. The preflight audit reads the versioned
configuration, file format and expression contracts.
[IR](../ir.md) · [Architecture](../architecture.md) · [CLI](../cli.md)

The default demo route stages one Designer case and compares its attested
final files directly with `-O0` and `-O2`. The integrated backend replayed
the Classic wildcard and Formula XLSM case, the Classic App with two nested
Standard Macros, and an AMP final-output case. Both optimization levels
matched all three. The XLSM comparison includes the VBA project hash.
[XLSM](../../reports/rea_evidence/m4_demo/designer-e2e/inspections/inspect-51ca03cca95e/case/target-delivery-57af10ccc217/acceptance.json) ·
[App](../../reports/rea_evidence/m4_demo/designer-e2e/app-inspections/inspect-510433b7ea51/case/target-delivery-69870a96760a/acceptance.json) ·
[AMP](../../reports/rea_evidence/m4_demo/NativeAMP/target-delivery-92e40155fa0f/acceptance.json)

The grouped M3.3 evidence remains scoped to the recorded tool configurations.
The audit preserves confidence and unresolved options. Selected anchor
evidence uses the M2 capture providers. App Dynamic Input preflight, broad
replacement XPath in nested Macro Actions, and direct verification of command,
email and event artifacts remain open. The frozen compatibility path serves
historical cases. [Coverage matrix](../coverage/m33_target_calibration.csv)

The full regression passed with 1,928 tests and 82.30% coverage. An offline
wheel installation loaded the packaged audit contracts and generated
standalone packages that retained the leading zeros in a CSV identifier.
[Regression log](../../reports/rea_evidence/m4_demo/pytest-verified.log) ·
[Wheel verification](../../reports/rea_evidence/m4_demo/wheel-smoke.log)
