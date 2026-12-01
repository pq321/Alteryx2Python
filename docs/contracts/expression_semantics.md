# Formula2 expression semantics in Designer 2025.1.2.165

This contract records the Classic and AMP function registries, native expression outputs and the rules supported by both binary evidence and a Designer run. Confidence is recorded per rule. The registry identifies 196 entries in each engine, including their parameter counts, signatures, flags and implementation addresses. [Machine-readable contract](expression_semantics.json)

The calibration suite contains 1,428 named cases per engine. Browse Everywhere captured readable output for 1,182 Classic cases and 1,181 AMP cases. Of the 1,181 cases readable in both engines, 1,179 had identical output. The other two invoked unseeded `RandInt`. The fixture preserves the raw values, declared output type, display wrappers and missing evidence. A missing anchor leaves the case incomplete. [Native fixture](../../tests/fixtures/native_contracts/formula_full_2025_1.json)

## Rules supported by binary analysis and native output

- `AND` and `OR` have equal precedence and associate left to right. `&&` and `||` use the same precedence. [Native operator comparisons](../../reports/rea_evidence/m3_formula2/precedence-o2.json)
- A binary Double is rounded directly when written to a FixedDecimal field. The native results for `2.675` to scale 2, `0.125` to scale 2, and `-0.5` to scale 0 are `2.67`, `0.12`, and `-0`. A nonzero numeric result written to a Bool field is true. [Native field setter evidence](../../reports/rea_evidence/m3_formula2/amp-field-storage-retry-decompile.json)
- `StartsWith` defaults to case-insensitive matching. Passing `0` as the third argument selects case-sensitive matching. `PadLeft` and `PadRight` use the first code point of the fill argument. The Classic implementations of `Left` and `Right` retain a non-null string for a negative integer width and return empty text for zero width. [Function body evidence](../../reports/rea_evidence/m3_formula2/classic-formula-helpers-decompile.json) · [String boundary evidence](../../reports/rea_evidence/m3_formula2/classic-string-boundaries-decompile.json)
- `ToNumber(NULL())` returns zero with the default settings. `Pow`, `Asin` and `Acos` return null for the tested arguments outside their real-valued domains. [Conversion evidence](../../reports/rea_evidence/m3_formula2/classic-conversion-functions-decompile.json) · [Function body evidence](../../reports/rea_evidence/m3_formula2/classic-formula-helpers-decompile.json)
- Unseeded `Rand` and `RandInt` use `non_deterministic_range_only` verification. The gate checks the return type, value domain and fixed boundary results. `RandInt(2.7)` produced integers 0 through 3 in repeated runs. `RandInt(-5)` produced integers -5 through 0. `RandInt(0)` and `RandInt(NULL())` returned zero. [Native replay](../../reports/rea_evidence/m3_formula2/rng-replay/same-engine-diff.json)

## Target verification

The deterministic gate compares the captured native values with independently executed `-O0` and `-O2` packages. The fixture includes 1,346 text outputs, many produced by a native `ToString` wrapper. These cases verify the rendered expression result. The fixture records typed outputs independently wherever the workflow wrote a typed field.

The offline replay used the original saved Classic and AMP captures. The table combines the complete replay from a fixed compiler snapshot with the focused replays for the subsequent standard-function changes. The counts are the same at each optimization level.

| Engine | Exact deterministic matches | Range checks | Value differences | Parse errors with native output | Missing native output |
| --- | ---: | ---: | ---: | ---: | ---: |
| Classic | 1,160 | 2 | 17 | 3 | 246 |
| AMP | 1,159 | 2 | 17 | 3 | 247 |

The remaining deterministic cases include evaluation faults inside conditional expressions, type checking for mixed `Switch` arguments, and code-page conversions. For example, the native expression `IF IsNull(1/0) THEN "<NULL>" ELSE ToString(1/0) ENDIF` writes a null cell, whereas the current target writes the literal text `<NULL>`. The existing capture establishes the value. It has no node-level diagnostic that identifies the evaluation failure or its propagation boundary. The three parse errors with readable native outputs concern `SmartRound` and the two code-page conversion cases. Their captured results cover one rounding magnitude and UTF-8 ASCII/null inputs. M3.1 was accepted with the recorded exceptions. Full pytest passed 1,834 tests with 83.28% coverage. [Offline gate and residual cases](../../reports/rea_evidence/m3_formula2/offline-gate.json)

## Accepted exceptions

| Classification | Recorded expressions |
| --- | --- |
| `known_runtime_error_boundary` | `d_1_0`, `d_i32_0`, `d_d_0`, `d_0_0`, `d_1_dz`, `b_and_sc`, `b_or_sc`, `b_and_sc3`, `b_or_sc3`, `b_if_elseif_lazy`, `b_switch_str_num`, `b_switch_alt`, `m_getval`, `m_mod_func_0`, `m_getenv_missing`, `m_getenv_null` |
| `known_subnormal_formatting_edge` | `m_number_long_double3` |
| `unimplemented` | `m_smart_round`, `m_convert_cp`, `m_convert_cp_null` |

The machine-readable contract retains each expression and its classification. The replay keeps all original outcomes and match counts.
