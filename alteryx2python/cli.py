from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path, PureWindowsPath
from typing import Any

import pandas as pd

from alteryx2python.certification import certification_issues_for_nodes
from alteryx2python.equivalence import run_equivalence, run_equivalence_suite
from alteryx2python.native_runner import run_native
from alteryx2python.compact import build_compact_workflow
from alteryx2python.comparison.dataframe_diff import compare_dataframes
from alteryx2python.generator.business_layout import TARGETS
from alteryx2python.generator.python_generator import PythonGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.support_surfaces import build_support_map
from alteryx2python.tools.registry import TOOL_REGISTRY


def _positive_xml_mb(value: str) -> int:
    megabytes = int(value)
    if not 1 <= megabytes <= (sys.maxsize - 1) // 1024**2:
        raise argparse.ArgumentTypeError("XML size limit must be a positive integer in MiB")
    return megabytes


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "convert":
        argv = ["demo", *argv]
    try:
        parser = _build_parser(include_demo=bool(argv and argv[0] == "demo"))
    except SyntaxError as error:
        if not (error.text or "").lstrip().startswith(("<<<<<<<", "=======", ">>>>>>>")):
            raise
        print(f"Unresolved Git conflict in {error.filename}:{error.lineno}. "
              "Resolve the conflicting edits or run from a clean checkout of main.", file=sys.stderr)
        return 2
    args = parser.parse_args(argv)
    try:
        report, exit_code = args.func(args)
    except KeyboardInterrupt:
        if args.command not in {"scan-portfolio", "batch-convert", "discover-configs"}:
            raise
        report = {"command": args.command, "status": "interrupted", "output_dir": str(args.output_dir)}
        exit_code = 130
    except Exception as exc:  # pragma: no cover - exercised through subprocess CLI tests
        report = _error_report(args.command, exc)
        exit_code = 2
    display = _format_inspect_summary if args.command == "inspect" and args.summary else None
    if args.command == "demo":
        from alteryx2python.parity.presentation import format_result

        def display(result):
            return format_result(args, result, exit_code)
    if args.command == "onboard" and not args.json:
        display = _format_onboard_summary
    if args.command == "readable" and not args.json:
        from alteryx2python.generator.export_summary import readable_display
        display = readable_display
    if args.command == "verify-fabric" and not args.json:
        display = _format_fabric_verification
    if args.command in {"scan-portfolio", "batch-convert", "discover-configs"}:
        display = lambda result: json.dumps(_portfolio_stdout(result), indent=2, sort_keys=True)
    _emit_report(report, getattr(args, "log", None), display=display)
    return exit_code


