"""Derive navigation, dependency hints and measurements from the delivered source."""

from __future__ import annotations

import ast
import json
from collections import Counter, defaultdict
from pathlib import PureWindowsPath

from .component_plan import MODULES

_DISTRIBUTIONS = {
    **{name: name for name in (
        "pandas", "numpy", "openpyxl", "xlsxwriter", "pyarrow", "requests", "scipy",
        "matplotlib", "lxml", "polars", "reportlab", "pyxlsb", "xlrd", "sqlalchemy",
        "pyodbc", "httpx", "boto3", "deltalake", "shapely", "pyproj",
    )},
    "dateutil": "python-dateutil", "yaml": "PyYAML", "PIL": "Pillow",
    "sklearn": "scikit-learn", "bs4": "beautifulsoup4",
}


def _dependencies(trees, spec):
    """Never turn an arbitrary import from user Python into a pip install."""
    core, optional = set(), set()
    for tree in trees.values():
        guarded = {
            child for block in ast.walk(tree) if isinstance(block, ast.Try)
            and any(isinstance(error, ast.Name) and error.id in {"ImportError", "ModuleNotFoundError"}
                    for handler in block.handlers if handler.type for error in ast.walk(handler.type))
            for item in block.body for child in ast.walk(item)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                package = _DISTRIBUTIONS.get(name.partition(".")[0])
                if package:
                    (optional if node in guarded else core).add(package)
    formats = {entry.get("format") for entry in (*spec.inputs.values(), *spec.outputs.values())}
    if "parquet" in formats:
        core.add("pyarrow")
    if formats & {"excel", "render_xlsx"}:
        core.add("openpyxl")
    if "render_pdf" in formats:
        core.add("reportlab")
    return {"required": sorted(core), "conditional": sorted(optional - core)}


def setup_notes(spec):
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


def _components(mappings):
    """A fused chain has one call and one output boundary. Shared definitions can have many calls."""
    groups = defaultdict(list)
    for entry in mappings:
        if entry.get("call_line") and not entry.get("optimization"):
            groups[entry["call_line"]].append(entry)
    for line, entries in sorted(groups.items()):
        step = entries[-1]
        binding = step.get("binding")
        kind = binding["section"] if binding else "transform"
        if step["tool_type"] in {"JupyterCode", "Download"}:
            kind = "external"
        elif step["tool_type"] in {"MacroLoopCall", "MacroSubgraphCall"}:
            kind = "macro"
        yield {
            "name": binding["key"] if binding else step.get("stage", step["function"]),
            "kind": kind, "file": step["file"], "line": step["line"], "call_line": line,
            "function": step["function"], "guarded": bool(step.get("guarded")),
            "inputs": list(entries[0].get("inputs", {}).values()),
            "outputs": list(step["variables"].values()),
            "parameters": step.get("parameters", []), "runtime_bindings": step.get("runtime_bindings", []),
            "source_nodes": [item["node_id"] for item in entries],
            "tools": [item["tool_type"] for item in entries],
        }


def _helper_costs(trees, components):
    """Follow direct helper references, including IO aliases and shared imports."""
    functions = {(path, item.name): item for path, tree in trees.items()
                 for item in tree.body if isinstance(item, (ast.FunctionDef, ast.ClassDef))}
    support = {"helpers.py", "io_utils.py"}
    definitions = {key: value for key, value in functions.items() if key[0] in support}
    names = defaultdict(dict)
    for path, name in definitions:
        names[path][name] = (path, name)
    for path, tree in trees.items():
        for stmt in tree.body:
            if isinstance(stmt, ast.ImportFrom) and stmt.module == "helpers":
                for alias in stmt.names:
                    names[path][alias.asname or alias.name] = ("helpers.py", alias.name)
            if (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Name)
                    and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
                    and stmt.value.id in names[path]):
                names[path][stmt.targets[0].id] = names[path][stmt.value.id]

    def uses(path, item):
        return {names[path][node.id] for node in ast.walk(item)
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in names[path]}

    edges = {key: uses(key[0], fn) for key, fn in definitions.items()}
    owners = defaultdict(set)

    def mark(owner, pending):
        while pending:
            key = pending.pop()
            if owner not in owners[key]:
                owners[key].add(owner)
                pending.update(edges.get(key, ()))

    for step in components:
        if step["kind"] in {"inputs", "references", "outputs"}:
            continue
        path = step["file"]
        mark(step["name"], uses(path, functions[path, step["function"]]))
    for path, tree in trees.items():
        if path in {"runner.py", "pipeline.py"} or path.startswith("macros/"):
            mark(path, uses(path, tree))
    for name, definition in names["io_utils.py"].items():
        if not name.startswith("_"):
            mark(name, {definition})
    return sorted((
        {"file": path, "name": name, "line": item.lineno, "lines": item.end_lineno - item.lineno + 1,
         "used_by": sorted(owners[path, name])}
        for (path, name), item in definitions.items()
    ), key=lambda row: (-row["lines"], row["file"], row["name"]))


