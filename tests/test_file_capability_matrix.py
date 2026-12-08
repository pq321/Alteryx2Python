from decimal import Decimal
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import openpyxl
import pandas as pd
import pytest

from alteryx2python.audit_contracts import contract_root, node_contract_issues
from alteryx2python.file_capabilities import FileCapabilitySpec, resolve_file_capability
from alteryx2python.generator.native_io import lower_sqlite_input
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.source_linker import SourceLinker, UnsupportedLowering
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.dbfileinput import dbfileinput_tool
from alteryx2python.tools.dbfileoutput import dbfileoutput_tool, excel_output_mode, write_xlsx
from alteryx2python.tools.dynamicinput import dynamicinput_tool
from alteryx2python.tools.flat_ascii import read_flat_ascii
from alteryx2python.workflow_generator import WorkflowBuilder


def file_config(path, code, **options):
    return {"file": str(path), "file_attributes": {"FileFormat": code}, "format_specific_options": options}


def parse(builder, tmp_path):
    xml = builder if isinstance(builder, str) else builder.render()
    return XmlWorkflowParser().parse_xml(xml, tmp_path / "workflow.yxmd")


def run_target(tmp_path, *args):
    return subprocess.run([sys.executable, "-m", "target", "--input-dir", ".", "--output-dir", "out", *args],
                          cwd=tmp_path, env={**os.environ, "PYTHONPATH": ""}, capture_output=True, text=True, timeout=30)


def test_directional_identity_nested_template_and_contradictory_code(tmp_path):
    cfg = file_config("book.xlsm|||Sheet1", "56")
    spec = resolve_file_capability("DbFileInput", cfg)
    assert isinstance(spec, FileCapabilitySpec)
    assert (spec.direction, spec.format_id, spec.format_name, spec.subtype, spec.suffix, spec.selector) == (
        "input", "56", "excel", "xlsm", ".xlsm", "Sheet1",
    )
    assert spec == resolve_file_capability("DynamicInput", {"input_configuration": cfg})
    assert resolve_file_capability("DbFileOutput", cfg).supported
    assert resolve_file_capability("DbFileInput", file_config("file.csv", "99")).reason_code == "unsupported_file_format"
    assert resolve_file_capability("DbFileInput", file_config("file.csv", "25")).reason_code == "file_extension_mismatch"
    builder = WorkflowBuilder()
    builder._node("DbFileInput", '<File FileFormat="25">file.csv</File>', (0, 0))
    workflow = parse(builder, tmp_path)
    assert "file_extension_mismatch" in {issue["code"] for issue in node_contract_issues(workflow.nodes[0], "classic", contract_root())}
    with pytest.raises(UnsupportedLowering, match=r"requires a \.xlsx"):
        ModularPackageGenerator().generate(workflow)


def test_xlsm_static_diagnostic_and_runtime_path_binding(tmp_path):
    cfg = file_config("book|||Sheet1", "56")
    rejected = resolve_file_capability("DbFileOutput", cfg)
    assert not rejected.supported and rejected.subtype == "xlsm"
    assert rejected.reason_code == "file_extension_mismatch"
    assert ".xlsm destination" in rejected.reason_detail
    assert resolve_file_capability("DbFileOutput", cfg, parameterized=True).supported
    builder = WorkflowBuilder()
    source = builder.add_text_input(["N"], [["42"]])
    output = builder._node("DbFileOutput", '<File FileFormat="56">%User.Book%|||Sheet1</File>', (100, 0))
    builder.connect(source, output)
    root = ET.fromstring(builder.render())
    constants = ET.SubElement(root.find("Properties"), "Constants")
    constants.append(ET.fromstring('<Constant><Namespace>User</Namespace><Name>Book</Name><Value>book</Value></Constant>'))
    workflow = parse(ET.tostring(root, encoding="unicode"), tmp_path)
    artifact = ModularPackageGenerator().generate(workflow)
    entry = next(iter(artifact.config_spec.outputs.values()))
    assert entry["expected_suffix"] == ".xlsm"
    assert entry["parameter"]
    artifact.write(tmp_path / "target")
    override = tmp_path / "case.json"
    override.write_text(json.dumps({"parameters": {entry["parameter"]: "changed.xlsm|||Updated"}}), encoding="utf-8")
    completed = run_target(tmp_path, "--config", str(override))
    assert completed.returncode == 0, completed.stderr
    with ZipFile(tmp_path / "out/changed.xlsm") as book:
        assert b"macroEnabled.main+xml" in book.read("[Content_Types].xml")
        assert b'name="Updated"' in book.read("xl/workbook.xml")
    completed = run_target(tmp_path)
    assert completed.returncode and "must have .xlsm extension" in completed.stderr
    assert not (tmp_path / "out/book").exists()


