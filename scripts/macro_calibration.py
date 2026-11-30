"""Calibrate native macro lowering against installed Designer and Python tools."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as ET

from alteryx2python.generator.macro_sources import resolve_macro_path
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parity.runner import CaptureContext, read_yxdb
from alteryx2python.parity.snapshot import compare_snapshots, frame_snapshot
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.workflow_generator import WorkflowBuilder


ROOT = Path(__file__).resolve().parents[1]


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")


def save_xml(path, root):
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def copy_macro_input_assets(root, source_dir, destination):
    """Mirror local MacroInput schema fixtures used when Designer opens a macro."""
    for file in root.findall(".//Properties/Configuration/FileInput/Configuration/File"):
        raw = (file.text or "").strip().partition("|||")[0]
        relative = Path(raw)
        if not raw or relative.is_absolute() or ".." in relative.parts:
            continue
        source = source_dir / relative
        target = destination / relative
        if source.is_file() and source.resolve() != target.resolve():
            if target.exists() and target.read_bytes() != source.read_bytes():
                raise ValueError(f"Macro input fixtures collide: {relative}")
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                shutil.copy2(source, target)


def copy_macro_graph(source, directory, inventory, copies, stack=()):
    """Rename each distinct source once so the compiler can detect reuse."""
    if source in stack:
        raise ValueError(f"Recursive calibration macro: {source.name}")
    if source in copies:
        return copies[source]
    root = ET.parse(source).getroot()
    directory.mkdir(parents=True, exist_ok=True)
    copy_macro_input_assets(root, source.parent, directory)
    clone = directory / f"Calibration_{len(copies) + 1}_{source.name}"
    copies[source] = clone
    for node in root.iter("Node"):
        settings = node.find("EngineSettings")
        if settings is None or not (raw := settings.get("Macro")):
            continue
        child = resolve_macro_path(raw, source.parent)
        if child is None:
            raise FileNotFoundError(raw)
        child_clone = copy_macro_graph(child, directory, inventory, copies, (*stack, source))
        settings.set("Macro", str(child_clone.relative_to(directory)))
    save_xml(clone, root)
    graph = XmlWorkflowParser().parse(clone)
    inventory.append({
        "file": clone.name,
        "source": source.name,
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "nodes": [{"id": n.node_id, "tool": n.tool_type} for n in graph.nodes],
        "edges": [[e.source_node_id, e.source_anchor, e.target_node_id, e.target_anchor] for e in graph.edges],
    })
    return clone


def boundary(root, kind):
    return [
        node.findtext("Properties/Configuration/Name")
        for node in root.iter("Node")
        if (gui := node.find("GuiSettings")) is not None and f".{kind}." in gui.get("Plugin", "")
    ]


def wrapper(case, source, directory, name, native_output=False):
    builder = WorkflowBuilder()
    file_input = builder.add_text_input(
        case["columns"], [["" if value is None else value for value in row] for row in case["rows"]]
    )
    source_anchor = "Output"
    if case.get("empty"):
        filter_id = builder.add_filter("1 = 0")
        builder.connect(file_input, filter_id)
        file_input, source_anchor = filter_id, "True"
    sink = builder.add_csv_output("output.csv")
    macro = builder._tool_id()
    installed = ET.parse(source).getroot()
    input_anchor = case.get("input_anchor") or boundary(installed, "MacroInput")[0]
    output_anchor = case.get("output_anchor") or boundary(installed, "MacroOutput")[0]
    builder.connect(file_input, macro, source_anchor=source_anchor, target_anchor=input_anchor)
    builder.connect(macro, sink, source_anchor=output_anchor)
    root = ET.fromstring(builder.render())
    node = ET.SubElement(root.find("Nodes"), "Node", ToolID=str(macro))
    ET.SubElement(ET.SubElement(node, "GuiSettings"), "Position", x="380", y="186")
    cfg = ET.SubElement(ET.SubElement(node, "Properties"), "Configuration")
    for key, value in case.get("values", {}).items():
        ET.SubElement(cfg, "Value", name=key).text = str(value) if value is not None else None
    macro_ref = str(source.relative_to(directory)) if source.is_relative_to(directory) else str(source)
    ET.SubElement(node, "EngineSettings", Macro=macro_ref)
    if native_output:
        config = root.find(f"./Nodes/Node[@ToolID='{sink}']/Properties/Configuration")
        config.clear()
        ET.SubElement(config, "File", FileFormat="19").text = "designer.yxdb"
    else:
        root.find(f"./Nodes/Node[@ToolID='{sink}']/Properties/Configuration/FormatSpecificOptions/CodePage").text = "65001"
    result = directory / f"{name}.yxmd"
    save_xml(result, root)
    return result, str(macro), output_anchor


def python_run(path, macro_id, output_anchor, receipt=None):
    workflow = XmlWorkflowParser().parse(path)
    trace = CaptureContext()
    try:
        result = run_workflow_graph(workflow, trace, target_node_ids={macro_id})
        return result.node_results[macro_id].outputs[output_anchor]
    finally:
        if receipt:
            write_json(receipt, {"nodes": trace.nodes, "macro_invocations": trace.macro_invocations})


def independent_phase2(package, case_dir):
    """Execute the package in isolation while preserving null/empty distinctions."""
    launcher = """
