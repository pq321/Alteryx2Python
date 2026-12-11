"""Exercise runtime file choices through a standalone compiled workflow package."""
import json
import os
from pathlib import Path
import subprocess
import sys
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from openpyxl import Workbook, load_workbook

from alteryx2python.file_capabilities import split_table_reference
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.workflow_generator import WorkflowBuilder, escape
from test_app_binding_contract import _action, _app, _node, _question


@pytest.mark.parametrize("saved_excel", [False, True])
def test_file_actions_switch_both_ends_between_csv_and_excel(tmp_path, saved_excel):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "input.csv").write_text("Value\n17\n", encoding="utf-8")
    book = Workbook()
    book.active.title = "Source"
    book.active.append(["Value"])
    book.active.append([38])
    book.save(inputs / "input.xlsx")
    book.close()

    saved_format = "25" if saved_excel else "0"
    saved_input = "input.xlsx|||Source$" if saved_excel else "input.csv"
    saved_output = "output.xlsx|||Results" if saved_excel else "output.csv"
    workflow = _app(
        _node(1, "DbFileInput", f'<File FileFormat="{saved_format}">{saved_input}</File>')
        + _node(2, "DbFileOutput", f'<File FileFormat="{saved_format}">{saved_output}</File>'
                '<FormatSpecificOptions><OutputOption>Append</OutputOption></FormatSpecificOptions>'),
        _question("SourceFile", default=saved_input) + _question("TargetFile", default=saved_output)
        + _question("FormatId", default=saved_format),
        _action("UpdateValue", "1/File", "<Variable>SourceFile</Variable>")
        + _action("UpdateValue", "2/File", "<Variable>TargetFile</Variable>")
        + _action("UpdateValue", "1/File/@FileFormat", "<Variable>FormatId</Variable>")
        + _action("UpdateValue", "2/File/@FileFormat", "<Variable>FormatId</Variable>"),
        '<Connection><Origin ToolID="1" Connection="Output"/>'
        '<Destination ToolID="2" Connection="Input"/></Connection>',
    )
    source = tmp_path / "format_switch.yxwz"
    ET.ElementTree(workflow).write(source, encoding="utf-8")
    workflow_ir = XmlWorkflowParser().parse(source)
    package = tmp_path / "converted"
    ModularPackageGenerator().generate(workflow_ir).write(package)

    def execute(name, source_ref, target_ref, format_id):
        output = tmp_path / name
        config = tmp_path / f"{name}.json"
        config.write_text(json.dumps({"parameters": {
            "sourcefile": source_ref, "targetfile": target_ref, "formatid": format_id,
        }}), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-I", str(package), "--input-dir", str(inputs), "--output-dir", str(output),
             "--config", str(config)], cwd=tmp_path, text=True, capture_output=True,
        )
        return result, output

    result, output = execute("csv", "input.csv", "output.csv", "0")
    assert result.returncode == 0, result.stderr
    assert (output / "output.csv").read_bytes() == b"Value\r\n17\r\n"
    (tmp_path / "excel").mkdir()
    previous = Workbook()
    previous.active.title = "Existing"
    previous.active["A1"] = "Keep this worksheet"
    previous.save(tmp_path / "excel" / "output.xlsx")
    previous.close()
    result, output = execute("excel", "input.xlsx|||Source$A1:A", "output.xlsx|||Results$B2:B", "25")
    assert result.returncode == 0, result.stderr
    book = load_workbook(output / "output.xlsx")
    try:
        assert book.sheetnames == ["Existing", "Results"]
        assert book["Existing"]["A1"].value == "Keep this worksheet"
        assert [book["Results"][cell].value for cell in ("B2", "B3")] == ["Value", 38]
    finally:
        book.close()
    result, output = execute("wrong", "input.csv", "output.xlsx", "0")
    assert result.returncode != 0
    assert "does not match the file extension" in result.stderr
    assert not (output / "output.xlsx").exists()


