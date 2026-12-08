import subprocess
import sys

from openpyxl import Workbook, load_workbook

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.portfolio import scan_portfolio
from alteryx2python.workflow_generator import WorkflowBuilder

from test_sink_macro_effects import macro_call, macro_input, node, write_macro


def test_biff97_workflow_compiles_and_runs_using_xlsx_replacements(tmp_path):
    book = Workbook()
    book.active.title = "Data"
    book.active.append(["id"])
    book.active.append([7])
    book.save(tmp_path / "input.xlsx")
    book.close()
    builder = WorkflowBuilder()
    source = builder._node("DbFileInput", '<File FileFormat="8">input.xls|||Data$</File>', (80, 0))
    sink = builder._node("DbFileOutput", '<File FileFormat="8">output.xls|||Results</File>', (180, 0))
    builder.connect(source, sink)
    workflow = tmp_path / "legacy.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    rows, _ = scan_portfolio([workflow], jobs=1)
    row, = rows
    assert row["compilation"]["status"] == "compiled"
    assert not row["blockers"]
    paths = {item["node_id"]: item for item in row["file_paths"]}
    assert paths[str(source)]["saved_path"] == "input.xls|||Data$"
    assert paths[str(source)]["effective_path"] == "input.xlsx|||Data$"
    assert paths[str(sink)]["effective_path"] == "output.xlsx|||Results"

    package = tmp_path / "generated"
    ModularPackageGenerator().generate(XmlWorkflowParser().parse(workflow)).write(package)
    target = tmp_path / "target"
    result = subprocess.run([sys.executable, "-I", str(package), "--input-dir", str(tmp_path),
                             "--output-dir", str(target)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    book = load_workbook(target / "output.xlsx")
    try:
        assert list(book["Results"].values) == [("id",), (7,)]
    finally:
        book.close()
    assert not list(tmp_path.glob("*.xls"))


def test_biff97_row_destinations_preserve_worksheet_in_generated_package(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Path", "id"], [["row.xls|||Details", 7]])
    sink = builder._node("DbFileOutput", """
        <File FileFormat="8">placeholder.xls</File>
        <MultiFile value="True"/><MultiFileType>Path</MultiFileType><MultiFileField>Path</MultiFileField>
    """, (180, 0))
    builder.connect(source, sink)
    workflow = tmp_path / "legacy.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    package = tmp_path / "generated"
    ModularPackageGenerator().generate(XmlWorkflowParser().parse(workflow)).write(package)
    target = tmp_path / "target"
    result = subprocess.run([sys.executable, "-I", str(package), "--output-dir", str(target)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    book = load_workbook(target / "row.xlsx")
    try:
        assert list(book["Details"].values) == [("id",), (7,)]
    finally:
        book.close()


def test_scan_accepts_explicit_local_macro_for_external_path(tmp_path):
    library = tmp_path / "company-macros"
    library.mkdir()
    child = WorkflowBuilder()
    child.connect(macro_input(child), node(child, "MacroOutput", "<Name>Output</Name>"))
    name = write_macro(library, child, "CompanyDates")
    builder = WorkflowBuilder()
    call = macro_call(builder, rf"\\synthetic-host\missing-share\{name}")
    builder.connect(builder.add_text_input(["value"], [[1], [2]]), call)
    builder.connect(call, builder.add_csv_output("output.csv"))
    source = tmp_path / "caller.yxmd"
    source.write_text(builder.render(), encoding="utf-8")
    for roots, expected in (((), "blocked"), ((library,), "compiled")):
        rows, _ = scan_portfolio([source], jobs=1, macro_roots=roots)
        row, = rows
        assert row["compilation"]["status"] == expected, row["blockers"]
        assert bool(row["missing_macros"]) == (not roots)


def test_sharepoint_output_has_an_explicit_connector_finding(tmp_path):
    builder = WorkflowBuilder()
    source_id = builder.add_text_input(["value"], [[1]])
    target_id = builder.next_tool_id
    builder.nodes_xml.append(
        f'<Node ToolID="{target_id}"><GuiSettings Plugin="AlteryxConnectorDotNet.SharepointOutput.SharepointOutput"/>'
        '<Properties><Configuration/></Properties></Node>'
    )
    builder.connect(source_id, target_id)
    workflow = tmp_path / "sharepoint.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    rows, _ = scan_portfolio([workflow], jobs=1)
    row, = rows
    matches = [item for item in row["findings"] if item["code"] == "external_connector_required"]
    assert [(item["tool_type"], item["category"]) for item in matches] == [
        ("SharePointListOutput", "io_format_or_connector"),
    ]


def test_row_bound_blob_ignores_unresolved_filename_template(tmp_path):
    (tmp_path / "input.bin").write_bytes(b"synthetic blob")
    builder = WorkflowBuilder()
    source_id = builder.add_text_input(["FullName"], [["input.bin"]])
    blob = builder._node("BlobInput", """
        <FileName>%User.UnusedFilename%</FileName><ModifyMethod>ReplacePath</ModifyMethod>
        <ModifyFilename_Field>FullName</ModifyFilename_Field>
    """, (180, 0))
    sink = builder._node("BlobOutput", "<FileName>copied.bin</FileName><BlobField>Blob</BlobField>", (270, 0))
    builder.connect(source_id, blob)
    builder.connect(blob, sink)
    workflow = tmp_path / "blob.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    rows, _ = scan_portfolio([workflow], jobs=1)
    row, = rows
    assert row["compilation"]["status"] == "compiled", row["blockers"]
    package = tmp_path / "generated"
    ModularPackageGenerator().generate(XmlWorkflowParser().parse(workflow)).write(package)
    target = tmp_path / "target"
    result = subprocess.run([sys.executable, "-I", str(package), "--input-dir", str(tmp_path),
                             "--output-dir", str(target)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert (target / "copied.bin").read_bytes() == b"synthetic blob"