from pathlib import Path
import sys
sys.path.insert(0, str(Path.cwd()))
from package.pipeline import transform
from package.io_utils import load_config, read_reference_table
config = load_config(output_dir=Path.cwd() / "phase2")
references = {key: read_reference_table(config, key) for key in config.get("references", {})}
transform({}, parameters=config.get("parameters"), references=references).to_pickle("phase2-output.pkl")
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", launcher], cwd=case_dir, text=True,
        capture_output=True, timeout=90, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "Phase 2 process failed")
    import pandas as pd

    return pd.read_pickle(package.parent / "phase2-output.pkl")


def stage(report, name, execute):
    try:
        result = execute()
    except Exception as error:
        report[name] = {"status": "failed", "error": f"{type(error).__name__}: {error}"}
        return None
    report[name] = {"status": "passed"}
    return result


def prepare(case, destination, install):
    source = resolve_macro_path(case["macro"], install or ROOT)
    if source is None:
        raise FileNotFoundError(case["macro"])
    directory = destination / case["id"]
    directory.mkdir(parents=True, exist_ok=True)
    previous_path = directory / "manifest.json"
    previous = json.loads(previous_path.read_text(encoding="utf-8")) if previous_path.is_file() else None
    inventory = []
    clone = copy_macro_graph(source, directory / "macros", inventory, {})
    designer, _, _ = wrapper(case, clone, directory, f'{case["id"]}_designer', native_output=True)
    generic = wrapper(case, clone, directory, "generic")
    builtin_case = {**case, "values": {**case.get("values", {}), **case.get("baseline_values", {})}}
    builtin = wrapper(builtin_case, source, directory, "builtin")
    write_json(directory / "phase1-node-map.json", inventory)
    manifest = {
        "instrumented_file": designer.name,
        "instrumented_sha256": hashlib.sha256(designer.read_bytes()).hexdigest(),
        "macro_dependencies_sha256": {
            str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (directory / "macros").rglob("*.yxmc")
        },
        "probes": [],
        "sink_files": {"output": "designer.yxdb"},
    }
    assets = {path.relative_to(directory.parent).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
              for path in (directory / "macros").rglob("*") if path.is_file() and path.suffix.lower() != ".yxmc"}
    if assets:
        manifest["source_probe_hashes"] = assets
    if (directory / "designer.yxdb").exists() and previous != manifest:
        raise ValueError(f"Designer inputs changed. Use a fresh output directory for {case['id']}.")
    write_json(previous_path, manifest)
    plan = {"workflow": str(designer), "status": "ready", "run_dir": str(directory)}
    return directory, plan, generic, builtin, inventory