def _build_parser(*, include_demo: bool = False) -> argparse.ArgumentParser:
    from alteryx2python.platform_onboard import FILES_ROOT, PLATFORMS, TABLES_ROOT, VOLUME_ROOT

    parser = argparse.ArgumentParser(prog="alteryx2python")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("convert", help="Export a Python package without staging inputs or running Designer")
    readable = subparsers.add_parser('readable', help='Phase two: compile preserved workflow IR into standalone editable Python')
    readable.add_argument('source', help='Native workflow, preserved .ir.json, or recognized phase-one .py')
    readable.add_argument('--output', required=True)
    readable.add_argument('--answers', help='JSON file containing default user answers')
    readable.add_argument('--constants', help='JSON file containing workflow constant overrides')
    readable.add_argument('--parameter-mode', choices=['dynamic', 'specialized', 'reusable'], default='dynamic',
                          help='Choose named defaults, frozen answers, or an explicit file adapter and reusable frame transform')
    readable.add_argument('--delivery-profile', choices=['html-draft-v1', 'html-smtp-v1', 'xlsx-table-v1'])
    readable.add_argument('--log-event', action='append', default=[], metavar='ID')
    readable.add_argument('--bind-input', action='append', default=[], metavar='NODE_ID=PATH')
    readable.add_argument('--format', choices=['auto', 'package', 'single-file'], default='auto',
                          help='Export a Python package or a single file. Auto uses a package unless the output '
                               'ends in .py or the parameter mode is reusable.')
    readable.add_argument('--target', choices=TARGETS, help='Package adapters to include (default local)')
    readable.add_argument('--optimization-level', '-O', type=int, choices=[0, 2], default=2,
                          help='Target optimization level: 0 (node-traceable debug) or 2 (optimized delivery, default)')
    readable.add_argument('--semantics', choices=['strict', 'modern'], default='modern',
                          help='Preserve Unicode and full text by default. Use strict for legacy field widths.')
    readable.add_argument('--json', action='store_true', help='Print machine-readable export details')
    readable.add_argument('-v', '--verbose', action='store_true', help='Print compilation diagnostics')
    readable.set_defaults(func=_readable_command)
    benchmark = subparsers.add_parser('benchmark', help='Build or verify the deterministic two-phase benchmark')
    benchmark.add_argument('action', choices=['build', 'run', 'inventory'])
    benchmark.add_argument('--output', required=True)
    benchmark.add_argument('--source')
    benchmark.add_argument('--data', default='examples/readable_benchmark/data/iris.data')
    benchmark.add_argument('--samples', action='append', help='Sample file or directory; repeat to include workflows, apps and macros')
    benchmark.add_argument('--answers')
    benchmark.set_defaults(func=_benchmark_command)

    inspect_parser = subparsers.add_parser("inspect", help="Inspect workflow nodes, edges, tools, and dependencies")
    inspect_parser.add_argument("workflow", nargs="?", help="Workflow path. Summary mode opens a file picker if omitted.")
    inspect_mode = inspect_parser.add_mutually_exclusive_group()
    inspect_mode.add_argument("--compact", action="store_true")
    inspect_mode.add_argument("--summary", action="store_true", help="Print a preflight summary and save inspect.json and audit.json")
    inspect_parser.add_argument("--run", action="store_true", help="Run independent branches in an isolated diagnostic pass")
    inspect_parser.add_argument("--output-dir", type=Path, help="New report directory for --summary (default: reports/demo-inspect/inspect-*)")
    inspect_parser.add_argument("--answers", type=Path, help="App answers JSON for the --summary preflight")
    inspect_parser.add_argument("--macro-root", type=Path, action="append", default=[],
                                help="Additional macro search directory for --summary (repeatable)")
    inspect_parser.add_argument("--log")
    inspect_parser.set_defaults(func=_inspect_command)

    compact_parser = subparsers.add_parser("compact", help="Emit a topology-preserving compact workflow JSON")
    compact_parser.add_argument("workflow")
    compact_parser.add_argument("--log")
    compact_parser.set_defaults(func=_compact_command)

    support_parser = subparsers.add_parser("support-map", help="Emit a change-request support surface map")
    support_parser.add_argument("workflow")
    support_parser.add_argument("--log")
    support_parser.set_defaults(func=_support_map_command)

    audit_parser = subparsers.add_parser('audit', help='List workflow gaps and optionally run independent branches')
    audit_parser.add_argument('workflow')
    audit_parser.add_argument('--run', action='store_true', help='Attempt the Python diagnostic execution')
    audit_parser.add_argument('--answers')
    audit_parser.add_argument('--as-of')
    audit_parser.add_argument('--input-dir', type=Path)
    audit_parser.add_argument('--bind-input', action='append', default=[], metavar='NODE_ID=PATH')
    audit_parser.add_argument('--parameter-mode', choices=['dynamic', 'specialized', 'reusable'], default='dynamic')
    audit_parser.add_argument('--delivery-profile', choices=['html-draft-v1', 'html-smtp-v1', 'xlsx-table-v1'])
    audit_parser.add_argument('--log')
    audit_parser.set_defaults(func=_audit_command)

    discovery = subparsers.add_parser("discover-configs", help="Inventory saved tool settings and local topology")
    discovery.add_argument("sources", type=Path, nargs="*", help="Directories, workflows, apps, macros or packages")
    discovery.add_argument("--profile", type=Path, help="Recheck an aggregate ZIP or configuration-patterns.json without source XML")
    discovery.add_argument("--output-dir", type=Path, required=True, help="Directory for internal and aggregate reports")
    mode = discovery.add_mutually_exclusive_group()
    mode.add_argument("--fast", "--skip-compile", action="store_false", dest="audit",
                      help="Read saved XML only, without following references (default)")
    mode.add_argument("--with-audit", action="store_true", dest="audit",
                      help="Also resolve macro dependencies and try compiling packages")
    discovery.add_argument("--include-zip", action="store_true", help="Also search ordinary ZIP archives")
    discovery.add_argument("--resume", action="store_true", help="Continue an interrupted scan in the same directory")
    discovery.add_argument("--cache-dir", type=Path, help="Reuse per-source discovery results across scans")
    discovery.add_argument("-v", "--verbose", action="store_true", help="Show local source paths on stderr")
    discovery.add_argument("--macro-root", type=Path, action="append", default=[], help="Also scan shared macro definitions")
    discovery.add_argument("--evidence-dir", type=Path, action="append", default=[], help="Trusted local parity reports")
    discovery.add_argument("--jobs", type=int, default=4, help="Concurrent source scans")
    discovery.add_argument("--max-xml-mb", type=_positive_xml_mb, default=128)
    discovery.set_defaults(func=_discover_configs_command, audit=False)

    portfolio = subparsers.add_parser("scan-portfolio", help="Audit a directory of workflows and YXZP packages")
    portfolio.add_argument("sources", type=Path, nargs="+", help="Workflow, archive or directory to scan recursively")
    portfolio.add_argument("--output-dir", type=Path, required=True, help="Directory for portfolio reports and checkpoints")
    portfolio.add_argument("--cache-dir", type=Path, help="Persistent local cache for archive definitions and UNC workflows")
    portfolio.add_argument("--jobs", "--workers", type=int, default=4, help="Concurrent source scans (default: 4)")
    portfolio.add_argument("--macro-root", type=Path, action="append", default=[],
                           help="Additional directory for local shared macros")
    portfolio.add_argument("--delivery-profile", choices=["html-draft-v1", "html-smtp-v1", "xlsx-table-v1"],
                           help="Delivery profile to validate without sending email or writing workflow outputs")
    scan_mode = portfolio.add_mutually_exclusive_group()
    scan_mode.add_argument("--resume", action="store_true",
                           help="Continue in the same output directory and reuse completed analysis")
    scan_mode.add_argument("--rescan", action="store_true",
                           help="Archive prior reports and reanalyze every source using the existing extraction cache")
    portfolio.add_argument("-v", "--verbose", action="store_true", help="Print progress for each completed source")
    portfolio.set_defaults(func=_scan_portfolio_command)

    batch = subparsers.add_parser(
        "batch-convert",
        help="Directly convert workflows, folders, or YXZP archives into standalone Python packages without Designer",
    )
    batch.add_argument("sources", type=Path, nargs="+", help="Workflow file, archive (.yxzp/.zip), or folder to convert recursively")
    batch.add_argument("--output-dir", type=Path, required=True, help="Directory for generated packages, reports and checkpoints")
    batch.add_argument("--cache-dir", type=Path, help="Persistent local cache for archive definitions and UNC workflows")
    batch.add_argument("--target", choices=TARGETS, help="Package adapters to include (defaults to --platform or local)")
    batch.add_argument("--optimization-level", "-O", choices=["0", "2", "both"], default="2",
                       help="Emit -O0, -O2 (default), or both per workflow")
    batch.add_argument("--semantics", choices=["strict", "modern"], default="modern",
                       help="Preserve Unicode and full text by default. Use strict for legacy field widths.")
    batch.add_argument("--delivery-profile", choices=["html-draft-v1", "html-smtp-v1", "xlsx-table-v1"])
    batch.add_argument("--macro-root", type=Path, action="append", default=[],
                       help="Additional directory for local shared macros (.yxmc files are embedded into calling workflows)")
    batch.add_argument("--jobs", "--workers", type=int, default=4, help="Concurrent source conversions (default: 4)")
    batch.add_argument("--platform", choices=PLATFORMS, help="Onboard the generated packages to this platform")
    batch.add_argument("--resume", action="store_true", help="Reuse completed sources from checkpoint.jsonl")
    batch.add_argument("-v", "--verbose", action="store_true", help="Print progress for each completed source")
    batch.add_argument("--log")
    batch.set_defaults(func=_batch_convert_command)

    for command in (portfolio, batch):
        command.add_argument("--max-xml-mb", type=_positive_xml_mb, default=128,
                             help="Maximum size of each XML workflow definition in MiB (default: 128)")

    onboard = subparsers.add_parser("onboard", help="Deploy existing Python packages as platform notebooks and wheels")
    onboard.add_argument("source", type=Path, help="Generated Python package or a folder of generated packages")
    onboard.add_argument("--platform", choices=PLATFORMS, required=True)
    onboard.add_argument("--output-dir", type=Path, required=True)
    onboard.add_argument("--workspace", default="")
    onboard.add_argument("--lakehouse", default="")
    onboard.add_argument("--files-root", default=FILES_ROOT)
    onboard.add_argument("--tables-root", default=TABLES_ROOT)
    onboard.add_argument("--catalog", default="main")
    onboard.add_argument("--schema", default="default")
    onboard.add_argument("--volume-root", default=VOLUME_ROOT)
    onboard.add_argument("--input-subdir", default="", help="Input subdirectory relative to the platform storage root")
    onboard.add_argument("--output-subdir", default="", help="Output subdirectory relative to the platform storage root")
    onboard.add_argument("--storage-mode", choices=["files", "volumes", "delta"])
    onboard.add_argument("--no-wheel", dest="build_wheel", action="store_false")
    onboard.add_argument("--case-config", type=Path, help="Import verified workbook seeds and non-file App answers")
    onboard.add_argument("--json", action="store_true", help="Print the deployment report as JSON")
    onboard.set_defaults(func=_onboard_command)
    verify_fabric = subparsers.add_parser("verify-fabric", help="Compare a standalone package with its local Fabric notebook run")
    verify_fabric.add_argument("source", type=Path, help="Generated Python package or Fabric deployment bundle")
    verify_fabric.add_argument("--input-dir", type=Path, required=True)
    verify_fabric.add_argument("--case-config", type=Path)
    verify_fabric.add_argument("--answers", type=Path, help="JSON object of declared package parameters")
    verify_fabric.add_argument("--as-of")
    verify_fabric.add_argument("--stale-output-dir", type=Path)
    verify_fabric.add_argument("--json", action="store_true")
    verify_fabric.set_defaults(func=_verify_fabric_command)

    generate_parser = subparsers.add_parser("generate", help="Generate a Python script for one workflow")
    generate_parser.add_argument("workflow")
    generate_parser.add_argument("--output", required=True)
    generate_parser.add_argument("--answers", help="JSON file with app/macro question answers")
    generate_parser.add_argument("--log")
    generate_parser.set_defaults(func=_generate_command)

    migrate = subparsers.add_parser("migrate", help="Prepare a four-step migration or resume after Designer evidence")
    migrate.add_argument("workflow", nargs="?", type=Path)
    migrate.add_argument("--run-dir", required=True, type=Path)
    answer_mode = migrate.add_mutually_exclusive_group()
    answer_mode.add_argument("--answers", type=Path)
    answer_mode.add_argument("--interactive", action="store_true", help="Prompt for app answers in the terminal")
    migrate.add_argument("--allow-missing-input", action="store_true", help="Prepare a controlled missing-input case")
    migrate.add_argument("--allow-event-command", action="append", default=[], help="Explicit event executable for an isolated test")
    migrate.add_argument("--log-event", action="append", default=[], metavar="ID",
                         help="Replace a post-run command with local Python logging")
    migrate.add_argument("--designer", nargs="?", const="auto", choices=["auto", "wand", "options"],
                         help="Open the prepared case in Designer (default mode: auto)")
    migrate.add_argument("--designer-pid", type=int)
    migrate.add_argument("--designer-launcher", type=Path)
    migrate.add_argument("--probes", action="store_true", help="Enable the legacy full node capture")
    migrate.add_argument("--resume", action="store_true", help="Use existing Designer evidence and run the two Python phases")
    migrate.add_argument("--native-outcome", choices=["success", "failed"], help="Record the outcome personally observed in Designer")
    migrate.add_argument("--failed-node", action="append", default=[])
    migrate.add_argument("--skipped-node", action="append", default=[])
    migrate.set_defaults(func=_migrate_command)

    generate_samples_parser = subparsers.add_parser(
        "generate-samples",
        help="Recursively generate Python scripts for Alteryx sample workflows",
    )
    generate_samples_parser.add_argument("sample_root")
    generate_samples_parser.add_argument("--output-dir", required=True)
    generate_samples_parser.add_argument("--log")
    generate_samples_parser.set_defaults(func=_generate_samples_command)

    run_parser = subparsers.add_parser("run", help="Run a workflow target node through the canonical runtime")
    run_parser.add_argument("workflow")
    run_parser.add_argument("--target-node", required=True)
    run_parser.add_argument("--answers")
    run_parser.add_argument("--data-slice", action="store_true", help="Explicitly skip app configuration for an isolated migration slice")
    run_parser.add_argument("--override-output", action="append", default=[])
    run_parser.add_argument("--log")
    run_parser.add_argument("--log-event", action="append", default=[], metavar="ID")
    run_parser.add_argument("--workflow-log", type=Path)
    run_parser.add_argument("--workflow-log-columns", type=Path)
    run_parser.add_argument("--as-of", help="ISO date/time override for Date Time Now tools")
    run_parser.add_argument("--input-dir", type=Path)
    run_parser.add_argument("--bind-input", action="append", default=[], metavar="NODE_ID=PATH")
    run_parser.add_argument("--allow-command", action="append", default=[], metavar="EXECUTABLE")
    run_parser.add_argument("--delivery-profile", choices=["html-draft-v1", "html-smtp-v1", "xlsx-table-v1"])
    run_parser.add_argument("--output-dir", type=Path)
    run_parser.add_argument("--use-workflow-output-paths", action="store_true")
    run_parser.set_defaults(func=_run_command)

    compare_parser = subparsers.add_parser("compare", help="Compare actual and expected outputs")
    compare_parser.add_argument("--actual", required=True)
    compare_parser.add_argument("--expected", required=True)
    compare_parser.add_argument("--mode", choices=["bytes", "csv", "xlsx"], default="bytes")
    compare_parser.add_argument("--log")
    compare_parser.set_defaults(func=_compare_command)

    certify_parser = subparsers.add_parser("certify", help="Run, certification-gate, and compare a workflow target")
    certify_parser.add_argument("workflow")
    certify_parser.add_argument("--target-node", required=True)
    certify_parser.add_argument("--expect", required=True)
    certify_parser.add_argument("--compare", choices=["bytes", "csv", "xlsx"], default="bytes")
    certify_parser.add_argument("--override-output", action="append", default=[])
    certify_parser.add_argument("--actual")
    certify_parser.add_argument("--log")
    certify_parser.set_defaults(func=_certify_command)

    generate_workflow_parser = subparsers.add_parser(
        "generate-workflow",
        help="Generate a deterministic data-processing workflow (.yxmd) for equivalence testing",
    )
    generation_mode = generate_workflow_parser.add_mutually_exclusive_group(required=True)
    generation_mode.add_argument("--preset")
    generation_mode.add_argument("--spec", help="JSON graph specification, or existing native workflow/template")
    generate_workflow_parser.add_argument("--output", required=True)
    generate_workflow_parser.add_argument("--python-output", help="Also generate corresponding Python in the same command")
    generate_workflow_parser.add_argument("--csv-out")
    generate_workflow_parser.add_argument("--seed", type=int, default=42)
    generate_workflow_parser.add_argument("--rows", type=int, default=40)
    generate_workflow_parser.add_argument("--log")
    generate_workflow_parser.set_defaults(func=_generate_workflow_command)

    run_native_parser = subparsers.add_parser(
        "run-native",
        help="Run a workflow through a native Alteryx backend (headless engine or Designer CLI)",
    )
    run_native_parser.add_argument("workflow")
    run_native_parser.add_argument("--watch-file")
    run_native_parser.add_argument("--runner", choices=["auto", "engine-cmd", "designer-cli"], default="auto")
    run_native_parser.add_argument("--timeout", type=int, default=240)
    run_native_parser.add_argument("--log")
    run_native_parser.set_defaults(func=_run_native_command)

    equivalence_parser = subparsers.add_parser(
        "equivalence",
        help="Run one workflow natively and through Python, then compare outputs",
    )
    equivalence_parser.add_argument("workflow")
    equivalence_parser.add_argument("--native-csv")
    equivalence_parser.add_argument("--oracle")
    equivalence_parser.add_argument("--runner", choices=["auto", "engine-cmd", "designer-cli"], default="auto")
    equivalence_parser.add_argument("--timeout", type=int, default=240)
    equivalence_parser.add_argument("--per-node", action="store_true", help="Require typed native evidence for every node/output anchor")
    equivalence_parser.add_argument("--output-dir")
    equivalence_parser.add_argument("--engine")
    equivalence_parser.add_argument("--log")
    equivalence_parser.set_defaults(func=_equivalence_command)

    equivalence_suite_parser = subparsers.add_parser(
        "equivalence-suite",
        help="Generate and equivalence-test every preset workflow",
    )
    equivalence_suite_parser.add_argument("--out-dir", required=True)
    equivalence_suite_parser.add_argument("--presets")
    equivalence_suite_parser.add_argument("--seed", type=int, default=42)
    equivalence_suite_parser.add_argument("--rows", type=int, default=40)
    equivalence_suite_parser.add_argument("--runner", choices=["auto", "engine-cmd", "designer-cli"], default="auto")
    equivalence_suite_parser.add_argument("--log")
    equivalence_suite_parser.set_defaults(func=_equivalence_suite_command)

    tools_parser = subparsers.add_parser("tools", help="List the complete official mapping and declared executable profiles")
    tools_parser.add_argument("--tool")
    tools_parser.add_argument("--output")
    tools_parser.set_defaults(func=_tools_command)
    export_parser = subparsers.add_parser("workflow-export", help="Export a native workflow as an editable JSON graph, preserving its XML")
    export_parser.add_argument("workflow")
    export_parser.add_argument("--output", required=True)
    export_parser.set_defaults(func=_workflow_export_command)
    edit_parser = subparsers.add_parser("workflow-edit", help="Add/remove nodes and connections without discarding unrelated native XML")
    edit_parser.add_argument("workflow")
    edit_parser.add_argument("--output", required=True)
    edit_parser.add_argument("--add-node", action="append", default=[], help="NodeSpec JSON file")
    edit_parser.add_argument("--remove-node", action="append", default=[])
    edit_parser.add_argument("--connect", action="append", default=[], help="ID:ANCHOR=ID:ANCHOR")
    edit_parser.add_argument("--disconnect", action="append", default=[])
    edit_parser.set_defaults(func=_workflow_edit_command)
    template_parser = subparsers.add_parser("node-template", help="Extract an exact node template from an installed sample or user workflow")
    template_parser.add_argument("workflow")
    template_parser.add_argument("--node", required=True)
    template_parser.add_argument("--new-id", help="Assign a new native ToolID to the extracted template")
    template_parser.add_argument("--output", required=True)
    template_parser.set_defaults(func=_node_template_command)
    validate_parser = subparsers.add_parser("validate-workflow", help="Validate graph structure and report unsupported execution profiles")
    validate_parser.add_argument("workflow")
    validate_parser.add_argument("--require-executable", action="store_true")
    validate_parser.set_defaults(func=_validate_workflow_command)
    questions_parser = subparsers.add_parser("questions", help="List native app/macro questions and defaults")
    questions_parser.add_argument("workflow")
    questions_parser.set_defaults(func=_questions_command)
    configure_parser = subparsers.add_parser("configure-workflow", help="Bind answers and apply native question Actions to a workflow copy")
    configure_parser.add_argument("workflow")
    configure_parser.add_argument("--answers", required=True)
    configure_parser.add_argument("--output", required=True)
    configure_parser.add_argument("--defaults-only", action="store_true", help="Keep the native interface and Actions; update only question defaults")
    configure_parser.set_defaults(func=_configure_workflow_command)
    python_parser = subparsers.add_parser("run-python", help="Run the complete graph and export typed per-node results")
    python_parser.add_argument("workflow")
    python_parser.add_argument("--answers")
    python_parser.add_argument("--output-dir", required=True)
    python_parser.set_defaults(func=_run_python_command)
    proof_parser = subparsers.add_parser("proof-suite", help="Run a tool/configuration case manifest with per-node native evidence")
    proof_parser.add_argument("--cases", required=True)
    proof_parser.add_argument("--out-dir", required=True)
    proof_parser.add_argument("--engine")
    proof_parser.add_argument("--timeout", type=int, default=120)
    proof_parser.set_defaults(func=_proof_suite_command)

    for command_parser in subparsers.choices.values():
        if "--log" not in command_parser._option_string_actions:
            command_parser.add_argument("--log")
    # Offline commands do not depend on the Designer presentation stack.
    if include_demo:
        from alteryx2python.parity.presentation import add_parser

        add_parser(subparsers, _demo_command)
    else:
        subparsers.add_parser("demo", help="Inspect, run Designer, compare, and present a migration")
    return parser


