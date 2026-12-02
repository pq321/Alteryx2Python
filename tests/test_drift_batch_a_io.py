"""Exercise shared file I/O through each generated workflow entry point."""

import csv
import subprocess
import sys
from xml.sax.saxutils import escape

import pandas as pd
import pytest
from openpyxl import Workbook

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.python_generator import PythonGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.blobinput import blob_input_options
from alteryx2python.tools.bloboutput import bloboutput_tool
from alteryx2python.workflow_generator import WorkflowBuilder


@pytest.fixture(params=["phase-one", "single-file", "O0", "O2"])
def run_workflow(request, tmp_path):
    def run(builder):
        workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "workflow.yxmd")
        output = tmp_path / "output"
        if request.param == "phase-one":
            namespace = {}
            exec(PythonGenerator().generate(workflow), namespace)
            result, _ = namespace["run_workflow"](runtime_config={
                "input_dir": tmp_path, "output_dir": output, "redirect_sinks": True,
            })
            assert not result.skipped_node_ids, result.skipped_node_ids
        else:
            if request.param == "single-file":
                artifact = ReadablePythonGenerator().generate(workflow)
                target = tmp_path / "workflow.py"
                artifact.write(target)
            else:
                target = tmp_path / "package"
                level = int(request.param[1:])
                ModularPackageGenerator().generate(workflow, optimization_level=level).write(target)
            process = subprocess.run(
                [sys.executable, "-I", str(target), "--input-dir", str(tmp_path), "--output-dir", str(output)],
                cwd=tmp_path, capture_output=True, text=True, timeout=30,
            )
            assert process.returncode == 0, process.stderr
        return output

    return run


def _rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.reader(stream))


def _blob_output(builder, source, path_field):
    sink = builder._node(
        "BlobOutput",
        f"<ModifyMethod>Path</ModifyMethod><ModifyFilename_Field>{path_field}</ModifyFilename_Field>"
        "<BlobField>Blob</BlobField>",
        (400, 100),
    )
    builder.connect(source, sink)


def test_wildcard_input_combines_files_and_adds_filename(tmp_path, run_workflow):
    drop = tmp_path / "drop"
    (drop / "nested").mkdir(parents=True)
    (drop / "trades_b.csv").write_text("00023,00002\nignored,ignored\n", encoding="utf-8")
    (drop / "nested/trades_a.csv").write_text("00007,00001\nignored,ignored\n", encoding="utf-8")
    (drop / "ignore.csv").write_text("wrong,wrong\n", encoding="utf-8")
    builder = WorkflowBuilder()
    source = builder._node(
        "DbFileInput",
        '<File FileFormat="0" RecordLimit="1" SearchSubDirs="True" OutputFileName="FileNameWithExtension">'
        "drop/trades_?.csv</File>"
        "<FormatSpecificOptions><FirstRowData>True</FirstRowData><FieldLen>5</FieldLen></FormatSpecificOptions>",
        (100, 100),
    )
    builder.connect(source, builder.add_csv_output("trades.csv"))

    output = run_workflow(builder)

    assert _rows(output / "trades.csv") == [
        ["Field_1", "Field_2", "FileName"],
        ["00007", "00001", "trades_a.csv"],
        ["00023", "00002", "trades_b.csv"],
    ]


@pytest.mark.parametrize("run_workflow", ["single-file", "O0", "O2"], indirect=True)
def test_generated_wildcard_csv_truncates_text_before_stacking(tmp_path, run_workflow):
    (tmp_path / "trades_a.csv").write_text("Id\n000123\n", encoding="utf-8")
    (tmp_path / "trades_b.csv").write_text("Id\n000456\n", encoding="utf-8")
    builder = WorkflowBuilder()
    source = builder._node(
        "DbFileInput", '<File FileFormat="0">trades_*.csv</File>'
        "<FormatSpecificOptions><FieldLen>4</FieldLen></FormatSpecificOptions>", (100, 100),
    )
    builder.connect(source, builder.add_csv_output("trades.csv"))

    output = run_workflow(builder)

    assert _rows(output / "trades.csv") == [["Id"], ["0001"], ["0004"]]


def test_blob_output_preserves_relative_subdirectories(tmp_path, run_workflow):
    (tmp_path / "first.bin").write_bytes(b"first\x00")
    (tmp_path / "second.bin").write_bytes(b"second\xff")
    builder = WorkflowBuilder()
    paths = builder.add_text_input(
        ["SourcePath", "Destination"],
        [["first.bin", "apac/approval.pdf"], ["second.bin", r"emea\approval.pdf"]],
    )
    read = builder._node(
        "BlobInput",
        "<ModifyMethod>Path</ModifyMethod><ModifyFilename_Field>SourcePath</ModifyFilename_Field>",
        (200, 100),
    )
    builder.connect(paths, read)
    _blob_output(builder, read, "Destination")

    output = run_workflow(builder)

    assert {file.relative_to(output).as_posix(): file.read_bytes() for file in output.rglob("*.pdf")} == {
        "apac/approval.pdf": b"first\x00",
        "emea/approval.pdf": b"second\xff",
    }