def verify(case, directory, generic, builtin, inventory, native_status):
    report = {
        "case": case["id"], "macro": case["macro"], "designer_status": native_status,
        "source_nodes": len(inventory[-1]["nodes"]),
        "source_expanded_nodes": sum(len(entry["nodes"]) for entry in inventory),
    }
    phase1 = stage(report, "phase1", lambda: python_run(*generic, directory / "phase1-nodes.json"))
    reference = stage(report, "python_native", lambda: python_run(*builtin))
    artifact = stage(report, "compile", lambda: ModularPackageGenerator().generate(XmlWorkflowParser().parse(generic[0])))
    phase2 = None
    if artifact:
        package_id = hashlib.sha256(json.dumps(artifact.manifest["file_sha256"], sort_keys=True).encode()).hexdigest()[:12]
        package = directory / "phase2" / package_id / "package"
        if not package.is_dir():
            artifact.write(package)
        report["package"] = package.relative_to(directory).as_posix()
        mapped = artifact.manifest["nodes"]
        report["retained_macro_nodes"] = sum(
            entry["node_id"].startswith(f"{generic[1]}__") and not entry.get("optimization")
            for entry in mapped
        )
        reasons = Counter(entry["reason"] for entry in artifact.manifest["optimization_provenance"].values())
        report.update(
            optimization_reasons=dict(reasons),
            pipeline_lines=len(artifact.files["pipeline.py"].splitlines()),
            helper_lines=len(artifact.files.get("helpers.py", "").splitlines()),
            macro_modules=sum(path.startswith("macros/") and not path.endswith("__init__.py") for path in artifact.files),
        )
        phase2 = stage(report, "standalone", lambda: independent_phase2(package, package.parent))
    native_path = directory / "designer.yxdb"
    designer = stage(report, "designer_output", lambda: read_yxdb(native_path)) if native_path.is_file() else None
    frames = {
        **{name: frame_snapshot(frame) for name, frame in {"phase1": phase1, "python_native": reference, "phase2": phase2}.items()
           if frame is not None},
        **({"designer": designer} if designer is not None else {}),
    }
    for name, snapshot in frames.items():
        write_json(directory / f"{name}-output.json", snapshot)
    report["comparisons"] = {}
    comparisons = [
        ("designer", "phase1"), ("designer", "phase2"), ("phase1", "phase2"),
        ("python_native", "phase2"), ("designer", "python_native"),
    ]
    for left, right in comparisons:
        if left in frames and right in frames:
            report["comparisons"][f"{left}/{right}"] = compare_snapshots(frames[left], frames[right])
    return report