def _demo_command(args):
    from alteryx2python.parity.presentation import run

    return run(args, _inspect_command, _format_inspect_summary)


def _inspect_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    macro_roots = getattr(args, "macro_root", ())
    if getattr(args, "run", False):
        if args.compact:
            raise ValueError("--run requires summary output")
        args.summary = True
    if not args.summary and (args.output_dir is not None or args.answers is not None or macro_roots):
        raise ValueError("--output-dir, --answers, and --macro-root require --summary")
    if args.workflow is None and not args.summary:
        raise ValueError("Provide a workflow path or use --summary to select a file")
    path = Path(args.workflow) if args.workflow is not None else _pick_inspection_workflow()
    if path is None:
        return {"command": "inspect", "status": "cancelled"}, 0
    parser = XmlWorkflowParser()
    if args.summary:
        path = path.resolve()
        saved_xml = path.read_bytes()
        workflow = parser.parse_xml(saved_xml, path)
        return _inspect_summary_report(workflow, _inspection_report(workflow), args.output_dir, args.answers,
                                       macro_roots, saved_xml=saved_xml, run=getattr(args, "run", False))
    workflow = parser.parse(path)
    if args.compact:
        return _compact_report(workflow), 0
    from alteryx2python.workflow_audit import audit_branches

    return {**_inspection_report(workflow), **audit_branches(workflow, run=False)}, 0


def _inspection_report(workflow: Any) -> dict[str, Any]:
    from alteryx2python.audit_contracts import output_configuration_warnings

    unsupported_nodes = _unsupported_nodes(workflow)
    inputs, dynamic_inputs, dynamic_outputs = _inspect_file_paths(workflow)
    return {
        "command": "inspect",
        "status": "ok",
        "workflow": _workflow_summary(workflow),
        "nodes": [_node_summary(node) for node in workflow.nodes],
        "edges": [
            {
                "edge_id": edge.edge_id,
                "source_node_id": edge.source_node_id,
                "source_anchor": edge.source_anchor,
                "target_node_id": edge.target_node_id,
                "target_anchor": edge.target_anchor,
            }
            for edge in workflow.edges
        ],
        "tool_types": sorted({node.tool_type for node in workflow.nodes}),
        "external_dependencies": list(dict.fromkeys(item["source"] for item in inputs if item["source"])),
        "configured_file_references": list(workflow.external_dependencies),
        "input_paths": inputs,
        "dynamic_inputs": dynamic_inputs,
        "dynamic_outputs": dynamic_outputs,
        "output_configuration_warnings": output_configuration_warnings(workflow),
        "unsupported_nodes": unsupported_nodes,
        "warnings": list(workflow.warnings),
    }


