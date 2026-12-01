# M3.3 Batch 1 core configuration evidence

Scope covers Select, Formula, Filter, Summarize, Join, Union, AppendFields, FindReplace, Sort, CrossTab, Transpose, TextInput, DbFileInput and DbFileOutput in Designer 2025.1.2.

| Evidence | Coverage |
| --- | --- |
| GUI writers | The audit maps 89 installed inventory paths to declarations, sequence or inherited metadata. The approved boundaries are recorded below. [Audit](../../reports/rea_evidence/m3_tools/batch1/gui/gui-path-audit.json) |
| Classic readers | REA traced all 14 configuration readers through the Base and Spatial engine DLLs. [Addresses and evidence](../../reports/rea_evidence/m3_tools/batch1/classic/README.md) |
| AMP readers | REA traced all 14 configuration readers through AlteryxE2 and CorePlugins. [Addresses and evidence](../../reports/rea_evidence/m3_tools/batch1/amp/README.md) |

Two grouped canvases ran 32 cases each. In the original artifacts, Classic matched all 32 cases at both optimization levels and AMP matched 30 cases. The two AMP Union cases were repeated with named connections and `InPerm`, then matched at both optimization levels and in Browse Everywhere. The missing Classic Join cache anchor matched after one targeted YXDB capture. [Classic artifacts](../../reports/rea_evidence/m3_tools/batch1/matrix-classic/artifacts-both-targets.json) · [AMP artifacts](../../reports/rea_evidence/m3_tools/batch1/matrix-amp/artifacts-both-targets.json) · [AMP Union](../../reports/rea_evidence/m3_tools/batch1/amp-union-subids/browse-o0.json) · [Classic Join](../../reports/rea_evidence/m3_tools/batch1/matrix-classic/join-after-probe.json)

## Confirmed configuration behavior

| Rule | Confidence | Result |
| --- | --- | --- |
| Filter Simple mode | `proven` in the tested cases | Both engines use the Simple condition when an Expression also exists. With Simple-local operands present, both used those operands. When the fixture supplied only top-level operands, Classic consumed them and AMP returned zero True rows. |
| FindReplace omitted ReplaceMultipleFound | `proven` in the tested Replace mode | AMP used the same behavior as explicit True. Classic reported an error and did not produce the case artifact. Explicit True and False matched in both engines. |
| CSV input field type | `proven` in the tested code pages | Both engines emitted `V_WString`, with width 254 by default and width 4 when configured. Numeric-looking values retained leading zeroes. |
| CSV numeric conversions | `proven` in the tested cases | Select and AutoField produced numeric values for selected fields. Formula accepted `ToNumber([Amount])+1` and rejected `[Amount]+1` on text. Summarize accepted the field after the Select cast. |

The front end applies the differences from the saved engine setting. The follow-up comparison records 22 matching case results across both optimization levels, plus the Classic FindReplace rejection. [Follow-up target comparison](../../reports/rea_evidence/m3_tools/batch1/config-readers-vs-target.json)

The text-preserving scan and the downstream conversion cases matched Designer byte for byte in all 28 output comparisons. The rejected Formula is retained as an expected rejection. [Classic replay](../../reports/rea_evidence/m3_tools/batch1/csv-typed-verified-classic/target-replay.json) · [AMP replay](../../reports/rea_evidence/m3_tools/batch1/csv-typed-verified-amp/target-replay.json)

## GUI boundaries

| Path | Disposition |
| --- | --- |
| CrossTab `Methods/@type` | `known_boundary`. Legacy serialization observed in saved workflows. |
| DbFileInput `FormatSpecificOptions/NumWarnings` and `ReadCentroids` | `static_only`. Static declarations are associated with MapInfo input. The format attribution remains unverified. |
| DbFileOutput `@IsCachingOutput` | `static_only`. Present in the installed caching macro. |
| Summarize root-level `Separator` | `known_boundary`. The legacy GUI reader uses it when no action-local separator is specified. |

The installed inventory retains its original declarations and unresolved paths. The historical comparisons against the Phase 1 CSV reader remain available for reproduction. [Historical regression](../../reports/rea_evidence/m3_tools/batch1/target-regression.log)