def markdown(rows):
    lines = [
        "# Macro calibration", "",
        "| Case | Source / expanded / retained nodes | Pipeline / helper lines | Macro modules | Designer status | Python stages | Comparisons |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        nodes = f'{row["source_nodes"]} / {row["source_expanded_nodes"]} / {row.get("retained_macro_nodes", "—")}'
        stages = ", ".join(f"{name}={row[name]['status']}" for name in ("phase1", "python_native", "compile", "standalone") if name in row)
        comparisons = ", ".join(f"{name}={'match' if not result['differences'] else 'mismatch'}"
                                for name, result in row["comparisons"].items()) or "—"
        lines.append(
            f'| [{row["case"]}]({row["case"]}/phase1-node-map.json) | {nodes} | '
            f'{row.get("pipeline_lines", "—")} / {row.get("helper_lines", "—")} | {row.get("macro_modules", "—")} | '
            f'{row["designer_status"]} | {stages} | {comparisons} |'
        )
    for row in rows:
        gaps = [f"{name} · {entry['error']}" for name, entry in row.items()
                if isinstance(entry, dict) and entry.get("error")]
        if gaps or row.get("package"):
            lines += ["", f'## {row["case"]}', "", *[f"- {gap}" for gap in gaps]]
            if package := row.get("package"):
                lines.append(f'- [Generated pipeline]({row["case"]}/{package}/pipeline.py)')
        if probe_summary := row.get("node_probes"):
            counts = ", ".join(f"{name}={count}" for name, count in probe_summary["counts"].items())
            lines.append(f'- Designer node probes {probe_summary["status"]}, {counts}. '
                         f'[Details]({row["case"]}/native-probes/comparison.json)')
    return "\n".join(lines) + "\n"


def prepare_probes(case, directory, _plan, generic):
    from macro_calibration_probes import instrument_macro

    phase1 = json.loads((directory / "phase1-nodes.json").read_text(encoding="utf-8"))
    invocations = phase1["macro_invocations"].get(generic[1], {})
    if len(invocations) != 1:
        return None
    work = directory / "native-probes"
    cloned_root = next((directory / "macros").glob("Calibration_1_*.yxmc"))
    cloned, probes = instrument_macro(cloned_root, work / "macros", next(iter(invocations.values())), (generic[1],))
    designer, _, _ = wrapper(case, cloned, work, f'{case["id"]}_probes', native_output=True)
    write_json(work / "expected-ports.json", probes)
    write_json(work / "manifest.json", {
        "instrumented_file": designer.name,
        "instrumented_sha256": hashlib.sha256(designer.read_bytes()).hexdigest(),
        "macro_dependencies_sha256": {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                                      for path in (work / "macros").rglob("*.yxmc")},
        "probes": [],  # Empty/inactive native ports can legitimately produce no file.
        "sink_files": {"output": "designer.yxdb"},
    })
    return {"workflow": str(designer), "status": "ready", "run_dir": str(work)}


def compare_probes(directory):
    work = directory / "native-probes"
    expected = work / "expected-ports.json"
    if not expected.is_file() or not (work / "designer.yxdb").is_file():
        return None
    final = compare_snapshots(read_yxdb(directory / "designer.yxdb"), read_yxdb(work / "designer.yxdb"))
    if not final["values_match"]:
        return {"status": "instrumented_output_mismatch", "comparisons": {}}
    compared = {}
    for probe in json.loads(expected.read_text(encoding="utf-8")):
        identity = "/".join([*probe["call_path"], probe["node"], probe["anchor"]])
        path = work / probe["file"]
        compared[identity] = (compare_snapshots(read_yxdb(path), probe["expected"])
                              if path.is_file() else {"status": "missing_probe"})
    result = {"status": "compared", "comparisons": compared}
    write_json(work / "comparison.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path, nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--install", type=Path, help="Optional directory containing installed macros")
    parser.add_argument("--designer", type=Path, help="Run Designer from this AlteryxGui.exe")
    parser.add_argument("--timeout", type=int, default=45)
    parser.add_argument("--probes", action="store_true", help="Capture nested node outputs in a separate Designer run")
    args = parser.parse_args()
    destination = args.out.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    cases = [case for path in args.fixtures for case in json.loads(path.read_text(encoding="utf-8-sig"))]
    case_ids = [case["id"] for case in cases]
    if len(set(case_ids)) != len(case_ids) or any(not case_id or not case_id.replace("-", "").replace("_", "").isalnum() for case_id in case_ids):
        parser.error("Case IDs must be unique and contain only letters, digits, hyphens or underscores")
    prepared = [prepare(case, destination, args.install) for case in cases]
    plan_path = destination / "designer-plan.json"
    run_path = destination / "designer-run.json"
    write_json(plan_path, [entry[1] for entry in prepared if not (entry[0] / "designer.yxdb").is_file()])
    outcomes = {}
    if run_path.is_file():
        outcomes.update({entry["workflow"]: entry for entry in json.loads(run_path.read_text(encoding="utf-8-sig"))})
    if args.designer and json.loads(plan_path.read_text(encoding="utf-8")):
        subprocess.run([
            "pwsh", "-NoProfile", "-File", str(ROOT / "scripts/designer_click_run.ps1"),
            "-Plan", str(plan_path), "-Report", str(run_path),
            "-DesignerLauncher", str(args.designer), "-TimeoutSeconds", str(args.timeout),
        ], check=False, timeout=max(120, args.timeout * len(cases) + 60))
    if run_path.is_file():
        outcomes.update({entry["workflow"]: entry for entry in json.loads(run_path.read_text(encoding="utf-8-sig"))})
        write_json(run_path, list(outcomes.values()))
    rows = [
        verify(case, directory, generic, builtin, inventory, outcomes.get(plan["workflow"], {}).get("status", "not_run"))
        for case, (directory, plan, generic, builtin, inventory) in zip(cases, prepared)
    ]
    if args.probes:
        probe_entries = [
            entry for case, (directory, plan, generic, _, _) in zip(cases, prepared)
            if (directory / "designer.yxdb").is_file()
            and not (directory / "native-probes" / "designer.yxdb").is_file()
            and (entry := prepare_probes(case, directory, plan, generic)) is not None
        ]
        if args.designer and probe_entries:
            probe_plan = destination / "designer-probe-plan.json"
            write_json(probe_plan, probe_entries)
            subprocess.run([
                "pwsh", "-NoProfile", "-File", str(ROOT / "scripts/designer_click_run.ps1"),
                "-Plan", str(probe_plan), "-Report", str(destination / "designer-probe-run.json"),
                "-DesignerLauncher", str(args.designer), "-TimeoutSeconds", str(args.timeout),
            ], check=False, timeout=max(120, args.timeout * len(probe_entries) + 60))
        for row, (directory, *_) in zip(rows, prepared):
            if comparison := compare_probes(directory):
                row["node_probes"] = {
                    "status": comparison["status"],
                    "counts": dict(Counter(entry["status"] for entry in comparison["comparisons"].values())),
                }
    write_json(destination / "calibration.json", rows)
    (destination / "SUMMARY.md").write_text(markdown(rows), encoding="utf-8")


if __name__ == "__main__":
    main()
