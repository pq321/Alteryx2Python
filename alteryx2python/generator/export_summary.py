"""Shared offline export reporting. A writer can create zero, one or many files."""
from pathlib import Path

from alteryx2python.audit_contracts import output_configuration_warnings
from .package_docs import setup_notes


def package_summary(artifact, workflow):
    spec = artifact.config_spec
    active = [item for item in spec.outputs.values() if not item.get("disabled") and item.get("enabled", True)]
    writers = [item for item in active if not item.get("format", "").startswith("email_")]
    manual = artifact.manifest.get("manual_steps", [])
    return {
        "status": "needs_edit" if manual else "generated",
        "semantics": artifact.manifest["semantics"],
        "node_count": len(workflow.nodes),
        "edge_count": len(workflow.edges),
        "file_writers": len(writers),
        "dynamic_writers": sum(bool(item.get("multi_file_field")) for item in writers),
        "email_actions": len(active) - len(writers),
        "manual_steps": manual,
        "before_running": setup_notes(spec),
        "output_configuration_warnings": output_configuration_warnings(workflow),
    }


def package_lines(report, verbose=False):
    folder = Path(report["package"])
    lines = [f"Package: {folder}", f"Workflow: {report['node_count']} tools, {report['edge_count']} connections"]
    if report["file_writers"]:
        line = f"File output steps: {report['file_writers']}"
        if report["dynamic_writers"]:
            line += f" ({report['dynamic_writers']} dynamic, file count determined at runtime)"
        lines.append(line)
    notes = report["before_running"]
    if not verbose:
        paths = sum(note.startswith("Check inputs.") for note in notes)
        params = sum(note.startswith("Review empty") for note in notes)
        review = [f"{n} {label}{'s' if n > 1 else ''}" for n, label in
                  ((paths, "input path"), (params, "empty parameter")) if n]
        if review:
            lines.append("Review config.toml: " + ", ".join(review))
        notes = [s for s in notes if not s.startswith(("Check inputs.", "Review empty"))]
    lines.extend(notes)
    warnings = report["output_configuration_warnings"]
    lines.extend(warnings if verbose else warnings[:3])
    if not verbose and len(warnings) > 3:
        lines.append(f"{len(warnings) - 3} more output notices. Use --verbose for details.")
    if manual := report["manual_steps"]:
        lines.append(f"Edit manual_steps.py before running ({len(manual)} step{'s' if len(manual) != 1 else ''}).")
        for step in manual if verbose else manual[:3]:
            lines.append(f"  {step['function']} — {step['tool']} #{step['node_id']} — {step['reason']}")
    action = "Run after editing" if manual else "Run"
    lines.append(f'{action}: python "{folder / "cli.py"}"')
    return lines


def readable_display(report):
    if error := report.get("error"):
        return f"[EXPORT] FAILED\n{error['message'] or error['type']}"
    if report["format"] == "single-file":
        return f"[EXPORT] SUCCESS\nScript: {report['files'][0]}"
    verdict = "NEEDS EDIT" if report["manual_steps"] else "SUCCESS"
    return "\n".join([f"[EXPORT] {verdict}", *package_lines(report, report["verbose"])])