def _inspect_file_paths(workflow):
    from alteryx2python.parity.local_adapters import dynamic_output_issue
    from alteryx2python.runtime.scheduling import container_guards, detour_exclusions
    from alteryx2python.runtime.variables import resolve_variable_tokens, workflow_variables

    inputs, dynamic_inputs, dynamic_outputs = [], [], []
    variables = workflow_variables(workflow)
    source = Path(workflow.source_file).absolute()
    nodes = {node.node_id: node for node in workflow.nodes}
    is_app = source.suffix.lower() == ".yxwz"
    _, skipped = detour_exclusions(workflow.nodes, workflow.edges) if not is_app else (set(), set())
    for node in workflow.nodes:
        if node.node_id in skipped or (not is_app and None in container_guards(node, nodes, ())):
            continue
        config = node.config.get("normalized", {})
        if node.tool_type == "DbFileOutput" and config.get("multi_file") and not config.get("disabled"):
            dynamic_outputs.append({
                "node_id": node.node_id, "field": config.get("multi_file_field"),
                "mode": config.get("multi_file_type"), "capture_issue": dynamic_output_issue(config),
            })
        if node.tool_type == "DynamicInput":
            dynamic_inputs.append({
                "node_id": node.node_id,
                "path_field": config.get("read_list_field"),
                "configured_template": config.get("input_configuration", {}).get("file"),
            })
        if node.tool_type != "DbFileInput" or not config.get("file"):
            continue
        configured = config["file"]
        entry = {"node_id": node.node_id, "configured": configured, "source": None}
        try:
            value = resolve_variable_tokens(configured, variables)
        except ValueError as error:
            entry["issue"] = str(error)
        else:
            filename, separator, selector = value.partition("|||")
            # Inspect reports the configured source without touching a share or a cache.
            if Path(filename).suffix.lower() in {".csv", ".tsv", ".txt", ".xlsx", ".yxdb", ".xls", ".xlsm"} and "://" not in filename:
                if os.name == "nt" or not PureWindowsPath(filename).is_absolute():
                    filename = os.path.abspath(source.parent / filename)
            entry["source"] = filename + separator + selector
        inputs.append(entry)
    return inputs, dynamic_inputs, dynamic_outputs


def _pick_inspection_workflow() -> Path | None:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError as exc:
        raise ValueError("The file picker is unavailable. Pass a workflow path to inspect --summary.") from exc
    try:
        window = tk.Tk()
        try:
            window.withdraw()
            selected = filedialog.askopenfilename(
                parent=window,
                title="Select an Alteryx workflow",
                filetypes=[("Alteryx files", ("*.yxmd", "*.yxwz", "*.yxmc"))],
            )
        finally:
            window.destroy()
    except tk.TclError as exc:
        raise ValueError("The file picker requires a desktop session. Pass a workflow path to inspect --summary.") from exc
    return Path(selected) if selected else None


def _inspect_summary_report(workflow, inspection, output_dir, answers_file, macro_roots=(), *, saved_xml, run=False):
    from dataclasses import asdict
    from tempfile import mkdtemp

    from alteryx2python.diagnostics import blocker_details_markdown, blocker_summary, deduplicate_blockers
    from alteryx2python.branch_diagnostics import markdown, summary
    from alteryx2python.generator.macro_sources import explicit_macro_roots, portfolio_macro_roots
    from alteryx2python.parity.runner import write_json
    from alteryx2python.portfolio import project_workflow_audit
    from alteryx2python.runtime.app_config import list_questions
    from alteryx2python.workflow_audit import audit_workflow

    try:
        questions = [asdict(question) for question in list_questions(workflow.source_xml)]
    except ValueError as exc:
        questions = []
        inspection["question_error"] = str(exc)
    inspection["questions"] = questions
    answers = _read_answers(answers_file) if answers_file is not None else None
    roots = tuple(root.resolve(strict=True) for root in macro_roots)
    if any(not root.is_dir() for root in roots):
        raise ValueError("Every --macro-root must be a directory")
    perspective = "dynamic" if answers_file is None else "dynamic with supplied defaults"
    with explicit_macro_roots(roots), portfolio_macro_roots((Path(workflow.source_file).parent, *roots)):
        audit = audit_workflow(workflow, answers=answers, parameter_mode="dynamic",
                               staged_input_preflight=True, delivery_scan=True, diagnose=True, run=run,
                               runtime={"semantics": "modern"})
    projection = project_workflow_audit(workflow, audit, saved_xml)
    inspection["output_configuration_warnings"].extend(audit["phase_two"].get("excel_warnings", []))
    blockers = [issue for issue in projection["blockers"] if issue["category"] != "delivery_policy"]
    policies = deduplicate_blockers([issue for issue in projection["findings"]
                                    if issue.get("category") == "delivery_policy"])
    notices = [issue for issue in [*projection["findings"], *projection["saved_findings"]]
               if not issue.get("category")]
    status = "needs_review" if blockers or "question_error" in inspection or audit["phase_two"]["status"] == "deferred" else "completed"
    diagnostics = audit["diagnostics"]
    structural = {"missing_field", "ambiguous_field", "duplicate_output", "missing_join_keys",
                  "join_key_count_mismatch", "invalid_declaration"}
    if (diagnostics.get("failure") or diagnostics.get("blocked")
            or diagnostics.get("by_evidence", {}).get("runtime")
            or (run and audit["execution"]["status"] != "completed")
            or (not run and structural.intersection(diagnostics.get("by_code", {})))):
        status = "needs_review"
    inspection.update(analysis_mode=perspective, macro_roots=[str(root) for root in roots],
                      diagnostic_summary=summary(diagnostics))
    audit.update(status=status, analysis_mode=perspective, blockers=blockers, delivery_policy=policies,
                 runtime_checks=projection["runtime_checks"], notices=notices)
    if output_dir is None:
        report_root = Path("reports/demo-inspect").resolve()
        report_root.mkdir(parents=True, exist_ok=True)
        output_dir = Path(mkdtemp(prefix="inspect-", dir=report_root))
    else:
        output_dir = output_dir.resolve()
        output_dir.mkdir(parents=True, exist_ok=False)
    inspect_path = output_dir / "inspect.json"
    audit_path = output_dir / "audit.json"
    details_path = output_dir / "blocker-details.md"
    write_json(inspect_path, inspection)
    write_json(audit_path, audit)
    details = blocker_details_markdown(blocker_summary([
        {"source": workflow.source_file, "members": [], "blockers": blockers},
    ]))
    details_path.write_text("\n".join(["# Conversion blockers", "", f"Analysis: {perspective}.", "", *details,
                                       "", *markdown(diagnostics)]) + "\n",
                            encoding="utf-8")
    return {
        "command": "inspect",
        "status": status,
        "workflow": inspection["workflow"],
        "tool_type_count": len(inspection["tool_types"]),
        "questions": questions,
        "question_error": inspection.get("question_error"),
        "answers_file": str(answers_file.resolve()) if answers_file is not None else None,
        "external_dependencies": inspection["external_dependencies"],
        "input_paths": inspection["input_paths"],
        "dynamic_inputs": inspection["dynamic_inputs"],
        "dynamic_outputs": inspection["dynamic_outputs"],
        "output_configuration_warnings": inspection["output_configuration_warnings"],
        "warnings": inspection["warnings"],
        "analysis_mode": perspective,
        "diagnostic_summary": summary(diagnostics),
        "blockers": blockers,
        "delivery_policy": policies,
        "runtime_checks": projection["runtime_checks"],
        "notices": notices,
        "phase_two": audit["phase_two"],
        "inspect_report": str(inspect_path),
        "audit_report": str(audit_path),
        "blocker_details_report": str(details_path),
    }, 0 if status == "completed" else 2


def _format_inspect_summary(report: dict[str, Any]) -> str:
    from alteryx2python.diagnostics import python_call_location

    if report["status"] == "error":
        return f'Inspect error: {report["error"]["message"]}'
    if report["status"] == "cancelled":
        return "Workflow selection cancelled."

    workflow = report["workflow"]
    questions = [f'{question["name"]} ({question["kind"]})' for question in report["questions"]]
    phase_two = report["phase_two"]
    lines = [
        f'Workflow: {Path(workflow["source_file"]).name}',
        f'Graph: {workflow["node_count"]} nodes, {workflow["edge_count"]} connections, {report["tool_type_count"]} tool types',
        f'Preflight: {report["status"]} ({report["analysis_mode"]}) | Phase 2 compile: {phase_two["status"]} | Native parity: unverified',
        f'App answers: {Path(report["answers_file"]).name if report["answers_file"] else "saved workflow defaults"}'
        if questions else "App questions: none detected",
    ]
    if questions:
        lines.append(f'App questions ({len(questions)}): {", ".join(questions[:3])}'
                     + (" (more in inspect.json)" if len(questions) > 3 else ""))
    if report.get("diagnostic_summary"):
        lines.append(report["diagnostic_summary"])
    if report["question_error"]:
        lines.append(f'Question inventory issue: {report["question_error"]}')
    lines.append(f'External dependencies: {len(report["external_dependencies"])} | Parser warnings: {len(report["warnings"])}')
    for dependency in report["external_dependencies"][:2]:
        lines.append(f"  Dependency: {dependency}")
    unresolved = [item for item in report["input_paths"] if "issue" in item]
    for item in unresolved[:2]:
        lines.append(f'  Input Data {item["node_id"]}: {item["issue"]}')
    if report["dynamic_inputs"]:
        ids = ", ".join(item["node_id"] for item in report["dynamic_inputs"])
        lines.append(f"Dynamic Input nodes {ids}: runtime file paths are discovered during Step 2.")
    if phase_two.get("staged_input_nodes"):
        ids = ", ".join(phase_two["staged_input_nodes"])
        lines.append(f"Phase 2 preflight assumes Step 2 stages Input Data nodes {ids}.")
    for label, issues in (("Conversion blockers", report["blockers"]), ("Runtime checks", report["runtime_checks"]),
                          ("Delivery policy", report["delivery_policy"]), ("Non-blocking notices", report["notices"])):
        lines.append(f"{label}: {len(issues)}")
        for issue in issues[:3]:
            location = issue.get("node_id")
            reason = issue.get("reason") or issue.get("message") or issue.get("code", "see audit.json")
            if not issue.get("reason") and not issue.get("message") and issue.get("field"):
                reason = f'{reason} ({issue["field"]})'
            reason = " ".join(reason.split())
            site = " ".join(filter(None, (f"Node {location}" if location else "", issue.get("tool_type"))))
            site += python_call_location(issue)
            lines.append(f'  {f"{site}: " if site else ""}{reason[:240]}')
    lines.extend((f'Inspect report: {report["inspect_report"]}', f'Audit report: {report["audit_report"]}',
                  f'Blocker details: {report["blocker_details_report"]}'))
    return "\n".join(lines)


