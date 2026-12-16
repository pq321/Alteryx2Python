"""Offline, single-workflow package export. No input staging or Designer run."""
from __future__ import annotations

import ast
from dataclasses import asdict
import hashlib
import json
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory

from alteryx2python.generator.config_extractor import secret_parameter
from alteryx2python.generator.macro_sources import explicit_macro_roots, portfolio_macro_roots
from alteryx2python.generator.package_compiler import ModularPackageGenerator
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


def _requirements(files):
    # Import names are not necessarily distribution names. Only emit known
    # dependencies, leaving application-specific imports for the operator.
    packages = {"pandas", "numpy", "openpyxl", "xlsxwriter", "pyarrow", "requests", "scipy",
                "matplotlib", "lxml", "polars", "reportlab", "pyxlsb", "xlrd", "sqlalchemy",
                "pyodbc", "dateutil", "yaml", "PIL", "sklearn", "bs4", "httpx", "boto3"}
    names = {"dateutil": "python-dateutil", "yaml": "PyYAML", "PIL": "Pillow",
             "sklearn": "scikit-learn", "bs4": "beautifulsoup4"}
    imported = set()
    for filename, content in files.items():
        if not filename.endswith(".py"):
            continue
        for node in ast.walk(ast.parse(content)):
            if isinstance(node, ast.Import):
                imported.update(item.name.partition(".")[0] for item in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                imported.add(node.module.partition(".")[0])
    return sorted(names.get(module, module) for module in imported & packages)


def _setup_notes(spec):
    notes = []
    for key, item in spec.inputs.items():
        if not item.get("generated_from_output") and "path" in item:
            notes.append(f"Check inputs.{key}.path ({PureWindowsPath(item['path']).name or 'empty'})")
    for key, value in spec.parameters.items():
        if key in spec.parameter_env:
            notes.append(f"Set environment variable {spec.parameter_env[key]} for {key}")
        elif value == "" and key != spec.python_param_names.get("__as_of__"):
            notes.append(f"Review empty parameter {key}")
    emails = [entry for entry in [*spec.outputs.values(), *spec.events] if entry.get("mode") == "draft"
              and entry.get("enabled", True)]
    if emails:
        notes.append(f"{len(emails)} email actions save local .eml drafts. SMTP is off.")
    return notes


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
    with explicit_macro_roots(roots), portfolio_macro_roots((source.parent, *roots)):
        artifact = ModularPackageGenerator().generate(
            workflow, answers=answers or None, input_bindings=bindings, optimization_level=2,
        )
    args.stage = "Writing the package"
    notes = _setup_notes(artifact.config_spec)
    dependencies = _requirements(artifact.files)
    report = {
        "status": "generated", "source": str(source), "source_sha256": workflow.source_hash,
        "package": str(destination), "optimization_level": 2, "native_equivalence": "unverified",
        "designer": "not_run", "node_count": len(workflow.nodes), "edge_count": len(workflow.edges),
        "settings_source": reused or "workflow defaults", "snapshot_case": str(args.case) if args.case else None,
        "before_running": notes,
    }
    with TemporaryDirectory(dir=destination.parent, prefix=".convert-") as temp:
        package = Path(temp) / "package"
        artifact.write(package)
        (package / "reports").mkdir()
        (package / "reports/conversion.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        (package / "requirements.txt").write_text("".join(f"{dep}\n" for dep in dependencies), encoding="utf-8")
        guide = [
            f"# {source.stem}", "", "Exported from the saved workflow. Designer verification has not run.",
            "", "## Run locally", "", "Use Python 3.11 or later. Review config.toml and install any additional",
            "dependencies used by embedded Python scripts. Relative inputs resolve beside config.toml.",
            "Outputs go to output/ by default.", "", "~~~powershell",
            "python -m pip install -r requirements.txt", "python cli.py", "~~~", "",
            "## Before running", "", *(f"- {note}" for note in notes),
        ]
        if reused:
            guide.extend(["", f"Settings loaded from {reused}."])
        if args.case:
            guide.extend(["", f"Input paths reference snapshots in {args.case.resolve()}. Keep the case or update the paths."])
        if any("SMTP" in note for note in notes):
            guide.extend(["", 'For live delivery set mode = "smtp" on the selected email output or event.',
                          "Configure the server and supply SMTP_USERNAME and SMTP_PASSWORD through the environment."])
        (package / "README.md").write_text("\n".join(guide) + "\n", encoding="utf-8")
        package.rename(destination)
    lines = [f"Package: {destination}", f"Workflow: {len(workflow.nodes)} tools, {len(workflow.edges)} connections",
             "Designer: not run (unverified)"]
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
