import subprocess
import sys
from xml.etree import ElementTree

import pytest

from alteryx2python.generator.native_io import target_blob_input_options
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder
from alteryx2python.yxdb_file import read_yxdb_records


@pytest.mark.parametrize("level", [0, 2])
def test_target_blob_input_filename_modes_and_split(tmp_path, level):
    files = tmp_path / "inputs"
    files.mkdir()
    payload = b"\x00\x01\xff" * 610
    for name, data in {
        "base.v2.bin": payload,
        "p_base.v2.bin": b"prefix",
        "base.v2_s.bin": b"suffix",
        "replacement.alt.bin": b"filename",
        "other.dat": b"path",
    }.items():
        (files / name).write_bytes(data)

    builder = WorkflowBuilder()
    cases = (
        ("Prefix", "p_", b"prefix"), ("Suffix", "_s", b"suffix"),
        ("FileName", "replacement.alt", b"filename"), ("Path", "inputs/other.dat", b"path"),
    )
    for mode, value, _ in cases:
        source = builder.add_text_input(["NamePart"], [[value]])
        blob = builder._node(
            "BlobInput",
            f"<FileName>inputs/base.v2.bin</FileName><ModifyMethod>{mode}</ModifyMethod>"
            '<ModifyFilename_Field>NamePart</ModifyFilename_Field>'
            '<ModifyFilename_StopOnError value="True"/><SplitBlobs value="False"/>',
            (250, 100),
        )
        sink = builder._node("DbFileOutput", f'<File FileFormat="19">{mode}.yxdb</File>', (600, 100))
        builder.connect(source, blob)
        builder.connect(blob, sink)

    split = builder._node(
        "BlobInput",
        "<FileName>inputs/base.v2.bin</FileName><ModifyMethod>None</ModifyMethod>"
        '<SplitBlobs value="True"/><BlobChunkSize>1</BlobChunkSize>',
        (250, 100),
    )
    sink = builder._node("DbFileOutput", '<File FileFormat="19">split.yxdb</File>', (600, 100))
    builder.connect(split, sink)

    workflow = tmp_path / "blobs.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    ir = XmlWorkflowParser().parse(workflow)
    ModularPackageGenerator().generate(ir, optimization_level=level).write(tmp_path / "target")
    outputs = tmp_path / "outputs"
    run = subprocess.run(
        [sys.executable, "-m", "target", "--input-dir", str(tmp_path), "--output-dir", str(outputs)],
        cwd=tmp_path, capture_output=True, text=True, check=False, timeout=20,
    )
    assert run.returncode == 0, run.stderr

    for mode, value, expected in cases:
        fields, rows = read_yxdb_records(outputs / f"{mode}.yxdb")
        assert [field["name"] for field in fields] == ["NamePart", "Blob"]
        assert rows == [[value, expected]]
    fields, rows = read_yxdb_records(outputs / "split.yxdb")
    assert [(field["name"], field["type"], field["size"]) for field in fields] == [
        ("Blob", "Blob", "2147483647"), ("BlobNumber", "Int32", None),
    ]
    assert rows == [[payload[:1024], 1], [payload[1024:], 2]]


@pytest.mark.parametrize("value", ["", "0", "-1", "1048577"])
def test_target_blob_input_rejects_invalid_chunk_size(value):
    with pytest.raises(ValueError, match="between 1 and 1,048,576 KiB"):
        target_blob_input_options({"native_output": True, "split_blobs": True, "blob_chunk_size": value})


@pytest.mark.parametrize("mode", ["Path", "None"])
@pytest.mark.parametrize("level", [0, 2])
def test_amp_blob_input_without_upstream_requires_valid_method(tmp_path, mode, level):
    # Designer 2025.1.2 AMP native receipt in m3_tools/batch3/amp-blob-source.
    payload = b"\x00\x06\xff"
    (tmp_path / "blob.bin").write_bytes(payload)
    builder = WorkflowBuilder()
    reader = builder._node("BlobInput", f"<FileName>blob.bin</FileName><ModifyMethod>{mode}</ModifyMethod>", (300, 100))
    writer = builder._node(
        "DbFileOutput", '<File FileFormat="19">blob.yxdb</File><FormatSpecificOptions>'
        '<WriteCompatibleVersion>True</WriteCompatibleVersion></FormatSpecificOptions>', (600, 100),
    )
    builder.connect(reader, writer)
    root = ElementTree.fromstring(builder.render())
    ElementTree.SubElement(root.find("Properties"), "RunWithE2", value="True")
    workflow = XmlWorkflowParser().parse_xml(ElementTree.tostring(root, encoding="unicode"), tmp_path / "blob.yxmd")
    ModularPackageGenerator().generate(workflow, optimization_level=level).write(tmp_path / "target")
    run = subprocess.run(
        [sys.executable, "-m", "target", "--input-dir", ".", "--output-dir", "out"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    result = tmp_path / "out" / "blob.yxdb"
    if mode == "None":
        assert run.returncode == 1
        assert "AMP Blob Input does not accept ModifyMethod=None" in run.stderr
        assert not result.exists()
    else:
        assert run.returncode == 0, run.stderr
        assert read_yxdb_records(result)[1] == [[payload]]
