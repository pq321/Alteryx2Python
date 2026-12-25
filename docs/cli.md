# CLI

The CLI supports workflow inspection, standalone Python compilation, and
comparison with recorded Designer outputs.

Certification commands are JSON-first:

- every command prints a structured JSON report to stdout
- `--log PATH` writes the same JSON report to disk
- successful certification exits `0`
- mismatches exit non-zero
- runtime or unsupported-behavior errors still produce structured JSON with error type, message, and traceback
- failed `run` and `certify` commands include support diagnostics with failed-node context, input traces, likely cause, and suggested fix

## Export Python without Designer

```powershell
.\scripts\presentation.ps1 convert "C:\work\Report.yxwz" --output-dir "$HOME\Downloads"
```

`python -m alteryx2python convert` accepts the same arguments. Omit the workflow
after `demo inspect`. The command exports one optimized package without reading
business inputs or running Designer. Use `--answers FILE`, `--bind-input ID=PATH`
or `--macro-root DIR` for overrides. `--case DIR` explicitly references staged
inputs from a matching case. See the [operations runbook](operations_runbook.md)
for configuration, draft email and runtime credentials.

## Designer migration

```powershell
uv run alteryx2python demo inspect "E:/workflows/reconcile.yxmd"
uv run alteryx2python demo designer
uv run alteryx2python demo compare --verbose --timeout 600
uv run alteryx2python demo deliver --paths-only
```

Each command prints its step number and result. Inspect checks compilation,
propagates field names through supported tools and reports unsupported dynamic
output settings. Designer runs separately.

### Diagnose multiple problems in one run

```powershell
.\scripts\presentation.ps1 inspect "E:/workflows/reconcile.yxwz" --run --answers "E:/workflows/answers.json"
```

Omit `--answers` to use saved defaults. Without `--run`, inspection uses only
workflow metadata. With it, the diagnostic executor reads real inputs, captures
file outputs in a temporary directory and skips external actions such as
commands, downloads and email. Independent branches continue after a tool
failure. An explicit workflow stop can still end execution. See
`blocker-details.md` for all findings by category and `audit.json` for the
execution record. The equivalent direct command is `inspect --summary --run`.

After a target failure or output mismatch, `demo compare` automatically runs
an isolated diagnostic pass on the staged case with its answers, clock and
semantics. It has its own `--timeout` budget. Read `comparison-summary.md`
and `branch-diagnostics.json` in the comparison directory. The original
package result and files remain the sole basis for acceptance.

- Runtime findings describe observed errors in the diagnostic executor, which
  can differ from optimized Python. Failed Select and Formula tools get
  independent assignment checks. Counts can overlap with node failures.
- Potential findings use column definitions. For blocked paths, verified
  Designer probe schemas take priority over saved metadata and inferred
  projections. Empty frames enable further field checks only. Dynamic columns
  without evidence are listed as unresolved.
- Repeated Join Multiple keys and differing non-key values within Unique
  groups are order risks. Group counts describe candidate groups, not the
  number of differences from Designer. Matching output column names on the
  same path help prioritize investigation. Confirm row order with native
  intermediate records before changing retention logic.
- Join Multiple skips selected output fields missing from current inputs
  and reports them as `stale_selection` warnings. Their old renames have no
  effect on live names. Missing join keys and duplicate active business
  renames still require attention. Field names allow a unique case-insensitive
  match. Text values in join keys are case-sensitive. Nulls match nulls
  and remain distinct from empty strings.
- With `CartesianMode=Error`, a single key producing more than 16 combinations
  from two or more repeated inputs fails before allocating the product.
  `Warn` keeps those rows with a warning and `Allow` permits the product.
  A one-to-many group can exceed 16 rows.

### Trace row order and Unique selections

After inspection, run the following commands to preserve the previous case
and capture a new one using the saved answers.

```powershell
.\scripts\presentation.ps1 designer --trace-order --timeout 900
.\scripts\presentation.ps1 compare --verbose --timeout 900
```

Designer writes local YXDB files for each active keyed Unique input and
Unique output, plus the inputs and outputs of upstream Join Multiple tools.
These files contain business data. Keep them in the case directory. Extra
outputs can affect AMP scheduling, so check the final result against the
original run as well.

