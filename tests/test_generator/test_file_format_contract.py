import json
import subprocess
import sys
from xml.etree import ElementTree as ET

import pytest

from alteryx2python.generator.native_io import target_table_format
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder
from alteryx2python.yxdb_amp import is_amp_yxdb, read_amp_yxdb
from alteryx2python.yxdb_file import read_yxdb_records


@pytest.mark.parametrize(
    ("code", "suffix", "family"),
    [
        ("6", ".xls", None),
        ("8", ".xls", "excel"),
        ("xls97", ".xls", "excel"),
        ("59", ".parquet", None),
        ("79", ".parquet", "parquet"),
        ("37", ".xml", "xml"),
        ("0", ".tsv", "csv"),
    ],
)
def test_target_uses_registered_file_formats(code, suffix, family):
    assert target_table_format(code, suffix) == family


def compile_workflow(builder, directory, amp, level):
    root = ET.fromstring(builder.render())
    ET.SubElement(root.find("Properties"), "RunWithE2", value=str(amp))
    workflow = XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), directory / "workflow.yxmd")
    ModularPackageGenerator().generate(workflow, optimization_level=level).write(directory / "target")


@pytest.mark.parametrize("level", [0, 2])
@pytest.mark.parametrize(("amp", "compatible"), [(False, False), (True, False), (True, True)])
def test_generated_yxdb_writer(tmp_path, amp, compatible, level):
    pytest.importorskip("yxdb")
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Code", "Amount"], [["one", "7"], ["two", "9"]])
    sink = builder._node(
        "DbFileOutput",
        '<File FileFormat="19">actual.yxdb</File><FormatSpecificOptions>'
        f"<WriteCompatibleVersion>{compatible}</WriteCompatibleVersion>"
        "</FormatSpecificOptions>",
        (400, 100),
    )
    builder.connect(source, sink)
    compile_workflow(builder, tmp_path, amp, level)
    process = subprocess.run(
        [sys.executable, "-m", "target", "--output-dir", "out"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert process.returncode == 0, process.stderr
    path = tmp_path / "out/actual.yxdb"
    assert is_amp_yxdb(path) == (amp and not compatible)
    read = read_amp_yxdb if amp and not compatible else read_yxdb_records
    fields, rows = read(path)
    assert [field["type"] for field in fields] == (["V_String", "Int32"] if amp else ["String", "Byte"])
    assert rows == [["one", 7], ["two", 9]]


@pytest.mark.parametrize("amp", [False, True])
def test_generated_csv_wildcard_uses_engine_order(tmp_path, amp):
    inputs = tmp_path / "inputs"
    (inputs / "child").mkdir(parents=True)
    for relative, data in [("z.csv", "4"), ("a.csv", "1"), ("child/a.csv", "3")]:
        (inputs / relative).write_text("Amount\n" + data + "\n", encoding="utf-8")
    builder = WorkflowBuilder()
    source = builder._node(
        "DbFileInput",
        '<File FileFormat="0" SearchSubDirs="True" OutputFileName="FileName">inputs/?.csv</File>',
        (100, 100),
    )
    sink = builder._node(
        "DbFileOutput", '<File FileFormat="0">actual.csv</File>'
        "<FormatSpecificOptions><CodePage>65001</CodePage></FormatSpecificOptions>",
        (400, 100),
    )
    builder.connect(source, sink)
    compile_workflow(builder, tmp_path, amp, 2)
    process = subprocess.run(
        [sys.executable, "-m", "target", "--input-dir", ".", "--output-dir", "out"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert process.returncode == 0, process.stderr
    raw = (tmp_path / "out/actual.csv").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") is not amp
    assert raw.decode("utf-8-sig").splitlines() == (
        ["Amount,FileName", "1,a", "4,z", "3,a"] if amp
        else ["Amount,FileName", "1,a", "3,a", "4,z"]
    )


@pytest.mark.parametrize("amp", [False, True])
def test_generated_json_input_uses_explicit_native_mode(tmp_path, amp):
    (tmp_path / "source.json").write_text('[{"Trade":"T1","Amount":10}]', encoding="utf-8")
    builder = WorkflowBuilder()
    source = builder._node(
        "DbFileInput",
        '<File FileFormat="54">source.json</File><FormatSpecificOptions>'
        "<SingleField>True</SingleField><CodePage>65001</CodePage></FormatSpecificOptions>",
        (100, 100),
    )
    sink = builder._node("DbFileOutput", '<File FileFormat="54">actual.json</File>', (400, 100))
    builder.connect(source, sink)
    compile_workflow(builder, tmp_path, amp, 2)
    process = subprocess.run(
        [sys.executable, "-m", "target", "--input-dir", ".", "--output-dir", "out"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert process.returncode == 0, process.stderr
    assert json.loads((tmp_path / "out/actual.json").read_bytes()) == [
        {"JSON_Name": "0.Trade", "JSON_ValueString": "T1"},
        {"JSON_Name": "0.Amount", "JSON_ValueString": "10"},
    ]
