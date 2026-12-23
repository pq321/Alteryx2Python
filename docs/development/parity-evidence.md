# Differential parity evidence contract

Designer App recovery keeps the original App outcome and records one selected attempt in `designer-run.json`. Keep the first run and Debug artifacts separate, including count files. Step 3 may accept the final files with an App warning only when Python succeeds, every expected sink has a matching file or verified zero-row outcome, and there are no unexpected files. A missing native result remains unverified even if Python produces a usable workbook. This business verdict grants no additional exact engine or configuration coverage.

## 1. Scope / trigger
Applies to native Alteryx/Python comparisons, tool coverage and certification claims.

## 2. Signatures
`python -m alteryx2python.parity inventory|coverage|samples|prepare|run|collect|attest|review-bundle|review-check`.
`compare_runs(native: dict, python: dict, *, profile="behavioral") -> dict`; `frame_snapshot(frame) -> dict`.

## 3. Contracts
Snapshots preserve ordered columns/rows, typed JSON cells and independently
derived Alteryx schema (`name`, `type`, `size`, `scale`). Unknown metadata is null.
Node diagnostics are node-local; global arrays contain complete history.
Provenance includes source/instrumented/runtime/engine/output hashes where available.
Official inventory remains independent of catalog and registry; missing IDs stay visible.

## 4. Validation and error matrix

For final-file delivery, `business_pass` requires successful native and Python runs, complete capture and no unexpected outputs. Both `match` and `coarse_match` qualify. Retain the raw status for diagnosis and exact coverage accounting. Modern comparison can recognize text preserved past the declared width using the output audit schema, a unique header and an exact prefix at the width boundary. Missing data, changed multiplicities and unexplained values remain differences.

Synthetic configuration replay applies the same distinction per branch. A pass covers the projected settings and engine in that example. Only exact, reproducible matches count toward exact configuration evidence. Company workflow data and unobserved paths remain unverified.

The following checkpoint rules apply to detailed diagnostics.
Default behavioral acceptance: both fail regardless of exception class/text, or both succeed with equal per-node data. Known node outcomes must agree; successful upstream checkpoints remain checked after later failure. Numeric values may match across int/float/decimal representations; strings remain distinct, null/empty and row/column order are preserved.
Presentation Step 3 additionally aligns fields by name and accepts checkpoint row permutations with identical records and duplicate counts. Sort outputs and inputs to order-sensitive tools retain ordered comparison. The table views retain original positions and report ordering differences independently of the verdict. File artifact comparison retains its own format-specific rules.
An ordered checkpoint whose aligned data matches still fails the order check. Report it as a row order mismatch and show aligned rows and both original positions so a move is not rendered as a changed value.
Step 3 reports `coarse_match` separately when its date, fixed-decimal scale, nullable text, or text-to-number rules explain all remaining checkpoint differences. Numeric text is compared only across text and numeric captures, including protected float and decimal join keys. Identifier text can use ASCII leading padding when paired with an integer field and distinct original identifiers do not collapse. Preserve leading zeros, raw cells, row multiplicities, and exact evidence. Exclude protected keys and null-sensitive fields from null/empty normalization. Coarse results do not satisfy the exact delivery gate.
Number new output probes consistently per original tool and output anchor. Native YXDB and its HTML view share the `node<ToolID>-anchor<N>` stem. Input views use `node<ToolID>-input-anchor<N>`. Read existing native files through their capture manifest.
The Step 3 summary attributes a repeated input mismatch to its upstream output only when both captures confirm the input mirrors that output. Detailed evidence retains the input comparison.
Missing node/anchor/outcome evidence => `incomplete`; outcome/data differences => `mismatch`.
Unavailable implementations/dependencies/models/license/executable/timeout => `blocked`, never a matching semantic failure.
Physical schema and raw diagnostics are optional `strict` requirements, not default acceptance gates. Non-match returns nonzero.
Never reuse a run directory for native execution or accept changed workflow hashes.
Python runtime digest mismatch requires explicit recapture against unchanged source.

## 5. Good/base/bad cases
Good: native YXDB records plus independent Python capture match for each anchor.
Base: data/outcomes match but metadata/diagnostics unknown => behavioral match, strict incomplete.
Bad: baseline passthrough or Python-generated golden used as native evidence.

## 6. Required tests
Corrupt rows/schema, remove anchors/nodes, change hashes, preserve null versus empty,
shuffle duplicate rows, exercise failed/blocked executions and official missing IDs.
Regression: native Unique `Duplicates`, Text Input null, overlapping Join columns.

## 7. Wrong versus correct
Wrong: 100% registered tools means identical Alteryx behavior.
Correct: report mapping/parser/runtime inventory separately from versioned,
configuration-specific differential acceptance. Unknown native node diagnostics prevent strict pass. Human review bundles preserve pending confirmations and identify evidence_method=human_review; machine probe comparisons use independently captured native YXDB and outcome attestation. Never auto-fill user confirmation from Python results.

## 8. CLI construction and configuration
Graph specifications preserve unknown source/template XML structurally and resolve native engine bindings from active catalog entries. Do not parse commented EngineSettings with regular expressions. Native construction is separate from configuration execution and proof.
Native Questions/Actions bind before data graph routing, including targeted execution; partial migration slices explicitly use skip_app_configuration. Compiled data workflows remove applied Actions so replacements cannot execute twice. Generated Python preserves all IR fields/source XML and snapshots recursively resolved macro configuration dependencies. File sinks in proof runs are isolated; existing oracle files must never be deleted or overwritten by Python execution. CSV-only comparisons cannot certify null/type/intermediate-node equivalence. Blocked/incomplete proof suites must return nonzero, and tool-case attribution must reference tools present in the tested workflow. Native automation uses EngineCmd; never start/attach Designer or create scheduled tasks to claim guaranteed background execution.

## 9. Disabled branches and call boundaries
Place native output probes beside their source tools in the XML container
hierarchy. Static disabled descendants have an explicit skipped status.
Attest dynamic skips from observed Designer behavior. Compare present zero-row
outputs and treat missing active probes as incomplete. Typed macro replay
inputs must come from the actual caller edges and retain attested file hashes.
Store repeated and nested Python macro executions under caller ID and
invocation number. Preserve the distinction between caller-boundary parity
and parity inside a native macro body.

## 10. Phase 1 vs. Phase 2 boundary delivery
Preparation saves the original, unbound WorkflowIR in `phase_one.py` and records its hash. Phase 1 executes that IR with the case answers, input aliases, clock, and output locations supplied at runtime. It captures the original node IDs and anchors for comparison with Designer. Designer isolation nodes remain in the raw native evidence. The comparison projects away their synthetic fields and nodes.

Phase 2 compiles the same frozen IR and records the same Phase 1 artifact hash. The primary run, parameter perturbation, and empty-input checks bind their run values externally and compare final artifacts and observed outcomes. Older prepared cases without a frozen artifact can capture one from their recorded original workflow.

Migration preparation compiles an unverified candidate from the frozen IR before staging validation inputs. A missing input or unavailable Designer run can leave a candidate and an incomplete validation receipt. Delivery compiles from the same frozen artifact before capturing Phase 1 and uses the regenerated package for verification. Matching failure behavior has its own comparison scope and leaves successful-output equivalence unverified.