Read `compare/order-trace.json` for counts and field names without row
values. Checkpoints compare Designer with the isolated Python audit.
`order_only` means the same records, including duplicate counts, appeared
in a different order. `rows_differ` means the records themselves differ.
An unavailable checkpoint cannot support an order diagnosis.

For field-based Join Multiple, Classic and AMP with `SortedGrouping=True`
order groups by the join keys before field selection. Ties retain input
order. AMP with grouping disabled can produce a repeatable sequence of
groups that differs from pandas. Python does not reproduce that sequence
in general. Changing the setting can change which records Unique retains.

For an order-only difference with visible join keys, `key_sequence_differs`
compares the order in which groups first appear. The count in
`within_group_order_differences` covers groups whose internal row order
differs. The trace excludes rows with null visible keys because an outer
join can omit the key from the projected side. It reports the excluded count.

For each Unique, `different_retained_groups_by_field` counts differences
on common keys. Its subset `same_candidates_different_first_by_field`
counts groups with the same candidate values and multiplicities for that
field where each side kept its own first value and those values differed.
`designer_vs_first_captured_by_field` counts cases where the Designer
output differs from the first captured candidate. Check unmatched groups
separately. Only the final package comparison determines acceptance.

### Designer case handling

`PREPARED` means the workflow has only been staged. A failed App or missing
outputs return a nonzero exit code. A failed refresh keeps the earlier case
and profile together, saves the current error in `last-designer-failure.json`
and stops automatic comparison and delivery until another preparation succeeds.

Use `--verbose` (`-v`) for detailed checks, progress or replay commands. Pass
`--timeout SECONDS` (default `600`) to `demo compare` for large workbooks.
For `.xlsx` and `.xlsm` files, integrity verification checks logical worksheet
cell contents (and VBA bytes for `.xlsm`) whenever container bytes change, so
corporate sensitivity labels (such as Microsoft Purview / AIP metadata) do not
trigger false failures.

Inspection writes under the local Downloads folder by default. Pass
`demo inspect --output-dir <path>` to place the inspection and its case
under another folder, including a share. Use `demo designer --prepare-only`
to stage the inputs and generate a candidate package before opening Designer.

The default case saves the original workflow IR and stages the input files.
The Designer run captures final outputs. Compare runs the optimized `-O2`
package against those artifacts. The default verification case excludes Email
tools and workflow email events from both runs. For XLSX Output Data in MultiFile
Path mode, the Designer copy writes to `native/xlsx-<ToolID>/`. Capture keeps
the filename, worksheet and KeepField behavior. Comparison pairs actual files
by tool and filename. For a dynamic destination or `SuppressBlankFile`, an
independent Designer row count of zero and a Python zero-row skip can confirm
that no file was expected. A missing file alone cannot confirm this. A partial
run can still be compared for diagnosis. Use distinct filenames across
independent outputs. Legacy and probe modes do
not support this adapter.

Only an exact match produces an OK verification verdict. A coarse match
returns a nonzero comparison result. Deliver can still display a review
summary for a coarse match. See `delivery-summary.md` for package paths,
case configurations, output pairs and replay commands. Generated `config.yaml` uses JSON-compatible
YAML and supplies package defaults. Pass `--config <file.toml>` or
`--config <file.json>` to override them.

Use [compare-browse](contracts/browse_everywhere.md) for selected output
anchors. It uses the `-O0` trace, with targeted YXDB when cache evidence is
incomplete. Use `demo designer --legacy` for the historical Phase 1 comparison
or `demo designer --probes` for historical comparison with intermediate probes.
Existing cases keep their recorded verification mode. `demo compare --target`
can read the frozen IR from an older case and replay its final sinks.

Direct acceptance covers successful, attested final file outputs. Run Command,
email and workflow event artifacts require separate verification. Dynamic Input
preflight traces supported upstream workflow nodes to stage the discovered
files. Analytic Apps with Dynamic Input still require the historical path
for supported configurations.

The prepared Designer copy and both target runs share a recorded clock for
ordinary Formula fields. Clock-dependent tools and Macro internals outside
that binding require their own native evidence.