def test_row_driven_xlsm_partitions_with_extensionless_template(tmp_path, monkeypatch):
    source = tmp_path / "grouped.yxmd"
    source.write_text("""<AlteryxDocument>
        <Nodes>
          <Node ToolID="1"><GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput"/>
            <Properties><Configuration><Fields><Field name="Dest"/><Field name="Value"/></Fields>
              <Data><r><c>a.xlsm|||East</c><c>10</c></r>
                <r><c>b.xlsm|||West</c><c>20</c></r>
                <r><c>a.xlsm|||East</c><c>30</c></r></Data>
            </Configuration></Properties>
          </Node>
          <Node ToolID="2"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
            <Properties><Configuration><File FileFormat="56">template|||Default</File>
              <FormatSpecificOptions><OutputOption>OverwriteFile</OutputOption></FormatSpecificOptions>
              <MultiFile value="True"/><MultiFileType>Path</MultiFileType>
              <MultiFileField>Dest</MultiFileField><KeepField value="False"/>
            </Configuration></Properties>
          </Node>
        </Nodes>
        <Connections><Connection><Origin ToolID="1" Connection="Output"/>
          <Destination ToolID="2" Connection="Input"/></Connection></Connections>
        </AlteryxDocument>""", encoding="utf-8")
    workflow = XmlWorkflowParser().parse(source)
    run_workflow_graph(workflow, WorkflowContext())

    package = tmp_path / "converted"
    ModularPackageGenerator().generate(workflow).write(package)
    output = tmp_path / "output"
    result = subprocess.run(
        [sys.executable, "-I", str(package), "--output-dir", str(output)],
        cwd=tmp_path, text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    single = tmp_path / "grouped.py"
    single_output = tmp_path / "single-output"
    ReadablePythonGenerator().generate(workflow).write(single)
    result = subprocess.run(
        [sys.executable, "-I", str(single), "--output-dir", str(single_output)],
        cwd=tmp_path, text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    for root in (tmp_path, output, single_output):
        for file, sheet, values in [("a.xlsm", "East", [10, 30]), ("b.xlsm", "West", [20])]:
            book = load_workbook(root / file)
            try:
                assert book.sheetnames == [sheet]
                assert list(book[sheet].values) == [("Value",), *((value,) for value in values)]
            finally:
                book.close()

    monkeypatch.syspath_prepend(str(tmp_path))
    from converted.io_utils import load_config
    from converted.runner import run_pipeline

    config = load_config(output_dir=tmp_path / "retained")
    config["runtime"]["return_frames"] = True
    result = run_pipeline(config)
    records = result["output_records"]
    assert [(Path(record["destination"]).name, record["sheet_name"], record["rows"], record["cols"])
            for record in records] == [("a.xlsm", "East", 2, 1), ("b.xlsm", "West", 1, 1)]
    for record, values in zip(records, ([10, 30], [20]), strict=True):
        frame = result["frames"][record["frame_key"]]
        assert list(frame.columns) == ["Value"]
        assert frame["Value"].tolist() == values
    assert "_output_frames" not in config["runtime"]


@pytest.mark.skipif(os.name != "nt", reason="Windows batch command fixture")
def test_flat_run_command_writes_exact_bytes_before_allowlisted_execution(tmp_path):
    script = tmp_path / "write-marker.cmd"
    script_lines = ["@echo off", ">marker.txt echo finished", "exit /b 0"]
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Command"], [[line] for line in script_lines])
    command = builder._node(
        "RunCommand",
        f"<ProgramName>{escape(str(script))}</ProgramName><WorkingDir>.</WorkingDir>"
        f'<OutputConfiguration><Configuration><File FileFormat="21">{escape(str(script))}</File>'
        "<FormatSpecificOptions><CodePage>28591</CodePage><LineEndStyle>CRLF</LineEndStyle>"
        "</FormatSpecificOptions></Configuration></OutputConfiguration>",
        (200, 100),
    )
    builder.connect(source, command)
    workflow = tmp_path / "write_then_run.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    package = tmp_path / "converted"
    ModularPackageGenerator().generate(XmlWorkflowParser().parse(workflow)).write(package)
    argv = [sys.executable, "-I", str(package), "--input-dir", str(tmp_path)]
    rejected = subprocess.run(argv, cwd=tmp_path, text=True, capture_output=True)
    assert rejected.returncode != 0
    assert "not explicitly allowed" in rejected.stderr
    assert not script.exists()

    allowed = subprocess.run([*argv, "--allow-command", str(script)], cwd=tmp_path, text=True, capture_output=True)
    assert allowed.returncode == 0, allowed.stderr
    assert script.read_bytes() == ("\r\n".join(script_lines) + "\r\n").encode("latin-1")
    assert (tmp_path / "marker.txt").read_text().strip() == "finished"


def _standalone(target, root, *arguments):
    return subprocess.run(
        [sys.executable, "-I", str(target), "--input-dir", str(root),
         "--output-dir", str(root), *arguments], cwd=root, text=True, capture_output=True, timeout=45,
    )


@pytest.mark.parametrize("suffix", [".xlsx", ".xlsm"])
def test_excel_append_map_is_reparsed_after_an_action(tmp_path, suffix):
    seed = Path(__file__).parent / "fixtures/stress_s1/monthly_close_xlsm_pack/seed/close.xlsm"
    destination = f"results{suffix}"
    nodes = (_node(1, "TextInput", "<Fields><Field name='Incoming'/></Fields><Data><r><c>38</c></r></Data>")
             + _node(2, "DbFileOutput", f'<File FileFormat="25">{destination}|Results</File>'
                     '<FormatSpecificOptions><OutputOption>Overwrite</OutputOption>'
                     '<AppendMap><AppendField Source="Incoming" Dest="Final"/></AppendMap>'
                     '</FormatSpecificOptions>'))
    connection = '<Connection><Origin ToolID="1" Connection="Output"/><Destination ToolID="2" Connection="Input"/></Connection>'
    app = _app(nodes, _question("Mode", default="Overwrite"),
               _action("UpdateValue", "2/FormatSpecificOptions/OutputOption", "<Variable>Mode</Variable>"), connection)
    source = tmp_path / "mode.yxwz"
    ET.ElementTree(app).write(source, encoding="utf-8")
    ir = XmlWorkflowParser().parse(source)
    package = tmp_path / "converted"
    ModularPackageGenerator().generate(ir).write(package)

    def prepare_seed(path, columns):
        if suffix == ".xlsm":
            path.write_bytes(seed.read_bytes())
            book = load_workbook(path, keep_vba=True)
            sheet = book.create_sheet("Results")
        else:
            book = Workbook()
            sheet = book.active
            sheet.title = "Results"
        sheet.append(columns)
        sheet.append([5])
        book.save(path)
        book.close()
        if suffix == ".xlsm":
            book.vba_archive.close()

    for mode in ("Overwrite", "Append"):
        for execution in ("phase-one", "standalone"):
            directory = tmp_path / f"{execution}-{mode}"
            directory.mkdir()
            path = directory / destination
            prepare_seed(path, ["Final"])
            if execution == "phase-one":
                run_workflow_graph(ir, WorkflowContext(runtime_config={
                    "input_dir": str(directory), "use_workflow_output_paths": True, "answers": {"Mode": mode},
                }))
            else:
                config = directory / "case.json"
                config.write_text(json.dumps({"parameters": {"mode": mode}}), encoding="utf-8")
                result = _standalone(package, directory, "--config", str(config))
                assert result.returncode == 0, result.stderr
            book = load_workbook(path)
            try:
                expected = [("Incoming",), (38,)] if mode == "Overwrite" else [("Final",), (5,), (38,)]
                assert list(book["Results"].values) == expected
            finally:
                book.close()
            if suffix == ".xlsm":
                with ZipFile(path) as actual, ZipFile(seed) as original:
                    assert actual.read("xl/vbaProject.bin") == original.read("xl/vbaProject.bin")


@pytest.mark.parametrize("keep_field", [False, True])
def test_excel_dynamic_names_share_a_workbook_and_keep_row_order(tmp_path, keep_field):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Sheet", "Value"], [["Alpha", 10], ["Beta", 20], ["Alpha", 30]])
    output = builder._node("DbFileOutput", f"""
        <File FileFormat="25">shared.xlsx|Saved</File>
        <FormatSpecificOptions><OutputOption>Overwrite</OutputOption></FormatSpecificOptions>
        <MultiFile value="True"/><MultiFileType>FileName</MultiFileType>
        <MultiFileField>Sheet</MultiFileField><KeepField value="{keep_field}"/>
    """, (100, 0))
    builder.connect(source, output)
    extra_source = builder.add_text_input(["Extra"], [[40]])
    extra_sink = builder._node("DbFileOutput", """
        <File FileFormat="25">shared.xlsx|||Other</File>
        <FormatSpecificOptions><OutputOption>Overwrite</OutputOption></FormatSpecificOptions>
    """, (100, 80))
    builder.connect(extra_source, extra_sink)
    source = tmp_path / "sheets.yxmd"
    source.write_text(builder.render(), encoding="utf-8")
    ir = XmlWorkflowParser().parse(source)
    package = tmp_path / "converted"
    ModularPackageGenerator().generate(ir).write(package)
    single = tmp_path / "single.py"
    ReadablePythonGenerator().generate(ir).write(single)
    for name, program in (("phase-one", None), ("package", package), ("single", single)):
        root = tmp_path / name
        root.mkdir()
        path = root / "shared.xlsx"
        seed = Workbook()
        seed.active.title = "Original"
        seed.active.append(["keep"])
        seed.save(path)
        seed.close()
        if program is None:
            run_workflow_graph(ir, WorkflowContext(runtime_config={
                "input_dir": str(root), "use_workflow_output_paths": True,
            }))
        else:
            result = _standalone(program, root)
            assert result.returncode == 0, result.stderr
        book = load_workbook(path)
        try:
            assert set(book.sheetnames) == {"Original", "Alpha", "Beta", "Other"}
            assert list(book["Original"].values) == [("keep",)]
            assert list(book["Other"].values) == [("Extra",), (40,)]
            for sheet, values in {"Alpha": [10, 30], "Beta": [20]}.items():
                rows = [("Sheet", "Value"), *((sheet, value) for value in values)] if keep_field else [("Value",), *((n,) for n in values)]
                assert list(book[sheet].values) == rows
        finally:
            book.close()


def test_excel_dynamic_paths_preflight_every_target_before_publishing(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Target", "Value"], [["a.xlsx|Data", 10], ["b.xlsx|||Second$A1:A2", 20]])
    output = builder._node("DbFileOutput", """
        <File FileFormat="25">template.xlsx|||Default</File>
        <FormatSpecificOptions><OutputOption>Append</OutputOption></FormatSpecificOptions>
        <MultiFile value="True"/><MultiFileType>Path</MultiFileType><MultiFileField>Target</MultiFileField>
    """, (100, 0))
    builder.connect(source, output)
    source = tmp_path / "paths.yxmd"
    source.write_text(builder.render(), encoding="utf-8")
    ir = XmlWorkflowParser().parse(source)
    package = tmp_path / "converted"
    ModularPackageGenerator().generate(ir).write(package)

    for name in ("phase-one", "package"):
        root = tmp_path / name
        root.mkdir()
        for file, sheet in (("a.xlsx", "Data"), ("b.xlsx", "Second")):
            book = Workbook()
            book.active.title = sheet
            book.active.append(["Value"])
            book.active.append([1])
            book.save(root / file)
            book.close()
        before = {file.name: file.read_bytes() for file in root.iterdir()}
        if name == "phase-one":
            with pytest.raises(ValueError, match=r"b\.xlsx.*Second.*does not fit"):
                run_workflow_graph(ir, WorkflowContext(runtime_config={
                    "input_dir": str(root), "use_workflow_output_paths": True,
                }))
        else:
            result = _standalone(package, root)
            assert result.returncode and "does not fit Excel range" in result.stderr
            assert "b.xlsx" in result.stderr and "(Second)" in result.stderr
        assert {file.name: file.read_bytes() for file in root.iterdir()} == before


def test_excel_single_and_triple_pipe_have_equivalent_input_selection(tmp_path):
    book = Workbook()
    book.active.title = "Other"
    book.active.append(["Value"])
    book.active.append([99])
    sheet = book.create_sheet("Data")
    sheet.append(["Value"])
    sheet.append([47])
    book.save(tmp_path / "source.xlsx")
    book.close()

    builder = WorkflowBuilder()
    for index, separator in enumerate(("|", "|||")):
        source = builder._node("DbFileInput", f'<File FileFormat="25">source.xlsx{separator}Data$</File>', (0, index * 80))
        builder.connect(source, builder.add_csv_output(f"rows{index}.csv"))
    source = tmp_path / "selectors.yxmd"
    source.write_text(builder.render(), encoding="utf-8")
    ir = XmlWorkflowParser().parse(source)
    run_workflow_graph(ir, WorkflowContext())
    for output in sorted(tmp_path.glob("rows*.csv")):
        assert output.read_text(encoding="utf-8-sig").splitlines() == ["Value", "47"]
        output.unlink()
    package = tmp_path / "converted"
    ModularPackageGenerator().generate(ir).write(package)
    result = _standalone(package, tmp_path)
    assert result.returncode == 0, result.stderr
    for index in range(2):
        assert (tmp_path / f"rows{index}.csv").read_text(encoding="utf-8-sig").splitlines() == ["Value", "47"]
    assert split_table_reference("odbc:DSN=Example|Parameter=Value") == ("odbc:DSN=Example|Parameter=Value", "", "")
    assert split_table_reference("plain|text.csv") == ("plain|text.csv", "", "")


@pytest.mark.parametrize(
    ("row_reference", "expected"),
    [("renamed.xls|Alternate$", None),
     ("damaged.xls", "Damaged Excel workbook"),
     ("missing.xls", "Excel input file does not exist"),
     ("legacy.xls", "BIFF Excel input requires conversion")],
)
def test_dynamic_excel_uses_effective_payload_and_row_selector(tmp_path, row_reference, expected):
    if row_reference == "legacy.xls":
        xlwt = pytest.importorskip("xlwt")
        book = xlwt.Workbook()
        sheet = book.add_sheet("Data")
        sheet.write(0, 0, "Value")
        sheet.write(1, 0, 41)
        book.save(str(tmp_path / "legacy.xls"))
    book = Workbook()
    book.active.title = "Data"
    book.active.append(["Value"])
    book.active.append([13])
    sheet = book.create_sheet("Alternate")
    sheet.append(["Value"])
    sheet.append([42])
    book.save(tmp_path / "template.xlsx")
    book.save(tmp_path / "renamed.xls")
    book.close()
    (tmp_path / "damaged.xls").write_bytes(b"PK\x03\x04truncated")

    builder = WorkflowBuilder()
    source = builder.add_text_input(["Source"], [[row_reference]])
    dynamic = builder._node("DynamicInput", """
    <Mode>ReadList</Mode><ReadList_Type>Path</ReadList_Type><ReadList_Field>Source</ReadList_Field>
    <InputConfiguration><Configuration><File FileFormat="25">template.xlsx|||Data$</File>
    </Configuration></InputConfiguration>
    """, (100, 0))
    builder.connect(source, dynamic)
    builder.connect(dynamic, builder.add_csv_output("dynamic.csv"))
    source = tmp_path / "dynamic.yxmd"
    source.write_text(builder.render(), encoding="utf-8")
    ir = XmlWorkflowParser().parse(source)
    package = tmp_path / "converted"
    ModularPackageGenerator().generate(ir).write(package)
    if expected is None:
        run_workflow_graph(ir, WorkflowContext())
        output = tmp_path / "dynamic.csv"
        assert output.read_text(encoding="utf-8-sig").splitlines() == ["Value", "42"]
        output.unlink()
        result = _standalone(package, tmp_path)
        assert result.returncode == 0, result.stderr
        assert output.read_text(encoding="utf-8-sig").splitlines() == ["Value", "42"]
    else:
        with pytest.raises((FileNotFoundError, ValueError, NotImplementedError), match=expected):
            run_workflow_graph(ir, WorkflowContext())
        result = _standalone(package, tmp_path)
        assert result.returncode and expected in result.stderr and row_reference in result.stderr
        assert not (tmp_path / "dynamic.csv").exists()


def test_excel_row_sheets_follow_native_order_and_case_aliases(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(
        ["Sheet", "Value"], [["Zulu", 1], ["\u674e", 2], ["\u00c9clair", 3], ["alpha", 4], ["ALPHA", 5], ["Zulu", 6]],
    )
    output = builder._node("DbFileOutput", """
        <File FileFormat="25">ordered.xlsx|Saved</File>
        <FormatSpecificOptions><OutputOption>Overwrite</OutputOption></FormatSpecificOptions>
        <MultiFile value="True"/><MultiFileType>FileName</MultiFileType><MultiFileField>Sheet</MultiFileField>
    """, (100, 0))
    builder.connect(source, output)
    ir = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "sheets.yxmd")
    run_workflow_graph(ir, WorkflowContext())
    book = load_workbook(tmp_path / "ordered.xlsx")
    try:
        assert book.sheetnames == ["ALPHA", "Zulu", "\u00c9clair", "\u674e"]
        assert list(book["ALPHA"].values) == [("Value",), (5,), (4,)]
        assert list(book["Zulu"].values) == [("Value",), (1,), (6,)]
    finally:
        book.close()


def test_excel_file_action_uses_saved_selector_only_when_override_omits_it(tmp_path):
    for filename in ("saved", "other"):
        book = Workbook()
        for index, name in enumerate(("First", "Saved", "Default", "Chosen")):
            sheet = book.active if index == 0 else book.create_sheet(name)
            sheet.title = name
            sheet.append(["Value"])
            sheet.append([index])
        book.save(tmp_path / f"{filename}.xlsx")
        book.close()
    app = _app(
        _node(1, "DbFileInput", '<File FileFormat="25">saved.xlsx|Saved$</File>')
        + _node(2, "DbFileOutput", '<File FileFormat="0">result.csv</File>'),
        _question("SourceFile", default="saved.xlsx|Default$"),
        _action("UpdateValue", "1/File", "<Variable>SourceFile</Variable>"),
        '<Connection><Origin ToolID="1" Connection="Output"/><Destination ToolID="2" Connection="Input"/></Connection>',
    )
    source = tmp_path / "selection.yxwz"
    ET.ElementTree(app).write(source, encoding="utf-8")
    ir = XmlWorkflowParser().parse(source)
    package = tmp_path / "converted"
    ModularPackageGenerator().generate(ir).write(package)
    for reference, expected in (("other.xlsx", "1"), ("other.xlsx|Chosen$", "3")):
        output = tmp_path / "result.csv"
        run_workflow_graph(ir, WorkflowContext(runtime_config={"answers": {"SourceFile": reference}}))
        assert output.read_text(encoding="utf-8-sig").splitlines()[-1] == expected
        output.unlink()
        config = tmp_path / "run.json"
        config.write_text(json.dumps({"parameters": {"sourcefile": reference}}), encoding="utf-8")
        result = _standalone(package, tmp_path, "--config", str(config))
        assert result.returncode == 0, result.stderr
        assert output.read_text(encoding="utf-8-sig").splitlines()[-1] == expected


def test_biff97_migration_reports_the_replacement_and_keeps_explicit_original_reads(tmp_path):
    pytest.importorskip("xlrd")
    xlwt = pytest.importorskip("xlwt")
    original = xlwt.Workbook()
    sheet = original.add_sheet("Data")
    sheet.write(0, 0, "Value")
    sheet.write(1, 0, 11)
    original.save(str(tmp_path / "legacy.xls"))
    builder = WorkflowBuilder()
    source = builder._node("DbFileInput", '<File FileFormat="8">legacy.xls|Data$</File>', (0, 0))
    builder.connect(source, builder.add_csv_output("rows.csv"))
    ir = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "legacy.yxmd")
    package = tmp_path / "converted"
    ModularPackageGenerator().generate(ir).write(package)
    with pytest.raises(FileNotFoundError, match=r"Excel conversion replacement is missing: .*legacy\.xlsx"):
        run_workflow_graph(ir, WorkflowContext())
    result = _standalone(package, tmp_path)
    assert result.returncode and "Excel conversion replacement is missing" in result.stderr
    assert "legacy.xlsx" in result.stderr and "legacy.xls|Data$" in result.stderr
    output = tmp_path / "rows.csv"
    run_workflow_graph(ir, WorkflowContext(runtime_config={"allow_legacy_xls": True}))
    assert output.read_text(encoding="utf-8-sig").splitlines()[-1] == "11"
    output.unlink()

    replacement = Workbook()
    replacement.active.title = "Data"
    replacement.active.append(["Value"])
    replacement.active.append([42])
    replacement.save(tmp_path / "legacy.xlsx")
    replacement.close()
    run_workflow_graph(ir, WorkflowContext())
    assert output.read_text(encoding="utf-8-sig").splitlines()[-1] == "42"
    output.unlink()
    result = _standalone(package, tmp_path)
    assert result.returncode == 0, result.stderr
    assert output.read_text(encoding="utf-8-sig").splitlines()[-1] == "42"