def test_blob_capture_keeps_isolated_names(tmp_path):
    capture = tmp_path / "capture"
    context = WorkflowContext(runtime_config={"capture_output_dir": capture})
    original = tmp_path / "original.pdf"
    original.write_bytes(b"keep")
    frame = pd.DataFrame({
        "Destination": [str(original), r"..\other.pdf"],
        "Blob": [b"capture original", b"capture other"],
    })
    bloboutput_tool(
        {"Input": frame},
        {"node_id": "7", "base_dir": tmp_path, "modify_method": "Path",
         "modify_filename_field": "Destination", "blob_field": "Blob"},
        context,
    )
    assert (capture / "blob-7/original.pdf").read_bytes() == b"capture original"
    assert (capture / "blob-7/other.pdf").read_bytes() == b"capture other"
    assert original.read_bytes() == b"keep"


@pytest.mark.parametrize("option", ['<HeaderRow value="False"/>', "<FirstRowData>True</FirstRowData>"])
def test_excel_sheet_list_keeps_its_field_name(tmp_path, run_workflow, option):
    workbook = Workbook()
    workbook.active.title = "Trades"
    workbook.create_sheet("Accounts")
    workbook.save(tmp_path / "book.xlsx")
    builder = WorkflowBuilder()
    selector = escape("<List of Sheet Names>")
    source = builder._node(
        "DbFileInput",
        f'<File FileFormat="25">book.xlsx|||{selector}</File>'
        f"<FormatSpecificOptions>{option}</FormatSpecificOptions>",
        (100, 100),
    )
    builder.connect(source, builder.add_csv_output("sheets.csv"))

    output = run_workflow(builder)

    assert _rows(output / "sheets.csv") == [["Sheet Names"], ["Trades"], ["Accounts"]]


def test_delimited_suppress_blank_file_applies_after_record_limit(run_workflow):
    builder = WorkflowBuilder()
    populated = builder.add_text_input(["Trade"], [["T1"]])
    empty = builder.add_text_input(["Trade"], [])
    for source, filename, limit, suppress in (
        (populated, "limited.csv", "0", "True"),
        (empty, "empty.txt", "", "True"),
        (empty, "with_header.txt", "", "False"),
        (populated, "nonblank.csv", "1", "True"),
    ):
        sink = builder._node(
            "DbFileOutput",
            f'<File FileFormat="0" MaxRecords="{limit}">{filename}</File>'
            f"<FormatSpecificOptions><SuppressBlankFile>{suppress}</SuppressBlankFile></FormatSpecificOptions>",
            (400, 100),
        )
        builder.connect(source, sink)

    output = run_workflow(builder)

    assert not (output / "limited.csv").exists()
    assert not (output / "empty.txt").exists()
    assert _rows(output / "with_header.txt") == [["Trade"]]
    assert _rows(output / "nonblank.csv") == [["Trade"], ["T1"]]


def test_blob_split_uses_default_1024_kib(tmp_path, run_workflow):
    chunk = b"x" * (1024 * 1024)
    (tmp_path / "payload.bin").write_bytes(chunk + b"tail")
    builder = WorkflowBuilder()
    source = builder._node(
        "BlobInput", '<FileName>payload.bin</FileName><SplitBlobs value="True"/>', (100, 100),
    )
    chunk_paths = builder.add_formula([("ChunkPath", "V_WString", "40", 'ToString([BlobNumber]) + ".bin"')])
    builder.connect(source, chunk_paths)
    _blob_output(builder, chunk_paths, "ChunkPath")

    output = run_workflow(builder)

    assert {file.name: file.read_bytes() for file in output.glob("*.bin")} == {"1.bin": chunk, "2.bin": b"tail"}


@pytest.mark.parametrize("size", [0, "0", "-1", "1048577"])
def test_native_blob_split_rejects_explicit_out_of_range_size(size):
    with pytest.raises(ValueError, match="between 1 and 1,048,576 KiB"):
        blob_input_options({"native_output": True, "split_blobs": True, "blob_chunk_size": size})


def test_empty_directory_has_designer_fields(tmp_path, run_workflow):
    (tmp_path / "empty").mkdir()
    builder = WorkflowBuilder()
    source = builder._node(
        "Directory", "<Directory>empty</Directory><FileSpec>*.csv</FileSpec>", (100, 100),
    )
    builder.connect(source, builder.add_csv_output("directory.csv"))

    output = run_workflow(builder)

    assert _rows(output / "directory.csv") == [[
        "FullPath", "Directory", "FileName", "ShortFileName", "CreationTime", "LastAccessTime", "LastWriteTime",
        "Size", "AttributeArchive", "AttributeCompressed", "AttributeEncrypted", "AttributeHidden", "AttributeNormal",
        "AttributeOffline", "AttributeReadonly", "AttributeReparsePoint", "AttributeSparseFile", "AttributeSystem",
        "AttributeTemporary",
    ]]
