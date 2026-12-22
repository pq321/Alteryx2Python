from __future__ import annotations

import argparse
import json
from pathlib import Path

from .coverage import coverage_report, refresh_inventory
from .runner import (
    capture_python,
    collect_native,
    compare_runs,
    execute_native,
    instrumented_path,
    prepare,
    verify_manifest,
    write_json,
)
from .samples import generate_samples


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Local Alteryx/Python per-node differential evidence"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    inventory = commands.add_parser("inventory")
    inventory.add_argument(
        "--output", type=Path
    )
    inventory.add_argument("--alteryx-dir", type=Path, help="Inventory the installed Designer instead of the current online list")
    coverage = commands.add_parser("coverage")
    coverage.add_argument(
        "--inventory", type=Path, default=Path("docs/tools/official_inventory.json")
    )
    coverage.add_argument("--output", type=Path, required=True)
    coverage.add_argument(
        "--require-mapped",
        action="store_true",
        help="Fail if any official identifier is unmapped",
    )
    samples = commands.add_parser("samples")
    samples.add_argument("--output-dir", type=Path, required=True)
    sample_kind = samples.add_mutually_exclusive_group()
    sample_kind.add_argument("--container-macro", action="store_true", help="Generate enabled and disabled nested-macro cases")
    sample_kind.add_argument("--control-log", action="store_true", help="Generate a Control Container log and trigger case")
    sample_kind.add_argument("--variable-events", action="store_true", help="Generate a case for variable binding and command events")
    sample_kind.add_argument("--fuzzy-keys", action="store_true", help="Generate Fuzzy Match key and pair cases")
    for command in ("prepare", "run"):
        item = commands.add_parser(command)
        item.add_argument("workflow", type=Path)
        item.add_argument("--output-dir", type=Path, required=True)
        item.add_argument("--answers", type=Path, help="JSON object of analytic-app answers")
        item.add_argument("--allow-event-command", action="append", default=[])
        item.add_argument("--instrumented-filename")
        if command == "run":
            item.add_argument("--engine", type=Path, required=True)
            item.add_argument("--timeout", type=float, default=120)
    collect = commands.add_parser("collect")
    collect.add_argument("directory", type=Path)
    collect.add_argument("--manual", action="store_true")
    collect.add_argument(
        "--refresh-python",
        action="store_true",
        help="Capture the current runtime against the unchanged source",
    )
    collect.add_argument(
        "--profile", choices=["behavioral", "strict"], default="behavioral"
    )
    attest = commands.add_parser(
        "attest", help="Record the native Designer outcome you observed"
    )
    attest.add_argument("directory", type=Path)
    attest.add_argument("--status", choices=["success", "failed"], required=True)
    attest.add_argument("--failed-node", action="append", default=[])
    attest.add_argument("--skipped-node", action="append", default=[])
    attest.add_argument("--reviewer", default="manual")
    attest.add_argument("--note", default="")
    review = commands.add_parser(
        "review-bundle",
        help="Generate corresponding Python and a manual checkpoint checklist",
    )
    review.add_argument("workflow", type=Path)
    review.add_argument("--output-dir", type=Path, required=True)
    review_check = commands.add_parser(
        "review-check",
        help="Validate filled review.json against captured Python results",
    )
    review_check.add_argument("directory", type=Path)
    replay = commands.add_parser("replay-macro", help="Replay a macro with attested native boundary inputs")
    replay.add_argument("directory", type=Path)
    replay.add_argument("caller_id")
    replay.add_argument("--output-dir", type=Path, required=True)
    delivery = commands.add_parser("verify-delivery", help="Verify generated Python against a prepared native workflow")
    delivery.add_argument("directory", type=Path)
    delivery.add_argument("--output-dir", type=Path, required=True)
    demo = commands.add_parser("prepare-record-id-demo", help="Prepare the installed Record ID sample and its CSV delivery")
    demo.add_argument("sample", type=Path)
    demo.add_argument("--output-dir", type=Path, required=True)
    amp_export = commands.add_parser("prepare-amp-export", help="Prepare a Designer workflow to export AMP probes as classic YXDB")
    amp_export.add_argument("directories", nargs="+", type=Path)
    browse = commands.add_parser("compare-browse", help="Compare Designer Browse Everywhere anchors with a Python -O0 package")
    browse.add_argument("workflow", type=Path)
    browse.add_argument("cache", type=Path)
    browse.add_argument("--install-bin", required=True, type=Path)
    browse.add_argument("--anchor", action="append", required=True, metavar="ID:ANCHOR")
    browse.add_argument("--output", required=True, type=Path)
    browse_probes = browse.add_mutually_exclusive_group()
    browse_probes.add_argument("--probe-directory", type=Path, help="Use verified native YXDB probes for incomplete anchors")
    browse_probes.add_argument("--prepare-probes", type=Path, help="Prepare a Designer case for incomplete anchors only")
    browse.add_argument("--designer-receipt", type=Path, help="Verify cache ownership against a Designer run receipt")
    browse.add_argument("--phase-one", action="store_true", help="Replay the legacy Phase 1 interpreter")
    scope = commands.add_parser("phase-one-scope", help="Report the selected palette and runtime profiles")
    scope.add_argument("--output", type=Path, required=True)
    scope.add_argument("--samples", type=Path, help="Scan an installed Designer sample directory for configured fixtures")
    matrix = commands.add_parser("phase-one-plan", help="Prepare installed Designer examples for the selected palette")
    matrix.add_argument("--samples", type=Path, required=True)
    matrix.add_argument("--output-dir", type=Path, required=True)
    matrix.add_argument("--limit", type=int)
    schema_sync = commands.add_parser("schema-sync", help="Inventory installed configuration definitions")
    schema_sync.add_argument("--alteryx-dir", type=Path, default=Path("D:/Alteryx"))
    schema_sync.add_argument("--output-dir", type=Path)
    schema_sync.add_argument("--tool")
    schema_sync.add_argument("--all-installed", action="store_true", help="Extract schemas for the full installed catalog")
    schema_ledger = schema_sync.add_mutually_exclusive_group()
    schema_ledger.add_argument("--historical-csv", type=Path)
    schema_ledger.add_argument("--refresh-ledger", action="store_true",
                               help="Refresh schema rows while preserving existing cases and receipts")
    outputs = commands.add_parser("check-outputs", help="Run synthetic Output Data cases in standalone Python and optionally Designer")
    outputs.add_argument("--work-dir", type=Path, required=True)
    native = outputs.add_mutually_exclusive_group()
    native.add_argument("--designer-pid", type=int)
    native.add_argument("--native-runs", type=Path)
    outputs.add_argument("--timeout", type=int, default=90)
    configs = commands.add_parser("check-configs", help="Replay observed configuration shapes on synthetic data")
    configs.add_argument("--profile", type=Path, required=True, help="Aggregate ZIP or configuration-patterns.json")
    configs.add_argument("--work-dir", type=Path, required=True)
    configs.add_argument("--designer-pid", type=int, help="Run new synthetic workflows in this Designer session")
    configs.add_argument("--native-runs", type=Path, action="append", default=[],
                         help="Reuse unchanged workflows from a trusted local capture (repeatable)")
    configs.add_argument("--limit", type=int, help="Top reproducible patterns by distinct workflow count")
    configs.add_argument("--observed-context", action="store_true",
                         help="Require a reproducible local topology from topology-patterns.json")
    configs.add_argument("--batch-size", type=int, default=48)
    configs.add_argument("--timeout", type=int, default=120)
    check_tool = commands.add_parser("check-tool", help="Check explicit configuration fixtures with strict compilation")
    check_tool.add_argument("tool")
    check_tool.add_argument("--cases", type=Path)
    check_tool.add_argument("--data-runs", type=Path, help="Use content-checked Classic YXDB source probes as inputs")
    check_tool.add_argument("--work-dir", type=Path, required=True)
    check_tool.add_argument("--strict-scaffold", action="store_true", help="Strict checks are always enforced")
    verify_tool = commands.add_parser("verify-tool", help="Execute checked cases in Designer and compare both stages")
    verify_tool.add_argument("tool")
    verify_tool.add_argument("--work-dir", type=Path, required=True)
    source = verify_tool.add_mutually_exclusive_group(required=True)
    source.add_argument("--designer-pid", type=int)
    source.add_argument("--native-runs", type=Path, help="Recompare unchanged, previously attested Designer runs")
    verify_tool.add_argument("--timeout", type=int, default=60)
    verify_tool.add_argument("--strict-scaffold", action="store_true", help="Strict checks are always enforced")
    update_ledger = commands.add_parser("update-ledger", help="Update coverage from intact strict verification receipts")
    update_ledger.add_argument("--ledger-dir", type=Path, default=Path("docs/coverage"))
    update_ledger.add_argument("--receipts", nargs="+", type=Path, default=[Path("reports")])
    args = parser.parse_args(argv)
    try:
        if args.command == "check-configs":
            from .config_replay import check_configs

            return check_configs(args)
        if args.command == "check-outputs":
            from .output_matrix import check_outputs

            return check_outputs(args.work_dir, designer_pid=args.designer_pid, native_runs=args.native_runs, timeout=args.timeout)
        if args.command == "update-ledger":
            from .ledger import attest_ledger_from_receipts

            report = attest_ledger_from_receipts(args.ledger_dir, args.receipts)
            print(json.dumps(report, ensure_ascii=False))
            return 0 if report["status"] == "updated" else 1
        if args.command == "check-tool":
            from .scaffold import check_tool

            definition = args.cases or Path("tests/fixtures/tool_matrix") / args.tool / "cases.json"
            report = check_tool(args.tool, definition, args.work_dir, data_runs=args.data_runs)
            print(json.dumps({"status": report["status"], "workflows": len(report["checks"])}))
            return 0
        if args.command == "verify-tool":
            from .scaffold import verify_tool

            report = verify_tool(
                args.tool, args.work_dir, args.designer_pid, timeout=args.timeout, native_directory=args.native_runs,
            )
            print(json.dumps({key: value for key, value in report.items() if key != "evidence"}, ensure_ascii=False))
            return 0 if report["status"] == "match" else 1
        if args.command == "schema-sync":
            from .schema_registry import sync_schemas

            installed = None
            if args.all_installed:
                from .installed_inventory import installed_inventory

                installed = installed_inventory(args.alteryx_dir)
            if args.output_dir is None:
                args.output_dir = Path("reports/installed-contracts/schemas" if installed else "docs/coverage/schemas")
            report = sync_schemas(args.alteryx_dir, args.output_dir, tool_type=args.tool, installed=installed)
            if installed and args.tool is None:
                from .installed_contracts import summarize_installed_contracts

                kinds = {row["tool_type"] for row in installed["tools"]}
                report.update(summarize_installed_contracts(installed, args.output_dir, tool_types=kinds))
            if args.historical_csv:
                from .ledger import sync_ledger_from_schemas

                report["ledger"] = sync_ledger_from_schemas(
                    args.output_dir.parent,
                    historical_csv=args.historical_csv.read_text(encoding="utf-8-sig"),
                )
            elif args.refresh_ledger:
                from .ledger import refresh_schema_ledger

                report["ledger"] = refresh_schema_ledger(args.output_dir.parent)
            print(json.dumps(report, ensure_ascii=False))
            return int(bool(report["unresolved_tools"]))
        if args.command == "prepare-record-id-demo":
            from .delivery import prepare_record_id_demo

            print(json.dumps(prepare_record_id_demo(args.sample, args.output_dir), ensure_ascii=False))
            return 0
        if args.command == "verify-delivery":
            from .delivery import verify_delivery

            result = verify_delivery(args.directory, args.output_dir)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["status"] == "match" else 1
        if args.command == "prepare-amp-export":
            from .amp_export import prepare_amp_export

            print(json.dumps([prepare_amp_export(directory) for directory in args.directories], ensure_ascii=False))
            return 0
        if args.command == "compare-browse":
            from .browse_everywhere import compare_browse

            result = compare_browse(args.workflow, args.cache, args.install_bin, args.anchor, args.output,
                                    phase_one=args.phase_one, probe_directory=args.probe_directory,
                                    designer_receipt=args.designer_receipt)
            summary = {"status": result["status"], "report": str(args.output.resolve())}
            if args.prepare_probes is not None and result["probe_targets"]:
                if args.prepare_probes.exists():
                    raise ValueError("Targeted probes require a fresh output directory")
                manifest = prepare(args.workflow, args.prepare_probes, include_probes=False,
                                   probe_targets=tuple(result["probe_targets"]), capture_reference=False)
                plan = args.prepare_probes / "designer-plan.json"
                write_json(plan, [{"status": "ready",
                                   "workflow": str(instrumented_path(args.prepare_probes, manifest).resolve()),
                                   "run_dir": str(args.prepare_probes.resolve())}])
                summary["probe_plan"] = str(plan.resolve())
            print(json.dumps(summary))
            return int(result["status"] != "match")
        if args.command == "phase-one-plan":
            from .matrix import prepare_sample_matrix

            if args.limit is not None and args.limit < 1:
                raise ValueError("Sample limit must be positive")
            summary = prepare_sample_matrix(args.samples, args.output_dir.resolve(), limit=args.limit)
            print(json.dumps(summary, ensure_ascii=False))
            return 0 if summary["ready"] else 1
        if args.command == "phase-one-scope":
            from .scope import phase_one_scope

            report = phase_one_scope(args.samples)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            write_json(args.output, report)
            print(json.dumps({"tool_count": report["tool_count"], "output": str(args.output)}))
            return 0
        if args.command == "replay-macro":
            from .macro_replay import prepare_macro_replay

            result = prepare_macro_replay(args.directory, args.caller_id, args.output_dir)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["status"] == "match" else 1
        if args.command in {"attest", "review-bundle", "review-check"}:
            from .manual import attest_native, create_review_bundle, check_review_bundle

            if args.command == "attest":
                result = attest_native(
                    args.directory,
                    args.status,
                    failed_nodes=args.failed_node,
                    skipped_nodes=args.skipped_node,
                    reviewer=args.reviewer,
                    note=args.note,
                )
            elif args.command == "review-bundle":
                result = create_review_bundle(args.workflow, args.output_dir)
            else:
                result = check_review_bundle(args.directory)
            print(json.dumps(result, ensure_ascii=False))
            return (
                1
                if args.command == "review-check" and result["status"] != "match"
                else 0
            )
        if args.command == "inventory":
            if args.alteryx_dir is not None:
                from .installed_inventory import installed_inventory

                result = installed_inventory(args.alteryx_dir)
                output = args.output or Path("reports/installed-contracts/inventory.json")
                output.parent.mkdir(parents=True, exist_ok=True)
                write_json(output, result)
            else:
                output = args.output or Path("docs/tools/official_inventory.json")
                result = refresh_inventory(output)
            print(
                json.dumps({"tools": len(result["tools"]), "output": str(output)})
            )
            return 0
        if args.command == "coverage":
            report = coverage_report(
                json.loads(args.inventory.read_text(encoding="utf-8"))
            )
            args.output.parent.mkdir(parents=True, exist_ok=True)
            write_json(args.output, report)
            print(
                json.dumps(
                    {key: value for key, value in report.items() if key != "tools"}
                )
            )
            return 1 if args.require_mapped and report["missing_rows"] else 0
        if args.command == "samples":
            generator = generate_samples
            if args.control_log:
                from .samples import generate_control_log_sample

                generator = generate_control_log_sample
            elif args.container_macro:
                from .samples import generate_container_macro_samples

                generator = generate_container_macro_samples
            elif args.variable_events:
                from .samples import generate_variable_event_sample

                generator = generate_variable_event_sample
            elif args.fuzzy_keys:
                from .samples import generate_fuzzy_key_samples

                generator = generate_fuzzy_key_samples
            print(json.dumps([str(path) for path in generator(args.output_dir)]))
            return 0
        if args.command in {"prepare", "run"}:
            answers = json.loads(args.answers.read_text(encoding="utf-8-sig")) if args.answers else None
            if args.answers and not isinstance(answers, dict):
                raise ValueError("App answers must be a JSON object")
            manifest = prepare(
                args.workflow, args.output_dir, answers=answers, event_commands=tuple(args.allow_event_command),
                instrumented_filename=args.instrumented_filename,
            )
            if args.command == "prepare":
                print(
                    json.dumps(
                        {
                            "status": "prepared",
                            "workflow": str(instrumented_path(args.output_dir, manifest)),
                        }
                    )
                )
                return 0
            execute_native(args.output_dir, args.engine, args.timeout)
            directory = args.output_dir
        else:
            directory = args.directory
            if args.refresh_python:
                manifest = verify_manifest(directory)
                write_json(
                    directory / "python.json",
                    capture_python(
                        Path(manifest["source"]), answers=manifest.get("answers"),
                        event_commands=tuple(manifest.get("event_commands_sha256", {})),
                        log_event_ids=manifest.get("log_event_ids", ()),
                    ),
                )
        native = collect_native(directory, manual=getattr(args, "manual", False))
        write_json(directory / "native.json", native)
        python = json.loads((directory / "python.json").read_text(encoding="utf-8"))
        report = compare_runs(
            native, python, profile=getattr(args, "profile", "behavioral")
        )
        write_json(directory / "comparison.json", report)
        print(
            json.dumps(
                {
                    "status": report["status"],
                    "issues": report["issues"],
                    "report": str(directory / "comparison.json"),
                }
            )
        )
        return 0 if report["status"] == "match" else 1
    except Exception as exc:
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