def _compact_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    workflow = XmlWorkflowParser().parse(Path(args.workflow))
    return _compact_report(workflow), 0


def _support_map_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    workflow = XmlWorkflowParser().parse(Path(args.workflow))
    return {
        "command": "support-map",
        "status": "ok",
        "support_map": build_support_map(workflow),
    }, 0


def _compact_report(workflow: Any) -> dict[str, Any]:
    return {
        "command": "compact",
        "status": "ok",
        "compact_workflow": build_compact_workflow(workflow),
        "support_map": build_support_map(workflow),
    }


def _generate_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    workflow_path = Path(args.workflow)
    output_path = Path(args.output)
    if output_path.resolve() == workflow_path.resolve():
        raise ValueError("Generated Python must not overwrite the source workflow")
    workflow = XmlWorkflowParser().parse(workflow_path)
    if args.answers:
        from alteryx2python.runtime.app_config import prepare_workflow
        workflow = prepare_workflow(workflow, _read_answers(args.answers))
    generated = _write_generated_workflow(workflow, output_path)
    return {
        "command": "generate",
        "status": "ok",
        "workflow": _workflow_summary(workflow),
        "output": str(generated),
        "tool_types": sorted({node.tool_type for node in workflow.nodes}),
        "unsupported_nodes": _unsupported_nodes(workflow),
        "warnings": list(workflow.warnings),
        "representation": "source-xml-and-complete-ir",
        "semantic_equivalence_proven": False,
    }, 0


def _migrate_command(args):
    from alteryx2python.parity.migration import launch_designer, prepare_migration, resume_migration
    from alteryx2python.parity.path_access import PathAccessError
    from alteryx2python.parity.runner import write_json

    if args.resume:
        if (args.workflow or args.answers or args.interactive or args.allow_missing_input or args.allow_event_command
                or args.log_event or args.designer or args.designer_pid or args.designer_launcher or args.probes):
            raise ValueError("Resume takes the existing run directory and optional native attestation")
        if not args.native_outcome and (args.failed_node or args.skipped_node):
            raise ValueError("Failed/skipped nodes require a native outcome")
        result = resume_migration(args.run_dir, native_outcome=args.native_outcome,
                                  failed_nodes=args.failed_node, skipped_nodes=args.skipped_node)
        return result, 0 if result["status"] == "match" else 1
    if args.native_outcome or args.failed_node or args.skipped_node:
        raise ValueError("Preparation needs a workflow. Native outcomes and node evidence belong to --resume.")
    if not args.designer and (args.designer_pid or args.designer_launcher):
        raise ValueError("Designer session options require --designer")
    if args.workflow:
        try:
            result = prepare_migration(args.workflow, args.run_dir, supplied=_read_answers(args.answers) if args.answers else None,
                                       interactive=args.interactive, allow_missing=args.allow_missing_input,
                                       event_commands=tuple(args.allow_event_command), log_event_ids=args.log_event,
                                       include_probes=args.probes)
        except PathAccessError:
            return json.loads((args.run_dir / "migration.json").read_text(encoding="utf-8")), 2
    elif args.designer and not (args.answers or args.interactive or args.allow_missing_input or args.allow_event_command
                                or args.log_event or args.probes):
        result = json.loads((args.run_dir / "migration.json").read_text(encoding="utf-8"))
    else:
        raise ValueError("Provide a workflow or use --designer with a prepared run directory")
    if args.designer:
        result["designer"] = launch_designer(args.run_dir.resolve(), args.designer, args.designer_pid, args.designer_launcher)
        write_json(args.run_dir / "migration.json", result)
        return result, 0 if result["designer"]["status"] in {"outputs_ready", "app_failed"} else 1
    return result, 0


def _generate_samples_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    sample_root = Path(args.sample_root)
    output_dir = Path(args.output_dir)
    workflow_paths = _workflow_paths(sample_root)
    generated: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    parser = XmlWorkflowParser()

    for workflow_path in workflow_paths:
        try:
            workflow = parser.parse(workflow_path)
            output_path = output_dir / _generated_relative_path(sample_root, workflow_path)
            generated_path = _write_generated_workflow(workflow, output_path)
            generated.append(
                {
                    "source": str(workflow_path),
                    "output": str(generated_path),
                    "workflow": _workflow_summary(workflow),
                    "tool_types": sorted({node.tool_type for node in workflow.nodes}),
                    "unsupported_nodes": _unsupported_nodes(workflow),
                    "warnings": list(workflow.warnings),
                }
            )
        except Exception as exc:
            errors.append(
                {
                    "source": str(workflow_path),
                    "error": {"type": type(exc).__name__, "message": str(exc)},
                }
            )

    return {
        "command": "generate-samples",
        "status": "ok" if not errors else "partial",
        "sample_root": str(sample_root),
        "output_dir": str(output_dir),
        "workflow_count": len(workflow_paths),
        "generated_count": len(generated),
        "error_count": len(errors),
        "generated": generated,
        "errors": errors,
        "unsupported_tool_types": _unsupported_tool_type_counts(generated),
    }, 0 if not errors else 1


def _audit_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from alteryx2python.input_bindings import parse_input_bindings
    from alteryx2python.workflow_audit import audit_workflow

    workflow = XmlWorkflowParser().parse(Path(args.workflow).resolve())
    runtime = {'as_of': args.as_of, 'input_bindings': parse_input_bindings(args.bind_input)}
    if args.input_dir is not None:
        runtime['input_dir'] = args.input_dir.resolve()
    report = audit_workflow(workflow, run=args.run, answers=_read_answers(args.answers) if args.answers else None, runtime=runtime,
                            parameter_mode=args.parameter_mode, delivery_profile=args.delivery_profile)
    return report, 0 if report['status'] == 'completed' else 2


def _discover_configs_command(args):
    from .config_discovery import discover

    return discover(args)


def _scan_portfolio_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from alteryx2python._source_checkpoint import CheckpointCompatibilityError
    from alteryx2python.portfolio import scan_portfolio, shareable_summary

    if not 1 <= args.jobs <= 64:
        raise ValueError("--jobs must be between 1 and 64")
    try:
        _, summary = scan_portfolio(
            args.sources, jobs=args.jobs, macro_roots=args.macro_root,
            output_dir=args.output_dir, resume=args.resume, rescan=args.rescan, verbose=args.verbose,
            cache_dir=args.cache_dir, max_xml_bytes=args.max_xml_mb * 1024**2, delivery_profile=args.delivery_profile,
        )
    except CheckpointCompatibilityError as error:
        print(f"{error}. Use --rescan or a new output directory to rebuild the analysis.", file=sys.stderr)
        raise
    except FileExistsError as error:
        if error.args == (args.output_dir.resolve(),):
            print("Output directory already contains files. Use --resume to continue, "
                  "--rescan to rebuild, or choose a new output directory.", file=sys.stderr)
        raise
    except BlockingIOError as error:
        print(str(error), file=sys.stderr)
        raise
    incomplete = summary["scan_errors"] or not summary["workflow_count"]
    counts = shareable_summary(summary)
    return {"command": "scan-portfolio", "status": "incomplete" if incomplete else "completed", **counts}, (
        1 if incomplete else 0
    )


def _run_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    workflow = XmlWorkflowParser().parse(Path(args.workflow))
    runtime = {"answers": _read_answers(args.answers)} if args.answers else {"skip_app_configuration": True} if args.data_slice else {}
    if args.allow_command:
        runtime["allowed_commands"] = args.allow_command
    if args.as_of is not None:
        runtime["as_of"] = args.as_of
    if args.input_dir is not None:
        runtime["input_dir"] = args.input_dir.resolve()
    if args.bind_input:
        from alteryx2python.input_bindings import parse_input_bindings

        runtime["input_bindings"] = parse_input_bindings(args.bind_input)
    if args.use_workflow_output_paths:
        if args.output_dir is not None:
            raise ValueError("Choose workflow output paths or an isolated output directory")
        runtime.update(use_workflow_output_paths=True, delivery_profile=args.delivery_profile)
    elif args.output_dir is not None:
        runtime.update(delivery_profile=args.delivery_profile, output_dir=args.output_dir.resolve(), redirect_sinks=True)
    elif args.delivery_profile:
        raise ValueError("--delivery-profile requires --output-dir or --use-workflow-output-paths")
    if (args.workflow_log or args.workflow_log_columns) and not args.log_event:
        raise ValueError("Workflow log options require --log-event")
    if args.workflow_log and args.log and args.workflow_log.resolve() == Path(args.log).resolve():
        raise ValueError("--workflow-log and --log require different files")
    if args.log_event:
        from alteryx2python.workflow_logging import configure_workflow_logging

        configure_workflow_logging(args.workflow_log, args.workflow_log_columns)
        runtime["log_event_ids"] = args.log_event
    context = WorkflowContext(runtime_config=runtime or None)
    try:
        overrides = _apply_output_overrides(workflow, args.override_output)
        result = run_workflow_graph(workflow, context, target_node_ids={str(args.target_node)})
    except Exception as exc:
        return _command_error_report(
            command="run",
            exc=exc,
            workflow=workflow,
            target_node=str(args.target_node),
            output_overrides=_parse_raw_overrides(args.override_output),
            context=context,
        ), 2
    report = {
        "command": "run",
        "status": "ok",
        "workflow": _workflow_summary(workflow),
        "target_node": str(args.target_node),
        "execution_order": list(result.execution_order),
        "skipped_node_ids": list(result.skipped_node_ids),
        "warnings": list(result.warnings),
        "context_warnings": list(context.warnings),
        "context_errors": list(context.errors),
        "diagnostics": list(context.diagnostics),
        "output_overrides": overrides,
        "outputs": _result_outputs(result),
        "contract_evidence": _result_contract_evidence(result),
        "runtime_result": result.to_dict(),
        "trace": context.execution_report(),
    }
    return report, 0


