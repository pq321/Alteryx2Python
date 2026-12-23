# Alteryx2Python Operations Runbook

This runbook is a practical, command-by-command operational guide for converting, auditing, verifying, running, and deploying Alteryx workflows (`.yxmd`), Analytic Apps (`.yxwz`), and packaged archives (`.yxzp` / `.zip`) with `alteryx2python`.

---

## Table of Contents

1. [Quick Decision Matrix — Which Command Do I Need?](#1-quick-decision-matrix--which-command-do-i-need)
2. [Environment Setup & Git Operations](#2-environment-setup--git-operations)
3. [Scenario 1: Convert a Single Workflow Directly to Python (No Inputs, Skip Designer Comparison)](#3-scenario-1-convert-a-single-workflow-directly-to-python-no-inputs-skip-designer-comparison)
4. [Scenario 2: Batch Convert Multiple Workflows, Folders, or YXZP Archives](#4-scenario-2-batch-convert-multiple-workflows-folders-or-yxzp-archives)
5. [Scenario 3: Portfolio Discovery & Readiness Analysis (`scan-portfolio`)](#5-scenario-3-portfolio-discovery--readiness-analysis-scan-portfolio)
   - [Find common configurations and review evidence (`discover-configs`)](#55-discover-the-configuration-combinations-used-by-your-workflows)
6. [Scenario 4: Full 4-Step End-to-End Designer Parity Verification (`demo`)](#6-scenario-4-full-4-step-end-to-end-designer-parity-verification-demo)
7. [Scenario 5: Running a Generated Standalone Python Package (No Alteryx, No Repo Required)](#7-scenario-5-running-a-generated-standalone-python-package-no-alteryx-no-repo-required)
8. [Scenario 6: Onboarding & Deploying to Microsoft Fabric (Step-by-Step)](#8-scenario-6-onboarding--deploying-to-microsoft-fabric-step-by-step)
9. [Scenario 7: Onboarding to Databricks (Optional)](#9-scenario-7-onboarding-to-databricks-optional)
10. [Troubleshooting & FAQ](#10-troubleshooting--faq)

---

## 1. Quick Decision Matrix — Which Command Do I Need?

| Goal | Requires Alteryx Designer? | Requires Sample Input Files? | Primary Command |
| --- | :---: | :---: | --- |
| **Convert 1 workflow directly to standalone Python** (skip comparison) | No | No | `.\scripts\presentation.ps1 convert <workflow>` |
| **Batch convert a folder / multiple files / `.yxzp` archives** | No | No | `python -m alteryx2python batch-convert <sources...> --output-dir <dir>` |
| **Analyze & triage a portfolio of workflows** (Wave 1/2/3 + gap ranking) | No | No | `python -m alteryx2python scan-portfolio <sources...> --output-dir <dir>` |
| **Find common tool configurations and missing evidence** | No | No | `python -m alteryx2python discover-configs <sources...> --output-dir <new-dir>` |
| **Preflight-inspect a single workflow** (tools, questions, dependencies) | No | No | `python -m alteryx2python inspect --summary <workflow>` |
| **Full 4-step Designer parity verification & delivery pack** | Yes | Yes | `.\scripts\presentation.ps1 inspect` → `designer` → `compare` → `deliver` |
| **Run a generated Python package in production / locally** | No | Yes | `python -I -X utf8 '<package_dir>' ...` (or `'<package_dir>\cli.py'`) |
| **Package for Microsoft Fabric (or Databricks)** | No | No | `python -m alteryx2python onboard <package_or_dir> --platform fabric --output-dir <dir>` |

> **Verification boundary**: Direct conversion (`convert` / `readable` / `batch-convert`) produces runnable standalone Python packages marked `native_equivalence: "unverified"`. Use the 4-step `demo` workflow (Scenario 4) whenever you need attested Designer-vs-Python parity evidence.

---

## 2. Environment Setup & Git Operations

All commands below assume Windows PowerShell opened at the repository root (for example, `C:\Users\<user>\OneDrive - UBS\Automation_Project\Alteryx2Python-git`).

### 2.1 Activate Python Environment

If you use the repository virtual environment:

```powershell
.\.venv\Scripts\Activate.ps1
```

If you use a Conda environment (e.g., `alteryx-migration-python`):

```powershell
conda activate alteryx-migration-python
```

Verify the active interpreter and CLI:

```powershell
python --version
python -m alteryx2python --help
```

> **Note for `scripts/presentation.ps1`**: The helper script uses `$env:ALTERYX2PYTHON_PYTHON` if set, otherwise `.\.venv\Scripts\python.exe` if present, otherwise `python` from `PATH`. To force a specific Python binary:
> ```powershell
> $env:ALTERYX2PYTHON_PYTHON = (Get-Command python).Source
> ```

### 2.2 Daily Git Commands

Check current branch, commit hash, and local modifications:

```powershell
git branch --show-current
git rev-parse --short HEAD
git status -s
git log -n 5 --oneline
```

Fetch and fast-forward pull the latest changes from `origin/main`:

```powershell
git fetch origin
git pull --ff-only origin main
git rev-parse --short HEAD
```

If you have temporary local edits that block `git pull --ff-only`:

```powershell
git stash push -m "local-wip"
git pull --ff-only origin main
git stash pop
```

If `git switch main` reports `fatal: 'main' is already used by worktree '...'`:
- Another Git worktree has `main` checked out. You can still pull directly on your current branch if it tracks `main`, or inspect and prune stale worktrees:

```powershell
git worktree list
# Pull directly when already on main:
git pull --ff-only origin main
# Or inspect commits on origin/main without switching branches:
git fetch origin
git checkout --detach origin/main
```

### 2.3 Run Targeted Tests (Optional Sanity Check)

Always pass `--no-cov` when running targeted test files (the repository default enables an 80% global coverage threshold meant only for full CI runs):

```powershell
python -m pytest --no-cov tests/test_presentation_naming.py -q
python -m pytest --no-cov tests/test_parity_behavior/test_target_delivery.py -q
```

---

## 3. Scenario 1: Convert a Single Workflow Directly to Python (No Inputs, Skip Designer Comparison)

### 3.1 Recommended one-command export

```powershell
.\scripts\presentation.ps1 convert "C:\path\to\MyWorkflow.yxwz"
```

This produces one optimized Python package with local filesystem support under `Downloads\Alteryx2Python\packages\<workflow>`. Use `--output-dir "$HOME\Downloads"` to choose a different parent. Repeated exports get a timestamped folder and preserve your edits. The equivalent Python command is `python -m alteryx2python convert <workflow>`.

Use `--target fabric` or `--target databricks` to include a deployment adapter. Use `--target portable` to include both. Each target also supports local files. If `batch-convert` receives `--platform`, it includes that adapter automatically.

Regenerate workflows into a fresh output folder after a template change. Read the new `config.toml` before applying overrides. Inputs, outputs, reference tables, parameters and macro calls use descriptive keys. Repeated names get a short suffix. Source tool numbers are available in `manifest.json` and in audit records. Use `-O0` with `readable` or `batch-convert` for per-tool tracing.

**Already ran inspect?** Run `.\scripts\presentation.ps1 convert` to export the latest inspected workflow directly. This skips Designer, input staging and comparison. `[CONVERT] SUCCESS` means the package was written. It makes no claim about business data or Designer equivalence. For verification, follow Scenario 4.

- Conversion uses the saved workflow settings and can reuse non-secret App answers from a matching inspection profile. Supply overrides with `--answers answers.json`, `--bind-input "762=C:\data\config.xlsx"` or `--macro-root C:\shared_macros`. Required macro definitions must be available to compile.
- To reference staged Input Data files from an earlier preparation, pass `--case "C:\path\to\case"`. Conversion checks the source and snapshot hashes. Keep the case in place or change the paths before running the package. Cached field metadata alone cannot supply data rows.
- Open `README.md` and `config.toml` in the printed package folder. Check `[inputs]`, `[parameters]` and the environment variable names under `[parameter_env]`. Relative input paths resolve beside the config file. Supply inaccessible network files and credentials before running the affected steps. `--verbose` lists the settings to review. `reports/conversion.json` records the export.
- Email tools and workflow email events default to local `.eml` drafts. To enable sending, set `mode = "smtp"` only on the desired `[outputs.<email_key>]` or `[[events.hooks]]` entry. Check the server, port, encryption and address fields. Set `SMTP_USERNAME` and `SMTP_PASSWORD` in the runtime environment if authentication is enabled. No rebuild is needed. Review embedded code and external commands separately before running.
- In the package folder run `python -m pip install -r requirements.txt`, provision any application-specific imports and run `python cli.py`.

For developer options such as single-file output or tracing individual nodes use `readable`.

```powershell
python -m alteryx2python readable "C:\path\to\MyWorkflow.yxmd" `
  --output "C:\path\to\output\MyWorkflow_pkg" --format package
```

`readable` writes to a new or empty directory. If you provide a populated parent folder such as Downloads, it creates a fresh workflow subfolder. An existing package with `manifest.json` is protected against overwrite.

`convert` and `readable` default to one optimized package with modern field handling. The console counts output steps. A dynamic step can write zero or many files. Use `readable --json` for a machine-readable result.

- **SUCCESS** means the package was written. Check paths, answers and credentials in the generated configuration before running.
- **NEEDS EDIT** means the package was written with unfinished transformations. Complete the named functions in `manual_steps.py` using the input and output order in each function and the original settings in `workflow.ir.json`. An unfinished function raises an error when called. Export returns 0 for both written states. Automation can inspect `status` and `manual_steps`.
- **FAILED** means generation could not complete. Missing required macros, unsupported sources or destinations and invalid workflows may still require changes before export.

Modern handling keeps Unicode and long text, widens overflowing integers and uses Python-style numeric conversions. For example, a float of 12.7 cast to an integer becomes 12. Explicit operations such as `Left` still apply. Use `--semantics strict` on `convert`, `readable`, `batch-convert` or `compare` when investigating legacy rounding or field widths. Strict, trace and single-file exports require fully translatable operations.

### 3.2 Common Options for Direct Single-Workflow Conversion

| Option | Values | When to Use |
| --- | --- | --- |
| `--format` | `auto` (default), `package`, `single-file` | Use `package` for separate calculation modules and configuration. The `single-file` form takes a Python file path. |
| `--target` | `local` (default), `fabric`, `databricks`, `portable` | Select the adapters included in a package. |
| `--optimization-level`, `-O` | `2` (default), `0` | `2` = optimized delivery package (fused stages, cleaner code). `0` = unoptimized node-traceable debug package preserving every tool boundary. |
| `--semantics` | `modern` (default), `strict` | Keep full text by default. Strict mode applies legacy width and encoding rules. |
| `--delivery-profile` | `xlsx-table-v1`, `html-draft-v1`, `html-smtp-v1` | Optional for Email. Drafts are the default. Select `html-smtp-v1` for live SMTP. A Render tool with no saved format may need an explicit format profile. |
| `--log-event ID` | Repeatable (e.g. `--log-event 0`) | Migrates an Alteryx After Run command event (e.g. `AlteryxLogTest.bat`) to structured local JSONL logging instead of shell execution. |
| `--answers FILE.json` | JSON file | Optionally supply default Analytic App answers (`.yxwz`) at compile time. |
| `--constants FILE.json` | JSON file | Optionally override workflow User/Engine constants. |
| `--bind-input NODE_ID=PATH` | Repeatable | Override a specific `DbFileInput` tool's configured path at compile time. |

### 3.3 Examples for Special Workflow Types

**Workflow with `PortfolioComposerRender` (Excel report output) + After Run logging event `0`:**

```powershell
python -m alteryx2python readable "C:\path\to\Topday_vs_ISTAR_Rec-PROD.yxwz" `
  --output "C:\path\to\output\Topday_vs_ISTAR_pkg" `
  --format package `
  --optimization-level 2 `
  --delivery-profile xlsx-table-v1 `
  --log-event 0 `
  -v
```

**Single-workflow conversion using `batch-convert` (useful if the workflow calls local `.yxmc` macros in another folder or if you want Fabric onboarding in one command):**

```powershell
python -m alteryx2python batch-convert "C:\path\to\MyWorkflow.yxmd" `
  --output-dir "C:\path\to\output\MyWorkflow_batch" `
  --macro-root "C:\path\to\shared_macros" `
  --platform fabric `
  -v
```

**Inspect an Analytic App's questions before converting or running:**

```powershell
python -m alteryx2python questions "C:\path\to\MyApp.yxwz"
```

### 3.4 Reading the generated package

Start with `README.md`. It links the scheduled calls in `pipeline.py` to their implementation and shows table dependencies. Smaller workflows may put all calculations in one module.

| Task | Where to look |
| --- | --- |
| Change paths, answers or destinations | `config.toml` |
| Follow a computation | `pipeline.py` and the referenced functions in `transforms.py`, `normalization.py`, `relationships.py` or `reporting.py` |
| Review custom Python or external requests | `connections.py`, the relevant macro in `macros/` and operation settings |
| Inspect embedded lookup data | `references/` |
| Check supported dependencies | `requirements.txt` and the conditional imports in `README.md` |
| Inspect file handling | `runner.py`, `io_utils.py` and `adapters/` |
| Find a tool or a removed step | `manifest.json`, `audit.json`, `workflow.ir.json` and `canonical.ir.json` |
| Check size, reused functions and largest helpers | `reports/maintainability.json` |

Use `from my_package import transform, run_pipeline` for a package named `my_package`. Pass in-memory dataframes keyed by the new input and reference names to `transform`. It returns a single frame for one result or a mapping for multiple results. For configured file I/O, use `from my_package.io_utils import load_config` and call `run_pipeline(load_config())`.

Keep the generated directory together when moving it. `config.toml` is the package settings file. Onboarding creates separate platform settings. Direct `convert` also writes `reports/conversion.json`.

## 4. Scenario 2: Batch Convert Multiple Workflows, Folders, or YXZP Archives

Use `batch-convert` to convert an entire directory tree, multiple selected files, or `.yxzp`/`.zip` Alteryx packages directly into standalone Python packages **in parallel, without Alteryx Designer and without input data**.

Use a fresh output directory for the first run. To resume an interruption, repeat the same command with `--resume`. The compiler checks the package template, target, optimization levels, semantics and delivery profile before reusing completed sources.

### 4.1 Basic Batch Conversion

```powershell
python -m alteryx2python batch-convert "C:\path\to\workflows_folder" `
  --output-dir "C:\path\to\batch_output" `
  -v
```

### 4.2 Full-Featured Batch Conversion (Macros + Parallel Workers + Platform Onboarding)

```powershell
python -m alteryx2python batch-convert `
  "C:\path\to\folder_a" `
  "C:\path\to\package_b.yxzp" `
  "C:\path\to\single_c.yxwz" `
  --output-dir "C:\path\to\batch_output_20261203" `
  --macro-root "C:\path\to\shared_macros" `
  --optimization-level 2 `
  --jobs 4 `
  --platform fabric `
  -v
```

### 4.3 Key `batch-convert` Options

| Option | Default | Description |
| --- | --- | --- |
| `sources...` | *(required)* | One or more workflow files (`.yxmd`, `.yxwz`), archives (`.yxzp`, `.zip`), or folders (recursively scanned). |
| `--output-dir PATH` | *(required)* | Fresh output directory (must be empty or non-existent). |
| `--cache-dir PATH` | *(none)* | Reuse archive definitions and standalone UNC workflows from a persistent local cache shared with `scan-portfolio`. |
| `--optimization-level`, `-O` | `2` | `0`, `2`, or `both` (emits `o0/` and `o2/` subfolders per workflow). |
| `--semantics` | `modern` | Preserve full text or select `strict` for legacy field handling. |
| `--delivery-profile` | *(none)* | `xlsx-table-v1`, `html-draft-v1`, or `html-smtp-v1` (applies to workflows using Render/Email). |
| `--macro-root PATH` | *(auto-discovered)* | Repeatable extra directory to resolve shared `.yxmc` macros. Local `.yxmc` files are never emitted as top-level targets—they are automatically embedded into the calling workflow's Python package. |
| `--jobs` / `--workers` | `4` | Number of concurrent source conversions. Each archive is extracted and converted in its own local work directory. |
| `--platform` | *(none)* | Optional `fabric` or `databricks`. Automatically runs `onboard` on all converted packages into `<output-dir>\deploy_<platform>\`. |
| `--resume` | off | Continue in the same output directory using the same inputs and conversion options. Skips each recorded source, including blocked sources. |
| `-v`, `--verbose` | off | Prints one progress line per completed source to stderr. |

### 4.4 Output Layout & Reports

Batch reports count `converted`, `needs_edit` and blocked workflows separately. A package marked `needs_edit` includes the functions you need to finish locally. A batch with only successful exports and editable packages reports `completed_with_edits` when at least one edit is required.

`checkpoint.jsonl` records each completed source immediately, including its workflow results and skipped archive assets. `batch-report.md` and `batch-report.json` refresh every 10 completed sources, on Ctrl+C, and at the end. After reconnecting to a share, rerun with `--resume` and the same `--output-dir` to keep completed packages and continue. If the output directory already contains a platform deployment and more sources are converted, the resumed run writes an updated deployment to a numbered directory.

UNC sources are copied sequentially to local temporary storage before reading workflow XML or opening archives. The input tree is walked once to discover workflows and shared macros.

```text
batch_output/
├── batch-report.md          # Human-readable summary table (converted vs blocked, embedded macros, error reasons)
├── batch-report.json        # Machine-readable per-workflow conversion results
├── batch-manifest.json      # Written when --platform is specified (links packages + platform deployment)
├── packages/
│   ├── Workflow_A/          # Standalone Python package (or Workflow_A/o0 + Workflow_A/o2 if -O both)
│   └── Workflow_B/
└── deploy_fabric/           # Written when --platform fabric is specified
    ├── deployment_manifest.json
    ├── ayx_workflow_a/
    └── ayx_workflow_b/
```

---

## 5. Scenario 3: Portfolio Discovery & Readiness Analysis (`scan-portfolio`)

Use `scan-portfolio` **before** migrating a large estate of Alteryx workflows. It performs a static, read-only audit across folders, `.yxmd`, `.yxwz`, `.yxzp`, and `.zip` archives **without executing any workflows, running commands, or touching live data**.

### 5.1 Run a Portfolio Scan

```powershell
python -m alteryx2python scan-portfolio "C:\path\to\alteryx_estate" `
  --output-dir "C:\path\to\portfolio_report_20261203" `
  --jobs 4
```

With multiple input roots and shared macro libraries:

```powershell
python -m alteryx2python scan-portfolio `
  "C:\path\to\desk_a_workflows" `
  "C:\path\to\desk_b_archives" `
  --macro-root "C:\path\to\corporate_macros" `
  --output-dir "C:\path\to\portfolio_report_20261203" `
  --jobs 8
```

Use an empty or new `--output-dir` to start a scan. For an existing report directory, choose a mode:

| Option | When to use it | What happens |
| --- | --- | --- |
| `--resume` | Continue after Ctrl+C or a disconnected share with the same scanner version, inputs and analysis options. | Load completed analyses from `checkpoint.jsonl`, scan the remaining sources and update the report in the same directory. |
| `--rescan` | Recalculate the blocker report after updating the code or changing analysis options. | Archive the previous scan reports and checkpoint under `previous-scans/`, then start a new analysis in the same output directory. Reuse extracted definitions via the same `--cache-dir` or by scanning the existing `extracted` directory. |

The progress total counts source files and packages. An archive can contain multiple workflows. If 120 of 985 sources already have a checkpoint, a resume starts with 120 reused and 865 to scan. `progress.json` records `reused_sources`, `scanned_sources` and `pending_sources`. `--jobs` accepts `1` to `64`. Add `-v` or `--verbose` for one stderr progress line per completed source. The default reports progress every 10 sources.

Add `--cache-dir "C:\AlteryxCache"` to keep extracted archive definitions and standalone UNC workflows on local disk. Sources with the same path, size, and modification time reuse their extracted definitions when the XML size limit permits it. `cache-index.json` and `catalog.csv` map each archive ID to its workflow names and local paths. To scan entirely offline, pass `"C:\AlteryxCache\extracted"` as the source. The cache retains earlier extracts and copies of UNC archives.

Use `--max-xml-mb N` with `scan-portfolio` or `batch-convert` to change the per-definition limit. The default is 128 MiB for standalone and archived XML definitions.

Without `--cache-dir`, UNC workflow files and archives are copied sequentially to local temporary storage before parsing or extraction. `checkpoint.jsonl` is flushed after every source. `blocker-summary.md`, `blocker-details.md`, `pattern-inventory.md`, `pattern-inventory.json`, `summary.json`, and `progress.json` refresh every 10 completed sources by default, on Ctrl+C, and at the end. Both commands print aggregate results to stdout and write workflow-level diagnostics to their local report directories.

### 5.2 Understanding the Generated Portfolio Reports

| File | Audience | What It Contains |
| --- | --- | --- |
| `portfolio-aggregate-summary.md` | Engineering & leadership | Total workflows, scan errors, **Wave 1 / 2 / 3** counts, and the **prioritized unlock curve** (which single gap fix unlocks the most additional workflows). |
| `portfolio-aggregate-summary.json` | Tooling / dashboards | Same aggregate counts, `workflows_by_tool`, `affected_by_gap`, and `unlock_curve`. |
| `shareable-summary.json` | External / cross-team sharing | Same privacy-safe aggregate metrics (zero workflow filenames, paths, or business data). |
| `portfolio-scan.md` | Migration engineers | Per-workflow Markdown table listing source file, archive member, Wave number, and finding codes. |
| `workflows.csv` | Excel / triage trackers | Workflow inventory with archive IDs, workflow names, cache paths, waves, and finding codes. |
| `blocker-summary.md` | Local migration triage | Ranked blocker counts with specific reasons and representative archive and workflow names. |
| `blocker-details.md` | Local diagnostics | Up to three occurrences per blocker bucket with source paths, node IDs, full error messages, and excerpts from the offending XML. This report contains unredacted workflow data. |
| `pattern-inventory.md` / `pattern-inventory.json` | Local engineering triage | Ranked operational patterns across parsed workflows, including compiled and blocked workflows. Each bucket reports distinct workflows, total occurrences including duplicate source copies, and up to three unredacted examples. |
| `portfolio-scan.json` / `local-details.json` | Deep diagnostics | Complete per-workflow JSON including exact tool IDs, finding details, and macro dependency fingerprints. |

Start a fresh report directory to collect patterns for sources checkpointed before the inventory was introduced. You can reuse the extraction cache.

### 5.3 How to Read Waves & Unlock Curves

- **Wave 1**: Ready-to-migrate candidates — compiles cleanly with no active delivery/tool blockers. Start `batch-convert` or `demo` validation here first.
- **Wave 2**: Near-ready workflows with reviewable delivery/contract items (e.g., side-effect delivery like `RunCommand`/`PortfolioComposerRender`, database connection bindings, or unverified configuration paths).
- **Wave 3**: Blocked workflows (unsupported tools, unresolved macros, or compiler blockers). Use the `unlock_curve` table in `portfolio-aggregate-summary.md` to prioritize engineering work by highest workflow unlock ROI.

### 5.4 Single-Workflow Deep Audit (Alternative to Full Portfolio Scan)

For inspecting or auditing just one workflow without starting a `demo` case:

```powershell
# Preflight summary (writes inspect.json + audit.json):
python -m alteryx2python inspect --summary "C:\path\to\MyWorkflow.yxmd" --output-dir "C:\path\to\inspect_out"

# Detailed JSON audit (optional --run executes independent branches locally):
python -m alteryx2python audit "C:\path\to\MyWorkflow.yxmd" --parameter-mode dynamic
```

---

### 5.5 Discover the configuration combinations used by your workflows

Use `discover-configs` to decide which settings need verification first. **The default is XML only** (`--fast` or `--skip-compile`). It reads the saved settings and topology, including unknown plugins, containers and disabled branches. It skips macro resolution, the full parser, auditing and compilation. It never follows UNC paths found in the workflow XML. A network directory supplied as a scan root still requires access to that directory.

**On the company machine**, select the workflow roots. Keep the output on a local disk. Omit `--macro-root` unless you want to scan a separate macro library.

```powershell
$report = Join-Path $env:USERPROFILE ("Downloads\configuration-scan-" + (Get-Date -Format yyyyMMdd-HHmmss))
python -m alteryx2python discover-configs "D:\CompanyWorkflows" --jobs 4 --output-dir $report
$LASTEXITCODE
Get-Content (Join-Path $report "aggregate\coverage-summary.md")
```

The scanner searches recursively for `.yxmd`, `.yxwz`, `.yxmc`, `.yxmcbatch` and `.yxzp` definitions, including nested Alteryx packages. Ordinary ZIP files are skipped by default. Supply a specific ZIP file as a source or use `--include-zip` to search ordinary ZIP files throughout directories and packages. The XML size limit defaults to 128 MiB per definition and can be adjusted with `--max-xml-mb`.

**Monitor and resume.** The console and `progress.json` show the stage, elapsed time and completed sources. A package counts as one source and can contain many definitions. A heartbeat continues during slow directory listings and reads. Check `seconds_since_completion` to distinguish recent completions from heartbeat updates. Use `--verbose` to print source paths locally. Keep these logs private.

```powershell
# In another shell, use the actual report path.
Get-Content "D:\Discovery-01\progress.json"

# After an interruption, repeat the original command with the same output directory.
python -m alteryx2python discover-configs "D:\CompanyWorkflows" --jobs 4 --output-dir $report --resume
```

Each completed source is saved in `internal/checkpoint.jsonl`. Restart with the same inputs, XML limit, ZIP and audit options. Changed or failed sources are retried. Reports are rebuilt after all sources finish. An older scan with no checkpoint must start over. Use `--cache-dir "D:\ConfigCache"` to reuse results across separate output directories. The cache checks XML content or package metadata and member checksums. It still reads selected source files or package directories to detect changes. Treat the cache and checkpoints as internal data.

**Optional full audit.** Use `--with-audit` in a separate output directory when you need parser and package compilation diagnostics. This mode can look up referenced macro files, including network locations. Neither mode launches Designer or executes the workflow.

| Exit | Action |
|---|---|
| 0 | Inventory completed. Compilation blockers and missing evidence are findings and do not prevent export. |
| 1 | Some definitions, parser calls, audits or evidence checks were incomplete, or there were no nodes. Review the available reports and resolve scan errors before drawing portfolio-wide conclusions. |
| 2 | Check the arguments, profile version, directory access and whether the output directory already exists. |
| 130 | Interrupted. Resume from the saved checkpoint. |

**Review the reports locally.** XML mode groups identical definition bytes within each kind and reports parser and compilation status as `not_attempted`. A zero blocker count in this mode gives no compilation assurance. Full audit also considers macro dependencies and compilation status when grouping copies. Macro definitions have separate counts and do not multiply by their number of calls. A saved setting can be inactive or changed by an App at runtime.

| File | What to check |
|---|---|
| `internal/workflow-details.json` | Source paths, archive members, duplicate locations, tool IDs, original plugin names, unknown XML paths and local diagnostics. Keep this directory inside the company. |
| `internal/configuration-examples.json` | Look up a pattern ID to locate up to three source examples and the available evidence paths. |
| `aggregate/tool-frequency.json` and `option-frequency.json` | Distinct workflows, macro definitions and nodes using each tool or setting. Repeated identical values at one node count once. |
| `aggregate/configuration-patterns.json` | Settings observed together, grouped by engine, with counts for each local topology. The parser and compilation counts describe the enclosing definition. A compiler finding identifies a node cited by the compiler. |
| `aggregate/topology-patterns.json` | Look up a topology ID for adjacent tools, branch anchors, containers and file-output context such as shared saved destinations and cancellation. |
| `aggregate/coverage-summary.md` and `coverage.json` | Review the first 30 priorities or the full backlog. Rank by affected workflows, then differences, compiler findings, parser and unknown-key gaps, and frequency. |

**Before any transfer**, review the aggregate files against company policy and obtain the required approval. The aggregate uses known tool names and settings, anonymous labels for unknown plugins and paths, field placeholders, and normalized formula tokens. It excludes source paths, business field names, script bodies, credentials and cell contents. Configuration combinations, counts and local topology can still reveal operational information. Unknown labels are local to one scan. Keep all `internal` files on the company machine.

**On the development machine**, only the reviewed `configuration-patterns.json` file is required to recompute coverage. Keep the other aggregate files if you want to inspect individual topologies and frequencies. Use trusted local evidence directories. The reports can reference files on the machine where they were recorded.

```powershell
$review = Join-Path "reports" ("config-review-" + (Get-Date -Format yyyyMMdd-HHmmss))
python -m alteryx2python discover-configs `
  --profile ".\approved\configuration-patterns.json" `
  --evidence-dir ".\reports\output-native" --output-dir $review
Get-Content (Join-Path $review "coverage-summary.md")
```

Repeat `--evidence-dir` for other local runs. See [how to capture Output Data examples](coverage/README.md#check-output-data-settings-locally). Reassessment writes local `coverage.json`, `coverage-summary.md` and `evidence-errors.json`. The original profile stays unchanged. A source scan also accepts `--evidence-dir`.

The ledger links declared settings. A registered parser, successful compilation or a ledger entry alone grants no native coverage. The command checks `verify-tool.json` fixtures and successful Designer target comparisons for individual Output Data sinks. It matches the normalized configuration, engine and local topology. A recorded output difference takes precedence over a historical match. Without local evidence, all nodes start unverified.

Read the three ratios separately. A configuration pattern needs evidence in every observed context. Node coverage weights those contexts by occurrence. Workflow coverage counts workflows whose saved nodes all have evidence. These ratios describe historical examples. Runtime conditions such as empty branches, existing worksheets, file locks, dynamically supplied values and complete workflow equivalence still require targeted runs.

### 5.6 Replay observed settings and repair conversion differences

**Phase 4 — generate synthetic workflows on the development machine.** Use an approved aggregate ZIP containing a single `configuration-patterns.json`, or pass that JSON file directly. The optional context pass also reads `topology-patterns.json` from the archive or the same directory. Keep source workflows, company spreadsheets and credentials on the company machine.

```powershell
$profileFile = "D:\Approved\aggregate.zip"
$root = Join-Path "reports" ("config-replay-" + (Get-Date -Format yyyyMMdd-HHmmss))
python -m alteryx2python.parity check-configs --profile $profileFile --work-dir "$root\preview" --limit 20
Get-Process AlteryxGui | Select-Object Id, MainWindowTitle
```

The preview prepares examples only. Review `probe.yxmd` and `cases.json` under each batch. The command ranks patterns by distinct workflow count, breaks ties by node count and generates examples from fixed recipes. It checks the projected settings and engine against the scanned pattern ID. A projected match can represent many different literals and field names. Unknown keys and settings without recipes stay in the backlog.

**Run Designer** in a dedicated, open session. Replace the example PID with the ID displayed above. Leave that desktop available to Designer automation. Omit `--limit` to process all reproducible patterns. The second command picks one observed local topology per eligible pattern, prioritizing workflow count. It checks the neighboring tools, anchors and supported container nesting against the exported topology ID. Neighbor settings and input rows are synthetic.

```powershell
$designerId = 12345
python -m alteryx2python.parity check-configs --profile $profileFile --designer-pid $designerId --work-dir "$root\base"
python -m alteryx2python.parity check-configs --profile $profileFile --observed-context --designer-pid $designerId --work-dir "$root\context"
Get-Content "$root\context\summary.md"
```

**Phase 5 — fix and replay.** Start with `summary.md` and the full ranked `results.json`. Open the affected batch's `cases.json` for the target node and each output anchor, then `comparison\acceptance.json` for native and generated files. The comparison executes the standalone optimized Python package. Check the fixture, parser and generated transformations before changing a conversion rule. Retain the original captures and use a new output folder for every comparison.

```powershell
python -m alteryx2python.parity check-configs --profile $profileFile --native-runs "$root\base" --work-dir "$root\fixed"
python -m alteryx2python.parity check-configs --profile $profileFile --observed-context --native-runs "$root\context" --work-dir "$root\fixed-context"
python -m alteryx2python discover-configs --profile $profileFile --evidence-dir "$root\fixed" --evidence-dir "$root\fixed-context" --output-dir "$root\coverage"
```

Use trusted local captures. Keep the same profile, selection and batch size. `--native-runs` reuses matching workflows and staged inputs. Add `--designer-pid` to capture new or changed workflows. Generate fresh captures after parser changes because the saved case contains the parsed workflow. A failed batch can be isolated with a smaller `--batch-size` and a new Designer run.

| Result | Interpretation |
|---|---|
| `prepared` | No native comparison was requested. |
| `match` | Every observed output of this synthetic branch matched the native comparison. |
| `coarse_match` | Business pass with explained differences. Exact coverage is tracked separately. |
| `mismatch` | Inspect the differing output, schema or values. |
| `incomplete` | A capture, build, execution or required output was missing or failed. |
| `unknown_keys`, `no_fixture`, `no_context_fixture`, `deferred` | Unverified. Unknown settings, unavailable recipe, unsupported neighborhood or outside the selected limit. |

Exit code 1 flags a mismatch, incomplete run or empty selection. Exit code 2 flags a command or profile error. A completed preview or a selection with only exact or tolerated passes returns 0. Check source scan errors separately. Reassessment with `--evidence-dir` verifies receipts and regenerates probes. Only exact branches with matching pattern and topology pairs contribute to exact coverage. A workflow containing one matching pattern can still have many unverified steps.

---

## 6. Scenario 4: Full 4-Step End-to-End Designer Parity Verification (`demo`)

Use the 4-step presentation/parity pipeline (`scripts/presentation.ps1`, which wraps `python -m alteryx2python demo`) when you have **Alteryx Designer installed locally** and want attested Designer-vs-Python output comparison (`-O2`) plus a generated `delivery-summary.md`.

Read the first line of each command before following a path printed below it. Use `$LASTEXITCODE` immediately after the command in PowerShell. Add `-v` or `--verbose` to that step for detailed diagnostics.

| Step | What the result means | If it stops |
|---|---|---|
| `[1/4 INSPECT]` | `OK` means compilation preflight passed. Designer has not run. | For `NEEDS REVIEW` or `BLOCKED`, check the first tool and reason, then open `blocker-details.md` beside `audit.json`. Fix the saved workflow and repeat Step 1. |
| `[2/4 DESIGNER]` | `PREPARED` means staging only. `OK` after a run means native output capture succeeded. | On `FAILED` or `BLOCKED`, use the named stage to distinguish preparation, launch and execution. Check the failure record or Designer receipt before retrying. |
| `[3/4 COMPARE]` | `OK` reports matching outputs. `COARSE MATCH` indicates tolerated differences. | For `MISMATCH`, inspect the first differing output in `comparison-summary.md`. For `INCOMPLETE`, check missing evidence and target execution errors. |
| `[4/4 DELIVER]` | `OK` means the delivery command completed. Read the comparison verdict in `delivery-summary.md` before handing over the package. | For a failed integrity check, regenerate the affected evidence and rerun delivery. |

### Python Tools in a workflow

1. Run `inspect` on the saved file. It analyzes the Production Mode script, falling back to notebook code cells. It does not run the script, install packages or contact business APIs. For a Python blocker, match the **Tool ID** to the configuration pane in Designer and use the script line or notebook cell and line in the CLI. The local `blocker-details.md` includes call context. Treat it as sensitive.
2. Check the input names on the saved connections. Both `Alteryx.read("#1")` and `Alteryx.read("#2")` work when those inputs exist. Named connections, variables and loops over `Alteryx.getIncomingConnectionNames()` are supported. A missing literal input is diagnosed during inspection. A computed name is checked when the script runs. Keep the output port in each standalone `Alteryx.write` call identifiable at compile time (1–5).
3. Review the script and prepare the runtime environment. The converter maps the public [Python Tool functions](https://help.alteryx.com/designer/current/en/tools/developer/python-tool/alteryx-python-functions.html) to Python, including metadata, workflow constants, local modules and package operations. The generated code uses DataFrames in memory, so Designer cache format and batch settings do not create cache files. Plot output uses a self-contained PNG in the `Plot` column.
4. Provide ordinary imports such as `requests`, local modules, credentials and network access in each execution environment. An active `Package.installPackages` call can invoke pip in that interpreter or use `uv pip` when pip is absent. A commented call installs nothing. For managed environments, provision dependencies in advance. Designer and the optimized Python package can each repeat API calls or other side effects. Use test endpoints and accounts.
5. The standard `designer` command runs Python Tools by default, including those in macros. Use `designer --prepare-only` to stage a copy without launching Designer. The default verification copy excludes Email tools and email events. Only captured file outputs are compared. Email delivery is outside the verdict.

### 6.1 Step-by-Step Commands

#### Step 1 — Inspect (Preflight & Case Folder Setup)

```powershell
.\scripts\presentation.ps1 inspect "C:\path\to\MyWorkflow.yxmd"
```

- Default output folder on Windows: `C:\Users\<user>\Downloads\Alteryx2Python\demo-inspect\<workflow-slug>\`
- Saves `inspect.json`, `audit.json`, `profile.json`, and updates `demo\latest.json` so Steps 2–4 automatically know which workflow is active.
- Optional flags:
  - `--output-dir "C:\path\to\parent"` — store inspection and case under a custom parent directory.
  - `--archive` — create a timestamped folder instead of refreshing the workflow folder in place.

#### Step 2 — Run in Alteryx Designer (Stage Inputs & Capture Native Outputs)

Review any **unverified settings** shown by `inspect` or `convert`. These identify saved Output Data configuration paths that the local contracts cannot confirm. Export continues. Check `output_configuration_warnings` in `inspect.json` or the package's `reports/conversion.json`. For local checks of supported output settings, see [Check Output Data settings locally](coverage/README.md#check-output-data-settings-locally).

If you only want Python, run `.\scripts\presentation.ps1 convert` after inspection and stop there. `designer --prepare-only` still needs readable source inputs. For a missing network file such as Tool 762, restore access before verification or use `convert` and edit the exported input path.

```powershell
.\scripts\presentation.ps1 designer --timeout 900
```

- For dynamic XLSX Output Data tools in the default target mode, Designer resolves the file names at run time. Capture redirects supported destinations into the case. Check the actual captured files, including the sheet names. The configured template workbook may never be written.
- A disabled Output Data tool does not require a file. For dynamic destinations and `SuppressBlankFile`, the verification copy records how many rows reached the writer in `native\output-count-<ToolID>.csv`. Keep these files with the case. A zero count can explain an absent file. A headerless empty CSV can also be a valid zero-byte file.
- If Step 2 reports **PARTIAL**, inspect the missing tool IDs in `designer-run.json`. Step 3 still runs Python for an isolated case. Missing Designer files remain unverified. The Python files are in `compare\o2\outputs`.
- When an App reports an error, the default launcher tries **Open Debug** and **Run** once if it can identify the active case, confirm the answers and isolate the writes. The first outputs move to `native\app-attempt`. An incomplete retry that adds no coverage is set aside and the original files are restored. Read `debug_retry` in `designer-run.json` to see which run supplied the files. Workflows with external commands, Python Tool or Download steps may skip the retry to avoid repeating side effects.
- **Excel inputs**. Inspect checks the saved settings against generated defaults. Step 2 checks sheet and named range selectors against the staged XLSX/XLSM copies after App answers. Modern packages resolve case differences and warn when using the sole worksheet for a missing sheet. For multiple possible sheets, fix the selection in `config.toml` or the App answer. Set `allow_single_sheet_fallback = false` on the input to disable the sole-sheet fallback.
- **Excel outputs**. In a modern package, a terminal **Create New Sheet** conflict preserves the old sheet and writes `Sheet1 (2)`, then `Sheet1 (3)` and so on. A locked workbook can redirect to `report (2).xlsx` alongside the original. A **data only** warning means the rows were saved separately without applying the original template, append mapping or range. Review the reported path before distribution. Set `recover_excel_conflicts = false` on the output to disable this behavior. An unwritable directory still needs a different output path.
- If preparation fails during a refresh, open `last-designer-failure.json` in the inspection folder. The previous case and profile stay together. Retry Step 2 before using automatic compare or deliver. Use `--archive` to keep attempts separate.
- Automatically migrates detected `After Run` command events (e.g. `AlteryxLogTest.bat`) to local JSONL logging without prompting.
- For `.yxwz` Analytic Apps: prompts once for App answers and saves them to `profile.json` so subsequent runs reuse them automatically.
- Stages input snapshots, handles `DynamicInput` preflight (including `.yxwz` answers and `ToolContainer`s), launches/reuses Alteryx Designer, runs the instrumented copy, and records `case\designer-run.json` and `case\native\`.
- Compiles an unverified package in `case\phase-two-candidate\` for early Python review. A candidate alone proves neither Designer execution nor parity. A failed refresh can restore an older candidate.
- Default timeout is **600 seconds** (10 minutes); pass `--timeout 900` (up to `3600`) for large 300k+ row Excel workbooks.
- Useful flags:
  - `--reprompt` — re-enter Analytic App answers or logging event selection instead of reusing `profile.json`.
  - `--answers "C:\path\to\answers.json"` — pass App answers non-interactively from JSON.
  - `--log-event 0` — explicitly specify which After Run event IDs to migrate to logging.
  - `--prepare-only` — stage the case and generate `phase-two-candidate` without clicking Run in Designer.
  - `--case "C:\path\to\...\case"` — re-run Designer on an already prepared case (e.g. after fixing a timeout).
  - `--archive` — create a timestamped `case-<timestamp>` folder instead of overwriting `case\`.
  - `--designer-pid <PID>` — target a specific open Designer process.

#### Step 3 — Compare Designer Outputs vs the Standalone `-O2` Python Package

```powershell
.\scripts\presentation.ps1 compare --verbose --timeout 900
```

- Validates Designer's recorded native sinks (`DbFileOutput`, `BlobOutput`, and `PortfolioComposerRender` workbooks).
- Compiles and executes one `-O2` standalone Python package in an isolated subprocess (`python -I -X utf8`).
- Compares logical workbook/CSV/YXDB content against Designer:
  - **`match`**: Exact logical equality.
  - **`coarse_match`** records tolerated differences such as reordered rows with unchanged duplicate counts, numeric roundoff, equivalent cell representations or text preserved past a declared field width.
  - **`mismatch`**: Real value, schema, or row-count differences (detailed per-sheet and per-column diagnostics in `comparison-summary.md`).
  - **`incomplete`**: Blocked before or during execution (exact `blocker_details` printed to terminal, `acceptance.json`, and `comparison-summary.md`).
- Writes `acceptance.json` and `comparison-summary.md` under `case\compare\` by default. The comparison builds the package in `o2\package\` under that directory. Once built, the `-O2` path appears in `acceptance.json` at `targets.o2.package`. With `compare --archive`, `case\presentation-result.json` points to the timestamped comparison receipt.
- A zero-file match requires a recorded zero input count from Designer and a corresponding Python skip. Check `empty_outputs` in `acceptance.json`. An absent file without this evidence remains unverified.
- Steps 3 and 4 use `business_pass` in `acceptance.json`. **PASSED WITH APP WARNING** means Python succeeded and all expected file results matched or met the accepted tolerance, including confirmed zero-row branches. The original Designer App error remains visible. Missing evidence, unexpected files and Python execution errors cannot pass.
- With `CancelOnError=False`, a terminal file write error allows independent writes to continue. Python still reports failure. A partial capture can show matches on individual files while the overall comparison remains incomplete or shows a mismatch. With cancellation enabled, AMP may have finished an independent write before another branch failed.
- If no usable outputs were captured, open `comparison-summary.md` for details. After fixing the underlying issue, rerun Step 2 with `--archive` and repeat Step 3. Use `convert` for an unverified package when you only need the Python code.
- Useful flags:
  - `--case "C:\path\to\...\case"` — compare a specific case folder instead of `latest.json`.
  - `--outcome success` — manually attest Designer outcome when running Designer manually rather than via UI automation.
  - `--package-target fabric` includes the Fabric adapter in the exact package compared in this step. Use `databricks` or `portable` as needed. Local files remain the execution target during comparison.
  - `--timeout 900` — timeout for the standalone `-O2` run.

#### Step 4 — Deliver (Generate Summary Markdown & Verify Receipt Integrity)

```powershell
.\scripts\presentation.ps1 deliver
```

- Re-verifies tamper-evident hashes on Designer outputs, the `-O2` package, and comparison receipts.
- Writes **`case\compare\delivery-summary.md`**, consolidating:
  - Alteryx Designer vs Python `-O2` output file paths
  - `-O2` standalone package paths (`cli.py`, `pipeline.py`, `config.toml`)
  - Copy-pasteable **Run Standalone Python** commands (including `--interactive` and `--help` for `.yxwz` Analytic Apps)
  - Copy-pasteable **Replay This Recorded Case** command
  - Copy-pasteable **Onboard to Microsoft Fabric** and **Databricks** commands
- Pass `--paths-only` to print paths and generate `delivery-summary.md` without automatically opening an output file in Excel/Explorer.

---

## 7. Scenario 5: Running a Generated Standalone Python Package (No Alteryx, No Repo Required)

The generated Python runs independently of Designer and this repository. Use Python 3.11 or later. Review `requirements.txt` and any embedded Python imports, install the packages in your execution environment, and supply the configured data files.

### 7.1 Entrypoints: Package Directory vs `cli.py`

The package directory and `cli.py` invoke the same command-line entry point.

```powershell
# Style A: Run the package directory (Python automatically runs __main__.py -> cli.py:main())
python -I -X utf8 "C:\path\to\o2\package" --help

# Style B: Run cli.py directly
python -I -X utf8 "C:\path\to\o2\package\cli.py" --help
```

> Why `-I -X utf8`?
> - `-I` runs Python in **isolated mode** (ignores `PYTHONPATH` and user site-packages, proving zero hidden dependency on the `alteryx2python` repo).
> - `-X utf8` ensures consistent UTF-8 I/O on Windows consoles.

### 7.2 Production / Standalone Execution Modes

**1. Run using the workflow's original configured paths (e.g., UNC share drive or local paths stored in the `.yxmd`):**

```powershell
python -I -X utf8 "C:\path\to\o2\package" --use-workflow-output-paths
```

> **Path faithfulness guarantee**: Generated packages faithfully preserve whatever input/output paths were configured in the workflow without silent fallbacks. If a share drive file is missing or lacks permissions, Python raises the real `FileNotFoundError` or `PermissionError`.

**2. Run with redirected local input/output directories (for testing without touching production shares):**

```powershell
python -I -X utf8 "C:\path\to\o2\package" `
  --input-dir "C:\local\test_inputs" `
  --output-dir "C:\local\test_outputs"
```

**3. Run an Analytic App (`.yxwz`) package interactively (prompts for all App questions):**

```powershell
python -I -X utf8 "C:\path\to\o2\package" --interactive --use-workflow-output-paths
```

**4. Run an Analytic App (`.yxwz`) package non-interactively (for scheduled tasks / scripts):**

First inspect the exact parameter flag names:

```powershell
python -I -X utf8 "C:\path\to\o2\package" --help
```

Then pass parameter flags directly, via `--set KEY=VALUE`, or via a custom `--config` file:

```powershell
# Option A: Pass parameter flags directly (example flag names from --help)
python -I -X utf8 "C:\path\to\o2\package" `
  --report-date "2026-10-13" `
  --trade-file "Trade1013.csv" `
  --use-workflow-output-paths

# Option B: Pass a JSON/TOML/YAML override config file
python -I -X utf8 "C:\path\to\o2\package" --config "C:\path\to\prod_overrides.json" --use-workflow-output-paths
```

**5. Enable audit logging and migrated workflow logging:**

```powershell
python -I -X utf8 "C:\path\to\o2\package" `
  --use-workflow-output-paths `
  --workflow-log "C:\logs\workflow.jsonl" `
  --audit-log "C:\logs\step_audit.jsonl" `
  --log-level INFO
```

### 7.3 Standalone Run vs Case Replay

- **Run Standalone Python** (`--use-workflow-output-paths` or `--input-dir` / `--output-dir`): Runs against **live inputs and current wall-clock time**. Use this for daily/production runs.
- **Replay This Recorded Case** (`--config ...\case_config.json --input-dir ...\case --as-of 'YYYY-MM-DD HH:MM:SS'`): Replays the **frozen validation snapshot** and frozen `DateTimeNow()` timestamp captured during Step 2 `designer` to reproduce the exact parity verification run.

---

## 8. Scenario 6: Onboarding & Deploying to Microsoft Fabric (Step-by-Step)

`onboard` packages one generated Python package (or an entire `batch-convert` folder) into ready-to-upload **Microsoft Fabric Python Notebook** artifacts (`.ipynb` + pure-Python `.whl` + `config.fabric.yaml`).

### 8.1 Step 1 — Generate the Fabric Deployment Bundle Locally

For a new conversion, select `--target fabric` or `--target portable` at export. For a Designer case, include `--package-target fabric` or `--package-target portable` during `demo compare` so the verified package contains the adapter.

For a case verified through Steps 1–3, run Step 4 against that case and use the `-O2` package path shown in `delivery-summary.md`. The default path is `<case>\compare\o2\package`. Review any `coarse_match` differences before deployment. If the case has only `phase-two-candidate`, check the blocker details in the Step 3 comparison report.

```powershell
.\scripts\presentation.ps1 deliver --case "C:\path\to\case-YYYYMMDD-HHMMSS" --paths-only
```

Set the package path to the folder listed in the summary:

```powershell
$package = "C:\path\to\case-YYYYMMDD-HHMMSS\compare\o2\package"
python -m alteryx2python onboard `
  $package `
  --platform fabric `
  --output-dir "C:\path\to\fabric_deploy"
```

For direct conversion via `readable --format package`, use the folder specified by `readable --output`. Verification against Designer is a separate step.

Optional flags pre-fill Workspace and Lakehouse metadata, storage mode, and notebook subdirectories:

```powershell
python -m alteryx2python onboard $package `
  --platform fabric `
  --output-dir "C:\path\to\fabric_deploy" `
  --workspace "Group_Operations_DEV" `
  --lakehouse "MyLakehouse" `
  --input-subdir "<workflow-slug>/input" `
  --output-subdir "<workflow-slug>/output" `
  --storage-mode files
```
Use `--storage-mode delta` to route supported tabular data to Lakehouse tables. Excel workbooks, reports, email drafts, binary files and packaged reference tables keep their file formats. A tabular entry can set `storage = "files"` to keep file delivery.

**For a batch of packages (from `batch-convert`):**

```powershell
python -m alteryx2python onboard "C:\path\to\batch_output" `
  --platform fabric `
  --output-dir "C:\path\to\batch_fabric_deploy"
```
*(When given a `batch-convert` output directory containing both `o0/` and `o2/`, `onboard` automatically picks `-O2` and writes a top-level `deployment_manifest.json`.)*

### 8.2 What `onboard --platform fabric` Produces

```text
fabric-<workflow-slug>/
├── notebooks/
│   └── ayx_<workflow_slug>.ipynb              # Thin 4-cell Fabric Python Notebook
├── wheels/
│   └── ayx_<workflow_slug>-0.1.0+<build>-py3-none-any.whl
├── packages/
│   └── ayx_<workflow_slug>/                   # Unpacked package mirror (alternative to wheel)
├── configs/
│   └── config.fabric.yaml                     # Fabric-adapted config (profile.adapter = "fabric_onelake")
├── input/                                     # Empty folder for the required workflow files
├── REQUIRED_INPUTS.md                         # Upload checklist, runtime handoffs, and path warnings
└── deployment.json                            # Manifest of inputs, outputs, parameters, and artifact paths
```

### 8.3 Step 2 — Upload & Configure in Microsoft Fabric Portal

> **Why Python Notebook (not PySpark)?**  
> The generated pipeline uses pure Python (`pandas` / `openpyxl` / stdlib). Using Fabric's **Python** kernel starts in seconds on a lightweight single-node Python runtime without spinning up a Spark cluster, while still mounting OneLake at `/lakehouse/default/Files` and `/lakehouse/default/Tables`.

Follow these steps inside your Fabric Workspace (e.g., `Group_Operations_DEV`):

#### 1. Ensure You Have a Lakehouse in the Workspace
- If the workspace already has a Lakehouse, reuse it.
- Otherwise click **+ New item** → **Lakehouse**, give it a name (for example, `Alteryx_Migration_LH`), and create it.

#### 2. Upload the Wheel, Input Files, and Config to Lakehouse `Files/`
Open the Lakehouse → **Explorer** → **Files** (click the `...` menu to create folders and upload files):

```text
Files/
├── packages/
│   └── ayx_<workflow_slug>-0.1.0+<build>-py3-none-any.whl
└── <workflow-slug>/
    ├── config.fabric.yaml                            # Updated config with Fabric/relative paths
    ├── input/                                        # Upload workflow input CSV/XLSX/XLSM/YXDB files here
    └── output/                                       # Output files will be written here
```

Use `REQUIRED_INPUTS.md` to populate `input/`. Keep the subdirectories listed there so same-named files from different source folders stay separate. For row-driven DynamicInput and BlobInput operations, supply the additional files selected by incoming rows. TextInput CSVs ship inside the package and wheel.

Pass `--case-config path/to/case_config.json` to `onboard` to carry over explicit Excel workbook seeds and declared non-file App answers. Upload any listed seeds alongside the other inputs. The notebook defaults to the config embedded in its build. To edit it, start with the bundle's `config.fabric.yaml`, preserve its build digest, and set `CONFIG_PATH`. Restart the kernel when switching builds of the same workflow.

#### Local check before upload

```powershell
python -m alteryx2python verify-fabric .\generated_package --input-dir .\source_inputs --case-config .\case_config.json --as-of "2026-12-01T09:00:00"
```

You can also pass a Fabric deployment directory containing its wheel and notebook. Use the source folder layout under `--input-dir`. Add `--answers answers.json` for declared App parameters, `--stale-output-dir previous_outputs` to check reruns, or `--json` for a machine-readable report. The verifier runs the package CLI and the wheel-backed Fabric notebook in separate Python processes, checks staged input SHA-256 hashes before and after, and compares CSV and XLSX/XLSM outputs. A mismatch or unsupported output format returns a nonzero exit code.

#### 3. Import the Generated Notebook into Your Fabric Workspace
- In your Fabric Workspace, click **Import** → **Notebook** → **From this computer**.
- Select `notebooks\ayx_<workflow_slug>.ipynb`.

#### 4. Switch the Notebook Kernel to **Python**
- Open the imported notebook.
- On the top toolbar, click the language dropdown (it defaults to **PySpark (Python)**) and select **Python** (under the **Python** section, **not** PySpark).

#### 5. Attach Your Default Lakehouse
- In the left **Explorer** pane → **Data items** → click **Add data items** → **Existing data sources** (or **Lakehouse**).
- Select your Lakehouse and ensure it is marked as the **Default Lakehouse** (pin icon). This automatically mounts `/lakehouse/default/Files` and `/lakehouse/default/Tables`.

#### 6. Configure the `Parameters` Cell
Edit Cell 2 (tagged `parameters`) in the notebook:

```python
FILES_ROOT = None           # Inherit the deployed Files root
TABLES_ROOT = None          # Inherit the deployed Tables root
INPUT_SUBDIR = None         # Example override "my-workflow/input"
OUTPUT_SUBDIR = None        # Example override "my-workflow/output"
STORAGE_MODE = None         # Override with "files" or "delta"
ADAPTER_OVERRIDE = ""        # Leave empty for fabric_onelake (use "local_fs" only for local testing)
PACKAGE_SEARCH_DIR = "/lakehouse/default/Files/packages"
CONFIG_PATH = ""            # Use the bundled configuration
RUN_PARAMS_JSON = "{}"       # For .yxwz Analytic Apps, pass JSON parameters here
AS_OF = ""                   # Optional fixed timestamp "YYYY-MM-DD HH:MM:SS"
```

Leave the five storage parameters as Python `None` to inherit the selected configuration. An explicit value wins even if it matches the original build default. From a Data Pipeline, omit parameters you want to inherit. To edit a deployment, copy `config.fabric.yaml` and set `CONFIG_PATH` to that copy.

Both subdirectories are relative to `FILES_ROOT`. Enter `<workflow-slug>/input` without a `Files/` prefix. If the input is a read-only OneLake Shortcut, point `OUTPUT_SUBDIR` to a writable sibling folder.

Set `runtime.command_timeout_seconds` in `config.fabric.yaml` to override the 300-second external RunCommand timeout. Use `null` for no timeout.
Fabric and Databricks onboarding default to `runtime.skip_delay_commands: true` for recognized lock-avoidance delays.

**Passing Analytic App (`.yxwz`) answers in Fabric:**
Set `RUN_PARAMS_JSON` using the Python parameter names from `config.fabric.yaml` → `parameters`:

```python
RUN_PARAMS_JSON = '{"report_date": "2026-10-13", "trade_file": "Trade1013.csv"}'
```

> **Note on third-party Python packages (e.g., `openpyxl`)**:  
> Fabric's built-in Python runtime includes `pandas` and `numpy`. If your workflow writes Excel files (`openpyxl`) and `openpyxl` is not pre-installed in your workspace's default Environment, either:
> - Add `openpyxl` to a Fabric **Environment** (Workspace → **+ New item** → **Environment** → Public libraries → Save & Publish, then select that Environment in the notebook's **Environment** dropdown), **or**
> - Add `%pip install openpyxl` in a cell above the Load cell for quick dev testing (if outbound PyPI / internal mirror access is enabled).

#### 7. Run & Verify Outputs
- Click **Run all** on the top toolbar.
- The Execute cell prints a JSON summary: `{"stages": <N>, "outputs": {...}}`.
- Refresh Lakehouse **Explorer → Files → `<workflow-slug>/output/`** to inspect or download the generated Excel/CSV outputs.

#### 8. Schedule via Fabric Data Pipeline (Production Automation)
- Because Cell 2 carries the standard `parameters` tag and Cell 4 calls `notebookutils.notebook.exit(summary_json)` when `isForPipeline` is true:
  1. Create a **Data Pipeline** in your Fabric Workspace.
  2. Add a **Notebook** activity pointing to `ayx_<workflow_slug>`.
  3. Under **Settings → Base parameters**, pass dynamic values such as `INPUT_SUBDIR`, `OUTPUT_SUBDIR`, or `RUN_PARAMS_JSON` (for example, using pipeline expressions for today's date).
  4. Add a **Copy data** activity (via On-Premises Data Gateway, if needed) before/after the Notebook activity to sync files between corporate network shares and OneLake `Files/`.
  5. Attach a **Schedule** trigger to run daily/weekly automatically.

---

## 9. Scenario 7: Onboarding to Databricks (Optional)

```powershell
python -m alteryx2python onboard "C:\path\to\o2\package" `
  --platform databricks `
  --output-dir "C:\path\to\databricks_deploy" `
  --catalog "main" `
  --schema "default" `
  --volume-root "/Volumes/main/default/files" `
  --storage-mode volumes
```

This generates:
- `notebooks/ayx_<slug>.ipynb` and `notebooks/ayx_<slug>.py` (Databricks source format with `dbutils.widgets` integration)
- `wheels/ayx_<slug>-0.1.0+<build>-py3-none-any.whl`
- `configs/config.databricks.yaml`
- `deployment.json`

Upload the wheel to your Unity Catalog Volume (`PACKAGE_SEARCH_DIR`, default `/Volumes/main/default/files/packages`) or attach it as a Job library, import the notebook, and pass parameters via Databricks Job widgets.

---

## 10. Troubleshooting & FAQ

### 1. Step 2 `designer` times out on large workbooks (`Designer automation timed out during 'wait for ... outputs'`)
- Large 300k+ row Excel workbooks (especially with `RunCommand` delays) can take 4–8 minutes in Alteryx Designer.
- Re-run on the existing prepared case with a higher `--timeout` (up to `3600` seconds):
  ```powershell
  .\scripts\presentation.ps1 designer --case "<CASE_PATH>" --timeout 900
  ```
- Before retrying, verify any leftover timed-out workflow tab in Designer has finished or been closed.

### 2. Step 1 `inspect` prints `Node X: unverified_configuration_path (Configuration/...)`
- This is **not** a file-path error and **not** a compiler blocker (check `Phase 2 blockers: 0` and `Phase 2 compile: compiled`).
- It means the workflow XML contains a tool configuration tag path (shown in parentheses) that has not yet been formally added to the versioned Designer contract JSON under `docs/coverage/schemas/`. You can proceed normally with Steps 2–4 or direct conversion.

### 3. Step 3 `compare` reports `coarse_match`
- A complete comparison can pass with explained differences. Check `case\compare\comparison-summary.md` for examples.
- Modern mode can accept a longer string in a uniquely named delimited or single-sheet Excel column when the Designer value is exactly the prefix at the declared width. An arbitrary shared prefix, missing record or changed amount still requires investigation.
- If row position or legacy rounding matters for this report, inspect those differences before deployment. `--semantics strict` changes field conversions only. The comparison still records row-order differences.

### 4. `PermissionError` or `FileNotFoundError` when running `compare` or standalone Python
- Generated packages faithfully preserve the workflow's own configured paths without silent fallbacks.
- If a file on a corporate UNC share is locked by another user/job or you do not have read/write permission to a production share:
  - For local testing, point the test workflow's output path to a local folder (or run standalone Python with `--output-dir <local_dir>`).
  - For production deployment, ensure the service account / Fabric gateway has read/write permission on the target paths.

### 5. Stale Designer vs Python mismatch on live-updating files
- If Step 2 `designer` ran hours before Step 3 `compare`, a live file on a shared drive read dynamically (e.g., via `BlobInput` or `DynamicInput`) may have been updated in between.
- Re-run Step 2 `designer` and Step 3 `compare` back-to-back so both execute against the same input state.

### 6. Re-entering Analytic App answers or changing After Run logging events
- Step 2 saves App answers and auto-migrated After Run logging event IDs in `profile.json` so retries don't keep prompting.
- To change them later, pass `--reprompt` (or `--answers <file.json>` / `--log-event <id>`):
  ```powershell
  .\scripts\presentation.ps1 designer --reprompt
  ```

### 7. Preserving previous runs instead of overwriting in place
- By default, `demo inspect`, `designer`, and `compare` reuse clean workflow-named folders (`demo-inspect\<workflow-slug>\case\compare\`).
- Pass `--archive` on any step to preserve the previous run and create a new timestamped folder.
