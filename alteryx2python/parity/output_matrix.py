"""Exercise file output options on shared Classic and AMP canvases."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder
from .designer_evidence import record_designer_evidence
from .migration import launch_designer, prepare_migration
from .runner import verify_manifest, write_json
from .target_delivery import verify_target_delivery


def build_canvas(folder: Path, *, amp: bool, empty: bool, collision: bool = False, cancel: bool = False):
    """Keep all paths synthetic. Use the same columns and values on both sides of each flip."""
    from openpyxl import Workbook

    folder.mkdir(parents=True, exist_ok=False)
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Name", "Path"], [["sample", "dynamic.xlsx|||Data"]])
    branch = builder.add_filter('[Name] = "sample"')
    builder.connect(source, branch)
    anchor = "False" if empty else "True"
    if collision:
        book = Workbook()
        book.active.title = "Data"
        book.active.append(["seed"])
        book.save(folder / "existing.xlsx")
        writer = builder._node("DbFileOutput", (
            '<File FileFormat="25">existing.xlsx|||Data</File><Passwords/>'
            '<FormatSpecificOptions><OutputOption>Create</OutputOption></FormatSpecificOptions>'
            '<MultiFile value="False"/>'), (500, 100))
        builder.connect(source, writer)
    builder.connect(source, builder.add_csv_output("independent.csv"))
    options = {}
    if not collision:
        for index, label in enumerate(("baseline", "no_header", "suppress", "disabled")):
            sink = builder.add_csv_output(f"{label}.csv", (500, 260 + index * 90))
            options[label] = sink
            builder.connect(branch, sink, source_anchor=anchor)
        for keep in (False, True):
            name = "kept" if keep else "dropped"
            formula = builder.add_formula([("Path", "V_WString", "128", f'"{name}.xlsx|||Data"')])
            builder.connect(branch, formula, source_anchor=anchor)
            sink = builder._node("DbFileOutput", (
                f'<File FileFormat="25">{name}-template.xlsx|||Data</File><Passwords/>'
                '<FormatSpecificOptions><OutputOption>OverwriteFile</OutputOption></FormatSpecificOptions>'
                '<MultiFile value="True"/><MultiFileType>Path</MultiFileType>'
                f'<MultiFileField>Path</MultiFileField><KeepField value="{keep}"/>'), (500, 675 + int(keep) * 90))
            builder.connect(formula, sink)

    root = ET.fromstring(builder.render())
    for label, tool in options.items():
        config = root.find(f".//Node[@ToolID='{tool}']/Properties/Configuration")
        if label == "disabled":
            ET.SubElement(config, "Disable").text = "True"
        if label == "no_header":
            config.find("FormatSpecificOptions/HeaderRow").text = "False"
        if label == "suppress":
            ET.SubElement(config.find("FormatSpecificOptions"), "SuppressBlankFile").text = "True"
    properties = root.find("Properties")
    ET.SubElement(properties, "RunWithE2", value=str(amp))
    ET.SubElement(properties, "CancelOnError", value=str(cancel))
    path = folder / "outputs.yxmd"
    path.write_bytes(ET.tostring(root, encoding="utf-8", xml_declaration=True))
    return path


def check_python(source, directory, *, empty, collision, cancel):
    """Run the actual standalone entrypoint, including file writes and exit status."""
    from openpyxl import load_workbook

    package = directory / "python"
    artifact = ModularPackageGenerator().generate(XmlWorkflowParser().parse(source), optimization_level=2)
    artifact.write(package)
    outputs = package / "output"
    outputs.mkdir()
    if collision:
        (outputs / "existing.xlsx").write_bytes((source.parent / "existing.xlsx").read_bytes())
    process = subprocess.run([sys.executable, "-I", "-X", "utf8", str(package / "cli.py")],
                             cwd=package, capture_output=True, timeout=90)
    (directory / "python.log").write_bytes(process.stdout + process.stderr)
    if collision:
        if not process.returncode or b"already exists" not in process.stderr:
            raise ValueError("Expected a Create sheet conflict. See python.log")
    elif process.returncode:
        raise ValueError("Python execution failed. See python.log")
    if (outputs / "independent.csv").exists() != (not collision or not cancel):
        raise ValueError("CancelOnError did not control the independent writer")
    if collision:
        return
    if (outputs / "disabled.csv").exists() or (outputs / "suppress.csv").exists() == empty:
        raise ValueError("Unexpected Disable or SuppressBlankFile behavior")
    baseline = (outputs / "baseline.csv").read_bytes()
    no_header = (outputs / "no_header.csv").read_bytes()
    if not baseline.startswith(b"Name,Path") or no_header.startswith(b"Name,Path") or bool(no_header) == empty:
        raise ValueError("CSV HeaderRow did not change the generated bytes")
    for label in ("kept", "dropped"):
        file = outputs / f"{label}.xlsx"
        if file.exists() == empty:
            raise ValueError(f"Unexpected dynamic output for {label}")
        if not empty:
            book = load_workbook(file)
            headers = [cell.value for cell in book["Data"][1]]
            book.close()
            if ("Path" in headers) != (label == "kept"):
                raise ValueError(f"KeepField did not control the Path column for {label}")


def verify_replay_source(case, source, collision):
    # Preparation expands the path of an existing workbook in the saved copy.
    # Normalize only that specific fixture path. Keep every other setting exact.
    saved = ET.parse(case / "outputs.yxmd").getroot()
    if collision:
        seed = case.parent / "existing.xlsx"
        for file in saved.iter("File"):
            if file.text == f"{seed}|||Data":
                file.text = "existing.xlsx|||Data"
    if ET.tostring(saved) != ET.tostring(ET.parse(source).getroot()):
        raise ValueError("Saved native case has different configuration")


def check_outputs(work_dir, *, designer_pid=None, native_runs=None, timeout=90):
    work_dir = work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=False)
    checks = []
    for engine in ("classic", "amp"):
        for scenario in ("rows", "empty", "continue", "cancel"):
            label = f"{engine}-{scenario}"
            folder = work_dir / label
            collision = scenario in {"continue", "cancel"}
            options = dict(empty=scenario == "empty", collision=collision, cancel=scenario == "cancel")
            row = {"case": label, "status": "failed", "native": "not_run"}
            checks.append(row)
            try:
                source = build_canvas(folder, amp=engine == "amp", **options)
                check_python(source, folder, **options)
                row["python"] = "expected_error" if collision else "passed"
                row["cancel_on_error"] = options["cancel"]
                if designer_pid or native_runs:
                    case = (native_runs.resolve() if native_runs else work_dir) / label / "case"
                    if not native_runs:
                        prepare_migration(source, case, include_probes=False, target_backend=True)
                        receipt = launch_designer(case, "auto", designer_pid, timeout=timeout)
                        record_designer_evidence(case / "native", verify_manifest(case / "native"), receipt,
                                                 receipt_path=case / "designer-run.json")
                    else:
                        verify_replay_source(case, source, collision)
                    manifest = verify_manifest(case / "native")
                    specs = manifest["sink_specs"]
                    row["disabled"] = [node for node, spec in specs.items() if spec["disabled"]]
                    if not collision and len(row["disabled"]) != 1:
                        raise ValueError("Expected one disabled output")
                    result = verify_target_delivery(case, folder / "comparison", timeout=timeout,
                                                    semantics="strict" if collision else "modern")
                    row["native"] = result["native_status"]
                    row["comparison"] = result["status"]
                    row["outputs"] = {sink["node_id"]: sink["targets"]["o2"]["status"] for sink in result["sinks"]}
                    row["zero_files"] = result.get("empty_outputs", {})
                    if collision:
                        receipt, = json.loads((case / "designer-run.json").read_text(encoding="utf-8-sig"))
                        row["missing"] = receipt.get("missing_outputs", [])
                        conflict = next(node for node in specs if specs[node]["output_option"] == "Create")
                        if conflict not in row["missing"] or result["native_status"] != "partial":
                            raise ValueError("Expected incomplete native outputs after the sheet conflict")
                        if not options["cancel"] and not any(
                            sink["targets"]["o2"]["status"] in {"match", "coarse_match"} for sink in result["sinks"]
                        ):
                            raise ValueError("No matching independent file after the sheet conflict")
                        if result["targets"] and result["targets"]["o2"]["status"] != "failed":
                            raise ValueError("Expected Python to report the sheet conflict during comparison")
                        if result["status"] == "mismatch":
                            raise ValueError("A captured file differed after the sheet conflict")
                        if options["cancel"] and result["sinks"]:
                            # AMP can commit an independent branch before cancellation.
                            row["detail"] = "Native files survived cancellation. Inspect their comparison separately."
                            row["status"] = "review"
                        else:
                            row["status"] = "expected_error"
                        continue
                    if not result["business_pass"]:
                        raise ValueError("Check comparison/acceptance.json")
                row["status"] = "passed"
            except (OSError, ValueError, RuntimeError, ET.ParseError, subprocess.TimeoutExpired) as exc:
                row["detail"] = str(exc)
            finally:
                print(label, row["status"], row.get("detail", ""), flush=True)
                write_json(work_dir / "output-matrix.json", checks)
    return 1 if any(row["status"] in {"failed", "review"} for row in checks) else 0
