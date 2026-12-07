# Conversion pipeline compatibility plan

Baseline: `77cd2b3`, verified against GitHub main. The supplied scan is a partial portfolio snapshot. Use synthetic workflow shapes and the checked-in contracts to reproduce defects. Keep confidential workflow names, XML, scan logs, and credentials outside the public commit.

## Workstreams

| Workstream | Report coverage and scope | Implementation and validation |
| --- | --- | --- |
| Audit and diagnostics | R01, R02, R04–R06, R15–R16, R24, R34–R35, R37–R39 | Trace the active normalized configuration and real Python calls. Normalize optional fields, keep missing anchors distinct from unsupported APIs, distinguish canvas Email from workflow events, reject only active unsupported settings, and retain source/macro context in accessible details. Separate compile, inventory coverage, delivery policy and native evidence. Redact credential-shaped values from locally produced reporting artifacts. Exercise saved versus effective paths, empty metadata, only an AfterError event and a genuine unsupported call. |
| Graph and macro boundaries | R07, R13–R14, R17–R18, R21–R22, R25, R36 | Keep saved edges and inferred barriers distinguishable, explain contradictions without discarding execution constraints. Resolve local `.yxmcbatch` and packaged relocations where exact ownership is established. Treat same-name-only external candidates and conflicting destinations as unresolved with explicit evidence. Preserve batch grouping, guard semantics and effect/validation-only macros. Preserve caller-to-child answers and per-group inputs when verified. Use a generated caller with a nested macro and a saved-DAG/inferred-order conflict fixture. |
| Effective I/O and conversion | R03, R05, R08–R12, R19–R21, R25–R33 | Extend the typed Action mechanism for DateTime, simple Filter, Email, Render, Blob and Sample settings, then schema-changing Select/TextInput/Unique/Join where downstream semantics can be carried. Bind saved and effective file values at the reader or writer, including runtime format dispatch, row-driven paths and format-appropriate options. Cover reporting, native cell/range handling, text output and local supported providers where concrete evidence exists. For Run Command, preserve Write Source bytes and use the existing explicit execution policy. Treat setup requests as dependency declarations. Track locale and external provider gaps explicitly. |

## Integration order

1. Review the plan and baseline anchors with GPT-6.2 Astra High before implementation. GPT-6.2 Sol High implementers own disjoint paths, with the lead owning shared reporting/I/O integration and the acceptance ledger.
2. Land early fixes at owning boundaries first. Enable one capability only when parser, runtime, generated Python and diagnostics agree. Report confirmed diagnostics separately from newly executable workflows. Prefer a few complete workflow paths over disconnected support checks.
3. Exercise one compact synthetic workflow per changed behavior family through normal user entry points, using both existing fixtures and constructed XML. Run generated packages in an isolated output directory and verify the cells, file names, row partitions, errors or draft artifacts that matter. Use focused existing suite coverage and one combined run. Only count a native result when EngineCmd independently produced it. Adapters requiring drivers, endpoints, approval or source evidence get an explicit capability boundary with a reason.
4. Record every R01–R39 item as exercised, diagnosed, or open, with actionable evidence. GPT-6.2 Astra High reviews the integrated diff and executions for practical compatibility and completeness. Fix blocking findings and return for review. Push fast-forward to GitHub main after approval.

Scope limits include the incomplete 217/985 portfolio snapshot and undisclosed external credentials or packages. For native ambiguity (including conflicting Action destinations, duplicate Disabled, whole-expression injection, saved retry cycles, DeleteTool reconnection), establish representative native evidence before choosing a behavior. Isolated synthetic files replace private inputs. Existing local scan-resume changes are outside this conversion branch.

## Compatibility evidence

| Report items | Result and remaining evidence |
| --- | --- |
| R01, R02, R04–R06, R15–R16, R24, R34–R35, R37–R39 | Audit and CLI fixtures cover event provenance, nullable findings, inert and active MIP, actual calls and missing anchors, saved and effective paths, selected Filter configuration, and report redaction. Compiler, inventory and native evidence have their own status. |
| R03, R26–R28 | Synthetic workflows write multiple XLSM workbooks from row paths through Phase 1, the modular package and the single-file script. Tests assert ordered partitions, sheet names, field removal and workbook cells. Local Excel execution covers open-ended row ranges. Delimiter-free single-column output and supported AppendMap options use the table writers. Additional native mapping layouts and macro-enabled template parity need captures from Alteryx. |
| R07, R13, R22–R23, R36 | For a saved DAG with conflicting inferred ordering, the diagnostic identifies the original edges and inferred constraints. Saved cycles and conflicting native destinations still need native replay to justify a behavior change. |
| R08, R19–R21 | Typed Actions exercised for DateTime, Simple Filter, Sample, Blob, Email, Render, Text Input, Select, Unique and Join projections. Generated results include draft Email, HTML, binary files, rows and schemas. Broader dynamic reporting schemas, Join Multiple, and DeleteTool reconnection require their own evidence. |
| R09 | The same modular package switches Input and Output Data between CSV and Excel at runtime, reading the selected range and writing the selected worksheet. The fixture also exercises filename and format mismatch handling. The single-file generator reports that FileFormat Actions need a modular package. |
| R10 | Grouped Basic HTML and batched XLSX Append produce real artifacts in Phase 1 and both Python output forms. RTF and broader layout settings remain open. |
| R11, R29–R31 | Local Dynamic Input reads real Classic and AMP YXDB in Phase 1 and a generated package. File limits, ordered field definitions, repeat paths, nulls and empty text are covered. External In-DB, ODBC, Access, SharePoint, Hyper and archive-member readers need provider-specific fixtures and contracts. |
| R12 | A synthetic Windows Run Command workflow writes a one-column format-21 script with exact Latin-1 and CRLF bytes. The fixture checks rejection without an allowlist and successful execution with an explicitly allowed path. Fixed-width layouts are outside the script/text subset. |
| R14, R17 | Exact package-relative lookup, ambiguity reporting and frozen macro ownership preserve nested .yxmcbatch across extraction and replay. An external UNC reference still requires explicit identity evidence. |
| R18, R25 | Native group-to-input partitioning remains open. Synthesized nested macros without a data output exercise Message and Action Error validation through both conversion phases. |
| R32–R33 | Python package setup is reported as a dependency requirement. Automatic provisioning and unverified DateTime locales remain open. |

EngineCmd 2025.1.2.165 returned code 2 on two isolated synthetic workflows because the API or FlowChartMode feature is unlicensed. The tests above describe Python execution evidence. Portfolio counts refer to the supplied partial audit.