def test_delete_and_append_preserves_xlsm_and_clears_stale_tail_atomically(tmp_path, monkeypatch):
    seed = Path(__file__).parent / "fixtures/stress_s1/monthly_close_xlsm_pack/seed/close.xlsm"
    dest = tmp_path / "target.xlsm"
    shutil.copyfile(seed, dest)
    workbook = openpyxl.load_workbook(dest, keep_vba=True)
    page = workbook.create_sheet("Controlled")
    page.append(["First", "Second"])
    for row in ((1, 2), (3, 4), (5, 6)):
        page.append(row)
    page["A1"].number_format = "@"
    page["B4"].number_format = "0.00"
    page["E4"] = "unrelated"
    other = workbook.create_sheet("KeepMe")
    other["A1"] = "=1+1"
    workbook.save(dest)
    workbook.vba_archive.close()
    workbook.close()
    with ZipFile(dest) as zipped:
        vba = zipped.read("xl/vbaProject.bin")
    frame = pd.DataFrame({"Second": [99], "First": [100]})
    cfg = file_config(f"{dest}|||Controlled", "56", OutputOption="Delete", AppendMap={"attributes": {"mode": "ByName"}})
    assert excel_output_mode(cfg) == "delete_and_append"
    dbfileoutput_tool({"Input": frame}, cfg, WorkflowContext())
    workbook = openpyxl.load_workbook(dest)
    page = workbook["Controlled"]
    assert [page["A1"].value, page["B1"].value] == ["First", "Second"]
    assert [page["A2"].value, page["B2"].value] == [100, 99]
    assert all(page[cell].value is None for cell in ("A3", "B3", "A4", "B4"))
    assert [page["A1"].number_format, page["B4"].number_format] == ["@", "0.00"]
    assert page["E4"].value == "unrelated" and workbook["KeepMe"]["A1"].value == "=1+1"
    workbook.close()
    dbfileoutput_tool({"Input": frame.iloc[:0]}, cfg, WorkflowContext())
    workbook = openpyxl.load_workbook(dest)
    assert workbook["Controlled"]["A2"].value is None and workbook["Controlled"]["A1"].value == "First"
    workbook.close()
    with ZipFile(dest) as zipped:
        assert zipped.read("xl/vbaProject.bin") == vba
    before = dest.read_bytes()

    def fail_after_writing(self, scratch):
        Path(scratch).write_bytes(b"partial write")
        raise OSError("fixture write failure")

    monkeypatch.setattr(openpyxl.Workbook, "save", fail_after_writing)
    with pytest.raises(OSError, match="fixture write failure"):
        dbfileoutput_tool({"Input": frame}, cfg, WorkflowContext())
    assert dest.read_bytes() == before


@pytest.mark.parametrize(("xml", "expected"), [
    ('<AppendMap mode="ByPos"/>', (20, 10)),
    ('<AppendMap>ByName</AppendMap>', (10, 20)),
    ('<AppendMap><AppendField Source="B" Destination="A"/><AppendField Source="A" Destination="B"/></AppendMap>', (20, 10)),
    ('<AppendMap/>', (20, 10)),
])
def test_structural_excel_options_agree_across_audit_runtime_and_package(tmp_path, xml, expected):
    path = tmp_path / "out/book.xlsx"
    write_xlsx(path, pd.DataFrame({"A": [1, 2], "B": [3, 4]}))
    builder = WorkflowBuilder()
    source = builder.add_text_input(["B", "A"], [["20", "10"]])
    sink = builder._node("DbFileOutput", '<File FileFormat="25">book.xlsx|||Sheet1</File>'
                         f'<FormatSpecificOptions><OutputOption>Delete</OutputOption>{xml}<PreSQL/><PostSQL/></FormatSpecificOptions>', (1, 0))
    builder.connect(source, sink)
    workflow = parse(builder, tmp_path)
    node = workflow.nodes[-1]
    assert resolve_file_capability(node).supported
    assert not list(node_contract_issues(node, "classic", contract_root()))
    artifact = ModularPackageGenerator().generate(workflow)
    artifact.write(tmp_path / "target")
    completed = run_target(tmp_path)
    assert completed.returncode == 0, completed.stderr
    workbook = openpyxl.load_workbook(path)
    assert list(workbook.active.values) == [("A", "B"), expected]
    workbook.close()