## Portfolio scanning

To rank observed configuration combinations, use
`python -m alteryx2python discover-configs "D:\Workflows" --output-dir "D:\Reports\configs-01"`.
By default this reads saved XML without following embedded file or macro paths.
Use `--with-audit` for static compilation, `--include-zip` for ordinary ZIP
files, and `--resume` with the original output directory after an interruption.
Watch `progress.json` and keep the `internal` directory and optional
`--cache-dir` local. See the
[Operations Runbook](operations_runbook.md#55-discover-the-configuration-combinations-used-by-your-workflows)
for aggregate review and offline evidence matching.

```powershell
uv run --offline alteryx2python scan-portfolio "E:/Company/Exports" --jobs 4 --output-dir "E:/Migration/portfolio-01"
```

The scan visits `.yxmd`, `.yxwz` and `.yxzp` recursively, including nested
packages. It extracts workflow and Macro definitions to temporary directories.
The audit compiles the default configuration in memory without executing the
workflow, reading table data, opening Designer or connecting to databases.
Use repeatable `--macro-root` options to resolve shared Macro definitions.
For an unavailable absolute Macro reference, place its actual definition in an
explicit macro root using the saved filename. Multiple matching definitions
require a unique match. SharePoint output requires a separate connector.
For BIFF97 (`FileFormat="8"`), Python migration uses the corresponding `.xlsx`
file and preserves the worksheet selector. Place a converted input workbook
at that path before execution.
Each Render node selects its format from its configured format or file extension.
A temporary report can use its saved temporary format. For configurations with
no explicit format, the legacy profiles `html-draft-v1` and `html-smtp-v1`
default to HTML, while `xlsx-table-v1` defaults to XLSX. Email tools and workflow
events default to local `.eml` drafts, including when Render uses XLSX.
Set `mode = "smtp"` for individual entries in the generated `config.toml`
or use `html-smtp-v1` for live delivery. The scan never sends email or
writes workflow outputs. Unsupported Email options are reported separately.
Email events keep their saved trigger conditions. In the generated email,
`%NumErrors%` counts Python runtime errors recorded for that run and
`%OutputLog%` includes its captured errors and warnings. Conversion errors
are reported during export, before an executable email event can run.
Resume with the same profile (or omit it again). Use `--rescan` for older
checkpoints without compatibility metadata.

The inventory reports independent configuration errors even when package
generation stops early. For example, it can report an incompatible Excel
extension, unsupported SQL and an invalid AppendMap on the same output.
`blocker-summary.md` lists checks that require execution separately.
`local-details.json` identifies their tools and includes saved and effective
file paths. Row-derived Blob paths include the driving field. The actual
wildcard matches and file contents are established during execution.

Use `--resume` with the same inputs, scan version, options and output directory
to continue from completed analyses. Use `--rescan` after updating the scanner
or changing analysis options. It archives the preceding reports and checkpoint
under `previous-scans/` inside the same output directory and analyzes every
selected source again. Pass the original source directory to keep discovering
the remaining packages. Both modes can use the same `--cache-dir`.
Checkpoints verify source content, discovery roots and macro lookups before
reusing analysis. Extraction entries verify the source and cached definitions.
An older extraction index without content fingerprints is refreshed on first
use. The console and `progress.json` show reused, scanned and pending source
counts.

| Wave | Meaning |
| --- | --- |
| 1 | Pilot candidate. The target package compiles, has a final file output and carries no active static finding. Verify with Designer before batch acceptance. |
| 2 | No implementation blocker was found. Configuration, environment, delivery, or deferred compiler checks need review. |
| 3 | An implementation blocker was found or a workflow could not be scanned. |

`local-details.json` identifies individual workflows and includes diagnostic
details. Saved XML password values are redacted in diagnostics; keep local
reports inside the company environment.
`shareable-summary.json` and successful scan stdout contain aggregate counts,
known tool names and fixed diagnostic categories. Unknown tool and Macro names
are grouped together. The unlock curve estimates how many additional
workflows would become pilot candidates after every reported finding on
each workflow is addressed. Archive and parse failures are outside the
projection.

The command returns `0` for a completed scan, including portfolios with
migration blockers, and `1` for an incomplete scan. A separate scan error
count distinguishes unreadable sources from workflows that were audited.

## Batch direct conversion (no Designer required)

```powershell
uv run --offline alteryx2python batch-convert "E:/Company/Workflows" --output-dir "E:/Migration/out-01" --semantics strict --optimization-level 2 --verbose
```

`batch-convert` recursively converts `.yxmd`, `.yxwz`, `.yxzp`, and `.zip`
sources directly into standalone Python packages without opening Designer.
Macros (`.yxmc`) found in the input folder, nested archives, or repeatable
`--macro-root` directories are indexed automatically and embedded inside each
calling workflow's own generated package rather than emitted as separate
top-level projects.

- `--optimization-level {0,2,both}` (`-O`): emit `-O2` (default), `-O0`, or both.
- `--semantics {strict,modern}`: `strict` (default) preserves Alteryx field
  truncation and legacy integer bounds; `modern` preserves full Unicode text and
  integer precision while emitting runtime warnings when legacy limits are
  exceeded (keeping leading zeros, `FixedDecimal`, `Null`, and case rules intact).
- `--delivery-profile {html-draft-v1,html-smtp-v1,xlsx-table-v1}`: optional
  profile for Render/Email workflows.
- Outputs `packages/`, `batch-report.json`, and `batch-report.md` with explicit
  `native_equivalence: "unverified"` status until validated against Designer.

The same `--optimization-level`, `--semantics`, and `--verbose` flags are also
available on `readable` for single-workflow package compilation.

## Commands

Inspect a workflow:

```powershell
uv run alteryx2python inspect "D:/Alteryx/Samples/en/04 Basic/01 Combine 2 Spreadsheets Containing Customer Data.yxmd" --log E:/tmp/inspect.json
```

Emit a topology-preserving compact workflow JSON:

```powershell
uv run alteryx2python compact "D:/Alteryx/Samples/en/04 Basic/01 Combine 2 Spreadsheets Containing Customer Data.yxmd" --log E:/tmp/compact.json
```

The same compact view is available through:

```powershell
uv run alteryx2python inspect "D:/Alteryx/Samples/en/04 Basic/01 Combine 2 Spreadsheets Containing Customer Data.yxmd" --compact
```

Emit a change-request support surface map:

```powershell
uv run alteryx2python support-map "D:/Alteryx/Samples/en/04 Basic/01 Combine 2 Spreadsheets Containing Customer Data.yxmd" --log E:/tmp/support-map.json
```

`support-map` statically identifies nodes that support engineers commonly edit during automation maintenance: input files, output/attachment files, report body fragments, report tables, report layout/render nodes, and subject/recipient candidates when present. The same map is also included in `compact` output so graph analysis and change-request analysis stay together.

Generate a Python script for one workflow:

```powershell
uv run alteryx2python generate "D:/Alteryx/Samples/en/02 Learn_one_tool_at_a_time/02 Preparation/Formula.yxmd" --output "E:/tmp/generated/Formula.py" --log "E:/tmp/generated/Formula.json"
```

Generate Python scripts for a sample workflow directory:

```powershell
uv run alteryx2python generate-samples "D:/Alteryx/Samples/en" --output-dir "reports/generated_workflows/all_samples" --log "reports/generated_workflows/all_samples_manifest.json"
```

`generate-samples` preserves the source directory layout under `--output-dir`, writes one `.py` file per `.yxmd`/`.yxwz`, and reports unsupported nodes per workflow so the remaining tool backlog stays visible.

Run a target node:

```powershell
uv run alteryx2python run "D:/Alteryx/Samples/en/04 Basic/01 Combine 2 Spreadsheets Containing Customer Data.yxmd" --target-node 23 --override-output 23=E:/tmp/Excel.CustomerProfileOutput.csv --log E:/tmp/run.json
```

Compare files:

```powershell
uv run alteryx2python compare --actual E:/tmp/Excel.CustomerProfileOutput.csv --expected tests/fixtures/real_workflows/combine_customer_profile_expected.csv --mode bytes --log E:/tmp/compare.json
```

Certify a workflow target:

```powershell
uv run alteryx2python certify "D:/Alteryx/Samples/en/04 Basic/01 Combine 2 Spreadsheets Containing Customer Data.yxmd" --target-node 23 --override-output 23=E:/tmp/Excel.CustomerProfileOutput.csv --expect tests/fixtures/real_workflows/combine_customer_profile_expected.csv --compare bytes --log E:/tmp/certify.json
```

Expected certified status:

```json
{
  "status": "certified",
  "execution_order": ["1", "2", "7", "3", "4", "6", "23"],
  "certification_issues": [],
  "contract_evidence": {
    "7": {
      "passed": true
    }
  },
  "compare": {
    "mode": "bytes",
    "matches": true,
    "first_difference": null
  }
}
```

## Contract Evidence In Reports

Successful `run` and `certify` reports include:

- `contract_evidence`: compact per-node assertion evidence keyed by node ID
- `runtime_result`: full runtime result export, including per-node outputs and nested `contract_evidence`
- `trace`: execution trace and context warnings/errors

Use `contract_evidence` to find the first node whose schema, output anchor, or row-count assertion failed. Use `runtime_result` when a downstream tool needs the full node-level output summary for debugging.

## Support Diagnostics In Error Reports

The pipeline is also a support runtime for bug fixes and change requests. Failed `run` and `certify` commands include `diagnostics` so support engineers do not have to inspect a raw Python traceback or reopen Alteryx Designer just to find the failing tool.

Diagnostics include:

- stable error code such as `missing_input_fields`, `missing_input_file`, `missing_input_anchor`, `missing_upstream_output_anchor`, `unsupported_tool`, or `node_execution_failed`
- failed workflow and node identity
- tool type, supported status, anchors, and compact config summary
- incoming/outgoing graph context
- shallow macro provenance for `.yxmc` / `.yxwz` backed nodes
- input row counts, columns, dtypes, and null counts
- missing fields and fuzzy field suggestions for schema drift
- likely cause and suggested fix

See [support_diagnostics.md](support_diagnostics.md) for the support contract and examples.

## Compact Workflow JSON

The `compact` command is the AI-facing view of an Alteryx workflow. It preserves the logical topology while stripping raw XML and GUI shell data.

It keeps:

- workflow identity, node count, and edge count
- every node ID and tool type
- every input and output anchor
- every edge as `from_node:from_anchor -> to_node:to_anchor`
- graph roots, leaves, and topological order
- per-node incoming and outgoing links
- compact tool config summaries
- compact schema field names/types when available
- unsupported status, warnings, and external dependencies
- `support_map` for change-request surfaces such as input/output files, report body/table/layout/render nodes, attachments, and subject/recipient candidates

It removes:

- raw XML payloads
- GUI coordinates and canvas layout
- annotation/UI shell metadata
- verbose `MetaInfo` source paths
- large embedded row payloads where a row count is enough for workflow reasoning

Use compact JSON when asking an AI agent to analyze workflow structure, migration order, unsupported tools, or node-level conversion plans. Use the full parser/runtime reports when debugging exact XML parsing or execution behavior.

## Output Overrides

Use `--override-output NODE_ID=PATH` to redirect an Alteryx output node to a controlled test path. This is the recommended pattern for repeatable tests because many official samples write to `%temp%`.

## Compare Modes

- `bytes`: byte-for-byte file comparison. Use this for strict replication.
- `csv`: parses both files with pandas and compares shape, schema, and values. Use this when byte output is expected to differ but tabular payload should match.

## Unsupported Behavior Logs

Unsupported tools or incomplete behavior are reported as structured errors. Example:

```powershell
uv run alteryx2python run "D:/Alteryx/Samples/en/04 Basic/01 Normalize_a_string_field.yxmd" --target-node 97 --log E:/tmp/unsupported.json
```

The JSON report includes:

- `status: "error"`
- `error.type`, such as `NotImplementedError`
- `error.message`, such as `Unsupported workflow tool: RegEx (node 97)`
- `error.traceback`

These logs are intended to become the backlog for the next tool implementation pass.
