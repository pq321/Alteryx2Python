# Readable Python Compilation Contract

- Phase Two consumes preserved WorkflowIR or a structurally recognized Phase One
  script. Never execute an input script or infer business intent from its text.
- Expressions lower from the existing expression AST. Generated execution must
  not import either project package or contain a graph/expression interpreter.
- Readability is a compiler property, never a sample-specific output repair.
  Resolve static configuration before emission; inline trivial wrappers and
  assemble stages from dependency boundaries. Do not relocate a generic runtime
  into generated support files and call it readable.
- Keep checkpoint machinery in a separate verification build from the same AST.
  Execute the delivered source as well; verification-only success is insufficient.
  Exercise changed fields, configurations and topologies through the same rules.
- Template and helper sources are versioned and hashed. Preserve node/function
  mappings and original IR in sidecars. Never overwrite maintained artifacts.
- Unknown tools, dynamic configurations, unhandled enabled events and metadata
  stubs are explicit compile blockers. A registered tool is not an implementation.
- Explicit specialized exports bind current answers before native compilation;
  record mode/answers/constant overrides. Never silently freeze dynamic inputs.
- Reusable exports expose a frame-in, frame-out `transform` and an explicit
  file adapter. File paths, App answers and any run clock are runtime values.
  Keep replay bindings outside the Python source. Split only graphs whose
  file I/O order and effects can be preserved. Record the reason when a
  migration needs a case-bound export.
- Direct Question references and event tokens use current dynamic parameters.
  Record-field precedence applies even to User/Global/Engine/Question names.
- Workflow email attachments use relocated sink bindings when applicable;
  external attachments preserve their configured paths. Never choose stale
  input files merely because a same-named current output exists elsewhere.
- Native field type/size declarations must survive conversion, including fixed
  integer storage widths, string widths and decimal width/scale.
- Python Tool explicit types bypass dtype inference and use output storage
  widths; unspecified source/description inherit input metadata. Supplied
  metadata overrides inherited values in runtime and generated code alike.
- Command/event execution is explicit and allowlisted. Verification overrides
  working directories; ordinary execution respects configured directories.
- Blocking branch scheduling and nested container membership apply in both the
  canonical runtime and generated code. Keep container owners inside macros.
- Python differential acceptance compares all outer anchors, exact values,
  dtypes, order, declared schemas and real artifacts. Native evidence is separate.
- Inventory rows remain visible when sample/configuration/dependency evidence is
  missing. Compilation probes never count as execution or native acceptance.

Regression cases: embedded macros after source deletion; nested disabled
containers; Windows command quoting; success/failure/warning events; user inputs
changed without recompilation; typed overflow/truncation; source overwrite gates.

---

## Compiler modules

Both export modes bind inputs in `parameters.py` and use `scalar.py` for scalar expressions. Package generation starts in `package_compiler.py`. The pipeline emitter orders nodes and records source locations. The lowering modules convert individual tools to operations, and `stage_emitter.py` groups compatible operations. Keep layout changes in `expression_layout.py` so line wrapping cannot change evaluation order or audit boundaries.

The package template is `native-package/4.2.2` with manifest format 3. Regenerate into a fresh directory. Import `transform` and `run_pipeline` from the package root. The generated settings file is `config.toml`. Platform deployment settings have their own lifecycle.

Select skips a missing selection with a warning only when a nonempty saved output schema contains neither its source nor its output name. Keep this evidence even if the tool preserves input order. Select, Join Multiple and Unique prefer exact field names and accept a single case-insensitive match. Preserve actual spelling unless explicitly renamed. Unique keeps the first incoming record for equal keys.

At the default `-O2`, `business_layout.py` names data sources, sinks, operations and parameters using annotations, workbook sheets, files, fields and question labels. Resolve collisions deterministically within each namespace. Preserve business numbers, file names and external contracts. A path override must leave business identifiers stable. Keep Alteryx identifiers in `manifest.json` and `audit.json` for diagnostics.

`component_plan.py` operates on the scheduled calls and canonical operators. It assigns focused modules to larger workflows. Share a function only for identical pure bodies and signatures, keeping every call in its original position. Preserve the logical audit stage, including when a function is shared. Fuse only compatible, unguarded single-consumer chains within the same scope. Document extraction can stay with a following calculation, filter and pivot. Keep the parsing, null handling, ordering, duplicate and cast rules of each underlying operation.

Links in `README.md` and `reports/maintainability.json` come from the final source. Use `manifest.json` → `nodes` to find the definition (`file`, `function`, `line`), invocation (`call_file`, `call_line`) and named bindings. Only stage boundaries expose pipeline variables. Eliminated nodes carry an optimization reason and may have no surviving location. `terminal_keys` maps terminal output anchors to returned keys. The maintenance report counts physical Python lines, including blanks and imports. Business lines cover the pipeline, computation modules and macros. The remainder covers I/O, helpers, adapters, settings, CLI and audit support.

