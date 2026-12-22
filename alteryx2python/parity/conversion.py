"""Offline, single-workflow package export. No input staging or Designer run."""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from alteryx2python.audit_contracts import output_configuration_warnings
from alteryx2python.generator.config_extractor import secret_parameter
from alteryx2python.generator.macro_sources import explicit_macro_roots, portfolio_macro_roots
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.package_docs import setup_notes
from alteryx2python.input_bindings import parse_input_bindings
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.app_config import list_questions


def _load(path):
    return path and json.loads(path.read_text(encoding="utf-8-sig"))


def saved_answers(questions, saved):
    return {
        q["name"]: saved.get(q["name"], saved.get(q.get("node_id")))
        for q in questions if (q["name"] in saved or q.get("node_id") in saved)
        and not secret_parameter(q["name"], q.get("description", ""))
    }


def _snapshot_bindings(case, workflow):
    manifest = _load(case / "native" / "manifest.json")
    if manifest.get("original_source_sha256") != workflow.source_hash:
        raise ValueError("The selected case belongs to a different workflow version")
    bindings = {}
    for filename, origin in manifest.get("input_origins", {}).items():
        nodes = [str(item["node_id"]) for item in origin["consumers"] if item["tool"] == "Input Data"]
        if not nodes:
            continue
        snapshot = Path(filename).resolve()
        if not snapshot.is_relative_to(case.resolve()):
            raise ValueError(f"Snapshot outside the selected case for Input Data {nodes}")
        expected = manifest["inputs_sha256"].get(filename)
        if not expected:
            continue
        with snapshot.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError(f"Input snapshot changed for Input Data {nodes}")
        for node in nodes:
            if node in bindings or any(mark in origin["source"] for mark in "*?"):
                raise ValueError(f"Input Data {node} needs a file set. Use the original pattern or --bind-input.")
            bindings[node] = str(snapshot)
    return bindings


def convert(args, source, destination, profile=None):
    args.stage = "Reading the saved workflow"
    workflow = XmlWorkflowParser().parse(source)
    questions = [asdict(q) for q in list_questions(workflow.source_xml)]
    answers = {}
    bindings = {}
    reused = None
    macro_roots = args.macro_root
    if profile and profile.get("sha256") == workflow.source_hash and profile.get("workflow") == str(source):
        macro_roots = macro_roots or [Path(item) for item in profile.get("macro_roots", ()) if Path(item).is_dir()]
        answers = saved_answers(questions, profile.get("answers") or profile.get("defaults") or {})
        if answers:
            reused = "saved profile"
    if args.case:
        args.stage = "Checking saved inputs"
        case = args.case.resolve()
        bindings = _snapshot_bindings(case, workflow)
        saved = case / "answers.json"
        answers = saved_answers(questions, _load(saved) if saved.is_file() else {})
        reused = str(case)
    if args.answers:
        answers.update(saved_answers(questions, _load(args.answers)))
        reused = str(args.answers)
    bindings.update(parse_input_bindings(args.bind_input))
    args.stage = "Generating optimized Python"
    roots = tuple(path.resolve(strict=True) for path in macro_roots)
    extra_notes = [f"Settings loaded from {reused}."] if reused else []
    if args.case:
        extra_notes.append(f"Input paths reference snapshots in {args.case.resolve()}. Keep the case or update the paths.")
    with explicit_macro_roots(roots), portfolio_macro_roots((source.parent, *roots)):
        artifact = ModularPackageGenerator().generate(
            workflow, answers=answers or None, input_bindings=bindings, optimization_level=2, target=args.target,
            setup_notes=tuple(extra_notes),
        )
    args.stage = "Writing the package"
    notes = setup_notes(artifact.config_spec)
    warnings = output_configuration_warnings(workflow)
    report = {
        "status": "generated", "source": str(source), "source_sha256": workflow.source_hash,
        "package": str(destination), "target": args.target, "optimization_level": 2, "native_equivalence": "unverified",
        "designer": "not_run", "node_count": len(workflow.nodes), "edge_count": len(workflow.edges),
        "settings_source": reused or "workflow defaults", "snapshot_case": str(args.case) if args.case else None,
        "before_running": notes, "output_configuration_warnings": warnings,
    }
    with TemporaryDirectory(dir=destination.parent, prefix=".convert-") as temp:
        package = Path(temp) / "package"
        artifact.write(package)
        (package / "reports/conversion.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        package.rename(destination)
    lines = [f"Package: {destination}", f"Workflow: {len(workflow.nodes)} tools, {len(workflow.edges)} connections",
             "Designer: not run (unverified)"]
    if warnings:
        lines.extend(warnings if args.verbose else warnings[:3])
        lines.append("Review saved output settings in reports/conversion.json")
    if reused:
        lines.append(f"Settings: {reused}")
    if args.case:
        lines.append(f"Input snapshots: {args.case.resolve()}")
    if args.verbose:
        lines.extend(notes)
    else:
        checks = sum(note.startswith("Check inputs.") for note in notes)
        empty = sum(note.startswith("Review empty") for note in notes)
        review = [f"{n} {label}{'s' if n > 1 else ''}" for n, label in
                  ((checks, "input path"), (empty, "empty parameter")) if n]
        if review:
            lines.append("Review config.toml: " + ", ".join(review))
        lines.extend(note for note in notes if note.startswith("Set environment") or "SMTP" in note)
    lines.append(f'Run: python "{destination / "cli.py"}"')
    return {**report, "display": "\n".join(lines)}, 0
