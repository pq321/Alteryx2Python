import json
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pandas as pd
import pytest
from openpyxl import load_workbook

from alteryx2python.parity.migration import prepare_migration, resume_migration
from alteryx2python.parity.runner import verify_manifest
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.tools.dbfileoutput import write_xlsx
from alteryx2python.workflow_audit import audit_workflow
from alteryx2python.workflow_generator import WorkflowBuilder


def test_shared_expression_grammar_and_standalone_linking(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Name", "Amount"], [["ALPHA", 7], ["", ""], ["other", 9]])
    formula = builder.add_formula([
        ("Selected", "Bool", "1", 'NOT ([Name] NOT IN ("alpha", "unused")) /* a quote: " */'),
        ("Score", "Int64", "8", "2 ^ 3 + 7 % 3 // trailing comment"),
        ("Kind", "Bool", "1", "IsNumber([Amount]) AND IsString([Name])"),
        ("Identical", "Bool", "1", "Null() = Null()"),
        ("Date", "V_WString", "40", 'ToString(DateTimeAdd(#2024-01-31#, 1, "months"))'),
        ("Label", "V_WString", "40", 'TrimLeft(ReverseString("abc "))'),
        ("Different", "Bool", "1", '[Name] <> "alpha"'),
        ("NPV", "Double", "8", "FinanceNPV(0, 10, 20)"),
    ])
    builder.connect(source, formula)
    builder.connect(formula, builder.add_csv_output("result.csv"))
    workflow = tmp_path / "expressions.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    audit = audit_workflow(XmlWorkflowParser().parse(workflow))
    assert audit["phase_two"]["status"] == "compiled", audit
    case = tmp_path / "case"
    prepare_migration(workflow, case)
    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result
    rows = pd.read_csv(case / "delivery/delivery-output/result.csv")
    assert rows["Score"].tolist() == [9] * 3
    assert rows["Kind"].tolist() == [True] * 3
    assert rows["Identical"].tolist() == [True] * 3
    assert rows["Date"].tolist() == ["2024-02-29 00:00:00"] * 3
    assert rows["Label"].tolist() == ["cba"] * 3
    assert rows["Selected"].tolist() == [True, False, False]
    assert rows["Different"].tolist() == [False, True, True]
    assert rows["NPV"].tolist() == [30.0] * 3


def test_recursive_user_wildcard_snapshots_membership(tmp_path):
    data = tmp_path / "raw"
    (data / "branch").mkdir(parents=True)
    (data / "part-b.csv").write_text("Label\ntrade-b\n", encoding="utf-8")
    (data / "branch/part-a.csv").write_text("Label\ntrade-a\n", encoding="utf-8")
    (data / "part-too-long.csv").write_text("Label\nignored\n", encoding="utf-8")
    builder = WorkflowBuilder(next_tool_id=121)
    source = builder._node(
        "DbFileInput", '<File FileFormat="0" SearchSubDirs="True" OutputFileName="FileName">'
        '%User.Folder%part-?.csv</File>', (30, 100),
    )
    builder.connect(source, builder.add_csv_output("result.csv"))
    document = ET.fromstring(builder.render())
    constant = ET.SubElement(ET.SubElement(document.find("Properties"), "Constants"), "Constant")
    for key, value in {"Namespace": "User", "Name": "Folder", "Value": str(data) + "/"}.items():
        ET.SubElement(constant, key).text = value
    ET.SubElement(constant, "IsNumeric", value="False")
    workflow = tmp_path / "input.yxmd"
    ET.ElementTree(document).write(workflow, encoding="utf-8")
    case = tmp_path / "case"
    prepared = prepare_migration(workflow, case)
    assert prepared["phase_two_generation"] == "generated"
    audit = json.loads((case / "source-audit.json").read_text())
    assert audit["phase_two"]["status"] == "compiled"
    native = case / "native"
    manifest = verify_manifest(native)
    assert manifest["staged_input_nodes"][str(source)] == "inputs/121/part-?.csv"
    assert "inputs/121/part-?.csv" in (case / "phase-two-candidate/config.toml").read_text()
    assert len(manifest["input_patterns"][str(source)]["files"]) == 2
    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == "match", result
    rows = pd.read_csv(case / "delivery/delivery-output/result.csv")
    assert rows.to_dict("records") == [
        {"Label": "trade-a", "FileName": "part-a"}, {"Label": "trade-b", "FileName": "part-b"},
    ]
    (case / "inputs/121/part-c.csv").write_text("Label\nnew\n", encoding="utf-8")
    with pytest.raises(ValueError, match="wildcard membership changed"):
        verify_manifest(native)


@pytest.mark.parametrize("suffix, code", [(".tsv", 0), (".json", 54), (".parquet", 59)])
def test_file_family_round_trip_standalone(tmp_path, suffix, code):
    if suffix == ".parquet":
        pytest.importorskip("pyarrow")
    source = tmp_path / f"source{suffix}"
    data = pd.DataFrame({"Trade": ["T1", "T2"], "Amount": [10, 20]})
    if suffix == ".json":
        data.to_json(source, orient="records")
    elif suffix == ".parquet":
        data.to_parquet(source, index=False)
    else:
        data.to_csv(source, sep="\t", index=False)
    builder = WorkflowBuilder()
    input_id = builder._node("DbFileInput", f'<File FileFormat="{code}">{source.name}</File>', (30, 100))
    delimiter = "<FormatSpecificOptions><Delimeter>\\t</Delimeter></FormatSpecificOptions>" if suffix == ".tsv" else ""
    sink_id = builder._node("DbFileOutput", f'<File FileFormat="{code}">out{suffix}</File>{delimiter}', (150, 100))
    builder.connect(input_id, sink_id)
    workflow = tmp_path / "roundtrip.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    prepare_migration(workflow, case)
    result = resume_migration(case)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result


def test_xlsm_sheet_and_range_modes_preserve_vba_part(tmp_path):
    output = tmp_path / "report.xlsm"
    data = pd.DataFrame({"Trade": ["T1"], "Amount": [10]})
    write_xlsx(output, data, "Keep")
    write_xlsx(output, data, "Trades", mode="create")
    marker = b"test VBA payload"
    # The binary is opaque to the writer. Exercise the same archive parts as an Excel template.
    with ZipFile(output, "a") as archive:
        archive.writestr("xl/vbaProject.bin", marker)
    write_xlsx(output, data, "Trades", mode="append")
    write_xlsx(output, pd.DataFrame({"Value": [42]}), "Trades", header=False,
               mode="overwrite_sheet", cell_range="E2:E3")
    book = load_workbook(output)
    assert book.sheetnames == ["Keep", "Trades"]
    assert list(book["Keep"].values) == [("Trade", "Amount"), ("T1", 10)]
    assert book["Trades"]["A3"].value == "T1"
    assert book["Trades"]["E2"].value == 42
    with ZipFile(output) as archive:
        assert archive.read("xl/vbaProject.bin") == marker
    with pytest.raises(ValueError, match="already exists"):
        write_xlsx(output, data, "Trades", mode="create")