`-O0` retains trace hooks and individual calls for inspection. It can expose extra unused output anchors. Both modes omit isolated statically disabled branches. Dynamic guards and boundary connections stay explicit. The `strict` and `modern` choices govern field semantics independently of the layout.

User-facing package exports default to modern `-O2`. This keeps complete strings and Unicode and retains explicit string operations. The modern numeric cast policy also applies. The generator API retains strict, fully translated defaults. Only editable exports may isolate unsupported intermediate operations in `manual_steps.py`. Mark these packages `needs_edit`, record functions and anchors in the manifest, and raise at the incomplete operation. Keep comparison runs fully translated.

Modern Excel exports resolve unique case-insensitive worksheet names and allow a warned sole-sheet fallback on external inputs. Terminal Excel writers may number conflicting Create sheets or save a separate file when a workbook cannot be updated. Preserve the original, warn with the actual destination and record that destination in the audit. Strict writers and workbooks consumed as intermediate inputs retain fixed destinations. A genuine write failure still surfaces after independent terminal branches run.

### How workflow simplification works

At `-O2`, both exports use `projection_plan.py`. Each pass propagates known schemas forward and required fields backward, taking the union at forks. A dynamic binding or unknown schema limits what can be removed on the affected path. The optimizer repeats while nodes or fields are being removed. It does not impose a fixed limit on chain length.

A field assignment keeps its place when it establishes output order, feeds a later expression, or could cause an observable conversion failure. The package can reuse an arithmetic subexpression before the result is cast. Reassigning an operand invalidates that reuse. Single-file delivery shares identical whole arithmetic calculations and retains the original intermediate frames in the verification script.

Use `manifest.json`'s `optimization_provenance` to follow a fused or removed node to its surviving operation. Use `-O0` to inspect separate operations.

## Scenario: Config-Decoupled, IR-Optimized Modular Package Compilation

### 1. Scope / Trigger
- Applies whenever compiling Phase 1 (`WorkflowIR` / `phase_one.py`) into Phase 2
  deliverable Python packages via `ModularPackageGenerator`, `cli.py readable`,
  `parity/delivery.py`, `parity/migration.py`, `parity/presentation.py`, or `webapp/backend.py`.

### 2. Signatures
- `optimize_workflow_ir(workflow, *, parameters=None, parameter_bindings=None, parameter_expressions=None) -> OptimizationResult`
- `extract_config(opt, *, original_workflow=None, delivery_profile=None, log_event_ids=()) -> ConfigSpec`
- `ModularPackageGenerator().generate(workflow, *, answers=None, constants=None, parameter_mode="dynamic", delivery_profile=None, log_event_ids=(), input_bindings=None, optimization_level=2, semantics="strict", target="local", setup_notes=(), editable=False) -> PackageArtifact`
- Generated package API `transform(tables, *, parameters=None, references=None, operations=None)` returns the final DataFrame for a single output and the named final results for multiple workflow sinks.
- CLI: `alteryx2python readable <source> --output <dir_or_py> [--format auto|package|single-file] [--target local|fabric|databricks|portable]`

### 3. Contracts
- **Strict Code vs. Input Decoupling**:
  - Externalize all I/O paths and format options (`[inputs.*]`, `[outputs.*]`), Analytic App `Questions`, `User.*` workflow constants, and folded 1-row `TextInput` parameter cells (`[parameters]`), multi-row `TextInput` lookup tables (`references/<key>.csv` + `[references.*]`), and lifecycle `Events` (`[[events.hooks]]`) into `config.toml` (parsed via Python >=3.11 stdlib `tomllib`; `.json` overrides also supported).
  - Keep static business logic literals (fixed filter strings/thresholds, arithmetic constants, group/sort keys) directly inside Python stage functions.
  - Never bake staged parity snapshot paths (`inputs/1/...`) or single-run Analytic App answers into delivered `.py` files; bind run-specific snapshots via an external `case_config.json`.
- **IR Redundancy Elimination**:
  - Eliminate UI no-ops (`BrowseV2`, `TextBox`, `HtmlBox`), static enabled `ToolContainer` wrappers, identity `Select` nodes, and unreachable dead branches.
  - Fold private 1-row `TextInput + AppendFields` parameter patterns into scalar parameters in general dynamic mode.
  - Algebraically compose consecutive `Select -> Select` chains (unless intermediate narrow cast/truncation would be lost), fuse consecutive single-consumer `Formula` nodes, inline 1-call Standard Macros, deduplicate 2+-call Standard Macros into `macros/<key>.py`, and lower `BatchMacro` / `IterativeMacro` to explicit loop modules in `macros/<key>.py`.
  - Keep distinct filters sequential so a later expression only sees surviving rows. The package can remove an identical deterministic filter on a true-only path and duplicate stable sorts with identical settings.
  - Batch Macro outputs use the declared mode. Validate column layout for AllSame, align by name for AutoByName, and validate widths and align by position for AutoByPosition.
