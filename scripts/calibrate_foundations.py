"""Build and compare local Designer probes for expression and file I/O support."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pandas as pd

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parity.migration import prepare_migration, resume_migration
from alteryx2python.parity.runner import file_hash, read_yxdb, write_json
from alteryx2python.parity.snapshot import compare_snapshots, frame_snapshot
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.tools.dbfileoutput import write_xlsx
from alteryx2python.workflow_generator import WorkflowBuilder

ROOT = Path(__file__).resolve().parents[1]

EXPRESSION_PROBES = {
    "language": {
        "equal": ('[A] = [B]', 'Bool'),
        "member": ('[A] IN ("alpha", "beta")', 'Bool'),
        "not_member": ('[A] NOT IN ("ALPHA")', 'Bool'),
        "null_equal": ('Null() = Null()', 'Bool'),
        "not_operator": ('NOT (1 = 0)', 'Bool'),
        "comments": ('1 /* block comment */ + 2 // line comment', 'Int64'),
        "length": ('Length([A])', 'Int64'),
        "number_kind": ('IsNumber([Amount])', 'Bool'),
        "text_kind": ('IsNumber([A])', 'Bool'),
        "integer_kind": ('IsInteger(1.0)', 'Bool'),
        "string_kind": ('IsString([A])', 'Bool'),
    },
    "conversion": {
        "left_trim": ('TrimLeft("  left")', 'V_WString'),
        "right_trim": ('TrimRight("right  ")', 'V_WString'),
        "formatted": ('ToString(1234.5, 2, 1, ",")', 'V_WString'),
        "parsed": ('ToNumber("1.234,56", 1, 1, ",")', 'Double'),
        "added_month": ('ToString(DateTimeAdd("2024-01-31", 1, "months"))', 'V_WString'),
        "added_year": ('ToString(DateTimeAdd("2024-02-29", 1, "years"))', 'V_WString'),
        "months": ('DateTimeDiff("2024-02-29", "2024-01-31", "months")', 'Int64'),
        "diff_day": ('DateTimeDiff("2024-02-29 00:00:00", "2024-01-29 00:00:01", "mon")', 'Int64'),
        "trim_fraction": ('DateTimeTrim("2024-02-29 11:00:00.123456", "msec")', 'V_WString'),
        "null_format": ('ToString(Null())', 'V_WString'),
    },
    "standard_functions": {
        "reverse": ('ReverseString("Alteryx")', 'V_WString'),
        "first": ('ReplaceFirst("aa", "a", "b")', 'V_WString'),
        "words": ('CountWords("one two  three")', 'Int64'),
        "codepoint": ('CharToInt("Ω")', 'Int64'),
        "power": ('Pow(2, 3)', 'Double'),
        "modulo": ('Mod(-7, 3)', 'Double'),
        "min_index": ('MinIDX(10, 2, 3)', 'Int64'),
        "max_index": ('MaxIDX(10, 2, 3)', 'Int64'),
        "hash": ('MD5_UTF8("Ω")', 'V_WString'),
        "cash_npv": ('FinanceNPV(0.1, -100, 120)', 'Double'),
        "cash_irr": ('FinanceIRR(-100, 60, 60)', 'Double'),
        "cash_xnpv": ('FinanceXNPV(0.1, -100, "2023-01-01", 120, "2024-01-01")', 'Double'),
        "cash_xirr": ('FinanceXIRR(-100, "2023-01-01", 120, "2024-01-01")', 'Double'),
        "pv": ('FinancePV(0.05, 5, -20, 0, 0)', 'Double'),
        "fv": ('FinanceFV(0.05, 5, -20, 0, 0)', 'Double'),
        "periods": ('FinanceNPER(0.05, -20, 80, 0, 0)', 'Double'),
        "rate": ('FinanceRate(5, -20, 80, 0, 0)', 'Double'),
        "pmt": ('FinancePMT(0.05, 5, 80, 0, 0)', 'Double'),
        "mirr": ('FinanceMIRR(0.05, 0.07, -100, 60, 60)', 'Double'),
        "unicode_hash": ('MD5_UNICODE("Ω")', 'V_WString'),
    },
}


def expression_canvas(root, name, probes):
    folder = root / name
    folder.mkdir(exist_ok=True)
    builder = WorkflowBuilder()
    source = builder.add_text_input(["A", "B", "Amount"], [["Alpha", "alpha", 7], ["", "beta", ""], ["gamma", "", 9]])
    formula = builder.add_formula([(field, kind, "", expr) for field, (expr, kind) in probes.items()])
    builder.connect(source, formula)
    portable = folder / "portable.yxmd"
    portable.write_text(builder.render(), encoding="utf-8")
    sink = builder._node("DbFileOutput", '<File FileFormat="19">result.yxdb</File>', (400, 100))
    builder.connect(formula, sink)
    designer = folder / f"foundations_{name}.yxmd"
    designer.write_text(builder.render(), encoding="utf-8")
    write_json(folder / "manifest.json", {
        "instrumented_file": designer.name, "instrumented_sha256": file_hash(designer),
        "probes": [], "macro_dependencies_sha256": {}, "sink_files": {str(sink): "result.yxdb"},
    })
    return {"workflow": str(designer), "run_dir": str(folder), "status": "ready"}, portable, str(formula)


def file_canvas(root, name, input_suffix, input_code, output_suffix):
    folder = root / name
    assets = folder / "fixtures"
    assets.mkdir(parents=True)
    for letter, amount in (("b", 20), ("a", 10)):
        file = assets / f"part-{letter}{input_suffix}"
        if input_suffix == ".csv":
            file.write_text(f"Amount\n{amount}\n", encoding="utf-8")
        else:
            write_xlsx(file, pd.DataFrame({"Amount": [amount]}), "Trades")
    output = folder / f"summary{output_suffix}"
    if output_suffix == ".xlsm":
        write_xlsx(output, pd.DataFrame({"Sentinel": ["preserved"]}), "Keep")
        write_xlsx(output, pd.DataFrame({"Amount": [-1, -2]}), "Trades", mode="create")
        # Excel normally uses relative worksheet relationship targets. Designer
        # 2025.1 duplicates the xl prefix when overwriting an absolute target.
        scratch = output.with_suffix(".tmp")
        with ZipFile(output) as book, ZipFile(scratch, "w") as normalized:
            for member in book.infolist():
                content = book.read(member)
                if member.filename == "xl/_rels/workbook.xml.rels":
                    content = content.replace(b'Target="/xl/worksheets/', b'Target="worksheets/')
                normalized.writestr(member, content)
        scratch.replace(output)

    builder = WorkflowBuilder()
    selector = "|||Trades$" if input_suffix == ".xlsx" else ""
    source = builder._node("DbFileInput",
        f'<File FileFormat="{input_code}" OutputFileName="FileName" SearchSubDirs="False">'
        f'%User.FixtureDir%part-*{input_suffix}{selector}</File>'
        '<FormatSpecificOptions><HeaderRow>True</HeaderRow></FormatSpecificOptions>', (65, 100))
    if output_suffix == ".xlsm":
        sink = builder._node("DbFileOutput",
            '<File FileFormat="56">summary.xlsm|||Trades</File>'
            '<FormatSpecificOptions><OutputOption>Overwrite</OutputOption></FormatSpecificOptions>', (300, 100))
    else:
        sink = builder.add_csv_output(output.name)
    builder.connect(source, sink)
    document = ET.fromstring(builder.render())
    constant = ET.SubElement(ET.SubElement(document.find("Properties"), "Constants"), "Constant")
    for tag, value in {"Namespace": "User", "Name": "FixtureDir", "Value": str(assets) + "/"}.items():
        ET.SubElement(constant, tag).text = value
    ET.SubElement(constant, "IsNumeric", value="False")
    source_file = folder / f"foundations_{name}.yxmd"
    ET.ElementTree(document).write(source_file, encoding="utf-8", xml_declaration=True)
    case_dir = folder / "migration"
    prepare_migration(source_file, case_dir)
    entry = json.loads((case_dir / "designer-plan.json").read_text(encoding="utf-8"))[0]
    manifest = json.loads((Path(entry["run_dir"]) / "manifest.json").read_text(encoding="utf-8"))
    entry["workflow"] = str(Path(entry["run_dir"]) / manifest["instrumented_file"])
    return entry, case_dir


def compare_expression(portable, formula, directory):
    workflow = XmlWorkflowParser().parse(portable)
    phase1 = run_workflow_graph(workflow, WorkflowContext()).node_results[formula].outputs["Output"]
    artifact = ModularPackageGenerator().generate(workflow)
    package = directory / "package"
    artifact.write(package)
    # The subprocess uses the emitted package and no repository import path.
    runner = (
        'import sys; from pathlib import Path; sys.path.insert(0, str(Path.cwd())); '
        'from package.pipeline import transform; '
        'from package.io_utils import load_config, read_reference_table; '
        'config=load_config(); refs={key:read_reference_table(config,key) for key in config.get("references",{})}; '
        'transform({}, references=refs).to_pickle("phase2.pkl")'
    )
    subprocess.run([sys.executable, "-I", "-c", runner], cwd=directory, timeout=45, check=True)
    phase2 = pd.read_pickle(directory / "phase2.pkl")
    expected = read_yxdb(directory / "result.yxdb")
    return {name: compare_snapshots(expected, frame_snapshot(frame))
            for name, frame in {"phase1": phase1, "phase2": phase2}.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--designer", type=Path, required=True)
    parser.add_argument("--only", choices=("expressions", "files"))
    args = parser.parse_args()
    root = args.out.resolve()
    root.mkdir(parents=True, exist_ok=False)
    expressions = [expression_canvas(root, name, probes) for name, probes in EXPRESSION_PROBES.items()] if args.only != "files" else []
    files = [file_canvas(root, "wildcard_csv", ".csv", 0, ".csv"),
             file_canvas(root, "wildcard_excel", ".xlsx", 25, ".xlsm")] if args.only != "expressions" else []
    pending = [entry[0] for entry in [*expressions, *files]]
    receipts = {}
    for attempt in range(3):
        if not pending:
            break
        plan, report = root / f"plan-{attempt}.json", root / f"run-{attempt}.json"
        write_json(plan, pending)
        subprocess.run(["pwsh", "-NoProfile", "-File", str(ROOT / "scripts/designer_click_run.ps1"),
                        "-Plan", str(plan), "-Report", str(report), "-DesignerLauncher", str(args.designer),
                        "-TimeoutSeconds", "42"], check=False, timeout=42 * len(pending) + 60)
        if report.is_file():
            for row in json.loads(report.read_text(encoding="utf-8-sig")):
                receipts[row["workflow"]] = row
        pending = [entry for entry in pending if not receipts.get(entry["workflow"], {}).get("output_files")]
    results = {}
    for entry, *details in [*expressions, *files]:
        folder = Path(entry["run_dir"])
        key = details[0].parent.name if len(details) == 1 else folder.name
        result = {"designer": receipts.get(entry["workflow"], {})}
        try:
            if len(details) == 2 and (folder / "result.yxdb").is_file():
                result["comparison"] = compare_expression(*details, folder)
            elif len(details) == 1 and result["designer"].get("output_files"):
                result["comparison"] = resume_migration(details[0], native_outcome="success")
        except Exception as error:
            result["error"] = f"{type(error).__name__}: {error}"
        results[key] = result
    write_json(root / "comparison.json", results)


if __name__ == "__main__":
    main()