@pytest.mark.parametrize("option", ["PreSQL", "PostSQL"])
@pytest.mark.parametrize("content", ['value="SELECT 1"/>', '><SQL>SELECT 1</SQL></{name}>'])
def test_nonempty_excel_sql_is_rejected_before_mutation(tmp_path, option, content):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["A"], [["8"]])
    sink = builder._node("DbFileOutput", '<File FileFormat="25">book.xlsx</File>'
                         f'<FormatSpecificOptions><{option} {content.format(name=option)}</FormatSpecificOptions>', (1, 0))
    builder.connect(source, sink)
    workflow = parse(builder, tmp_path)
    node = workflow.nodes[-1]
    cfg = node.config["normalized"]
    path = tmp_path / "book.xlsx"
    write_xlsx(path, pd.DataFrame({"A": [1]}))
    before = path.read_bytes()
    assert resolve_file_capability(node).reason_code == "unsupported_excel_sql"
    assert "unsupported_excel_sql" in {issue["code"] for issue in node_contract_issues(node, "classic", contract_root())}
    with pytest.raises(NotImplementedError, match=option):
        dbfileoutput_tool({"Input": pd.DataFrame({"A": [8]})}, cfg, WorkflowContext())
    with pytest.raises(UnsupportedLowering, match=option):
        ModularPackageGenerator().generate(workflow)
    assert path.read_bytes() == before


def test_delete_mode_without_header_and_missing_sheet(tmp_path):
    path = tmp_path / "book.xlsx"
    write_xlsx(path, pd.DataFrame({"a": [1, 2]}), header=False)
    cfg = file_config(path, "25", OutputOption="Delete", SkipFieldNames="True")
    dbfileoutput_tool({"Input": pd.DataFrame({"a": [9]})}, cfg, WorkflowContext())
    write_xlsx(path, pd.DataFrame({"b": [8]}), "New", mode="delete_and_append")
    workbook = openpyxl.load_workbook(path)
    assert list(workbook["Sheet1"].values) == [(9,)]
    assert list(workbook["New"].values) == [("b",), (8,)]
    workbook.close()


def test_ambiguous_excel_mapping_never_mutates_the_workbook(tmp_path):
    path = tmp_path / "book.xlsx"
    write_xlsx(path, pd.DataFrame({"A": [1], "B": [2]}))
    before = path.read_bytes()
    cfg = file_config(path, "25", OutputOption="Append", AppendMap={"AppendField": [
        {"attributes": {"Source": "X", "Destination": "A"}},
        {"attributes": {"Source": "Y", "Destination": "A"}},
    ]})
    assert resolve_file_capability("DbFileOutput", cfg).reason_code == "unsupported_excel_append_map"
    with pytest.raises(NotImplementedError, match="duplicate"):
        dbfileoutput_tool({"Input": pd.DataFrame({"X": [1], "Y": [2]})}, cfg, WorkflowContext())
    assert path.read_bytes() == before


FLAT_FIELDS = ('<fields><field name="Code" type="String" length="4"/>'
               '<field name="Amount" type="FixedDecimal" length="6" scale="2"/></fields>')


@pytest.mark.parametrize("external", [False, True])
def test_flat_layout_runtime_and_standalone(tmp_path, external):
    payload = tmp_path / "records.asc"
    payload.write_bytes(b"0007 12.500021 -2.00")
    xml = f'<flatfile version="1"><file path="records.asc" eoltype="none" trimWhiteSpace="t"/>{FLAT_FIELDS}</flatfile>'
    file = tmp_path / "schema.flat" if external else payload
    if external:
        file.write_text(xml, encoding="utf-8")
    inline = "" if external else f"<FormatSpecificOptions><FlatFileXML>{xml}</FlatFileXML></FormatSpecificOptions>"
    builder = WorkflowBuilder()
    source = builder._node("DbFileInput", f'<File FileFormat="21">{file.name}</File>{inline}', (0, 0))
    sink = builder.add_csv_output("read.csv")
    builder.connect(source, sink)
    workflow = parse(builder, tmp_path)
    node = workflow.nodes[0]
    assert resolve_file_capability(node).supported
    assert not list(node_contract_issues(node, "classic", contract_root()))
    frame = dbfileinput_tool({}, node.config["normalized"], WorkflowContext())["Output"]
    assert frame.to_dict("records") == [{"Code": "0007", "Amount": Decimal("12.50")},
                                        {"Code": "0021", "Amount": Decimal("-2.00")}]
    assert frame.Amount.iloc[0].as_tuple().exponent == -2
    artifact = ModularPackageGenerator().generate(workflow)
    artifact.write(tmp_path / "target")
    completed = run_target(tmp_path)
    assert completed.returncode == 0, completed.stderr
    lines = (tmp_path / "out/read.csv").read_bytes().decode("utf-8-sig").splitlines()
    assert lines == ["Code,Amount", "0007,12.50", "0021,-2.00"]
    payload.unlink()
    with pytest.raises(FileNotFoundError, match=r"payload not found: .*records\.asc"):
        dbfileinput_tool({}, node.config["normalized"], WorkflowContext())
    if external:
        file.unlink()
        with pytest.raises(FileNotFoundError, match=r"descriptor not found: .*schema\.flat"):
            dbfileinput_tool({}, node.config["normalized"], WorkflowContext())


