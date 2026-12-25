"""Four presentation commands backed by recorded migration evidence."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime
from html import escape
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from urllib.parse import quote
import warnings
from uuid import uuid4

from alteryx2python.yxdb_amp import UnsupportedAmpFeature, YxdbAmpFormatError

from .amp_export import EXPORT_DIR, _is_amp, native_probe_path, prepare_amp_export
from .designer_evidence import designer_outcome, record_designer_evidence
from .diagnostic_brief import write_diagnostic_brief
from .migration import launch_designer, launch_designer_plan, prepare_migration, resume_migration
from .output_comparison import build_output_comparison
from .path_access import PathAccessError, format_path_issue, record_path_issue
from .runner import file_hash, read_yxdb, verify_manifest, workbook_folders, write_json
from .table_reports import checkpoint_tool_label
from .target_delivery import verify_target_delivery, verify_target_receipt


def add_parser(subparsers, handler):
    demo = subparsers.add_parser("demo", help="Inspect, run Designer, compare, and present a migration")
    steps = demo.add_subparsers(dest="step", required=True)
    from alteryx2python.generator.business_layout import TARGETS

    convert = steps.add_parser("convert", help="Export an optimized Python package without running Designer")
    convert.add_argument("workflow", nargs="?", type=Path, help="Saved workflow, or omit after inspect")
    convert.add_argument("--output-dir", "--output", type=Path, help="Parent folder for the new workflow package")
    convert.add_argument("--target", choices=TARGETS, default="local", help="Adapters to include (default local)")
    convert.add_argument("--answers", type=Path, help="JSON with non-secret parameter defaults")
    convert.add_argument("--case", type=Path, help="Reuse verified input snapshots from a matching prepared case")
    convert.add_argument("--semantics", choices=["modern", "strict"], default="modern",
                         help="Preserve Unicode and full text by default. Use strict for legacy field widths.")
    convert.add_argument("--bind-input", action="append", default=[], metavar="NODE_ID=PATH")
    convert.add_argument("--macro-root", type=Path, action="append", default=[])
    convert.add_argument("-v", "--verbose", action="store_true", help="List configuration items to review")
    inspect = steps.add_parser("inspect", help="Choose or inspect a workflow and start a presentation case")
    inspect.add_argument("workflow", nargs="?")
    inspect.add_argument("--run", action="store_true", help="Also diagnose independent branches with current data")
    inspect.add_argument("-v", "--verbose", action="store_true", help="Include detailed checks and report paths")
    inspect.add_argument("--answers", type=Path, help="App answers JSON for preflight and default export parameters")
    inspect.add_argument("--macro-root", type=Path, action="append", default=[], help="Additional macro search directory")
    inspect.add_argument("--output-dir", type=Path, metavar="PATH",
                         help="Parent directory for this inspection and its migration case")
    inspect.add_argument("--archive", action="store_true",
                         help="Create a timestamped inspection if the workflow folder already exists")
    designer = steps.add_parser("designer", help="Stage the inspected workflow and run it in Designer")
    designer.add_argument("--answers", type=Path)
    designer.add_argument("--log-event", action="append", default=[], metavar="ID")
    designer.add_argument("--allow-event-command", action="append", default=[], metavar="PATH")
    designer.add_argument("--allow-command", action="append", metavar="PATH",
                          help="Optionally restrict Run Command tools to listed executables")
    designer.add_argument("--designer-pid", type=int)
    designer.add_argument("--designer-launcher", type=Path)
    designer.add_argument("--app-launch", choices=["auto", "wand", "options"], default="auto")
    designer.add_argument("--prepare-only", action="store_true")
    mode = designer.add_mutually_exclusive_group()
    mode.add_argument("--target", action="store_true",
                      help="Prepare an output-only case for direct target comparison (default)")
    mode.add_argument("--legacy", action="store_true",
                      help="Prepare a case for the frozen Phase 1 comparison path")
    mode.add_argument("--probes", action="store_true",
                      help="Prepare a legacy comparison case with intermediate YXDB probes")
    mode.add_argument("--trace-order", action="store_true",
                      help="Archive a new direct comparison with local YXDB captures around Join Multiple and Unique")
    designer.add_argument("--fast", action="store_true",
                          help="Default mode: skip intermediate node probes and compare final outputs directly")
    designer.add_argument("--reprompt", action="store_true",
                          help="Re-enter App answers and logging event choices instead of reusing the saved profile")
    designer.add_argument("--archive", action="store_true",
                          help="Use a timestamped case folder even for the first run")
    designer.add_argument("--timeout", type=int, default=600, metavar="SECONDS",
                          help="Designer automation timeout in seconds (5 to 3600, default: 600)")
    designer.add_argument("--case", type=Path, help="Launch an already prepared case")
    designer.add_argument("-v", "--verbose", action="store_true", help="Print step-by-step diagnostic progress")
    compare = steps.add_parser("compare", help="Compare Designer output with the standalone target")
    compare.add_argument("node", nargs="?", help="Alteryx Tool ID to highlight")
    compare.add_argument("--anchor", help="Anchor to highlight for the selected node")
    compare.add_argument("--outcome", choices=["success", "failed"])
    compare.add_argument("--failed-node", action="append", default=[])
    compare.add_argument("--skipped-node", action="append", default=[])
    compare.add_argument("--case", type=Path)
    compare.add_argument("--semantics", choices=["modern", "strict"], default="modern",
                         help="Generate modern Python by default. Use strict for legacy field widths.")
    compare.add_argument("--package-target", choices=TARGETS, default="local",
                         help="Include the selected deployment adapters in the compared target package")
    compare.add_argument("--target", action="store_true",
                         help="Use direct target comparison with a previously prepared case")
    compare.add_argument("--skip-amp-probes", action="store_true",
                         help="Skip AMP node probes and compare final outputs directly")
    compare.add_argument("--archive", action="store_true",
                         help="Use a timestamped compare folder or keep prior legacy delivery folders")
    compare.add_argument("--timeout", type=int, default=600, metavar="SECONDS",
                         help="Timeout per standalone Python target run (default: 600)")
    compare.add_argument("--amp-timeout", type=int, default=600, metavar="SECONDS",
                         help="Designer timeout per AMP export batch (5 to 3600 seconds)")
    compare.add_argument("-v", "--verbose", action="store_true",
                         help="Print live stage progress, timings, file sizes, and failure log details")
    deliver = steps.add_parser("deliver", help="Show the verified target package and open an output")
    deliver.add_argument("node", nargs="?", help="Node ID to locate in the generated script")
    deliver.add_argument("--paths-only", action="store_true")
    deliver.add_argument("--case", type=Path)
    deliver.add_argument("-v", "--verbose", action="store_true", help="Print verification notes and diagnostics")
    demo.set_defaults(func=handler)


def _read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _save_latest(state_file, data):
    temporary = state_file.with_name(f".latest-{uuid4().hex}.json")
    write_json(temporary, data)
    temporary.replace(state_file)


def _workflow_slug(stem):
    slug = re.sub(r'[\s<>:"/\\|?*\x00-\x1f\x7f-\x9f]+', "-", stem)
    slug = re.sub(r"([-_])[-_]+", r"\1", slug).strip(".-_")[:60].rstrip(".-_")
    if re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", slug.partition(".")[0].upper()):
        slug = "_" + slug[:59].rstrip(".-_")
    return slug or "workflow"


def _archive_path(path):
    name = f"{path.name}-{datetime.now():%Y%m%d-%H%M%S}"
    candidate = path.with_name(name)
    suffix = 2
    while os.path.lexists(candidate):
        candidate = path.with_name(f"{name}-{suffix}")
        suffix += 1
    return candidate


def fresh_package_path(parent, source):
    destination = parent / _workflow_slug(source.stem)
    return _archive_path(destination) if os.path.lexists(destination) else destination


def _remove_readonly(remove, filename, error):
    if os.name != "nt" or not isinstance(error[1], PermissionError) or os.stat(filename).st_mode & stat.S_IWRITE:
        raise error[1]
    os.chmod(filename, stat.S_IWRITE)
    remove(filename)


@contextmanager
def _refresh_directory(path):
    """Give a writer a fresh path and restore the previous directory on failure."""
    previous = path.with_name(f".{path.name}-refresh")
    try:
        previous.mkdir()
    except FileExistsError as error:
        raise ValueError(f"A refresh is already in progress for {path} ({previous})") from error
    backup = previous / "original"
    try:
        refreshing = os.path.lexists(path)
        if refreshing:
            metadata = path.lstat()
            reparse_point = getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            if reparse_point or not stat.S_ISDIR(metadata.st_mode):
                raise ValueError(f"Cannot replace this directory: {path}")
            try:
                path.rename(backup)
            except PermissionError as error:
                raise PermissionError(
                    f"Cannot refresh {path} because a file or folder inside it is open in another program "
                    f"(e.g. Alteryx Designer, Excel, VS Code, or File Explorer). "
                    f"Close open files under {path} and retry, or pass --archive to write a new timestamped folder."
                ) from error
        try:
            yield refreshing
        except BaseException:
            if refreshing:
                if os.path.lexists(path):
                    path.rename(previous / "failed")
                backup.rename(path)
            raise
    except BaseException:
        if not backup.exists():
            shutil.rmtree(previous, onerror=_remove_readonly)
        raise
    else:
        shutil.rmtree(previous, onerror=_remove_readonly)


def format_result(args, report, exit_code):
    """Give every terminal result, including an exception, one step and verdict."""
    step = args.step
    if step == "convert":
        if exit_code:
            reason = report.get("error", {}).get("message") or report.get("display", "Unknown error")
            return f"[CONVERT] FAILED\n{getattr(args, 'stage', 'Selecting workflow')}: {reason}"
        verdict = "NEEDS EDIT" if report.get("manual_steps") else "SUCCESS"
        return f"[CONVERT] {verdict}\n" + report["display"]
    number = ("inspect", "designer", "compare", "deliver").index(step) + 1
    status = report.get("status")
    verdict = "FAILED" if exit_code else "OK"
    if error := report.get("error"):
        stage = getattr(args, "stage", None)
        message = error["message"] or error["type"]
        if re.match(r"Unsupported native Action destination: [0-9]+(?=\s|$)", message):
            reason, separator, details = message.partition("\n")
            hint = "The Action specifies only a tool. Select its target configuration field in Designer."
            message = f"{reason}\n{hint}{separator}{details}"
        body = f"{stage}: {message}" if stage else message
    else:
        body = report["display"]
        if report.get("business_pass") and report.get("comparison_scope") == "outputs_from_failed_app":
            verdict = "PASSED WITH APP WARNING"
        elif exit_code and status == "match" and report.get("comparison_scope") == "outputs_from_failed_app":
            verdict = "FILES MATCHED WITH RUN ERROR"
        elif status == "coarse_match" and "business_pass" in report:
            verdict = "PASSED WITH DIFFERENCES" if report["business_pass"] else "FAILED"
        elif status in {"cancelled", "needs_review", "blocked", "incomplete", "mismatch", "coarse_match"}:
            verdict = status.replace("_", " ").upper()
        elif step == "designer":
            if not exit_code and report.get("designer", {}).get("app_outcome") == "failed":
                verdict = "OUTPUTS WITH APP WARNING"
            elif report.get("designer", {}).get("status") == "blocked":
                verdict = "BLOCKED"
            elif report.get("designer", {}).get("status") == "partial_outputs":
                verdict = "PARTIAL"
            elif args.prepare_only:
                verdict = "PREPARED"
    header = f"[{number}/4 {step.upper()}] {verdict}"
    separator = " | " if step == "compare" and "native_vs_phase_one" in report else "\n"
    return header + separator + body


def _inspect_display(report, verbose, format_inspect):
    from alteryx2python.diagnostics import python_call_location

    workflow = report["workflow"]
    lines = [format_inspect(report)] if verbose else [
        f'Workflow: {Path(workflow["source_file"]).name}',
        f'Graph: {workflow["node_count"]} nodes, {workflow["edge_count"]} connections',
        f'Phase 2 compile: {report["phase_two"]["status"]} | Designer: not run',
        report["diagnostic_summary"],
    ]
    if not verbose:
        if report.get("question_error"):
            lines.append(f'App questions: {report["question_error"]}')
        for issue in report["blockers"][:3]:
            reason = issue.get("reason") or issue.get("message") or issue.get("code")
            site = f'Tool {issue["node_id"]}' if issue.get("node_id") else "Conversion"
            site += python_call_location(issue)
            lines.append(f"{site}: {reason}")
        lines.append(f'Blocker details: {report["blocker_details_report"]}')
    warnings = report.get("output_configuration_warnings", [])
    lines.extend(warnings if verbose else warnings[:3])
    outputs = report.get("dynamic_outputs", [])
    unsupported = [out for out in outputs if out["capture_issue"]]
    for out in unsupported[:3]:
        lines.append(f'Designer capture blocked at Output Data {out["node_id"]}: {out["capture_issue"]}')
    if outputs and not unsupported:
        lines.append(f"Dynamic XLSX outputs: {len(outputs)}. Designer resolves filenames in Step 2.")
    if not verbose:
        lines.append(f'Reports: {Path(report["inspect_report"]).parent}')
    if report["status"] == "completed" and not unsupported:
        lines.append("Next: demo convert (export Python) or demo designer (verify outputs)")
    elif unsupported and report["phase_two"]["status"] == "compiled":
        lines.append("Python export is available with demo convert. Resolve capture issues before Designer verification.")
    else:
        lines.append("Review the issues above before running Designer.")
    return "\n".join(lines), bool(unsupported)


def run(args, inspect_workflow, format_inspect):
    root = (Path.home() / "Downloads" / "Alteryx2Python" if os.name == "nt" else Path("reports")).resolve()
    state_file = root / "demo" / "latest.json"
    if args.step == "convert":
        from .conversion import convert

        latest = _read(state_file) if not args.workflow and state_file.is_file() else {}
        if args.case and not args.workflow:
            latest = {"workflow": _read(args.case / "native" / "manifest.json")["original_source"]}
        if not args.workflow and not latest.get("workflow"):
            raise ValueError("Specify a workflow path or run inspect first.")
        source = Path(args.workflow or latest["workflow"]).resolve(strict=True)
        slug = _workflow_slug(source.stem)
        parent = (args.output_dir or root / "packages").resolve()
        parent.mkdir(parents=True, exist_ok=True)
        destination = fresh_package_path(parent, source)
        profile_file = Path(latest.get("profile") or root / "demo-inspect" / slug / "profile.json")
        profile = _read(profile_file) if profile_file.is_file() else None
        return convert(args, source, destination, profile)
    if args.step == "inspect":
        workflow = args.workflow
        if workflow is None:
            from alteryx2python.cli import _pick_inspection_workflow

            workflow = _pick_inspection_workflow()
            if workflow is None:
                report = {"command": "inspect", "status": "cancelled"}
                return {**report, "display": format_inspect(report)}, 0

        inspection_parent = (args.output_dir or root / "demo-inspect").resolve()
        inspection = inspection_parent / _workflow_slug(Path(workflow).stem)
        inspection_parent.mkdir(parents=True, exist_ok=True)
        # The inspection writer requires a fresh directory. Publish only its reports into the workflow folder.
        with TemporaryDirectory(prefix=".inspect-", dir=inspection_parent) as staging:
            staged = Path(staging) / "reports"
            report, status = inspect_workflow(argparse.Namespace(
                workflow=workflow, summary=True, compact=False, output_dir=staged, run=getattr(args, "run", False),
                answers=getattr(args, "answers", None), macro_root=getattr(args, "macro_root", ()),
            ))
            if getattr(args, "archive", False):
                base = inspection
                while True:
                    try:
                        inspection.mkdir()
                    except FileExistsError:
                        inspection = _archive_path(base)
                    else:
                        break
            else:
                inspection.mkdir(exist_ok=True)
            source = Path(report["workflow"]["source_file"])
            profile_path = inspection / "profile.json"
            source_hash = file_hash(source)
            from .conversion import saved_answers

            defaults = {}
            if getattr(args, "answers", None):
                defaults = saved_answers(report["questions"], _read(args.answers))
            elif profile_path.is_file():
                previous = _read(profile_path)
                if previous.get("sha256") == source_hash and previous.get("workflow") == str(source):
                    defaults = saved_answers(report["questions"], previous.get("answers") or previous.get("defaults") or {})
            write_json(staged / profile_path.name, {
                "workflow": str(source),
                "sha256": source_hash,
                "inspection": str(inspection),
                "answers": None,
                "defaults": defaults,
                "macro_roots": [str(path.resolve()) for path in getattr(args, "macro_root", ())],
                "log_event_ids": None,
                "probe_mode": "outputs_only",
                "case": None,
            })
            for key in ("inspect_report", "audit_report", "blocker_details_report"):
                staged_report = Path(report[key])
                published = inspection / staged_report.name
                staged_report.replace(published)
                report[key] = str(published)
            (staged / profile_path.name).replace(profile_path)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        _save_latest(state_file, {
            "workflow": str(source), "sha256": source_hash,
            "inspection": str(inspection), "profile": str(profile_path),
        })
        display, blocked = _inspect_display(report, args.verbose, format_inspect)
        if blocked:
            report["status"], status = "blocked", 2
        return {**report, "display": display}, status
    state = _read(state_file) if state_file.is_file() else {}
    if args.step == "designer":
        args.stage = "Preparing case (Designer not launched)"
        return _designer(args, state_file, state)
    if not args.case and state.get("inspection"):
        failure = Path(state["inspection"]) / "last-designer-failure.json"
        if failure.is_file():
            raise ValueError(f"The latest Designer preparation failed. Run demo designer again. Details: {failure}")
    case_value = args.case or state.get("case")
    if case_value is None:
        raise ValueError("Run demo designer first, or supply --case.")
    case = Path(case_value).resolve()
    if args.step == "compare":
        args.stage = "Checking Designer evidence"
        try:
            return _compare(args, case)
        except Exception:
            # Preserve reports, without silently selecting an older run for delivery.
            selection = case / "presentation-result.json"
            if selection.is_file():
                selection.replace(case / "previous-presentation-result.json")
            raise
    args.stage = "Checking comparison and delivery files"
    return _deliver(args, case)


def _show_path_warnings(case):
    report = case / "path-issues.json"
    if report.is_file():
        for issue in _read(report):
            if issue["severity"] == "warning":
                print("Path warning: " + format_path_issue(issue), file=sys.stderr, flush=True)
    return report


def _designer(args, state_file, state):
    verbose = args.verbose
    trace_order = getattr(args, "trace_order", False)
    if trace_order and (args.case is not None or args.fast):
        raise ValueError("--trace-order requires a new case without --fast")
    if args.case is not None:
        case = args.case.resolve()
        result = _read(case / "migration.json")
        state_file.parent.mkdir(parents=True, exist_ok=True)
        if result.get("status") == "incomplete":
            raise ValueError(result.get("failure", {}).get("message") or "Incomplete case. Run demo designer again.")
    else:
        if "workflow" not in state:
            raise ValueError("Run demo inspect <workflow> first.")
        source = Path(state["workflow"])
        if file_hash(source) != state["sha256"]:
            raise ValueError("Workflow changed since inspection. Run demo inspect again.")
        inspection = Path(state["inspection"])
        profile_path = Path(state.get("profile") or (inspection / "profile.json"))
        profile = _read(profile_path) if profile_path.is_file() else {
            "workflow": str(source), "sha256": state["sha256"], "inspection": str(inspection),
        }
        reprompt = bool(getattr(args, "reprompt", False))
        archive = trace_order or bool(getattr(args, "archive", False))
        include_probes = bool(getattr(args, "probes", False)) and not bool(getattr(args, "fast", False))
        target_backend = not (getattr(args, "legacy", False) or getattr(args, "probes", False))
        case = inspection / "case"
        if archive:
            case = _archive_path(case)
        saved = _read(inspection / "inspect.json")
        is_app = source.suffix.lower() == ".yxwz"

        if args.log_event:
            event_ids = list(args.log_event)
        elif not reprompt and profile.get("log_event_ids") is not None:
            event_ids = list(profile["log_event_ids"])
            if event_ids and verbose:
                print(f"Reusing saved logging event IDs from profile: {', '.join(event_ids)}",
                      file=sys.stderr, flush=True)
        else:
            event_ids = _choose_logging_events(source, interactive=reprompt)

        if args.answers:
            supplied_answers = _read(args.answers)
            interactive_answers = False
        elif is_app and not reprompt and isinstance(profile.get("answers"), dict):
            supplied_answers = dict(profile["answers"])
            interactive_answers = False
            print("Reusing saved App answers (--reprompt to change).",
                  file=sys.stderr, flush=True)
        else:
            supplied_answers = None
            interactive_answers = is_app and bool(saved.get("questions"))

        if verbose:
            print(f"Preparing case: {case}", file=sys.stderr, flush=True)
        failure = inspection / "last-designer-failure.json"
        with nullcontext(False) if archive else _refresh_directory(case) as refreshing:
            # Designer can still have the prior instrumented workflow open under its original name.
            instrumented_filename = f"instrumented-{uuid4().hex[:12]}{source.suffix.lower()}" if refreshing else None
            try:
                result = prepare_migration(
                    source, case, supplied=supplied_answers,
                    interactive=interactive_answers, instrumented_filename=instrumented_filename,
                    event_commands=tuple(args.allow_event_command), log_event_ids=event_ids,
                    include_probes=include_probes, tool_commands=args.allow_command,
                    target_backend=target_backend, trace_order=trace_order,
                )
            except Exception as error:
                # A refresh can restore an older case. Keep this attempt separate
                # so the restored profile and its answers still belong together.
                diagnostic = {
                    "source": str(source), "sha256": state["sha256"], "error": str(error),
                    "previous_case_retained": refreshing,
                }
                for filename in ("answers.json", "path-issues.json"):
                    if (case / filename).is_file():
                        diagnostic[filename] = _read(case / filename)
                write_json(failure, diagnostic)
                note = "\nPrevious case retained." if refreshing else ""
                raise ValueError(
                    f"{error}{note}\nAttempt details: {failure}\n"
                    "To export Python without staging inputs, run: python -m alteryx2python convert"
                ) from error

            if (case / "answers.json").is_file():
                profile["answers"] = _read(case / "answers.json")
            elif supplied_answers is not None:
                profile["answers"] = supplied_answers
            profile["log_event_ids"] = list(event_ids)
            profile["probe_mode"] = _read(case / "native" / "manifest.json")["probe_mode"]
            profile["case"] = str(case)
            write_json(profile_path, profile)
            _save_latest(state_file, {**state, "case": str(case), "profile": str(profile_path)})
            failure.unlink(missing_ok=True)
    try:
        manifest = verify_manifest(case / "native")
    except PathAccessError as error:
        record_path_issue(case, error.issue)
        raise
    if args.case is not None:
        _save_latest(state_file, {**state, "case": str(case)})
        if state.get("inspection"):
            failure = Path(state["inspection"]) / "last-designer-failure.json"
            if failure.is_file():
                failure.replace(failure.with_name("previous-designer-failure.json"))
    lines = [f"Case: {case}"] if verbose else []
    if manifest.get("trace_order"):
        lines.append(f"Order trace: {len(manifest['probes'])} local YXDB captures. Extra outputs can affect AMP order.")
    warnings = manifest.get("excel_input_warnings", [])
    lines.extend(f"Warning: {warning}" for warning in (warnings if verbose else warnings[:3]))
    if not verbose and len(warnings) > 3:
        lines.append(f"All {len(warnings)} Excel warnings: {case / 'native' / 'manifest.json'}")
    if manifest.get("excluded_email"):
        lines.append("Email excluded from Designer capture. The Python package defaults to local drafts.")
    path_report = _show_path_warnings(case)
    if path_report.is_file():
        lines.append(f"Path diagnostics: {path_report}")
    if result.get("phase_two_failure"):
        lines.append(f'Warning: Python candidate compilation failed: {result["phase_two_failure"]["message"]}')
    if args.prepare_only:
        lines.insert(0, "Designer was not launched by this command.")
        lines.append(f'Designer workflow: {result["native_workflow"]}')
        lines.append(f'Next: demo designer --case "{case}"')
        return {**result, "display": "\n".join(lines)}, 0
    args.stage = "Launching Designer"
    timeout = int(getattr(args, "timeout", 600) or 600)
    if not 5 <= timeout <= 3600:
        raise ValueError("Designer timeout must be between 5 and 3600 seconds")
    try:
        receipt = launch_designer(case, args.app_launch, args.designer_pid, args.designer_launcher, timeout,
                                  **({"verbose": True} if verbose else {}))
    except PathAccessError as error:
        record_path_issue(case, error.issue)
        raise
    result["designer"] = receipt
    if args.designer_pid is not None:
        result["designer_requested_pid"] = args.designer_pid
    if args.designer_launcher:
        result["designer_launcher"] = str(args.designer_launcher.resolve())
    write_json(case / "migration.json", result)
    outcome = designer_outcome(Path(result["native_workflow"]), manifest, receipt)
    counts = {spec.get("count_file") for spec in manifest.get("sink_specs", {}).values()}
    has_files = any(Path(file).name not in counts for file in receipt.get("output_files") or ())
    captured_after_error = outcome == "failed" and (has_files or bool(receipt.get("empty_outputs")))
    ready = captured_after_error or (receipt["status"] == "outputs_ready" and outcome == "success")
    if outcome == "partial":
        lines.insert(0, "Designer finished with incomplete outputs.")
        if receipt.get("missing_outputs"):
            lines.append("Missing output from Tool " + ", ".join(map(str, receipt["missing_outputs"])))
        if has_files or receipt.get("empty_outputs"):
            lines.append("Next: demo compare (available outputs only)")
        else:
            lines.append("Next: demo compare to run Python only. No Designer outputs to verify.")
    elif captured_after_error:
        lines.insert(0, "Designer reported an App error. Captured files are available for comparison."
                     if has_files else "Designer reported an App error. Only zero-row counts were captured.")
        if receipt.get("missing_outputs"):
            lines.append("Missing output from Tool " + ", ".join(map(str, receipt["missing_outputs"])))
    elif ready:
        lines.insert(0, "Designer outputs ready. Comparison pending.")
    else:
        stage = receipt.get("stage") or ("App execution" if receipt["status"] == "app_failed" else "Output capture")
        if receipt["status"] == "outputs_ready":
            lines.insert(0, "App execution or answers could not be verified.")
        else:
            reason = {"app_failed": "App failed", "output_timeout": "Timed out waiting for outputs"}.get(
                receipt["status"], receipt["status"].replace("_", " "),
            )
            lines.insert(0, f"{stage}: {reason}")
        if receipt["status"] == "output_timeout":
            missing = [node for node, folder in workbook_folders(manifest).items()
                       if not any((case / "native" / folder).glob("*.xlsx"))]
            missing.extend(node for node, path in manifest.get("sink_files", {}).items()
                           if not (case / "native" / path).is_file())
            if missing:
                lines.append("Missing output from Tool " + ", ".join(missing))
            else:
                lines.append("Designer did not finish writing all required output files in time.")
    if retry := receipt.get("debug_retry"):
        if retry.get("status") != "not_needed":
            lines.append(f"Open Debug: {retry['status']}. " + ("Using Debug results." if retry.get("selected")
                         else retry.get("detail", "Using the original capture.")))
    if (captured_after_error or outcome in {"success", "partial"}) and receipt.get("empty_outputs"):
        lines.append("Zero input rows, no file expected for Tool " + ", ".join(map(str, receipt["empty_outputs"])))
    if verbose or not ready or captured_after_error:
        if (case / "designer-run.json").is_file():
            lines.append(f'Results: {case / "designer-run.json"}')
        if receipt.get("screenshot"):
            lines.append(f'Results screenshot: {receipt["screenshot"]}')
    if receipt.get("detail") and (verbose or outcome == "failed" or not ready and receipt.get("app_outcome") != "success"):
        lines.append(receipt["detail"])
        if outcome == "failed" or receipt.get("status") == "app_failed":
            detail = receipt["detail"].replace("\\", "/").casefold()
            for path, origin in manifest.get("input_origins", {}).items():
                if path.replace("\\", "/").casefold() in detail:
                    issue = PathAccessError("Designer reported an error for the input snapshot", path, receipt["detail"],
                                            consumers=origin.get("consumers", []), source=origin.get("source"))
                    record_path_issue(case, issue.issue)
                    lines.append(str(issue))
            if path_report.is_file() and f"Path diagnostics: {path_report}" not in lines:
                lines.append(f"Path diagnostics: {path_report}")
    if ready:
        lines.append("Next: demo compare")
    elif outcome == "failed":
        lines.append("Next: demo compare to run Python. Missing Designer outputs remain unverified.")
    elif receipt["status"] == "blocked":
        if "timed out" in str(receipt.get("detail", "")).lower():
            suggested = min(3600, max(900, timeout + 300))
            lines.append(
                f'Retry this prepared case with a larger timeout: demo designer --case "{case}" --timeout {suggested}'
            )
        else:
            lines.append(f'Retry this prepared case after clearing the Designer blocker: demo designer --case "{case}"')
    return {**result, "display": "\n".join(lines)}, 0 if ready else 1


def _choose_logging_events(source, *, interactive=False):
    from alteryx2python.workflow_events import workflow_events

    options = [
        event for event in workflow_events(source.read_bytes())
        if event.get("program") and event.get("when") == "after"
    ]
    if not options:
        return []
    default_ids = [str(event["id"]) for event in options]
    if not interactive:
        summary = ", ".join(default_ids)
        print(
            f"Auto-migrating After Run command(s) to local JSONL logging (event IDs: {summary}) "
            "(pass --reprompt or --log-event to override).",
            file=sys.stderr,
            flush=True,
        )
        return default_ids
    default_label = ",".join(default_ids)
    print("After Run commands detected (migrated to local JSONL logging by default):", file=sys.stderr)
    for event in options:
        print(f'  {event["id"]}: {event["program"]}', file=sys.stderr)
    raw = _prompt(f"Logging event IDs [Enter={default_label}, or 'none' to leave unchanged]: ")
    if not raw:
        return default_ids
    if raw.lower() == "none":
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def _prompt(label):
    print(label, end="", file=sys.stderr, flush=True)
    value = sys.stdin.readline()
    if not value:
        raise ValueError("Input ended. Supply the recorded answers or outcome explicitly.")
    return value.strip()


def _export_amp_probes(case, manifest, migration, skipped, *, timeout=600):
    if not 5 <= timeout <= 3600:
        raise ValueError("AMP export timeout must be between 5 and 3600 seconds")
    native = case / "native"
    pending = []
    for probe in manifest["probes"]:
        path = native / probe["file"]
        if probe["node_id"] in skipped or not path.is_file() or not _is_amp(path):
            continue
        try:
            read_yxdb(path)
        except UnsupportedAmpFeature:
            pass
        except YxdbAmpFormatError:
            continue  # The collector reports invalid evidence at this anchor.
        else:
            continue
        try:
            if native_probe_path(path).is_file():
                continue
        except ValueError:
            pass
        pending.append(path)
    if not pending:
        return

    cache = native / EXPORT_DIR
    cache.mkdir(exist_ok=True)
    index_path = cache / "batches.json"
    index = _read(index_path) if index_path.is_file() else {}
    launcher = migration.get("designer_launcher")
    logs = []
    # Limit both the workflow size and the amount of data per Designer run.
    batches = []
    batch, size = [], 0
    for path in pending:
        length = path.stat().st_size
        if batch and (len(batch) >= 16 or size + length > 256 * 1024**2):
            batches.append(batch)
            batch, size = [], 0
        batch.append(path.name)
        size += length
    if batch:
        batches.append(batch)
    for number, names in enumerate(batches, 1):
        run_id = uuid4().hex[:12]
        destination = native / f"{EXPORT_DIR}-{run_id}"
        entry = prepare_amp_export(native, names=names, destination=destination, _manifest=manifest)
        plan = destination / "plan.json"
        write_json(plan, [entry])
        print(f"Exporting AMP probes in Designer ({number}/{len(batches)}, {len(names)} files)...",
              file=sys.stderr, flush=True)
        report = destination / "run.json"
        log = report.with_suffix(".log")
        result = launch_designer_plan(plan, report, "auto", migration.get("designer_requested_pid"),
                                      Path(launcher) if launcher else None, log=log, timeout=timeout)
        valid_names = [
            name for name in names
            if (destination / name).is_file()
            and (destination / name).stat().st_size > 0
            and not _is_amp(destination / name)
        ]
        if valid_names:
            index.update(dict.fromkeys(valid_names, destination.name))
            write_json(index_path, index)
        if result["status"] != "outputs_ready" or len(valid_names) != len(names):
            if len(valid_names) == len(names) and result["status"] in {"designer_not_idle", "tab_close_blocked", "blocked"}:
                print(
                    f"AMP export batch {number}/{len(batches)} produced all {len(names)} classic files "
                    f"despite status {result['status']}; continuing.",
                    file=sys.stderr, flush=True,
                )
                logs.append(log)
                continue
            detail = result.get("detail") or "Designer did not produce the expected classic files."
            raise ValueError(f'AMP export batch {number}/{len(batches)} ({result["status"]}). {detail} See {report} and {log}.')
        logs.append(log)
    return logs[-1]


def _table_text(value, *, code=False):
    text = re.sub(r"\r\n?|\n", " ", value)
    if code:
        if not text:
            return ""
        delimiter = "`" * (1 + max(map(len, re.findall(r"`+", text)), default=0))
        if text.startswith("`") or text.endswith("`") or (text.strip() and text.startswith(" ") and text.endswith(" ")):
            text = f" {text} "
        text = text.replace("|", r"\|")
        return f"{delimiter}{text}{delimiter}"
    return escape(text.replace("\\", "\\\\"), quote=False).replace("|", r"\|").replace("`", r"\`")


def _report_link(label, path, delivery, line=None):
    relative = Path(os.path.relpath(path, delivery)).as_posix()
    destination = quote(relative)
    suffix = f"#L{line}" if line else ""
    label = _table_text(label).replace("[", r"\[").replace("]", r"\]")
    return f"[{label}]({destination}{suffix})"


def _snapshot_lines(path, anchors):
    # write_json uses two-space indentation. Index only keys under nodes/inputs or nodes/outputs.
    def heading(key, indentation):
        return " " * indentation + json.dumps(key, ensure_ascii=False) + ": {"

    wanted = {
        (heading(owner, 4), heading(direction, 6), heading(anchor, 8)): (owner, direction, anchor)
        for owner, direction, anchor in anchors
    }
    if not wanted or not path.is_file():
        return {}
    lines = {}
    with path.open(encoding="utf-8") as capture:
        for line_number, line in enumerate(capture, 1):
            if line.rstrip() == '  "nodes": {':
                break
        else:
            return lines
        owner = direction = ""
        for line_number, line in enumerate(capture, line_number + 1):
            if line.startswith("  }"):
                break
            if line.startswith('    "'):
                owner, direction = line.rstrip(), ""
            elif line.startswith('      "'):
                direction = line.rstrip()
            elif line.startswith('        "') and (key := wanted.pop((owner, direction, line.rstrip()), None)):
                lines[key] = line_number
                if not wanted:
                    break
    return lines


def _comparison_links(native, delivery, anchor_findings, artifacts):
    anchor_keys = {
        (item["node_id"], item["direction"], item["anchor"]) for item in anchor_findings
        if item.get("missing_from") != "Phase 1"
    }
    capture = delivery / "phase-one-capture.json"
    snapshot_lines = _snapshot_lines(capture, anchor_keys)
    designer, phase_one = {}, {}
    for item in anchor_findings:
        owner, direction, anchor = item["node_id"], item["direction"], item["anchor"]
        label = f"{direction[:-1].title()} / {anchor}"
        if filename := item.get("designer_file"):
            path = native / filename
            if path.is_file():
                designer.setdefault(owner, []).append(_report_link(label, path, delivery))
        if line := snapshot_lines.get((owner, direction, anchor)):
            phase_one.setdefault(owner, []).append(_report_link(label, capture, delivery, line))
    for item in artifacts:
        if owner := item.get("node_id"):
            label = item.get("phase_one_filename", item["filename"])
            for links, field, folder in (
                (designer, "designer_file", native),
                (phase_one, "phase_one_file", delivery / "phase-one-output"),
            ):
                if filename := item.get(field):
                    path = folder / filename
                    if path.is_file():
                        links.setdefault(owner, []).append(_report_link(label, path, delivery))
    return designer, phase_one


def _mismatch_total(status, findings, file_findings=()):
    """Count each node once, each unassigned file once, or a workflow-only mismatch."""
    owners = {item["node_id"] for group in (findings, file_findings) for item in group if item.get("node_id")}
    count = len(owners) + sum(not item.get("node_id") for item in file_findings)
    if status == "mismatch":
        return max(count, 1)
    return count if count or status in {"match", "coarse_match"} else "—"


def _node_mismatch_detail(owner, mismatches, artifacts, outcomes, phase_two_findings, failed_stage):
    parts = []
    for item in mismatches:
        if item.get("node_id") != owner:
            continue
        if item.get("aligned_data_status"):
            parts.append("Row order differs (values match after sorting)")
            continue
        val_diffs = item.get("value_differences") or []
        if val_diffs:
            cols = []
            for entry in val_diffs:
                col = str(entry.get("column", ""))
                if col and col not in cols:
                    cols.append(col)
            first = val_diffs[0]
            exp_kind = (first.get("expected") or {}).get("kind")
            act_kind = (first.get("actual") or {}).get("kind")
            col_text = ", ".join(cols[:5]) + (f" (+{len(cols) - 5})" if len(cols) > 5 else "")
            if exp_kind and act_kind and exp_kind != act_kind:
                parts.append(f"Cols: {col_text} ({exp_kind} vs {act_kind})")
            else:
                parts.append(f"Cols: {col_text}")
        elif "expected_row_count" in item and "actual_row_count" in item:
            parts.append(f"Rows: {item['expected_row_count']} vs {item['actual_row_count']}")
        else:
            dims = sorted({str(d.get("dimension")) for d in item.get("differences", []) if d.get("dimension")})
            if dims:
                parts.append(f"Diff: {', '.join(dims)}")
    for item in artifacts:
        if item.get("node_id") != owner:
            continue
        detail = item.get("detail")
        if isinstance(detail, dict):
            dim = detail.get("dimension")
            if dim == "cell":
                parts.append(f"{detail.get('sheet', '')}!{detail.get('cell', '')}")
            elif dim == "sheet_rows":
                parts.append(f"{detail.get('sheet', '')}: rows {detail.get('expected')} vs {detail.get('actual')}")
            elif dim == "sheets":
                parts.append("Sheets differ")
            elif dim:
                parts.append(str(dim))
        elif item.get("filename"):
            parts.append(f"{item['filename']} ({item.get('status', 'different')})")
    for item in outcomes:
        if item.get("node_id") == owner:
            parts.append(f"{item.get('expected')} vs {item.get('actual')}")
    if failed_stage and owner in (failed_stage.get("node_ids") or ([failed_stage["node_id"]] if failed_stage.get("node_id") else [])):
        parts.append(f"{failed_stage.get('type', 'Error')} in {failed_stage.get('function', 'stage')}")
    elif any(item.get("node_id") == owner for item in phase_two_findings):
        parts.append("Phase 2 stage output differs")
    seen = []
    for part in parts:
        if part and part not in seen:
            seen.append(part)
    return "; ".join(seen) or "—"


def _format_artifact_summary(artifacts, coarse_artifacts):
    bits = []
    for item in artifacts[:4]:
        name = item.get("filename") or item.get("key") or "output"
        detail = item.get("detail")
        if isinstance(detail, dict) and detail.get("dimension") == "cell":
            bits.append(f"{name} ({detail.get('sheet', '')}!{detail.get('cell', '')})")
        elif isinstance(detail, dict) and detail.get("dimension") == "sheet_rows":
            bits.append(f"{name} ({detail.get('sheet', '')} rows {detail.get('expected')} vs {detail.get('actual')})")
        else:
            bits.append(f"{name} ({item.get('status', 'different')})")
    for item in coarse_artifacts[:4]:
        name = item.get("filename") or item.get("key") or "workbook"
        cells = int(item.get("roundoff_cells", 0))
        max_diff = float(item.get("max_abs_diff", 0.0))
        if cells:
            loc = ""
            if sample_cells := item.get("sample_cells"):
                loc = f"; cells: {', '.join(sample_cells[:4])}"
            elif sheets := item.get("roundoff_sheets"):
                loc = f"; sheets: {', '.join(sheets[:4])}"
            bits.append(f"{name}: {cells} numeric cell(s) <= 1e-6 (max {max_diff:.2e}{loc})")
        else:
            bits.append(f"{name}: numeric precision roundoff")
    return "; ".join(bits)


def _compare(args, case):
    started = perf_counter()
    native = case / "native"
    manifest = verify_manifest(native)
    if manifest.get("target_workflow_sha256") or getattr(args, "target", False):
        if not args.outcome and (case / "migration.json").is_file():
            last_run = _read(case / "migration.json").get("designer", {})
            if last_run.get("reason") == "designer_report_unavailable":
                raise ValueError(last_run["detail"])
        return _compare_target(args, case, manifest)
    validation_seconds = perf_counter() - started
    migration = _read(case / "migration.json")
    outcome = args.outcome
    failed = args.failed_node
    skipped = args.skipped_node
    if (failed or skipped) and outcome is None:
        raise ValueError("Node attestations require --outcome.")
    receipt_path = case / "designer-run.json"
    manual = (native / "manual-review.json").is_file()
    existing = manual or (native / "native-run.json").is_file()
    if outcome is None and not existing and migration.get("designer", {}).get("reason") == "designer_report_unavailable":
        raise ValueError(migration["designer"]["detail"])
    if outcome is None and not existing and not receipt_path.is_file():
        raise ValueError("No Designer run evidence. Run demo designer or supply an observed outcome explicitly.")
    if not 5 <= args.amp_timeout <= 3600:
        raise ValueError("AMP export timeout must be between 5 and 3600 seconds")
    export_issue = export_log = None
    skip_amp_probes = bool(getattr(args, "skip_amp_probes", False))
    export_started = perf_counter()
    if not skip_amp_probes:
        try:
            export_log = _export_amp_probes(case, manifest, migration, set(skipped), timeout=args.amp_timeout)
        except (OSError, ValueError) as error:
            export_issue = str(error)
    export_seconds = perf_counter() - export_started
    verbose = bool(getattr(args, "verbose", False))
    evidence_path = native / "designer-evidence.json"
    if outcome is None and not existing:
        receipts = _read(receipt_path)
        if not isinstance(receipts, list) or len(receipts) != 1:
            raise ValueError("Expected one Designer run receipt for the prepared case")
        if verbose:
            print(f"[compare] Recording Designer evidence for legacy case {case}...", file=sys.stderr, flush=True)
        record_designer_evidence(native, manifest, receipts[0], receipt_path=receipt_path,
                                 skip_amp_probes=skip_amp_probes)
    if verbose:
        print(f"[compare] Running legacy Phase 1 / Phase 2 comparison on {case}...", file=sys.stderr, flush=True)
    args.stage = "Comparing Phase 1 and Phase 2"
    with warnings.catch_warnings(record=True) as recorded_warnings:
        result = resume_migration(case, native_outcome=None if export_issue else outcome,
                                  failed_nodes=failed, skipped_nodes=skipped,
                                  table_selection=(args.node, args.anchor),
                                  _verified_manifest=manifest if export_log is None and export_issue is None else None,
                                  skip_amp_probes=skip_amp_probes,
                                  overwrite=not getattr(args, "archive", False))
    delivery = Path(result["report"]).parent
    native_report = delivery / "native-vs-phase-one.json"
    if not native_report.is_file() and result.get("failure"):
        write_json(case / "presentation-result.json", {"report": result["report"], "node": args.node})
        detail = result["failure"]["message"]
        return {**result, "display": f"Phase 1 blocked: {detail}\nAcceptance report: {result['report']}"}, 1
    parity = _read(native_report)
    comparisons = parity["comparisons"]
    mismatches = [item for item in comparisons if item["status"] == "mismatch" and not item.get("duplicates_upstream")]
    coarse = [item for item in comparisons if item["status"] == "coarse_match" and not item.get("duplicates_upstream")]
    incomplete = [item for item in comparisons if item["status"] == "incomplete"]
    aligned = [item for item in comparisons if item["status"] == "match" and item.get("order_differences")]
    missing = [*parity.get("missing_native_outputs", []), *parity.get("unreadable_native_outputs", [])]
    tools = {node["node_id"]: node["tool_type"] for node in manifest["nodes"]}
    artifact_findings = parity.get("artifact_differences", [])
    artifacts = [item for item in artifact_findings if item["status"] != "coarse_match"]
    coarse_artifacts = [item for item in artifact_findings if item["status"] == "coarse_match"]
    outcomes = parity.get("outcome_differences", [])
    phase_two_report = delivery / "phase-one-vs-phase-two.json"
    native_status, phase_two_status = result["native_vs_phase_one"], result["phase_one_vs_phase_two"]
    phase_two_findings = []
    phase_two_files = []
    has_phase_two_report = phase_two_report.is_file()
    if has_phase_two_report and phase_two_status == "mismatch":
        phase_two = _read(phase_two_report)
        phase_two_findings = [item for item in phase_two.get("nodes", []) if item["status"] != "match"]
        phase_two_files = phase_two.get("file_differences", [])
    business_nodes = {node_id for node_id, tool in tools.items() if tool not in {"TextInput", "DbFileInput"}}
    business_outputs = [item for item in comparisons if item.get("direction") == "outputs"
                        and item["node_id"] in business_nodes]
    node_id = args.node or next((item["node_id"] for group in
                                 (mismatches, incomplete, missing, outcomes, artifacts, phase_two_findings, coarse, aligned,
                                  business_outputs, comparisons)
                                 for item in group if item.get("node_id")), None)
    overview = [
        f'Designer / Phase 1: {result["native_vs_phase_one"]} | '
        f'Phase 1 / Phase 2: {result["phase_one_vs_phase_two"]} | Standalone: {result["standalone_execution"]}',
        f'Designer / Phase 1: {len(mismatches)} anchor mismatches, {len(incomplete)} incomplete anchors, '
        f'{len(artifacts)} output differences.',
    ]
    if blocker := result.get("designer_blocker"):
        overview.append("Designer blocked: " + (blocker.get("detail") or blocker.get("stage") or blocker.get("reason", "")))
    if failed_stage := result.get("phase_two_stage_failure"):
        overview.append(f'Phase 2 execution failed in {failed_stage["function"]} ({failed_stage["tool"]}).')
    if coarse_artifacts:
        overview.append(f"{len(coarse_artifacts)} workbook differences were limited to Excel numeric precision.")
    if aligned:
        # The outcome summary occupies the second line.
        overview[1] += f" {len(aligned)} matched after reordering."
    if coarse:
        overview[1] += f" {len(coarse)} coarse {'match' if len(coarse) == 1 else 'matches'}."
    native_count = _mismatch_total(native_status, [*mismatches, *outcomes], artifacts)
    phase_two_count = _mismatch_total(phase_two_status, phase_two_findings, phase_two_files)
    phase_two_label = "[Phase 1 / Phase 2](phase-one-vs-phase-two.json)" if has_phase_two_report else "Phase 1 / Phase 2"
    incomplete_nodes = {item["node_id"] for item in [*incomplete, *missing] if item.get("node_id")}
    has_final_outputs = bool(
        manifest.get("sink_files") or manifest.get("render_folders") or manifest.get("event_commands_sha256")
        or manifest.get("command_bindings")
    )
    if blocker:
        final_status, final_count = "blocked", "—"
        final_summary = blocker.get("detail") or blocker.get("stage") or blocker.get("reason", "Designer blocked")
    elif artifacts:
        final_status, final_count = "mismatch", len(artifacts)
        final_summary = _format_artifact_summary(artifacts, ())
    elif coarse_artifacts:
        final_status, final_count = "coarse_match", 0
        final_summary = _format_artifact_summary((), coarse_artifacts)
    elif has_final_outputs:
        if parity.get("native_status") == "success" and parity.get("python_status") == "success" and not any(
            reason.endswith("_unverified") for reason in parity.get("incomplete_evidence", [])
        ):
            final_status, final_count, final_summary = "match", 0, "All final output files matched."
        elif outcomes:
            final_status, final_count, final_summary = "mismatch", len(outcomes), "Workflow outcome differed."
        else:
            final_status, final_count, final_summary = native_status, "—", "Final output evidence incomplete."
    elif manifest.get("probe_mode") != "outputs_only":
        final_status, final_count, final_summary = native_status, native_count, "No file outputs; evaluated via node probes."
    else:
        final_status, final_count, final_summary = "incomplete", "—", "The workflow produced no final file evidence."

    skipped_amp = parity.get("skipped_amp_probes")
    if manifest.get("probe_mode") == "outputs_only" and not skipped_amp:
        probe_status, probe_count = "skipped (fast)", 0
        probe_summary = "Use `parity compare-browse` for an available Designer cache."
    elif skipped_amp:
        probe_status, probe_count = "skipped (--skip-amp-probes)", 0
        probe_summary = f"Skipped {skipped_amp} AMP probe(s); final outputs verified directly."
    elif mismatches:
        probe_status = "mismatch"
        probe_count = len({item["node_id"] for item in mismatches})
        probe_summary = f"{len(mismatches)} anchor mismatch(es)."
    elif incomplete or missing:
        probe_status, probe_count = "partial", 0
        probe_summary = f"{len(incomplete)} incomplete anchor(s) across {len(incomplete_nodes)} node(s)."
        if export_issue:
            probe_summary += " AMP export did not complete all batches."
    elif coarse:
        probe_status, probe_count = "coarse_match", 0
        probe_summary = f"{len(coarse)} coarse match anchor(s)."
    else:
        probe_status, probe_count = "match", 0
        probe_summary = "All captured node checkpoints matched."

    p2_display_status = phase_two_status
    if result.get("phase_two_generation") == "failed" and result.get("failure"):
        p2_display_status = "compilation_failed"
        p2_summary = f'{result["failure"]["type"]}: {result["failure"]["message"]}'
    elif failed_stage:
        p2_display_status = "runtime_failed"
        p2_summary = f'{failed_stage["type"]} in {failed_stage["function"]} ({failed_stage["tool"]}): {failed_stage.get("message", "")[:140]}'
    elif phase_two_status == "match":
        p2_summary = "Standalone package outputs matched Phase 1."
    elif phase_two_status == "mismatch":
        p2_summary = "Standalone package differed from Phase 1."
    elif p1_fail := result.get("phase_one_failure"):
        p2_summary = f'Phase 1 failed: {p1_fail.get("type", "Error")}: {p1_fail.get("message", "")[:140]}'
    elif err := result.get("failure"):
        p2_summary = f'{err.get("type", "Error")}: {err.get("message", "")[:140]}'
    else:
        p2_summary = "Not evaluated."

    report_lines = [
        "# Step 3 comparison", "",
        "| Check | Status | Mismatches | Summary |",
        "| --- | --- | ---: | --- |",
        f"| [Designer / Phase 1 (Final outputs)](native-vs-phase-one.json) | {final_status} | {final_count} | {_table_text(final_summary)} |",
        f"| [Designer / Phase 1 (Node probes)](native-vs-phase-one.json) | {probe_status} | {probe_count} | {_table_text(probe_summary)} |",
        f"| {phase_two_label} | {p2_display_status} | {phase_two_count} | {_table_text(p2_summary)} |",
    ]

    if blocker:
        detail = blocker.get("detail") or blocker.get("stage") or blocker.get("reason", "")
        report_lines.extend(["", f"Designer blocked. {_table_text(detail)}"])

    findings = {}
    for label, items in (
        ("row order mismatch", [item for item in mismatches if item.get("aligned_data_status")]),
        ("output mismatch", [item for item in mismatches
                             if item.get("direction") == "outputs" and not item.get("aligned_data_status")]),
        ("input mismatch", [item for item in mismatches
                            if item.get("direction") == "inputs" and not item.get("aligned_data_status")]),
        ("execution mismatch", outcomes),
        ("output file mismatch", artifacts),
        ("Phase 1 / Phase 2 mismatch", phase_two_findings),
    ):
        for item in items:
            if owner := item.get("node_id"):
                findings.setdefault(owner, set()).add(label)

    anchor_labels = {}
    table_links = {}
    for item in sorted(mismatches, key=lambda item: item["direction"] != "outputs"):
        owner, direction, anchor = item["node_id"], item["direction"], item["anchor"]
        label = f"{direction[:-1].title()} / {anchor}"
        anchor_label = _table_text(label)
        if owner == node_id and anchor == args.anchor:
            anchor_label = f"**{anchor_label}**"
        anchor_labels.setdefault(owner, []).append(anchor_label)
        if filename := item.get("table_report"):
            table_links.setdefault(owner, []).append(_report_link(label, delivery / filename, delivery))
    context_nodes = {item.get("node_id") for item in [*artifacts, *outcomes]} - table_links.keys()
    input_context = {}
    for item in [*comparisons, *parity.get("unassessed_table_reports", [])]:
        owner = item["node_id"]
        if owner in context_nodes and item.get("direction") == "inputs" and not item.get("duplicates_upstream"):
            if filename := item.get("table_report"):
                input_context.setdefault(owner, []).append(filename)
    for owner, filenames in input_context.items():
        table_links[owner] = [
            _report_link("Input context" if len(filenames) == 1 else f"Input context {index}", delivery / filename, delivery)
            for index, filename in enumerate(filenames, 1)
        ]
    designer_links, phase_one_links = _comparison_links(native, delivery, mismatches, artifacts)
    report_lines.extend(["", "## Nodes to review", ""])
    if findings:
        report_lines.extend([
            "| Alteryx Tool ID | Status | Details (columns / cells) | Unmatched anchors (Designer / Phase 1) | Side-by-side comparison (HTML) | Alteryx | Python Phase 1 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ])
    for owner in sorted(findings, key=lambda key: (len(key), key)):
        label = checkpoint_tool_label(owner, tools.get(owner), manifest.get("dynamic_inputs"))
        if args.node == owner:
            label = f"**{label}**"
        status = " · ".join(sorted(findings[owner]))
        detail_col = _node_mismatch_detail(owner, mismatches, artifacts, outcomes, phase_two_findings, failed_stage)
        designer = ", ".join(designer_links.get(owner, ())) or "—"
        phase_one = ", ".join(phase_one_links.get(owner, ())) or "—"
        anchors = "<br>".join(anchor_labels.get(owner, ())) or "—"
        tables = "<br>".join(table_links.get(owner, ())) or "—"
        report_lines.append(
            f"| {label} | {_table_text(status)} | {_table_text(detail_col)} | {anchors} | {tables} | {designer} | {phase_one} |"
        )
    if not findings:
        report_lines.append("No node-level findings.")
    if coarse:
        anchor_count = f"{len(coarse)} {'anchor' if len(coarse) == 1 else 'anchors'}"
        report_lines.extend([
            "", f"<details><summary>Coarse matches ({anchor_count})</summary>", "",
            "| Alteryx Tool ID | Anchor | Side-by-side comparison (HTML) |", "| --- | --- | --- |",
        ])
        for item in coarse:
            owner = item["node_id"]
            tool = checkpoint_tool_label(owner, tools.get(owner), manifest.get("dynamic_inputs"))
            anchor = f"{item['direction'][:-1].title()} / {item['anchor']}"
            filename = item.get("table_report")
            link = _report_link("Open", delivery / filename, delivery) if filename else "—"
            report_lines.append(f"| {_table_text(tool)} | {_table_text(anchor)} | {link} |")
        report_lines.extend(["", "</details>"])
    report_lines.append("")
    if result.get("phase_two_package"):
        report_lines.append("- [Phase 2 package](package/pipeline.py)")
    if first_divergence := result.get("phase_two_first_divergence"):
        module = first_divergence.get("file", "pipeline.py")
        position = _report_link("Phase 2 stage", delivery / "package" / module, delivery, first_divergence["line"])
        report_lines.append(f'- First differing Phase 2 stage output: {position}, node {first_divergence["node_id"]}, anchor {first_divergence["anchor"]}.')
    if failed_stage:
        site = f' ({failed_stage["tool"]})'
        module = failed_stage.get("file", "pipeline.py")
        link = _report_link("Phase 2 failure", delivery / "package" / module, delivery, failed_stage.get("line"))
        report_lines.append(f'- {link}{site}. {failed_stage["type"]}: {failed_stage.get("message", "")}')
    if coarse_artifacts:
        summary_text = _format_artifact_summary((), coarse_artifacts)
        report_lines.append(f"- Workbook precision coarse match: {summary_text}.")
    if result.get("phase_two_comparison_scope") == "failure_behavior":
        report_lines.append("- The Phase 1 / Phase 2 result covers failure behavior.")
    if err := result.get("failure"):
        report_lines.append(f'- Failure: `{err.get("type", "Error")}: {err.get("message", "")}`.')
    if p1_fail := result.get("phase_one_failure"):
        report_lines.append(f'- Phase 1 failure: `{p1_fail.get("type", "Error")}: {p1_fail.get("message", "")}`.')
    timings = result.get("timings_seconds", {})
    step_timings = {
        **timings,
        "manifest_validation": round(validation_seconds + timings.get("manifest_validation", 0), 3),
        "amp_probe_export": round(export_seconds, 3),
    }
    acceptance_details = {"timings_seconds": step_timings}
    if export_issue:
        acceptance_details["amp_export_issue"] = export_issue
    if recorded_warnings:
        acceptance_details["runtime_warnings"] = [
            {"category": warning.category.__name__, "message": str(warning.message)}
            for warning in recorded_warnings
        ]
        report_lines.append(f"- Runtime warnings: {len(recorded_warnings)}. See the acceptance report.")
    nodes_config_path = case / "nodes.json"
    nodes_config = _read(nodes_config_path) if nodes_config_path.is_file() else None
    facts_path = delivery / "observed-facts.json"
    runtime_facts = _read(facts_path) if facts_path.is_file() else None
    phase_two_data = _read(phase_two_report) if has_phase_two_report else None
    diagnostic_brief_path = write_diagnostic_brief(
        delivery / "diagnostic-brief.md",
        manifest=manifest,
        nodes_config=nodes_config,
        acceptance=result,
        parity=parity,
        phase_two_report=phase_two_data,
        runtime_facts=runtime_facts,
        export_issue=export_issue,
    )
    report_lines.extend(["", "## Evidence files", "", "- [Acceptance](acceptance.json)"])
    report_lines.append("- [Diagnostic brief](diagnostic-brief.md)")
    if evidence_path.is_file():
        report_lines.append("- " + _report_link("Designer run and skipped nodes", evidence_path, delivery))
    if (delivery / "standalone.json").is_file():
        report_lines.append("- [Independent Phase 2 run](standalone.json)")
    if incomplete or missing:
        report_lines.append(
            f"- Intermediate probe evidence incomplete: {len(incomplete)} anchors across {len(incomplete_nodes)} nodes "
            "(omitted from Nodes to review; see [Designer / Phase 1](native-vs-phase-one.json))."
        )
    if skipped_amp:
        report_lines.append(
            f"- Skipped {skipped_amp} AMP intermediate probes (--skip-amp-probes); verified final outputs directly."
        )
    if export_issue:
        report_lines.append(f"- AMP export evidence incomplete: {export_issue}")
    if export_log:
        report_lines.append("- " + _report_link("AMP export log", export_log, delivery))
    if parity.get("table_report_issue"):
        report_lines.append("- Some table views could not be saved. See the Designer / Phase 1 evidence.")
    comparison_report = delivery / "comparison-summary.md"
    comparison_report.write_text("\n".join(report_lines) + "\n", encoding="utf-8")
    write_json(case / "presentation-result.json", {
        "report": result["report"], "node": node_id, "comparison_report": str(comparison_report),
        "diagnostic_brief": str(diagnostic_brief_path),
    })
    step_timings["step_three_total"] = round(perf_counter() - started, 3)
    acceptance_path = Path(result["report"])
    write_json(acceptance_path, {**_read(acceptance_path), **acceptance_details})
    result["timings_seconds"] = step_timings
    lines = [*overview, f"Comparison report: {comparison_report}"]
    return {
        **result,
        "comparison_report": str(comparison_report),
        "diagnostic_brief": str(diagnostic_brief_path),
        "display": "\n".join(lines),
    }, 0 if result["status"] == "match" else 1


def _powershell_arg(value):
    text = str(value).replace("'", "''")
    return f"'{text}'"


def _compare_target(args, case, manifest):
    native = case / "native"
    verbose = bool(getattr(args, "verbose", False))
    timeout = int(getattr(args, "timeout", 600) or 600)
    if args.outcome:
        from .manual import attest_native
        attest_native(native, args.outcome, failed_nodes=args.failed_node, skipped_nodes=args.skipped_node,
                      _verified_manifest=manifest, allow_incomplete=True, skip_amp_probes=True)
    elif args.failed_node or args.skipped_node:
        raise ValueError("Node attestations require --outcome.")
    elif not any((native / name).is_file() for name in ("manual-review.json", "native-run.json")):
        evidence_path = native / "designer-evidence.json"
        receipt_path = case / "designer-run.json"
        evidence = _read(evidence_path) if evidence_path.is_file() else None
        legacy_app_error = evidence and evidence.get("designer_status") == "app_failed" and "app_outcome" not in evidence
        if evidence is None or (legacy_app_error and receipt_path.is_file()):
            if not receipt_path.is_file():
                raise ValueError("No Designer run evidence. Run demo designer or record the observed outcome.")
            receipts = _read(receipt_path)
            if not isinstance(receipts, list) or len(receipts) != 1:
                raise ValueError("Expected one Designer run receipt for the prepared case")
            if verbose:
                print(f"[compare] Recording Designer evidence in {native}...", file=sys.stderr, flush=True)
            record_designer_evidence(native, manifest, receipts[0], receipt_path=receipt_path, skip_amp_probes=True)
    args.stage = "Running Python and comparing final outputs"
    archive = bool(getattr(args, "archive", False))
    destination = case / "compare"
    if archive:
        destination = _archive_path(destination)
    with nullcontext() if archive else _refresh_directory(destination):
        result = verify_target_delivery(
            case, destination, manifest=manifest, timeout=timeout, verbose=verbose, package_target=args.package_target,
            semantics=args.semantics,
        )
        args.stage = "Writing comparison report"
        return _write_target_summary(args, case, destination, result, verbose=verbose)


def _target_blocker_notes(result):
    notes = []
    for reason in result.get("reasons", []):
        notes.append(f"- `{reason}`")
        notes.extend(f"  - {detail}" for detail in result.get("blocker_details", {}).get(reason, []))
    for key, target in result.get("targets", {}).items():
        if failure := target.get("failure"):
            notes.append(f"- `-O{key[1:]}` {target['status']} ({failure['type']}) — {failure['message']}")
        elif target["status"] != "success":
            notes.append(f"- `-O{key[1:]}` {target['status']}. See [stderr.log]({key}/stderr.log).")
        if names := target.get("unexpected_files"):
            notes.append(f"- `-O{key[1:]}` produced unexpected output files ({', '.join(names)}).")
    return notes


def _write_target_summary(args, case, destination, result, *, verbose):
    from .target_delivery import business_pass

    passed = business_pass(result)
    display = [f"Designer outcome: {result['native_status']}"] if verbose else []
    app_error_note = ""
    if result.get("comparison_scope") == "outputs_from_failed_app":
        app_error_note = "Designer reported an App error. Verification covers the files produced by this run."
        if result.get("debug_retry", {}).get("selected"):
            app_error_note += " Compared the isolated Debug rerun."
        display.append(app_error_note)
        if result.get("native_error"):
            display.append(result["native_error"])
    if result.get("comparison_scope") == "available_outputs":
        app_error_note = ("Partial Designer run. Only captured outputs were compared." if result["sinks"] or result.get("empty_outputs")
                          else "Partial Designer run. No outputs could be compared.")
        display.append(app_error_note)
    if result.get("comparison_scope") and result["status"] != "match":
        matched = [row for row in result["sinks"] if row["targets"]["o2"]["status"] == "match"]
        if matched:
            ids = ", ".join(dict.fromkeys(str(row["node_id"]) for row in matched))
            display.append(f"Matched captured outputs from Tool {ids}.")
    unverified = result.get("unverified_native_sinks", [])
    display.extend(unverified)
    for reason in result.get("reasons", ()):
        display.extend(result.get("blocker_details", {}).get(reason) or [reason])
    if result["status"] == "match":
        count = len(result["sinks"]) + len(result.get("empty_outputs", {}))
        display.append(f"Designer and Python (-O2) matched on {count} output{'s' if count != 1 else ''}.")
    for key, target in result["targets"].items():
        line = f"-O{key[1:]} execution: {target['status']}"
        display.extend(f"Warning: {notice}" for notice in target.get("excel_notices", ()))
        if (unverified or not passed) and target.get("package") and (destination / key / "outputs").is_dir():
            display.append(f"Python outputs: {destination / key / 'outputs'}")
        if failure := target.get("failure"):
            line += f" ({failure.get('type', 'Error')}: {failure.get('message', '')})"
        elif target["status"] != "success":
            stderr_log = destination / key / "stderr.log"
            if stderr_log.is_file():
                from .target_delivery import _stderr_tail

                message = _stderr_tail(stderr_log, 1)
                if message.startswith("Writing output "):
                    message = _stderr_tail(stderr_log, 2)
                for path, origin in _read(case / "native" / "manifest.json").get("input_origins", {}).items():
                    if path.replace("\\", "/").casefold() in message.replace("\\", "/").casefold():
                        message += f" (source: {origin['source']})"
                line += f" - {message} (see {stderr_log})"
        if verbose or target["status"] != "success":
            display.append(line)
        if extra := target.get("unexpected_files"):
            display.append(f"-O{key[1:]} unexpected outputs: {', '.join(extra)}")
    if passed and result["status"] == "coarse_match":
        display.append("Final outputs passed with tolerated differences. Details are in the comparison report.")
    if args.node or args.anchor:
        display.append("This comparison covers attested final sink artifacts.")
    markdown = [
        "# Designer and Python target comparison", "",
        f"Business result **{'PASSED' if passed else 'FAILED'}**",
        f"Overall status **{result['status']}**", "",
    ]
    if app_error_note:
        markdown.extend([app_error_note, ""])
        if result.get("native_error"):
            markdown.extend([f"Designer error: {_table_text(result['native_error'])}", ""])
    if unverified:
        markdown.extend(["## Unverified native outputs", "", *(f"- {item}" for item in unverified), ""])
    for target in result["targets"].values():
        if notices := target.get("excel_notices"):
            markdown.extend(["## Excel warnings", "", *(f"- {item}" for item in notices), ""])
    if result.get("notes", {}).get("excluded_email"):
        note = "Comparison covers file outputs only. Email delivery was excluded."
        display.append(note)
        markdown.extend([note, ""])
    if blocker_notes := _target_blocker_notes(result):
        markdown.extend(["## Verification issues", "", *blocker_notes, ""])
    empty = result.get("empty_outputs", {})
    if empty:
        display.append(f"{len(empty)} zero-row output(s) in Designer, no file expected. "
                       f"Python confirmed {sum(v == 'match' for v in empty.values())}/{len(empty)}.")
    for node, verdict in empty.items():
        note = f"Tool {node}: {verdict} (Designer received zero rows and produced no file)."
        if verdict == "mismatch":
            display.append(note)
        markdown.extend([note, ""])
    if result["sinks"]:
        markdown.extend(["| Tool ID | Python -O2 | Summary |", "| --- | --- | --- |"])
    elif not result.get("empty_outputs"):
        markdown.append("No sink outputs were compared.")
    details = []
    workbook_diffs = {}
    for row in result["sinks"]:
        o2 = row["targets"]["o2"]
        diff_obj = o2.get("diff")
        note = (diff_obj.get("primary_reason") if diff_obj else o2.get("reason")) or o2.get("status", "—")
        shared = False
        if diff_obj and diff_obj.get("kind") == "workbook":
            workbook = Path(row["native"])
            payload = diff_obj
            previous = workbook_diffs.setdefault(workbook, [])
            for owner, owner_payload in previous:
                if payload == owner_payload:
                    note = f"Same shared workbook diff as Tool {owner} ({workbook.name})"
                    shared = True
                    break
            else:
                previous.append((row["node_id"], payload))
        label = row["node_id"]
        if row.get("render_filename") or row.get("multi_file_name"):
            filename = Path(o2.get("path") or row["native"]).name
            label = f"{label} ({_table_text(filename, code=True)})"
        markdown.append(f"| {label} | {o2.get('status', '—')} | {_table_text(note)} |")
        if filename := row.get("multi_file_name"):
            note = f"{filename}: {note}"
        if not diff_obj and o2.get("reason"):
            if result.get("comparison_scope") or all(target["status"] == "success" for target in result["targets"].values()):
                display.append(f"Tool {row['node_id']}: {note}")
        if shared:
            display.append(f"Tool {row['node_id']}: {note}")
            continue
        if diff_obj:
            is_coarse = diff_obj.get("coarse_match_eligible") is True or o2.get("status") == "coarse_match"
            if is_coarse and (verbose or args.node or not passed):
                display.append(f"Tool {row['node_id']}: coarse_match - {note}")
            elif not is_coarse:
                display.append(f"Tool {row['node_id']} diff: {note}")
            row_mismatches: list[str] = []
            if diff_obj.get("kind") == "workbook":
                row_mismatches = [
                    f"{sh['sheet']} (Alteryx={sh['rows_alteryx']} vs Python={sh['rows_python']})"
                    for sh in diff_obj.get("sheets", [])
                    if sh.get("rows_alteryx") != sh.get("rows_python")
                ]
            elif diff_obj.get("kind") == "delimited" and diff_obj.get("rows_alteryx") != diff_obj.get("rows_python"):
                row_mismatches = [f"Alteryx={diff_obj.get('rows_alteryx')} vs Python={diff_obj.get('rows_python')}"]
            if row_mismatches:
                display.append("  Row count mismatch: " + "; ".join(row_mismatches))
            else:
                col_summaries: list[str] = []
                if diff_obj.get("kind") == "workbook":
                    for sh in diff_obj.get("sheets", []):
                        for col_entry in sh.get("columns_with_diffs", []):
                            cats = ", ".join(f"{k}={v}" for k, v in col_entry["categories"].items())
                            col_summaries.append(f"{col_entry['column']} ({col_entry['diff_rows']} rows: {cats})")
                            if len(col_summaries) >= 8:
                                break
                        if len(col_summaries) >= 8:
                            break
                elif diff_obj.get("kind") == "delimited":
                    for col_entry in diff_obj.get("columns_with_diffs", [])[:8]:
                        col_summaries.append(f"{col_entry['column']} ({col_entry['diff_rows']} rows)")
                if col_summaries and (verbose or not is_coarse):
                    display.append("  Affected columns: " + "; ".join(col_summaries))
                for sample in diff_obj.get("samples", [])[:5] if verbose else ():
                    display.append(
                        f"  Row {sample.get('row')} [{sample.get('column')}] ({sample.get('category')}): "
                        f"Alteryx={sample.get('alteryx')} | Python={sample.get('python')}"
                    )
        if not diff_obj:
            continue
        details.extend(["", f"## Tool {row['node_id']} differences (`{Path(row['native']).name}`)", ""])
        details.append(f"- Primary finding: **{diff_obj.get('primary_reason', 'differs')}**")
        if diff_obj.get("kind") == "workbook":
            for sh in diff_obj.get("sheets", []):
                details.append(
                    f"- Sheet `{sh['sheet']}`: rows Alteryx={sh['rows_alteryx']} vs Python={sh['rows_python']}, "
                    f"headers_match={sh['headers_match']} ({sh['column_count_alteryx']} vs {sh['column_count_python']} cols), "
                    f"diff_cells={sh['diff_cells']}" + (", row_order_diff=True" if sh.get("row_order_diff") else "")
                )
                if sh.get("columns_with_diffs"):
                    details.extend(["", "| Column | Diff rows | First row | Categories |", "| --- | ---: | ---: | --- |"])
                    for col_entry in sh["columns_with_diffs"][:20]:
                        cats = ", ".join(f"{k}={v}" for k, v in col_entry["categories"].items())
                        details.append(
                            f"| {_table_text(col_entry['column'])} | {col_entry['diff_rows']} | {col_entry['first_row']} | {_table_text(cats)} |"
                        )
        elif diff_obj.get("kind") == "delimited":
            details.append(
                f"- Rows: Alteryx={diff_obj['rows_alteryx']} vs Python={diff_obj['rows_python']}, "
                f"headers_match={diff_obj['headers_match']}, diff_cells={diff_obj['total_diff_cells']}"
            )
            if diff_obj.get("columns_with_diffs"):
                details.extend(["", "| Column | Diff rows | First row | Categories |", "| --- | ---: | ---: | --- |"])
                for col_entry in diff_obj["columns_with_diffs"][:20]:
                    cats = ", ".join(f"{k}={v}" for k, v in col_entry["categories"].items())
                    details.append(f"| {_table_text(col_entry['column'])} | {col_entry['diff_rows']} | {col_entry['first_row']} | {cats} |")
        if diff_obj.get("samples"):
            details.extend(["", "### Sample differing cells", "", "| Sheet / Row | Column | Category | Alteryx | Python |", "| --- | --- | --- | --- | --- |"])
            for sample in diff_obj["samples"]:
                loc = f"{sample['sheet']}!{sample.get('cell', sample['row'])}" if sample.get("sheet") else f"Row {sample.get('row')}"
                details.append(
                    f"| {_table_text(loc)} | {_table_text(sample.get('column', ''))} | {_table_text(sample.get('category', ''))} | "
                    f"{_table_text(str(sample.get('alteryx', '')), code=True)} | {_table_text(str(sample.get('python', '')), code=True)} |"
                )
    markdown.extend(details)
    if diagnostics := result.get("diagnostics"):
        from alteryx2python.branch_diagnostics import markdown as diagnostic_markdown, summary as diagnostic_summary

        display.insert(0, diagnostic_summary(diagnostics))
        markdown.extend(["", *diagnostic_markdown(diagnostics), "", "[Diagnostic execution](branch-diagnostics.json)"])
        if trace := diagnostics.get("order_trace"):
            from .order_trace import trace_lines

            lines = trace_lines(trace)
            display[1:1] = [f"Order trace: {destination / 'order-trace.json'}", *lines]
            markdown.extend(["", "## [Order trace](order-trace.json)", "",
                             "Designer captures vs isolated Python audit. Additional outputs may affect AMP ordering.", ""])
            markdown.extend(f"- {line}" for line in lines)
        elif any(f.get("mismatched_sinks") for f in diagnostics.get("findings", [])):
            tip = "To check which rows Unique keeps, run demo designer --trace-order and then demo compare."
            display.insert(1, tip)
            markdown.extend(["", tip])
    markdown.extend([
        "",
        "[Acceptance report](acceptance.json)", "",
    ])
    summary = destination / "comparison-summary.md"
    summary.write_text("\n".join(markdown), encoding="utf-8")
    if not verbose and len(display) > 8:
        display = display[:8] + ["More issues in the comparison report."]
    display.append(f"Comparison report: {summary}")
    if passed:
        display.append("Next: demo deliver")
    write_json(case / "presentation-result.json", {"report": result["report"], "node": args.node})
    return {**result, "business_pass": passed, "display": "\n".join(display)}, int(not passed)


def _render_delivery_summary_md(result, directory, case, replay_commands, *, node_filter=None):
    from .target_delivery import business_pass

    packages = {level: target for level, target in result.get("targets", {}).items() if target.get("package")}
    preferred_level = "o2" if "o2" in packages else next(iter(packages), None)
    preferred = packages.get(preferred_level, {})
    pkg_path = Path(preferred["package"]) if preferred.get("package") else None
    manifest_file = pkg_path / "manifest.json" if pkg_path else None
    workflow_name = case.parent.name
    has_app_params = False
    if manifest_file and manifest_file.is_file():
        try:
            manifest_data = _read(manifest_file)
            workflow_name = manifest_data.get("workflow_name") or workflow_name
            has_app_params = bool(manifest_data.get("parameters"))
        except (OSError, ValueError):
            pass
    slug = _workflow_slug(workflow_name)
    deploy_root = case.parent

    o2_status = result.get("targets", {}).get("o2", {}).get("status", "—")
    md = [
        f"# Delivery Summary — {workflow_name}",
        "",
        f"Business result **{'PASSED' if business_pass(result) else 'FAILED'}**",
        "",
        f"- **Designer / Target Status**: `{result['status']}` "
        f"(Designer: `{result.get('native_status', '—')}`, `-O2`: `{o2_status}`)",
        "- **Comparison Report**: [comparison-summary.md](comparison-summary.md)",
        "- **Acceptance Report**: [acceptance.json](acceptance.json)",
        "",
    ]
    if blocker_notes := _target_blocker_notes(result):
        md.extend(["## Verification issues", "", *blocker_notes, ""])
    if result.get("notes", {}).get("excluded_email"):
        md.extend(["Email was excluded from comparison. The package writes local drafts by default.", ""])
    md.extend(["## Outputs (Alteryx vs Python)", ""])
    for node, verdict in result.get("empty_outputs", {}).items():
        md.extend([f"Tool {node} — {verdict} (zero rows, no file)", ""])
    rows = [row for row in result.get("sinks", []) if not node_filter or row["node_id"] == node_filter]
    levels = list(result.get("targets") or {"o2": {}})
    if rows:
        columns = " | ".join(f"Python `-{level.upper()}` Output" for level in levels)
        md.extend([f"| Tool ID | Status | Alteryx Designer Output | {columns} |",
                   "| --- | --- | --- |" + " --- |" * len(levels)])
    else:
        md.append(f"No outputs were compared for Tool {node_filter}." if node_filter else "No sink outputs were compared.")
    for row in rows:
        entries = [row["targets"].get(level, {}) for level in levels]
        statuses = [entry.get("status", "—") for entry in entries]
        status = statuses[0] if len(set(statuses)) == 1 else " / ".join(
            f"-{level.upper()} {value}" for level, value in zip(levels, statuses)
        )
        paths = " | ".join(_table_text(str(entry["path"]), code=True) if entry.get("path") else "—"
                           for entry in [dict(path=row.get("native")), *entries])
        md.append(f"| {row['node_id']} | `{status}` | {paths} |")

    md.extend(["", "## Standalone Python Package", ""])
    if not packages:
        md.append(
            "No standalone package is available in this comparison report." if result.get("targets")
            else "Target comparison stopped before standalone packages could be built."
        )
        candidate = case / "phase-two-candidate"
        if candidate.is_dir():
            md.extend(["", f"- **Phase 2 package (unverified candidate)** — `{candidate}`"])
            if (candidate / "config.toml").is_file():
                md.extend([
                    "",
                    "Review the candidate configuration and supply the case inputs and App parameters as needed.",
                    "",
                    "```powershell",
                    f"python -I -X utf8 {_powershell_arg(candidate)} --config {_powershell_arg(candidate / 'config.toml')} "
                    "--input-dir '<INPUT_DIR>' --output-dir '<OUTPUT_DIR>'",
                    "```",
                ])
    for level in ("o2", "o0"):
        if level not in packages:
            continue
        pkg = Path(packages[level]["package"])
        tag = "recommended" if level == "o2" else "unoptimized"
        md.append(f"- **`-O{level[1:]}` package ({tag})**: `{pkg}`")
        md.append(f"  - CLI entrypoint: `{pkg / 'cli.py'}` (invoked automatically by `python {pkg}` via `__main__.py`)")
        md.append(f"  - Pipeline: `{pkg / 'pipeline.py'}`")
        md.append(f"  - Config: `{pkg / 'config.toml'}`")

    if pkg_path is not None:
        pkg_arg = _powershell_arg(pkg_path)
        interactive_flag = " --interactive" if has_app_params else ""
        md.extend([
            "",
            "### Run Standalone Python",
            "",
            "```powershell",
            "# Run using the workflow's own configured output paths (e.g. share drive / local paths in .yxmd/.yxwz):",
            f"python -I -X utf8 {pkg_arg}{interactive_flag} --use-workflow-output-paths",
            "",
            "# Or redirect inputs and outputs to custom directories (passing cli.py directly is equivalent):",
            f"python -I -X utf8 {pkg_arg}{interactive_flag} --input-dir '<INPUT_DIR>' --output-dir '<OUTPUT_DIR>'",
            *(
                ["", "# See all Analytic App parameter flags:", f"python -I -X utf8 {pkg_arg} --help"]
                if has_app_params else []
            ),
            "```",
        ])
        if preferred_level and preferred_level in replay_commands:
            md.extend([
                "",
                "### Replay This Recorded Case",
                "",
                "```powershell",
                replay_commands[preferred_level],
                "```",
            ])

        fabric_out = deploy_root / f"fabric-{slug}"
        databricks_out = deploy_root / f"databricks-{slug}"
        md.extend([
            "",
            "## Onboard to Microsoft Fabric",
            "",
            "```powershell",
            f"python -m alteryx2python onboard {pkg_arg} --platform fabric --output-dir {_powershell_arg(fabric_out)}",
            "```",
            "",
            "Next steps in Fabric:",
            "1. Import `notebooks/ayx_*.ipynb` into your Fabric Workspace, switch the notebook kernel to **Python**, and attach a **Default Lakehouse**.",
            "2. Upload `wheels/ayx_*-0.1.0-py3-none-any.whl` to Lakehouse `Files/packages/`, and upload input files to `Files/<folder>/input/`.",
            "3. Update paths in `configs/config.fabric.yaml`, set `INPUT_SUBDIR` / `OUTPUT_SUBDIR` / `CONFIG_PATH` in the parameters cell, and click **Run all**.",
            "",
            "## Onboard to Databricks (Optional)",
            "",
            "```powershell",
            f"python -m alteryx2python onboard {pkg_arg} --platform databricks --output-dir {_powershell_arg(databricks_out)}",
            "```",
            "",
        ])
    return "\n".join(md)


def _deliver_target(args, result, directory, case):
    from .target_delivery import business_pass

    verbose = bool(getattr(args, "verbose", False))
    verified = business_pass(result)
    if verified and result.get("comparison_scope") == "outputs_from_failed_app":
        lines = ["Final files passed with an App warning. Review the original Designer error in the comparison report."]
    elif result["status"] == "match" and result.get("comparison_scope") == "outputs_from_failed_app":
        lines = ["The produced files matched. See the run errors in the comparison report."]
    elif verified and result["status"] == "coarse_match":
        lines = ["Final outputs passed with tolerated differences. The Python package is available."]
    elif verified:
        lines = ["Verified Python package and comparison files are available."]
    else:
        lines = ["Final output verification did not pass. Files are available for review only."]
        lines.extend(_target_blocker_notes(result)[:3])
        if result["status"] == "mismatch":
            lines.append(f"See Step 3 differences in {directory / 'comparison-summary.md'}")
    if verbose:
        lines.append(f"Acceptance report: {result['report']}")
    previews = []
    replay_commands = {}
    for level, target in result["targets"].items():
        lines.extend(f"Warning: {notice}" for notice in target.get("excel_notices", ()))
        if package := target.get("package"):
            if verbose or args.paths_only or level == "o2":
                lines.append(f"-O{level[1:]} package: {package}")
            if verbose:
                lines.append(f"-O{level[1:]} case configuration: {target['config']}")
            command = [
                "python -I -X utf8", _powershell_arg(package),
                "--config", _powershell_arg(target["config"]),
                "--input-dir", _powershell_arg(result["input_dir"]),
                "--output-dir", _powershell_arg(directory / level / "replay"),
                "--as-of", _powershell_arg(result["as_of"]),
            ]
            replay_cmd = " ".join(command)
            replay_commands[level] = replay_cmd
            if verbose:
                lines.append("Replay recorded case: " + replay_cmd)
    for row in result["sinks"]:
        if args.node and row["node_id"] != args.node:
            continue
        if (verbose or args.node) and (native := row.get("native")):
            lines.append(f"Alteryx output {row['node_id']}: {native}")
        for level, target in row["targets"].items():
            if path := target.get("path"):
                if verbose or args.node:
                    lines.append(f"-O{level[1:]} output {row['node_id']}: {path}")
                if level == "o2" and Path(path).is_file():
                    previews.append(Path(path))
    delivery_summary = directory / "delivery-summary.md"
    delivery_summary.write_text(
        _render_delivery_summary_md(result, directory, case, replay_commands, node_filter=args.node),
        encoding="utf-8",
    )
    lines.append(f"Delivery summary: {delivery_summary}")
    if not args.paths_only and os.name == "nt":
        preview = next((path for path in previews if path.suffix.lower() in {".csv", ".tsv", ".txt", ".xlsx", ".xlsm"}), None)
        pipeline = directory / "o2" / "package" / "pipeline.py"
        for path in (delivery_summary, pipeline if verified else None, preview if verified else None):
            if path and path.is_file():
                try:
                    os.startfile(str(path))
                except OSError as error:
                    lines.append(f"Could not open {path}: {error}")
    return {
        **result,
        "delivery_summary": str(delivery_summary),
        "business_pass": verified,
        "display": "\n".join(lines),
    }, int(not verified)


def _deliver(args, case):
    if not (case / "presentation-result.json").is_file():
        raise ValueError("No current comparison result. Run demo compare first.")
    selection = _read(case / "presentation-result.json")
    report_path = Path(selection["report"])
    result = _read(report_path)
    directory = report_path.parent
    if result.get("verification") == "designer-target":
        verify_target_receipt(case, result, verbose=bool(getattr(args, "verbose", False)))
        return _deliver_target(args, result, directory, case)
    pkg_script = directory / "package" / "pipeline.py"
    pkg_manifest = directory / "package" / "manifest.json"
    pkg_config = directory / "package" / "config.toml"
    if pkg_script.is_file() and pkg_manifest.is_file():
        script = pkg_script
        manifest_path = pkg_manifest
    else:
        script = directory / "phase_two.py"
        manifest_path = directory / "phase_two.manifest.json"
    has_script = script.is_file() and manifest_path.is_file()
    failure = result.get("phase_two_stage_failure") or result.get("phase_two_first_divergence") or {}
    node_id = args.node or (failure.get("node_id") if failure.get("line") else selection.get("node"))
    nodes = _read(manifest_path)["nodes"] if has_script else []
    entry = next((item for item in nodes if item["node_id"] == node_id and item.get("line")), None)
    location = failure if not args.node and failure.get("line") else (entry or {})
    line = location.get("line")
    if module := location.get("file"):
        script = script.with_name(module)
    output_dir = directory / "delivery-output"
    outputs = sorted((path for path in output_dir.rglob("*") if path.is_file()),
                     key=lambda path: (len(path.relative_to(output_dir).parts), path))
    preview = next((path for path in outputs if path.suffix.lower() in {".xlsx", ".xlsm", ".csv", ".tsv", ".txt"}), None)
    output = preview or (outputs[0] if outputs else None)
    native = case / "native"
    pairs = build_output_comparison(native, directory) if (native / "manifest.json").is_file() else []
    replay = []
    case_config = directory / "case_config.json"
    if pkg_script.is_file() and case_config.is_file():
        replay_output = directory / "replay-output"
        replay_manifest = _read(native / "manifest.json") if (native / "manifest.json").is_file() else {}
        command_dir = directory / "replay-commands" if replay_manifest.get("tool_commands") else replay_output
        command = [
            "python -I -X utf8", _powershell_arg(pkg_script.parent),
            "--config", _powershell_arg(case_config), "--input-dir", _powershell_arg(case),
            "--output-dir", _powershell_arg(replay_output),
            "--command-working-dir", _powershell_arg(command_dir),
            "--event-working-dir", _powershell_arg(replay_output),
        ]
        executables = replay_manifest.get("event_commands_sha256", {})
        if executables:
            executables = executables | replay_manifest.get("tool_commands_sha256", {})
        for executable in executables:
            command.extend(["--allow-command", _powershell_arg(executable)])
        if result.get("as_of"):
            command.extend(["--as-of", _powershell_arg(result["as_of"])])
        if result.get("logging_events"):
            command.extend(["--workflow-log", _powershell_arg(directory / "replay-workflow.jsonl")])
        replay = ["Replay recorded case: " + " ".join(command)]
    lines = [
        f'Overall: {result["status"]} | Standalone: {result["standalone_execution"]}',
        (f'Phase 2: {script}' + (f':{line}' + (f' (node {node_id})' if node_id else "") if line else "")) if has_script else 'Phase 2 code unavailable.',
        *([f"Config: {pkg_config}"] if pkg_config.is_file() else []),
        *replay,
        *([f'Run with package defaults or your own config: python -I -X utf8 {_powershell_arg(pkg_script.parent)}']
          if pkg_script.is_file() else []),
        f'Acceptance report: {report_path}',
    ]
    if pairs:
        lines.append(f'Side-by-side outputs: {directory / "side-by-side"}')
        for pair in pairs:
            python_label = f'Python Phase {pair["python_phase"]}' if pair["python"] else "Python"
            lines.extend((f'  Alteryx: {pair["alteryx"] or "no corresponding artifact"}',
                          f'  {python_label}: {pair["python"] or "no corresponding artifact"}'))
    else:
        lines.append(f'Output: {output or "none recorded"}')
    if result.get("phase_two_bindings"):
        lines.append(f'Runtime bindings: {result["phase_two_bindings"]}')
    elif result.get("phase_two_reuse_blocker"):
        lines.append(f'Phase 2 mode: {result["phase_two_mode"]} (case replay)')
        lines.append(f'Reusable compilation: {result["phase_two_reuse_blocker"]}')
    if result.get("logging_events"):
        lines.append("Selected After Run events use local Python JSONL logging for this case.")
    if node_id and not entry and has_script:
        lines.append(f"Node {node_id} has no dedicated source location in this build.")
    if not args.paths_only and os.name == "nt":
        try:
            if has_script:
                editor = shutil.which("code.exe")
                launcher = shutil.which("code.cmd")
                if not editor and launcher:
                    candidate = Path(launcher).parent.parent / "Code.exe"
                    editor = str(candidate) if candidate.is_file() else None
                if editor:
                    subprocess.Popen([editor, "--goto", f"{script}:{line or 1}"])
                else:
                    subprocess.Popen(["notepad.exe", str(script)])
            pair = next((entry for entry in pairs if entry["alteryx"] and entry["python"]), pairs[0] if pairs else None)
            candidates = (pair["alteryx"], pair["python"]) if pair else (preview,)
            for candidate in candidates:
                if candidate and candidate.suffix.lower() in {".xlsx", ".xlsm", ".csv", ".tsv", ".txt"}:
                    os.startfile(str(candidate))
        except OSError as exc:
            lines.append(f"Could not open a preview: {exc}")
    return {**result, "display": "\n".join(lines)}, 0 if result["status"] == "match" else 1


class WorkflowSession:
    """Thin Python API over the inspect/designer/compare/deliver profile workflow."""

    def __init__(self, workflow: str | Path) -> None:
        self.workflow = Path(workflow).resolve()

    def _run_cli(self, argv: list[str]) -> int:
        from alteryx2python.cli import main

        return main(["demo", *argv])

    def inspect(self, *, output_dir: str | Path | None = None, archive: bool = False, run: bool = False) -> int:
        argv = ["inspect", str(self.workflow)]
        if run:
            argv.append("--run")
        if output_dir is not None:
            argv.extend(["--output-dir", str(output_dir)])
        if archive:
            argv.append("--archive")
        return self._run_cli(argv)

    def designer(
        self,
        *,
        probes: bool = False,
        trace_order: bool = False,
        answers: str | Path | None = None,
        log_events: tuple[str, ...] = (),
        reprompt: bool = False,
        prepare_only: bool = False,
        archive: bool = False,
    ) -> int:
        argv = ["designer"]
        if probes:
            argv.append("--probes")
        if trace_order:
            argv.append("--trace-order")
        if answers is not None:
            argv.extend(["--answers", str(answers)])
        for event_id in log_events:
            argv.extend(["--log-event", str(event_id)])
        if reprompt:
            argv.append("--reprompt")
        if prepare_only:
            argv.append("--prepare-only")
        if archive:
            argv.append("--archive")
        return self._run_cli(argv)

    def compare(self, *, skip_amp_probes: bool = False, archive: bool = False, case: str | Path | None = None) -> int:
        argv = ["compare"]
        if skip_amp_probes:
            argv.append("--skip-amp-probes")
        if archive:
            argv.append("--archive")
        if case is not None:
            argv.extend(["--case", str(case)])
        return self._run_cli(argv)

    def deliver(self, *, paths_only: bool = True, case: str | Path | None = None) -> int:
        argv = ["deliver"]
        if paths_only:
            argv.append("--paths-only")
        if case is not None:
            argv.extend(["--case", str(case)])
        return self._run_cli(argv)
