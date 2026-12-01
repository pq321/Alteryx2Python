"""Verify isolated target packages against the saved file-format matrix."""

import argparse
import json
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from openpyxl import load_workbook

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.yxdb_amp import is_amp_yxdb, read_amp_yxdb
from alteryx2python.yxdb_file import read_yxdb_records


def workbook_snapshot(path):
    workbook = load_workbook(path)
    try:
        sheets = [
            (sheet.title, [
                [(cell.value, cell.number_format, cell.font.bold) for cell in row]
                for row in sheet.iter_rows()
            ])
            for sheet in workbook
        ]
    finally:
        workbook.close()
    with ZipFile(path) as archive:
        vba = archive.read("xl/vbaProject.bin") if "xl/vbaProject.bin" in archive.namelist() else None
    return sheets, vba


def compare_files(native, target):
    if not native.is_file():
        return "native_output_missing", ["artifact"]
    if not target.is_file():
        return "target_output_missing", ["artifact"]
    suffix = native.suffix.lower()
    if suffix in {".xlsx", ".xlsm"}:
        left, right = workbook_snapshot(native), workbook_snapshot(target)
        differences = [name for name, a, b in zip(("worksheet_cells_and_styles", "vba_project"), left, right) if a != b]
    elif suffix == ".yxdb":
        left_amp, right_amp = is_amp_yxdb(native), is_amp_yxdb(target)
        left = (read_amp_yxdb if left_amp else read_yxdb_records)(native)
        right = (read_amp_yxdb if right_amp else read_yxdb_records)(target)
        field_keys = ("name", "type", "size", "scale")
        left_fields, right_fields = (
            [tuple(field.get(key) for key in field_keys) for field in fields]
            for fields in (left[0], right[0])
        )
        differences = [
            name for name, a, b in (
                ("container", left_amp, right_amp), ("schema", left_fields, right_fields),
                ("rows", left[1], right[1]),
            ) if a != b
        ]
    elif suffix == ".json":
        differences = [] if json.loads(native.read_bytes()) == json.loads(target.read_bytes()) else ["json_values"]
    else:
        differences = [] if native.read_bytes() == target.read_bytes() else ["bytes"]
    return ("mismatch" if differences else "match"), differences


def run_cases(workflow, cases, level):
    nodes = {str(case["node"]) for case in cases.values()}
    document = ET.parse(workflow)
    keep = nodes | {
        connection.find("Origin").get("ToolID")
        for connection in document.findall("Connections/Connection")
        if connection.find("Destination").get("ToolID") in nodes
    }
    for node in list(document.find("Nodes")):
        if node.get("ToolID") not in keep:
            document.find("Nodes").remove(node)
    for connection in list(document.find("Connections")):
        if any(endpoint.get("ToolID") not in keep for endpoint in connection):
            document.find("Connections").remove(connection)
    with TemporaryDirectory(prefix="a2p-file-formats-") as directory:
        work = Path(directory)
        outputs = work / "outputs"
        seeds = workflow.parent / "seeds"
        if seeds.exists():
            shutil.copytree(seeds, outputs)
        try:
            ir = XmlWorkflowParser().parse_xml(ET.tostring(document.getroot(), encoding="unicode"), workflow)
            artifact = ModularPackageGenerator().generate(ir, optimization_level=level)
            artifact.write(work / "candidate")
        except (ValueError, NotImplementedError) as exc:
            return None, ("target_compile_error", str(exc))
        process = subprocess.run(
            [sys.executable, "-I", "-c",
             "import runpy, sys; sys.path.insert(0, '.'); runpy.run_module('candidate', run_name='__main__')",
             "--input-dir", str(workflow.parent), "--output-dir", str(outputs)],
            cwd=work, capture_output=True, text=True, errors="replace", timeout=60,
        )
        if process.returncode:
            return None, ("target_runtime_error", process.stderr.strip().splitlines()[-1])
        return {
            name: compare_files(workflow.parent / case["path"], outputs / case["path"])
            for name, case in cases.items()
        }, None


def compare_cases(workflow, cases, level):
    matches, failure = run_cases(workflow, cases, level)
    if failure is None:
        return matches
    if len(cases) == 1:
        return {next(iter(cases)): (failure[0], [failure[1]])}
    items = list(cases.items())
    half = len(items) // 2
    return compare_cases(workflow, dict(items[:half]), level) | compare_cases(workflow, dict(items[half:]), level)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    root = args.directory.resolve()
    results = []
    for workflow in sorted(root.glob("*/*/*.yxmd")):
        folder = workflow.parent
        cases = json.loads((folder / "cases.json").read_text(encoding="utf-8"))
        receipt = json.loads((folder / "designer-run.json").read_text(encoding="utf-8-sig"))
        if not any(item.get("status") == "outputs_ready" for item in receipt):
            raise ValueError(f"No completed native run for {workflow}")
        for level in (0, 2):
            for name, (status, differences) in compare_cases(workflow, cases, level).items():
                evidence = folder / cases[name]["path"]
                results.append({
                    "workflow": workflow.relative_to(root).as_posix(), "case": name,
                    "optimization_level": level, "status": status, "differences": differences,
                    "native_sha256": sha256(evidence.read_bytes()).hexdigest() if evidence.is_file() else None,
                })
    args.report.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return int(any(case["status"] != "match" for case in results))


if __name__ == "__main__":
    raise SystemExit(main())
