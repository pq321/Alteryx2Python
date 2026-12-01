"""Directory and DynamicSelect regressions from Designer 2025.1."""

import csv
import os
from pathlib import Path
import subprocess
import sys

import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


@pytest.mark.skipif(os.name != "nt", reason="Designer uses Windows file enumeration and attributes")
@pytest.mark.parametrize("level", [0, 2])
def test_directory_schema_wildcards_and_dynamic_select_default(tmp_path: Path, level: int):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "template.csv").write_text("abc", encoding="ascii")
    (inputs / "template1.csv").write_text("defg", encoding="ascii")
    (inputs / "ignore.txt").write_text("xyz", encoding="ascii")
    (inputs / "nested").mkdir()
    (inputs / "nested" / "template2.csv").write_text("pqrst", encoding="ascii")

    workflow = WorkflowBuilder()
    directory = workflow._node(
        "Directory",
        '<Directory>inputs</Directory><FileSpec>template?.csv</FileSpec><IncludeSubDirs value="True"/>',
        (100, 100),
    )
    select = workflow._node("DynamicSelect", "<FieldTypes>Int64</FieldTypes>", (300, 100))
    workflow.connect(directory, select)
    files = workflow.add_csv_output("files.csv")
    sizes = workflow.add_csv_output("sizes.csv")
    workflow.connect(directory, files)
    workflow.connect(select, sizes)
    source = tmp_path / "list_directory.yxmd"
    source.write_text(workflow.render(), encoding="utf-8")
    ir = XmlWorkflowParser().parse(source)
    package = tmp_path / "directory_target"
    ModularPackageGenerator().generate(ir, optimization_level=level).write(package)
    output = tmp_path / "results"
    result = subprocess.run([sys.executable, "-I", str(package), "--input-dir", str(tmp_path),
                             "--output-dir", str(output)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr

    with (output / "files.csv").open(newline="", encoding="utf-8-sig") as stream:
        listing = list(csv.DictReader(stream))
    assert list(listing[0]) == [
        "FullPath", "Directory", "FileName", "ShortFileName", "CreationTime", "LastAccessTime", "LastWriteTime",
        "Size", "AttributeArchive", "AttributeCompressed", "AttributeEncrypted", "AttributeHidden", "AttributeNormal",
        "AttributeOffline", "AttributeReadonly", "AttributeReparsePoint", "AttributeSparseFile", "AttributeSystem",
        "AttributeTemporary",
    ]
    assert [row["FileName"] for row in listing] == ["template.csv", "template1.csv", "template2.csv"]
    assert [row["Directory"] for row in listing] == [str(inputs) + os.sep] * 2 + [str(inputs / "nested") + os.sep]
    assert all(row["AttributeArchive"] == "True" for row in listing)
    assert all(len(row["LastWriteTime"]) == 19 for row in listing)
    with (output / "sizes.csv").open(newline="", encoding="utf-8-sig") as stream:
        assert list(csv.reader(stream)) == [["Size"], ["3"], ["4"], ["5"]]
