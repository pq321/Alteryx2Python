# Workflow configuration resolution in Designer 2025.1.2.165

The machine-readable contract records confidence per rule and links to the REA and native receipts. Rules apply to the recorded engine build and fixture shape. [Contract JSON](config_resolution_order.json)

## Questions and Actions

Classic and AMP both use the supplied NumericUpDown answer when one is present. With the Designer-style Question declaration and `Mode=Expression`, both engines applied Actions in saved order for all four tested combinations. The second Action could overwrite the same attribute, replace text written by the first Action, or read the wired answer through `[#1]`. The generated Python package matched all 16 runs. [Native and target results](../../reports/rea_evidence/m1_frontend/native/target-normalized-actions.json)

With the Question constant declaration omitted, Classic ran the malformed fixture and AMP reported `Constant question.factor not found`. Adding the declaration alone made AMP complete. Changing only `Mode` preserved the error. AMP's lookup and update paths both check for an existing constant before raising the diagnostic. [Designer controls](../../reports/rea_evidence/m1_frontend/native/normalized-actions-metadata-key.json) · [REA lookup and update paths](../../reports/rea_evidence/m1_frontend/amp/question-constant-diagnostic-decompile.json)

The tested `UpdateValue` selector matched two `FormulaField` elements at the XML level. Both engines updated the first field, even when the second field also contained `ReplaceText`. The target compiler now uses that selection behavior. [Native and target results](../../reports/rea_evidence/m1_frontend/native/target-normalized-actions.json)

For the tested `Condition` with an `UpdateRawXml` true branch, both engines kept the unconditional Action's result at answer 2 and replaced the Formula field definition at answer 7. Dynamic structural Action lowering remains open in the target compiler. [Native runs](../../reports/rea_evidence/m1_frontend/native/condition-rawxml-run.json)

The supported `UpdateSelect` fixture follows the installed FileBrowse-backed multi-select ListBox schema. With `x` unchecked and `result` checked, Classic, AMP, and the standalone Python package produce only `result`, containing 4 and 10. The target run explicitly binds the same field states before compiling the data graph. [Native runs](../../reports/rea_evidence/m1_frontend/native/update-select-official-max.json) · [Target comparison](../../reports/rea_evidence/m1_frontend/native/update-select-official/parity.json)

The earlier Designer-saved single-choice fixture supplies a bare value. It produces `x,result` in Classic and `x` in AMP. The target frontend rejects this binding with an explicit multi-select requirement. [Single-choice comparison](../../reports/rea_evidence/m1_frontend/native/update-select/saved-engine-divergence.json)

## Constants, Macro scope, and containers

Both engines substituted the known User constant and preserved the undefined token in the complete quoted Formula literal. Standard, Batch, and Iterative Macro cases used a child constant with the same name as a caller constant. All six generated packages matched Designer. The Batch case saved in Designer had no ControlParam default and provided its values through the control rows. [Constants fixture](../../tests/fixtures/native_contracts/frontend_constants_2025_1.json) · [Macro results](../../reports/rea_evidence/m1_frontend/native/macro-scope-target-retry.json)

Both engines ran the child of an enabled Tool Container and skipped the child of a disabled Tool Container. In AMP, the Control Container with the registered GUI plugin and a populated control stream activated and completed. The local child did not run with an empty control stream or a disabled container. Classic reported that Control Containers require AMP. [Container comparisons](../../reports/rea_evidence/m1_frontend/native/container-target-parity.json) · [Classic diagnostic](../../reports/rea_evidence/m1_frontend/native/containers/classic-control-verified/designer-messages.png)

The inspected desktop bridge enters ordinary AMP XML execution through `e2Run`. Explicit CDF payload and serialized-plan operations reach `RunCdfInternal` through separate entry points. The CDF finding is scoped to static evidence from the installed build. [CDF trace](../../reports/rea_evidence/m1_frontend/cdf/findings.md)

## Fixture construction

When AMP rejects an App or Macro that Classic runs, inspect Designer-saved metadata before attributing the result to engine semantics. Use a Designer-saved copy or follow an installed workflow's structure. Check Question constants, interface node identifiers, Macro anchor questions, and Action modes. Keep the malformed case as a separate control when it explains a reproducible diagnostic.

Reuse successful native receipts when the Designer version, saved workflow, dependencies, inputs, and answers agree with the case under test. The saved AMP Standard and Batch Macro fixtures each have byte-identical Designer and standalone Python CSVs. [Standard receipt](../../reports/rea_evidence/m1_frontend/native/amp-standard-scope/designer-modern-scope.json) · [Batch receipt](../../reports/rea_evidence/m1_frontend/native/amp-batch-scope/designer-modern-scope.json)

## Macro lowering

Represent each Macro call as a deterministic subgraph with declared input and output anchors, bound Question and Action values, and child-local constants. The Standard Macro lowering target is a callable subgraph. A Batch Macro calls the subgraph for each control invocation and combines outputs according to its declared schema mode. An Iterative Macro feeds the iteration output into the declared input until the stream is empty or the configured iteration limit applies.

Apply IR folding, including inlining and Detour pruning, only when the transformation preserves the call's bindings, anchor schemas, execution order, and effects. Derive these transformations from the graph and configuration. Macro names identify dependencies and generated functions.

## Acceptance status

M1 accepted the supported frontend calibration matrix. Dynamic structural Action code generation remains outside the verified target cases. [Full regression](../../reports/rea_evidence/m1_frontend/m1-pytest-update-select.log)