def _compare_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    report = _compare_paths(Path(args.actual), Path(args.expected), args.mode)
    report["command"] = "compare"
    return report, 0 if report["matches"] else 1


def _certify_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    workflow = XmlWorkflowParser().parse(Path(args.workflow))
    context = WorkflowContext()
    try:
        overrides = _apply_output_overrides(workflow, args.override_output)
        result = run_workflow_graph(workflow, context, target_node_ids={str(args.target_node)})
        certification_issues = certification_issues_for_nodes(workflow, result.execution_order)

        actual_path = Path(args.actual) if args.actual else _single_output_path(overrides)
        compare_report = _compare_paths(actual_path, Path(args.expect), args.compare)
    except Exception as exc:
        return _command_error_report(
            command="certify",
            exc=exc,
            workflow=workflow,
            target_node=str(args.target_node),
            output_overrides=_parse_raw_overrides(args.override_output),
            context=context,
        ), 2
    status = "certified" if not certification_issues and compare_report["matches"] else "failed"
    report = {
        "command": "certify",
        "status": status,
        "workflow": _workflow_summary(workflow),
        "target_node": str(args.target_node),
        "execution_order": list(result.execution_order),
        "skipped_node_ids": list(result.skipped_node_ids),
        "warnings": list(result.warnings),
        "context_warnings": list(context.warnings),
        "context_errors": list(context.errors),
        "diagnostics": list(context.diagnostics),
        "output_overrides": overrides,
        "certification_issues": certification_issues,
        "compare": compare_report,
        "contract_evidence": _result_contract_evidence(result),
        "runtime_result": result.to_dict(),
        "trace": context.execution_report(),
    }
    return report, 0 if status == "certified" else 1


def _apply_output_overrides(workflow: Any, raw_overrides: list[str]) -> dict[str, str]:
    overrides: dict[str, str] = {}
    nodes_by_id = {node.node_id: node for node in workflow.nodes}
    for raw_override in raw_overrides:
        if "=" not in raw_override:
            raise ValueError("--override-output must use NODE_ID=PATH")
        node_id, path = raw_override.split("=", 1)
        node = nodes_by_id.get(node_id)
        if node is None:
            raise ValueError(f"Override references unknown node: {node_id}")
        if node.tool_type not in {"DbFileOutput", "PortfolioComposerRender"}:
            raise ValueError(f"Override references a node that cannot write an output: {node_id}")
        config_key = "output_file" if node.tool_type == "PortfolioComposerRender" else "file"
        normalized = node.config.get("normalized", {})
        if not isinstance(normalized, dict):
            normalized = {}
        if config_key == "file" and "|||" not in path:
            _, separator, selector = str(normalized.get("file", "")).partition("|||")
            normalized_path = path + separator + selector
        else:
            normalized_path = path
        node.config["normalized"] = {**normalized, config_key: normalized_path}
        overrides[node_id] = path
    return overrides


def _parse_raw_overrides(raw_overrides: list[str]) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for raw_override in raw_overrides:
        if "=" not in raw_override:
            overrides[raw_override] = ""
            continue
        node_id, path = raw_override.split("=", 1)
        overrides[node_id] = path
    return overrides


def _single_output_path(overrides: dict[str, str]) -> Path:
    if len(overrides) != 1:
        raise ValueError("--actual is required when there is not exactly one --override-output")
    return Path(next(iter(overrides.values())).partition("|||")[0])


def _compare_paths(actual_path: Path, expected_path: Path, mode: str) -> dict[str, Any]:
    if mode == "xlsx":
        from alteryx2python.comparison.workbook import workbook_snapshot

        actual, expected = workbook_snapshot(actual_path), workbook_snapshot(expected_path)
        differences = [name for name in dict.fromkeys([*expected, *actual]) if actual.get(name) != expected.get(name)]
        matches = not differences and list(actual) == list(expected)
        return {
            "mode": mode, "status": "match" if matches else "mismatch", "matches": matches,
            "actual": str(actual_path), "expected": str(expected_path),
            "actual_sheets": list(actual), "expected_sheets": list(expected), "different_sheets": differences,
        }
    if mode == "bytes":
        actual_bytes = actual_path.read_bytes()
        expected_bytes = expected_path.read_bytes()
        return {
            "mode": "bytes",
            "status": "match" if actual_bytes == expected_bytes else "mismatch",
            "matches": actual_bytes == expected_bytes,
            "actual": str(actual_path),
            "expected": str(expected_path),
            "actual_size": len(actual_bytes),
            "expected_size": len(expected_bytes),
            "first_difference": _first_byte_difference(actual_bytes, expected_bytes),
        }
    actual = pd.read_csv(actual_path, dtype=object, keep_default_na=False)
    expected = pd.read_csv(expected_path, dtype=object, keep_default_na=False)
    diff = compare_dataframes(actual, expected)
    return {
        "mode": "csv",
        "status": "match" if diff.matches else "mismatch",
        "matches": diff.matches,
        "actual": str(actual_path),
        "expected": str(expected_path),
        "actual_shape": [len(actual.index), len(actual.columns)],
        "expected_shape": [len(expected.index), len(expected.columns)],
        "diff": diff.to_dict(),
    }


def _generate_workflow_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from alteryx2python.workflow_presets import preset_names, render_preset

    if args.spec:
        from alteryx2python.workflow_spec import load_workflow_spec
        spec = load_workflow_spec(args.spec)
        output = Path(args.output)
        if args.python_output and Path(args.python_output).resolve() == output.resolve():
            raise ValueError("Native workflow and Python output require different paths")
        if output.suffix.lower() != "." + spec.kind:
            raise ValueError("Output suffix must agree with graph kind")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(spec.to_xml(), encoding="utf-8")
        parsed = XmlWorkflowParser().parse(output)
        if args.python_output:
            _write_generated_workflow(parsed, Path(args.python_output))
        return {"command": "generate-workflow", "status": "ok", "workflow": str(output),
                "nodes": len(parsed.nodes), "edges": len(parsed.edges), "python_output": args.python_output,
                "unsupported_nodes": _unsupported_nodes(parsed), "native_semantics_proven": False}, 0
    presets = preset_names()
    if args.preset not in presets:
        return {"command": "generate-workflow", "status": "error", "error": f"unknown preset {args.preset!r}; available: {presets}"}, 2
    output = Path(args.output)
    if args.python_output and Path(args.python_output).resolve() == output.resolve():
        raise ValueError("Native workflow and Python output require different paths")
    csv_out = Path(args.csv_out).resolve() if args.csv_out else output.resolve().with_name(output.stem + "_native.csv")
    output.parent.mkdir(parents=True, exist_ok=True)
    xml = render_preset(args.preset, str(csv_out), seed=args.seed, rows=args.rows)
    output.write_text(xml, encoding="utf-8")
    parsed = XmlWorkflowParser().parse(output)
    if args.python_output:
        _write_generated_workflow(parsed, Path(args.python_output))
    return {
        "command": "generate-workflow",
        "status": "ok",
        "preset": args.preset,
        "workflow": str(output),
        "csv_out": str(csv_out),
        "seed": args.seed,
        "rows": args.rows,
        "nodes": len(parsed.nodes),
        "edges": len(parsed.edges),
        "tool_types": sorted({node.tool_type for node in parsed.nodes}),
    }, 0


def _run_native_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    workflow = Path(args.workflow)
    if args.watch_file:
        watch_file = Path(args.watch_file)
    else:
        parsed = XmlWorkflowParser().parse(workflow)
        sinks = [node for node in parsed.nodes if node.tool_type == "DbFileOutput"]
        if len(sinks) != 1:
            raise ValueError("--watch-file is required when the workflow has multiple or no file outputs")
        from alteryx2python.tools.dbfileoutput import _resolve_path
        config = sinks[0].config.get("normalized", {})
        watch_file = _resolve_path(str(config.get("file", "")).split("|||", 1)[0], config.get("base_dir"))
    result = run_native(workflow, watch_file, runner=args.runner, timeout=args.timeout)
    return {
        "command": "run-native",
        "status": "ok" if result.ok else result.status,
        "runner": result.runner,
        "detail": result.detail,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "watch_file": str(watch_file),
        "output_exists": watch_file.exists(),
    }, 0 if result.ok else 1