- **Adaptive Self-Contained Package Layout**:
  - Every package contains `__init__.py`, `__main__.py`, `cli.py`, `settings.py`, `pipeline.py`, `runner.py`, `io_utils.py`, `adapters/`, `config.toml`, `audit_utils.py`, `audit.json`, `manifest.json`, `workflow.ir.json`, `canonical.ir.json`, `README.md`, `requirements.txt` and `reports/maintainability.json`.
  - Emit `transforms.py`, `normalization.py`, `relationships.py`, `reporting.py` and `connections.py` only when their functions are used. Include `bindings.py`, `helpers.py`, `macros/` and `references/` on demand. Retain the transitive dependencies of generated calls. Reuse compatible helper definitions across computation and I/O modules.
  - `local` includes filesystem support. `fabric` and `databricks` add the selected platform. `portable` includes both. A batch requested with `--platform` defaults to the matching target. A resume must match the template version, optimization levels, semantics, delivery profile and target of its checkpoint.
  - `runner.py` binds file readers, reference tables, workflow sinks, and external operations. `transform` accepts tables and operations from the caller and holds intermediate frames in local variables. The CLI can record structured execution diagnostics through `audit_utils.py`.
- **Deterministic Operator Semantics**:
  - Emit clean, vectorized idiomatic Pandas (`df.assign`, `np.where`, `.loc`, `merge`, `groupby().agg()`) without `alteryx_schema` / `declare_field` noise by default.
  - Lower declared widths and fixed-decimal types from the workflow definition. Phase 1 records and output comparisons are verification inputs. Compile the same Python for every run of a supported workflow definition.
- **Record-Field Precedence Gotcha**:
  - Bare `[field_name]` AST references ALWAYS resolve to DataFrame columns `df["field_name"]`, even when an Analytic App Question shares the same name (e.g., `[region]` column vs. `region` DropDown Question). Only `ParameterExpression(name)` or explicit `[Question.*]` / `[User.*]` / `[Engine.*]` namespaces resolve to parameters.

### 4. Validation & Error Matrix
- Unknown/unavailable tool or unimplemented configuration -> `UnsupportedLowering`
- Project import (`alteryx2python*`, `alteryx_runtime*`) or interpreter (`run_workflow_graph`, `evaluate_expression`) in generated `.py` -> `UnsupportedLowering`
- Input/output file parameter changing configured file suffix -> `ValueError` at CLI/config load
- Parameter outside numeric bounds / invalid choice / malformed ISO date -> `ValueError` in `validate_parameters`
- Command outside `allowed_commands` -> `PermissionError`
- Overwriting non-empty destination directory -> `FileExistsError`

### 5. Good / Base / Bad Cases
- **Good**: 7-question Analytic App compiles once into a ~41-line `pipeline.py` + `config.toml`; `defaults`, `alternate`, and `empty` runs produce identical `pipeline.py` SHA-256 and match Phase 1 solely by swapping `--config <case>.json`.
- **Base**: Workflow with narrow `V_WString(3)` truncating `"ABCDEF" -> "ABC"` triggers Tier 1a Option A refinement, adding `.str.slice(0, 3)` while keeping vectorized Pandas.
- **Bad**: Compiling from staged XML with `parameter_mode="specialized"` so `'inputs/1/trades.csv'` and `'APAC'` are hardcoded inside `pipeline.py`.

### 6. Tests Required
- `tests/test_generator/test_business_layout.py` covers renumbering, source links, shared functions, wide tables, binding collisions, document extraction and isolated execution.
- `tests/test_generator/test_ir_optimizer.py`: Select/Formula/Filter fusion, lossy truncation preservation, 1-row `TextInput + AppendFields` dynamic folding, 1-call macro inlining vs. 2-call deduplication vs. Batch/Iterative loop specs, container guard boundaries.
- `tests/test_generator/test_package_compiler.py`: 7-question single-compile multi-config execution, in-memory final results, static truncation, Dynamic Input bindings, reference tables, workflow logging and email events.
- `tests/test_parity_behavior/test_boundary_delivery.py`: Un-staged compilation during `resume_migration`, `case_config.json` binding, automatic `parameter_perturbation` and `empty_input` boundary differential verification.

### 7. Wrong vs. Correct

#### Wrong
```python
# Hardcoding staged snapshot paths, 1-row parameter DataFrames, and Alteryx schema scaffolding:
path = input_dir / 'inputs/1/trades.csv'
reference_data = pd.DataFrame({'suffix': pd.Series(['Reviewed'])})
declare_field(out, 'label', {'type': 'V_WString', 'size': 100})
```

#### Correct
```python
# Externalizing inputs/parameters to config.toml and keeping pipeline.py as pure native Pandas:
def compute_report_fields(df: pd.DataFrame, *, region: str, suffix: str) -> pd.DataFrame:
    out = df.copy()
    out["label"] = out["trade_id"].astype("string") + " " + suffix
    return out.loc[out["region"].eq(region).fillna(False)].copy()
```