@pytest.mark.parametrize(("import_line", "expected_start"), [("", 0), ("2", 1)])
def test_flat_external_layout_uses_workflow_relative_reference_and_configured_payload(tmp_path, import_line, expected_start):
    input_dir = tmp_path / "inputs"
    (input_dir / "data").mkdir(parents=True)
    (input_dir / "layouts").mkdir()
    (input_dir / "data" / "records.asc").write_bytes(b"0007 12.500021 -2.00")
    descriptor = input_dir / "layouts" / "schema.flat"
    descriptor.write_text(
        f'<flatfile version="1"><file path="alternate.asc" eoltype="none" trimWhiteSpace="t"/>'
        f'{FLAT_FIELDS}</flatfile>', encoding="utf-8",
    )
    builder = WorkflowBuilder()
    source = builder._node("DbFileInput", '<File FileFormat="21">data/records.asc</File>'
        '<FormatSpecificOptions><FlatFileXML><flatfile version="1" external="layouts\\schema.flat"/>'
        f'</FlatFileXML><ImportLine>{import_line}</ImportLine></FormatSpecificOptions>', (0, 0))
    sink = builder.add_csv_output("read.csv")
    builder.connect(source, sink)
    workflow = parse(builder, tmp_path)
    node = workflow.nodes[0]
    assert resolve_file_capability(node).supported
    assert not list(node_contract_issues(node, "classic", contract_root()))
    context = WorkflowContext(runtime_config={"input_dir": str(input_dir)})
    frame = dbfileinput_tool({}, node.config["normalized"], context)["Output"]
    assert frame.to_dict("records") == [{"Code": "0007", "Amount": Decimal("12.50")},
                                        {"Code": "0021", "Amount": Decimal("-2.00")}][expected_start:]
    ModularPackageGenerator().generate(workflow).write(tmp_path / "target")
    completed = run_target(tmp_path, "--input-dir", str(input_dir))
    assert completed.returncode == 0, completed.stderr
    assert (tmp_path / "out/read.csv").read_text(encoding="utf-8-sig").splitlines() == [
        "Code,Amount", *["0007,12.50", "0021,-2.00"][expected_start:],
    ]
    descriptor.unlink()
    with pytest.raises(FileNotFoundError, match=r"descriptor not found: .*schema\.flat"):
        dbfileinput_tool({}, node.config["normalized"], context)


@pytest.mark.parametrize(("eol", "newline"), [("crlf", "\r\n"), ("lf", "\n")])
def test_flat_explicit_character_width_and_short_long_lines(tmp_path, eol, newline):
    path = tmp_path / "chars.asc"
    path.write_bytes(newline.join(["é    01.20tail", "    ", "0001", ""]).encode())
    xml = (f'<flatfile widthUnits="characters" lineType="{eol}" trimWhiteSpace="t" allowShortLines="t" '
           f'allowLongLines="t">{FLAT_FIELDS}</flatfile>')
    frame = read_flat_ascii(path, layout_xml=xml, encoding="utf-8")
    assert frame.Code.tolist() == ["é", "", "0001"]
    assert frame.Amount.tolist() == [Decimal("1.20"), None, None]
    with pytest.raises(ValueError, match="record 1.*width"):
        read_flat_ascii(path, layout_xml=xml.replace('allowLongLines="t"', ''), encoding="utf-8")