def _equivalence_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    workflow = Path(args.workflow)
    if args.per_node:
        if not args.output_dir:
            raise ValueError("--per-node requires --output-dir for immutable native evidence")
        from alteryx2python.equivalence import run_node_equivalence
        report = run_node_equivalence(workflow, Path(args.output_dir), Path(args.engine) if args.engine else None, args.timeout)
        report["command"] = "equivalence"
        return report, 0 if report["status"] == "match" else 1 if report["status"] == "mismatch" else 2
    report = run_equivalence(
        workflow,
        native_csv=Path(args.native_csv) if args.native_csv else None,
        oracle_csv=Path(args.oracle) if args.oracle else None,
        runner=args.runner,
        timeout=args.timeout,
    )
    report["command"] = "equivalence"
    exit_code = 0 if report.get("equivalent") is True else (1 if report.get("equivalent") is False else 2)
    return report, exit_code


def _equivalence_suite_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    presets = [name.strip() for name in args.presets.split(",")] if args.presets else None
    report = run_equivalence_suite(
        Path(args.out_dir),
        presets=presets,
        seed=args.seed,
        rows=args.rows,
        runner=args.runner,
    )
    report["command"] = "equivalence-suite"
    summary = report["summary"]
    exit_code = 1 if summary["mismatched"] else 2 if summary["native_blocked"] else 0
    return report, exit_code


def _read_answers(path):
    answers = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(answers, dict):
        raise ValueError("Answers file must contain a JSON object keyed by question name or node ID")
    return answers


def _tools_command(args):
    from alteryx2python.parity.coverage import coverage_report
    report = coverage_report(json.loads((Path(__file__).parent.parent / "docs/tools/official_inventory.json").read_text(encoding="utf-8")))
    if args.tool:
        report["tools"] = [item for item in report["tools"] if args.tool in {item["tool_type"], item["plugin_id"], item["name"]}]
        if not report["tools"]:
            raise ValueError(f"Unknown official tool: {args.tool}")
    for item in report["tools"]:
        metadata = TOOL_REGISTRY._registry.get(item["tool_type"])
        item["declared_input_anchors"] = list(metadata.input_anchors) if metadata else None
        item["declared_output_anchors"] = list(metadata.output_anchors) if metadata else None
    if args.output:
        _write_json_file(Path(args.output), report)
    return {"command": "tools", **report}, 0