def _flow(components):
    providers = {}
    for number, step in enumerate(components):
        key = f"step{number}"
        label = step["name"].replace("_", " ")
        if step["kind"] in {"inputs", "references", "outputs"}:
            label = f"{step['kind'].rstrip('s')} {label}"
        if step["guarded"]:
            label += " (conditional)"
        yield f'    {key}["{label}"]'
        for value in dict.fromkeys(step["inputs"]):
            if value in providers:
                yield f"    {providers[value]} --> {key}"
        for value in step["outputs"]:
            providers[value] = key


def _guide(title, spec, report, notes):
    components = report["components"]
    sizes = report["modules"]
    modules = [f"- [{path}]({path}) · {MODULES[path[:-3]]}" for path in sizes if path[:-3] in MODULES]
    lines = [
        f"# {title}", "", "Generated from the saved workflow. Designer verification has not run.",
        "", "## Run locally", "",
        "Use Python 3.11 or later. Review [config.toml](config.toml) and the input and output paths.",
        "Relative inputs resolve beside config.toml. Outputs go to output/ by default.",
        "Check the dependencies of any embedded Python before executing it.", "",
        "~~~powershell", "python -m pip install -r requirements.txt", "python cli.py", "~~~",
    ]
    optional = report["dependencies"]["conditional"]
    if optional:
        lines.extend(["", "Additional imports on conditional paths include " + ", ".join(optional) + "."])
    if notes:
        lines.extend(["", "## Before running", "", *(f"- {note}" for note in notes)])
    if any("SMTP" in note for note in notes):
        lines.extend(["", 'For live delivery set mode = "smtp" on the selected email output or event.',
                      "Configure the server and supply SMTP_USERNAME and SMTP_PASSWORD through the environment."])
    if any(step["kind"] in {"external", "operations", "macro"} for step in components):
        lines.extend(["", "Review external requests, commands and macro effects before running, including in memory."])
    lines.extend([
        "", "## Follow the workflow", "",
        "Start with [pipeline.py](pipeline.py). The diagram shows table dependencies.",
        "The table follows execution order, including conditional steps and writes.",
        "", *modules,
        "", "~~~mermaid", "flowchart TD", *_flow(components), "~~~", "",
        "| Step | Reads | Produces | Implementation |",
        "| --- | --- | --- | --- |",
    ])
    for step in components:
        inputs = ", ".join(step["inputs"]) or step["kind"]
        outputs = ", ".join(step["outputs"]) or step["name"]
        label = step["name"] + (" (conditional)" if step["guarded"] else "")
        source = f"{step['file']}#L{step['line']}"
        lines.append(f"| [{label}](pipeline.py#L{step['call_line']}) | {inputs} | {outputs} | "
                     f"[{step['file']} · {step['function']}]({source}) |")
    lines.extend([
        "", "## Maintenance", "",
        "Use `transform(tables, parameters=..., references=..., operations=...)` for in-memory data.",
        "Use `run_pipeline(config)` for configured I/O. Both functions are exported by this package.",
        "Edit input paths, output destinations and parameter values in [config.toml](config.toml).",
        "A missing required column or an unsupported format may stop a run. Earlier writes can already exist.",
        "Review the audit log for failed or skipped steps.",
        "", f"The workflow has {report['business_lines']:,} lines of orchestration, calculations and macro code.",
        f"The remaining {report['support_lines']:,} lines handle I/O, validation, logging and helper functions.",
        "[Maintenance report](reports/maintainability.json) lists each module and its largest helpers.",
        "[Source map](manifest.json) records the original tools and optimization decisions.",
    ])
    if spec.events:
        lines.extend(["", "Review the workflow event hooks in config.toml, including failure handling."])
    return "\n".join(lines) + "\n"


def package_docs(workflow, spec, files, trees, mappings, *, extra_notes=()):
    components = list(_components(mappings))
    modules = {path: len(files[path].splitlines()) for path in sorted(trees)}
    business = sum(size for name, size in modules.items()
                   if name == "pipeline.py" or name.startswith("macros/") or name.removesuffix(".py") in MODULES)
    dependencies = _dependencies(trees, spec)
    calls = [step for step in components if step["kind"] not in {"inputs", "references", "outputs"}]
    report = {
        "python_lines": sum(modules.values()), "business_lines": business,
        "support_lines": sum(modules.values()) - business, "modules": modules,
        "stage_calls": len(calls),
        "shared_calls": len(calls) - len({(step["file"], step["function"]) for step in calls}),
        "source_coverage": dict(Counter(item["status"] for item in mappings if item["original"])),
        "components": components, "helpers": _helper_costs(trees, components), "dependencies": dependencies,
    }
    notes = [*setup_notes(spec), *extra_notes]
    return {
        "README.md": _guide(PureWindowsPath(workflow.source_file or "").stem or "Workflow", spec, report, notes),
        "requirements.txt": "".join(f"{name}\n" for name in dependencies["required"]),
        "reports/maintainability.json": json.dumps(report, indent=2, ensure_ascii=False) + "\n",
    }