@pytest.mark.parametrize("external", [False, True])
def test_dynamic_flat_template_uses_the_same_compiled_reader(tmp_path, external):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "actual.asc").write_bytes(b"0007 12.50")
    layout = f'<flatfile eol="none" trimWhiteSpace="t">{FLAT_FIELDS}</flatfile>'
    if external:
        (tmp_path / "schema.flat").write_text(layout, encoding="utf-8")
        layout = '<flatfile version="1" external="schema.flat"/>'
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Path"], [["data/actual.asc"]])
    dynamic = builder._node("DynamicInput", '<Mode>ReadList</Mode><ReadList_Field>Path</ReadList_Field>'
        '<ReadList_Type>Path</ReadList_Type><InputConfiguration><Configuration>'
        f'<File FileFormat="21">template.asc</File><FlatFileXML>{layout}</FlatFileXML>'
        '</Configuration></InputConfiguration>', (1, 0))
    sink = builder.add_csv_output("dynamic.csv")
    builder.connect(source, dynamic)
    builder.connect(dynamic, sink)
    workflow = parse(builder, tmp_path)
    node = next(node for node in workflow.nodes if node.tool_type == "DynamicInput")
    assert resolve_file_capability(node).format_name == "flat"
    data = dynamicinput_tool({"Input": pd.DataFrame({"Path": ["data/actual.asc"]})}, node.config["normalized"],
                             WorkflowContext(runtime_config={"input_dir": str(tmp_path)}))["Output"]
    assert data.to_dict("records") == [{"Code": "0007", "Amount": Decimal("12.50")}]
    ModularPackageGenerator().generate(workflow).write(tmp_path / "target")
    completed = run_target(tmp_path)
    assert completed.returncode == 0, completed.stderr
    assert (tmp_path / "out/dynamic.csv").read_text(encoding="utf-8-sig").splitlines()[-1] == "0007,12.50"


def test_biff97_is_explicit_read_only_for_input_and_dynamic_input(tmp_path, monkeypatch):
    pytest.importorskip("xlrd")
    xlwt = pytest.importorskip("xlwt")
    book = xlwt.Workbook()
    sheet = book.add_sheet("Data")
    sheet.write(0, 0, "Code")
    sheet.write(1, 0, "0007")
    path = tmp_path / "legacy.xls"
    book.save(str(path))
    cfg = file_config(f"{path}|||Data$", "8")
    dynamic = {"mode": "ReadList", "read_list_type": "Path", "read_list_field": "Path", "input_configuration": cfg}
    inputs = {"Input": pd.DataFrame({"Path": [str(path)]})}
    context = WorkflowContext()
    with pytest.raises(NotImplementedError, match=r"Legacy \.xls"):
        dbfileinput_tool({}, cfg, context)
    with pytest.raises(NotImplementedError, match=r"template format is unsupported: \.xls"):
        dynamicinput_tool(inputs, dynamic, context)
    assert dbfileinput_tool({}, cfg, context, allow_legacy_xls=True)["Output"].Code.tolist() == ["0007"]
    assert dynamicinput_tool(inputs, dynamic, context, allow_legacy_xls=True)["Output"].Code.tolist() == ["0007"]
    with pytest.raises(NotImplementedError, match=r"\.xls writes are unsupported"):
        dbfileoutput_tool(inputs, cfg, context)
    monkeypatch.setattr("alteryx2python.file_capabilities.find_spec", lambda name: None)
    assert resolve_file_capability("DbFileInput", cfg, allow_legacy_xls=True).reason_code == "missing_xlrd"


def test_sqlite_linked_reader_accepts_a_bound_query_and_rejects_external_connections(tmp_path):
    db = tmp_path / "data.sqlite"
    with sqlite3.connect(db) as connection:
        connection.executescript("CREATE TABLE data(value INTEGER); INSERT INTO data VALUES (4), (8);")
    linker = SourceLinker()
    config = {"connection": str(db), "_query_parameter": "query"}
    lines = lower_sqlite_input(config, linker)
    namespace = {}
    exec(linker.render() + "\ndef load(query):\n    " + "\n    ".join(lines), namespace)
    assert namespace["load"]("WITH t AS (SELECT value FROM data) SELECT value FROM t WHERE value > 4").value.tolist() == [8]
    with pytest.raises(UnsupportedLowering, match="Only local sqlite databases"):
        lower_sqlite_input({**config, "connection": "odbc:corporate"}, linker)