def _write_json_file(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _workflow_export_command(args):
    from alteryx2python.workflow_spec import load_workflow_spec
    spec = load_workflow_spec(args.workflow)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(spec.to_json() + "\n", encoding="utf-8")
    return {"command": "workflow-export", "status": "ok", "output": str(output)}, 0


def _connection_spec(value):
    from alteryx2python.workflow_spec import EdgeSpec
    try:
        source, target = value.split("=", 1)
        a, out = source.split(":", 1)
        b, inp = target.split(":", 1)
    except ValueError as exc:
        raise ValueError("Connection must use ID:ANCHOR=ID:ANCHOR") from exc
    return EdgeSpec(a, b, out, inp, inp in {"Action", "Question", "Q", "Condition"})


def _workflow_edit_command(args):
    from alteryx2python.workflow_spec import NodeSpec, load_workflow_spec
    spec = load_workflow_spec(args.workflow)
    removed = set(args.remove_node)
    if removed - {node.node_id for node in spec.nodes}:
        raise ValueError("--remove-node references an unknown top-level node")
    spec.nodes = [node for node in spec.nodes if node.node_id not in removed]
    spec.edges = [edge for edge in spec.edges if edge.source not in removed and edge.target not in removed]
    for path in args.add_node:
        node = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        node["node_id"] = str(node["node_id"])
        spec.nodes.append(NodeSpec(**node))
    for value in args.disconnect:
        edge = _connection_spec(value)
        before = len(spec.edges)
        spec.edges = [current for current in spec.edges if (current.source, current.target, current.source_anchor, current.target_anchor) != (edge.source, edge.target, edge.source_anchor, edge.target_anchor)]
        if before == len(spec.edges):
            raise ValueError(f"Connection to disconnect does not exist: {value}")
    spec.edges.extend(_connection_spec(value) for value in args.connect)
    rendered = spec.to_xml()  # Validate before writing a destination.
    output = Path(args.output)
    if output.suffix.lower() != "." + spec.kind:
        raise ValueError("Output suffix must agree with graph kind")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(rendered, encoding="utf-8")
    return {"command": "workflow-edit", "status": "ok", "output": str(output), "nodes": len(spec.nodes), "edges": len(spec.edges)}, 0


def _node_template_command(args):
    from dataclasses import asdict
    from xml.etree import ElementTree as ET
    from alteryx2python.workflow_spec import NodeSpec
    workflow = XmlWorkflowParser().parse(Path(args.workflow))
    node = next((n for n in workflow.nodes if n.node_id == str(args.node)), None)
    if node is None:
        raise ValueError("Unknown node ID")
    element = next(n for n in ET.fromstring(workflow.source_xml).iter("Node") if n.get("ToolID") == node.node_id)
    template = NodeSpec(str(args.new_id) if args.new_id else node.node_id, node.tool_type, template_xml=ET.tostring(element, encoding="unicode"), source_dir=str(Path(args.workflow).resolve().parent))
    _write_json_file(Path(args.output), asdict(template))
    return {"command": "node-template", "status": "ok", "output": args.output, "tool_type": node.tool_type}, 0


def _validate_workflow_command(args):
    from alteryx2python.workflow_spec import load_workflow_spec
    spec = load_workflow_spec(args.workflow)
    workflow = XmlWorkflowParser().parse_xml(spec.to_xml(), Path(args.workflow))
    unsupported = _unsupported_nodes(workflow)
    return {"command": "validate-workflow", "status": "blocked" if args.require_executable and unsupported else "ok",
            "graph_valid": True, "native_semantics_proven": False, "unsupported_nodes": unsupported,
            "warnings": workflow.warnings}, 2 if args.require_executable and unsupported else 0


def _questions_command(args):
    from dataclasses import asdict
    from alteryx2python.runtime.app_config import list_questions
    return {"command": "questions", "status": "ok", "questions": [asdict(q) for q in list_questions(Path(args.workflow))]}, 0


def _configure_workflow_command(args):
    from xml.etree import ElementTree as ET
    from alteryx2python.runtime.app_config import configure_workflow, compile_workflow
    from alteryx2python.parity.manual import _native_review_copy
    import tempfile
    with tempfile.TemporaryDirectory(prefix="a2p-config-") as directory:
        temporary = Path(directory) / "resolved.yxmd"
        rewrites = _native_review_copy(Path(args.workflow).resolve(), temporary)
        if args.defaults_only:
            configured, values = configure_workflow(temporary, _read_answers(args.answers), apply=False)
        else:
            configured, values = compile_workflow(temporary, _read_answers(args.answers), native_value_targets=True)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(configured).write(output, encoding="utf-8", xml_declaration=True)
    return {"command": "configure-workflow", "status": "ok", "output": str(output), "bound_questions": list(values),
            "configuration_mode": "defaults-only" if args.defaults_only else "compiled-data-graph", "path_rewrites": rewrites}, 0


def _run_python_command(args):
    from alteryx2python.parity.manual import export_review_results
    output = Path(args.output_dir)
    output.mkdir(parents=True, exist_ok=False)
    workflow = XmlWorkflowParser().parse(Path(args.workflow))
    runtime = {"answers": _read_answers(args.answers)} if args.answers else None
    result = export_review_results(workflow, output, runtime_config=runtime)
    return {"command": "run-python", "status": result["status"], "failure": result["failure"],
            "output_dir": str(output), "nodes": len(result["nodes"])}, 0 if result["status"] == "success" else 2


def _proof_suite_command(args):
    from alteryx2python.proof_suite import run_proof_suite
    report = run_proof_suite(Path(args.cases), Path(args.out_dir), engine=Path(args.engine) if args.engine else None, timeout=args.timeout)
    summary = report["summary"]
    return {"command": "proof-suite", **report}, 1 if summary["mismatch"] else 2 if summary["blocked"] or summary["incomplete"] else 0


def _first_byte_difference(actual: bytes, expected: bytes) -> dict[str, Any] | None:
    for index, (actual_byte, expected_byte) in enumerate(zip(actual, expected)):
        if actual_byte != expected_byte:
            return {"index": index, "actual": actual_byte, "expected": expected_byte}
    if len(actual) != len(expected):
        return {"index": min(len(actual), len(expected)), "actual": None, "expected": None}
    return None


def _workflow_summary(workflow: Any) -> dict[str, Any]:
    return {
        "workflow_id": workflow.workflow_id,
        "workflow_name": workflow.workflow_name,
        "source_file": workflow.source_file,
        "node_count": len(workflow.nodes),
        "edge_count": len(workflow.edges),
        "classification": workflow.classification,
    }


def _workflow_paths(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    return sorted([*path.rglob("*.yxmd"), *path.rglob("*.yxwz"), *path.rglob("*.yxmc")])


def _generated_relative_path(sample_root: Path, workflow_path: Path) -> Path:
    if sample_root.is_file():
        relative = Path(workflow_path.name)
    else:
        relative = workflow_path.relative_to(sample_root)
    return relative.with_suffix(".py")


def _write_generated_workflow(workflow: Any, output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    code = PythonGenerator().generate(workflow)
    output_path.write_text(code + "\n", encoding="utf-8")
    return output_path


def _unsupported_nodes(workflow: Any) -> list[dict[str, Any]]:
    registered = set(TOOL_REGISTRY.list_tool_types())
    return [_node_summary(node) for node in workflow.nodes if not node.tool_type.startswith("Macro_") and
            (node.tool_type not in registered or TOOL_REGISTRY.get(node.tool_type).execution_profile == "unavailable")]


def _unsupported_tool_type_counts(generated: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in generated:
        for node in item["unsupported_nodes"]:
            tool_type = str(node["tool_type"])
            counts[tool_type] = counts.get(tool_type, 0) + 1
    return dict(sorted(counts.items(), key=lambda entry: (-entry[1], entry[0])))


def _node_summary(node: Any) -> dict[str, Any]:
    return {
        "node_id": node.node_id,
        "tool_type": node.tool_type,
        "tool_name": node.tool_name,
        "supported_status": node.supported_status,
        "input_anchors": [anchor.name for anchor in node.input_anchors],
        "output_anchors": [anchor.name for anchor in node.output_anchors],
    }


def _result_outputs(result: Any) -> dict[str, Any]:
    outputs: dict[str, Any] = {}
    for node_id, node_result in result.node_results.items():
        outputs[node_id] = {
            anchor: {
                "row_count": len(frame.index),
                "columns": [str(column) for column in frame.columns],
            }
            for anchor, frame in node_result.outputs.items()
        }
    return outputs


def _result_contract_evidence(result: Any) -> dict[str, Any]:
    return {
        node_id: node_result.contract_evidence.to_dict()
        for node_id, node_result in result.node_results.items()
        if node_result.contract_evidence is not None
    }


def _error_report(command: str | None, exc: Exception) -> dict[str, Any]:
    from alteryx2python.diagnostics import redact_diagnostic_xml

    return {
        "command": command or "unknown",
        "status": "error",
        "error": {
            "type": type(exc).__name__,
            "message": redact_diagnostic_xml(str(exc)),
            "traceback": redact_diagnostic_xml(traceback.format_exc()).splitlines(),
        },
    }


def _command_error_report(
    *,
    command: str,
    exc: Exception,
    workflow: Any,
    target_node: str,
    output_overrides: dict[str, str],
    context: WorkflowContext,
) -> dict[str, Any]:
    return {
        **_error_report(command, exc),
        "workflow": _workflow_summary(workflow),
        "target_node": target_node,
        "output_overrides": output_overrides,
        "context_warnings": list(context.warnings),
        "context_errors": list(context.errors),
        "diagnostics": list(context.diagnostics),
        "trace": context.execution_report(),
    }


def _batch_convert_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from alteryx2python.batch_convert import batch_convert
    from alteryx2python.portfolio import batch_xml_limit

    with batch_xml_limit(args.max_xml_mb * 1024**2):
        report = batch_convert(
            args.sources,
            args.output_dir,
            optimization_level=args.optimization_level,
            target=args.target,
            semantics=args.semantics,
            delivery_profile=args.delivery_profile,
            macro_roots=tuple(args.macro_root),
            jobs=args.jobs,
            verbose=args.verbose,
            platform=args.platform,
            resume=args.resume,
            cache_dir=args.cache_dir,
        )
    return report, 0 if report["status"] in {"completed", "completed_with_edits"} else 1


def _portfolio_stdout(report):
    if report['status'] == 'error':
        return {key: report[key] for key in ('command', 'status')} | {'error': {'type': report['error']['type']}}
    if report['status'] == 'interrupted':
        return {key: report[key] for key in ('command', 'status')}
    if report['command'] == 'batch-convert':
        keys = ('command', 'status', 'summary', 'semantics', 'optimization_levels', 'native_equivalence')
        return {key: report[key] for key in keys}
    return report


def _onboard_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from alteryx2python.platform_onboard import is_generated_package, onboard_batch, onboard_package

    options = {
        key: getattr(args, key)
        for key in ("platform", "workspace", "lakehouse", "files_root", "tables_root", "catalog",
                    "schema", "volume_root", "input_subdir", "output_subdir", "storage_mode", "build_wheel", "case_config")
    }
    if is_generated_package(args.source):
        report = onboard_package(args.source, args.output_dir, **options)
        return {**report, "output_dir": str(args.output_dir.resolve())}, 0
    report = onboard_batch(args.source, args.output_dir, **options)
    return report, 0 if report["status"] == "completed" else 1


def _verify_fabric_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from alteryx2python.fabric_mock import verify_fabric_deployment

    report = verify_fabric_deployment(
        args.source, args.input_dir, case_config=args.case_config, answers=args.answers,
        as_of=args.as_of, stale_output_dir=args.stale_output_dir,
    )
    return report, 0 if report["status"] == "match" else 1


def _format_fabric_verification(report: dict[str, Any]) -> str:
    if report.get("error"):
        return f"Fabric verification failed. {report['error']['message']}"
    return "\n".join([
        f"Fabric verification {report['status']} ({len(report['compared_outputs'])} compared outputs).",
        *(json.dumps(difference, ensure_ascii=False) for difference in report["differences"]),
    ])


def _format_onboard_summary(report: dict[str, Any]) -> str:
    if "error" in report:
        return f"Onboarding failed. {report['error']['message']}"
    output_dir = Path(report["output_dir"])
    if "summary" not in report:
        return f"Onboarded {report['workflow_name']} to {report['platform']}. {output_dir / 'deployment.json'}"
    summary = report["summary"]
    return (
        f"Onboarded {summary['onboarded']} workflow(s) to {report['platform']} "
        f"({summary['skipped']} skipped, {summary['failed']} failed). {output_dir / report['manifest']}"
    )


def _readable_command(args):
    from alteryx2python.generator.package_compiler import ModularPackageGenerator
    from alteryx2python.generator.readable import ReadablePythonGenerator, read_phase_one, workflow_from_dict
    from alteryx2python.input_bindings import parse_input_bindings
    source = Path(args.source)
    if source.suffix.lower() == '.py':
        workflow = read_phase_one(source)
    elif source.suffix.lower() == '.json':
        workflow = workflow_from_dict(json.loads(source.read_text(encoding='utf-8-sig')))
    else:
        workflow = XmlWorkflowParser().parse(source)
    answers = json.loads(Path(args.answers).read_text(encoding='utf-8-sig')) if args.answers else None
    constants = json.loads(Path(args.constants).read_text(encoding='utf-8-sig')) if args.constants else None
    fmt = getattr(args, 'format', 'auto')
    opt_level = getattr(args, 'optimization_level', 2)
    semantics = args.semantics
    verbose = bool(getattr(args, 'verbose', False))
    use_package = fmt == 'package' or (
        fmt == 'auto' and not str(args.output).lower().endswith('.py') and args.parameter_mode != 'reusable'
    )
    if use_package:
        destination = Path(args.output)
        if destination.is_dir() and any(destination.iterdir()) and not (destination / "manifest.json").exists():
            from alteryx2python.parity.presentation import fresh_package_path
            destination = fresh_package_path(destination, source)
        if verbose:
            print(
                f"[readable] Compiling {source} (optimization=-O{opt_level}, semantics={semantics}) -> {destination}",
                file=sys.stderr,
                flush=True,
            )
        artifact = ModularPackageGenerator().generate(
            workflow, answers=answers, constants=constants,
            parameter_mode='dynamic' if args.parameter_mode == 'reusable' else args.parameter_mode,
            delivery_profile=args.delivery_profile, log_event_ids=args.log_event,
            input_bindings=parse_input_bindings(args.bind_input),
            optimization_level=opt_level,
            target=args.target or "local",
            semantics=semantics,
            editable=semantics == "modern" and opt_level == 2,
        )
        from alteryx2python.generator.export_summary import package_summary
        summary = package_summary(artifact, workflow)
        paths = artifact.write(destination)
        return {**summary, 'phase': 2, 'format': 'package', 'package': str(destination.resolve()),
                'verbose': verbose, 'target': args.target or 'local',
                'optimization_level': opt_level, 'semantics': semantics,
                'files': [str(path.resolve()) for path in paths],
                'nodes': len(artifact.manifest['nodes']), 'native_equivalence': 'unverified'}, 0
    if args.target:
        raise ValueError("--target applies to package exports only")
    artifact = ReadablePythonGenerator().generate(workflow, answers=answers, constants=constants,
        parameter_mode=args.parameter_mode, delivery_profile=args.delivery_profile, log_event_ids=args.log_event,
        input_bindings=parse_input_bindings(args.bind_input), optimization_level=opt_level, semantics=semantics)
    paths = artifact.write(args.output)
    return {'status': 'generated', 'phase': 2, 'format': 'single-file',
            'optimization_level': opt_level, 'semantics': semantics,
            'files': [str(path.resolve()) for path in paths],
            'nodes': len(artifact.manifest['nodes']), 'native_equivalence': 'unverified'}, 0


def _benchmark_command(args):
    from alteryx2python.benchmark import build_benchmark, run_benchmark
    if args.action == 'build':
        source = build_benchmark(args.output, args.data)
        return {'status': 'built', 'source': str(source.resolve())}, 0
    if args.action == 'inventory':
        from alteryx2python.benchmark_inventory import build_inventory
        report = build_inventory(args.output, args.samples or ['D:/Alteryx/Samples/en'], args.source)
        return report, 0 if report['fully_covered'] else 2
    if not args.source:
        raise ValueError('benchmark run requires --source')
    answers = json.loads(Path(args.answers).read_text(encoding='utf-8-sig')) if args.answers else None
    return run_benchmark(args.source, args.output, answers=answers), 0


def _emit_report(report: dict[str, Any], log_path: str | None, *, display=None) -> None:
    payload = json.dumps(report, indent=2, sort_keys=True, default=str)
    print(display(report) if display is not None else payload)
    if log_path:
        path = Path(log_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload + "\n", encoding="utf-8")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
