from pathlib import Path
import subprocess
import sys
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parity.migration import prepare_migration
from alteryx2python.parity.output_comparison import build_output_comparison
from alteryx2python.parity.runner import (
    _dynamic_local_tools,
    capture_python,
    collect_native,
    execute_native,
    file_hash,
    native_sink_artifacts,
    prepare,
    verify_manifest,
    verify_sink_artifacts,
)
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.blobinput import blobinput_tool
from alteryx2python.tools.bloboutput import bloboutput_tool
from alteryx2python.workflow_generator import WorkflowBuilder


MODES = [
    ("None", "", "read/base.bin", "written/base.bin"),
    ("sUfFiX", "-a", "read/base-a.bin", "written/base-a.bin"),
    ("Prefix", "a-", "read/a-base.bin", "written/a-base.bin"),
    ("ChangeFileName", "a", "read/a.bin", "written/a.bin"),
    ("ChangePath", "nested", "nested/base.bin", "nested/base.bin"),
    ("ReplaceEntirePath", "a", "read/a.data", "written/a.data"),
]


def _blob_workflow(tmp_path, method, value, read_name, write_name):
    payload = b"\x00template\xff"
    read_path = tmp_path / read_name
    read_path.parent.mkdir(exist_ok=True)
    read_path.write_bytes(payload)
    builder = WorkflowBuilder()
    input_file = "" if method == "ReplaceEntirePath" else "read/base.bin"
    output_file = "" if method == "ReplaceEntirePath" else "written/base.bin"
    if method != "None":
        read_value = read_name.replace("/", "\\") if method == "ReplaceEntirePath" else value
        write_value = str(tmp_path / write_name) if method == "ReplaceEntirePath" else value
        text = builder.add_text_input(["SourcePath", "OutputPath"], [[read_value, write_value]])
    blob_input = builder._node(
        "BlobInput", f"<FileName>{input_file}</FileName><ModifyMethod>{method}</ModifyMethod>"
        "<ModifyFilename_Field>SourcePath</ModifyFilename_Field>", (200, 200),
    )
    if method != "None":
        builder.connect(text, blob_input)
    blob_output = builder._node(
        "BlobOutput", f"<FileName>{output_file}</FileName><ModifyMethod>{method}</ModifyMethod>"
        "<ModifyFilename_Field>OutputPath</ModifyFilename_Field><BlobField>Blob</BlobField>", (400, 200),
    )
    builder.connect(blob_input, blob_output)
    source = tmp_path / "blob.yxmd"
    source.write_text(builder.render(), encoding="utf-8")
    return source, str(blob_input), str(blob_output), payload


@pytest.mark.parametrize("method,value,read_name,write_name", MODES)
def test_blob_migration_and_delivery_modes(tmp_path, method, value, read_name, write_name):
    source, input_id, output_id, payload = _blob_workflow(tmp_path, method, value, read_name, write_name)
    case = tmp_path / "case"
    result = prepare_migration(source, case)
    assert result["status"] == "awaiting_designer"
    assert result["phase_two_generation"] == "generated", result
    native = case / "native"
    manifest = verify_manifest(native)
    assert {item["node_id"] for item in manifest["probes"]} >= {input_id}
    assert not manifest["skipped_probes"]
    assert str(tmp_path / read_name) in {entry["source"] for entry in manifest["input_origins"].values()}
    native_location = native / manifest["sink_files"][output_id]
    if method == "None":
        actual = native_location
    else:
        actual = native / manifest["blob_output_folders"][output_id] / Path(write_name).name
    assert actual.is_relative_to(native)
    native_nodes = {node.get("ToolID"): node for node in ET.parse(result["native_workflow"]).iter("Node")}
    assert native_nodes[output_id].findtext("Properties/Configuration/ModifyMethod") == "Path"
    assert Path(native_nodes[output_id].findtext("Properties/Configuration/FileName")).is_relative_to(native)

    delivery = case / "delivery"
    first = capture_python(source, output_directory=delivery / "phase-one-output")
    assert first["status"] == "success", first.get("failure")
    if method == "None":
        assert first["sink_artifacts"][output_id] == file_hash(tmp_path / read_name)
    else:
        assert first["sink_artifacts"][output_id] == {Path(write_name).name: file_hash(tmp_path / read_name)}
    ir = XmlWorkflowParser().parse(source)
    for optimization_level in (0, 2):
        package = case / f"package-O{optimization_level}"
        ModularPackageGenerator().generate(ir, optimization_level=optimization_level).write(package)
        output = delivery / "delivery-output"
        run = subprocess.run(
            [sys.executable, str(package), "--input-dir", str(tmp_path), "--output-dir", str(output)],
            capture_output=True,
            text=True,
        )
        assert run.returncode == 0, run.stderr
        assert (output / Path(write_name).name).read_bytes() == payload
    # Exercise binary receipts independently of the installed native engine.
    actual.write_bytes(payload)
    if method != "None":
        assert any(node.findtext("Properties/Configuration/File") == str(native_location)
                   for node in native_nodes.values())
        native_location.write_bytes(b"receipt fixture")
    sinks = native_sink_artifacts(native, manifest)
    assert sinks == first["sink_artifacts"]
    assert verify_sink_artifacts(native, manifest, sinks)[0]
    assert len(build_output_comparison(native, delivery)) == 1
    actual.write_bytes(b"changed")
    assert not verify_sink_artifacts(native, manifest, sinks)[0]


def test_blob_flag_aliases_create_parent_directories(tmp_path):
    source = tmp_path / "source" / "relative.bin"
    source.parent.mkdir()
    source.write_bytes(b"data")
    context = WorkflowContext(runtime_config={"input_dir": str(source.parent), "output_dir": str(tmp_path / "out")})
    inputs = blobinput_tool(
        {"Input": pd.DataFrame({"Path": ["relative.bin"], "Copy": ["nested\\out.bin"]})},
        {"modify_filename": True, "modify_field": "Path"},
        context,
    )
    bloboutput_tool(
        {"Input": inputs["Output"]}, {"replace_entire_path": True, "modify_field": "Copy", "blob_field": "Blob"},
        context,
    )
    assert (tmp_path / "out" / "nested" / "out.bin").read_bytes() == b"data"


def test_blob_output_isolates_absolute_unc_and_parent_relative_destinations(tmp_path):
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"original")
    context = WorkflowContext(runtime_config={"capture_output_dir": str(tmp_path / "capture")})
    config = {"node_id": "9", "modify_method": "ReplacePath", "modify_field": "Path", "blob_field": "Blob"}
    frame = pd.DataFrame({
        "Path": [str(outside), r"\\server\share\network.bin", r"..\another.bin"],
        "Blob": [b"isolated", b"network route", b"parent route"],
    })
    bloboutput_tool({"Input": frame}, config, context)
    isolated = tmp_path / "capture" / "blob-9"
    assert {path.name: path.read_bytes() for path in isolated.iterdir()} == {
        "outside.bin": b"isolated", "network.bin": b"network route", "another.bin": b"parent route",
    }
    assert outside.read_bytes() == b"original"
    assert not (tmp_path / "another.bin").exists()


def test_blob_runtime_paths_follow_original_directory_when_preflight_cannot_evaluate(tmp_path):
    folder = tmp_path / "files"
    folder.mkdir()
    (folder / "data.bin").write_bytes(b"read")
    builder = WorkflowBuilder()
    directory = builder._node("Directory", "<Directory>files</Directory><FileSpec>*.bin</FileSpec>", (50, 200))
    blob = builder._node(
        "BlobInput", "<FileName/><ModifyMethod>Path</ModifyMethod><ModifyFilename_Field>FullPath</ModifyFilename_Field>",
        (200, 200),
    )
    builder.connect(directory, blob)
    source = tmp_path / "directory-blob.yxmd"
    source.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    result = prepare_migration(source, case)
    nodes = list(ET.parse(result["native_workflow"]).iter("Node"))
    assert nodes[0].findtext("Properties/Configuration/Directory") == str(folder)
    assert any(folder.parent.as_posix() in field.get("expression", "")
               for node in nodes for field in node.findall("Properties/Configuration/FormulaFields/FormulaField"))
    assert str(blob) in result["runtime_input_dependencies"]


def test_dynamic_blob_capture_prepares_outputs_only_target_case(tmp_path):
    source, _, output_id, _ = _blob_workflow(tmp_path, *MODES[-1])
    case = tmp_path / "case"
    result = prepare_migration(source, case, target_backend=True, include_probes=False)
    assert result["status"] == "awaiting_designer"
    assert result["phase_two_generation"] == "generated", result
    native = case / "native"
    manifest = verify_manifest(native)
    assert manifest["probe_mode"] == "outputs_only"
    assert manifest["probes"] == []
    receipt = native / manifest["sink_files"][output_id]
    assert not receipt.exists()
    assert receipt.suffix == ".yxdb"
    assert (native / manifest["blob_output_folders"][output_id]).is_dir()


def test_common_registry_tools_remain_available_to_capture():
    local = _dynamic_local_tools()
    assert {
        "Directory", "BlobConvert", "DynamicRename", "DynamicSelect", "Detour", "DetourEnd", "BlockUntilDone",
        "ControlContainer", "DateTime", "DataCleansePro", "MultiFieldBinning", "Imputation", "CreateSamples",
        "OversampleField", "FieldInfo", "FieldSummaryReport", "CountRecords", "Throttle", "Message",
        "Test", "WaitASecond", "XMLParse", "JSONParse", "JSONBuild",
    } <= local
    assert not local & {"Download", "Email", "RunCommand"}


def test_directory_can_preflight_a_dynamic_input_file_list(tmp_path):
    files = tmp_path / "files"
    files.mkdir()
    original = files / "data.csv"
    original.write_text("Name\nExample\n", encoding="utf-8")
    builder = WorkflowBuilder()
    directory = builder._node("Directory", "<Directory>files</Directory><FileSpec>*.csv</FileSpec>", (50, 200))
    dynamic = builder._node("DynamicInput", """
        <InputConfiguration><Configuration>
          <File FileFormat="0" SearchSubDirs="False">template.csv</File>
          <FormatSpecificOptions><HeaderRow>True</HeaderRow><Delimeter>,</Delimeter></FormatSpecificOptions>
        </Configuration></InputConfiguration>
        <Mode>ReadList</Mode><ReadList_Field>FullPath</ReadList_Field><ReadList_Type>Path</ReadList_Type>
        <ErrorBehaviour>Error</ErrorBehaviour>
    """, (200, 200))
    builder.connect(directory, dynamic)
    builder.connect(dynamic, builder.add_csv_output("results.csv"))
    source = tmp_path / "directory-dynamic.yxmd"
    source.write_text(builder.render(), encoding="utf-8")
    case = tmp_path / "case"
    assert prepare_migration(source, case)["status"] == "awaiting_designer"
    manifest = verify_manifest(case / "native")
    assert str(dynamic) in manifest["dynamic_inputs"]
    assert str(original) in {item["source"] for item in manifest["input_origins"].values()}


@pytest.fixture(scope="module")
def native_engine(tmp_path_factory):
    engine = Path("D:/Alteryx/bin/AlteryxEngineCmd.exe")
    if not engine.is_file():
        pytest.skip("Alteryx EngineCmd is unavailable")
    root = tmp_path_factory.mktemp("engine-control")
    builder = WorkflowBuilder()
    builder.connect(builder.add_text_input(["sample"], [["ok"]]), builder.add_csv_output("control.csv"))
    source = root / "control.yxmd"
    source.write_text(builder.render(), encoding="utf-8")
    native = root / "native"
    prepare(source, native, capture_reference=False)
    control = execute_native(native, engine, timeout=30)
    if not control.get("sink_artifacts"):
        pytest.skip("Alteryx EngineCmd emitted no output for the Text Input → CSV control workflow")
    return engine


@pytest.mark.parametrize("mode", ["None", "ReplaceEntirePath"])
def test_native_blob_instrumentation_with_installed_engine(tmp_path, mode, native_engine):
    fixture = next(item for item in MODES if item[0] == mode)
    source, input_id, output_id, _ = _blob_workflow(tmp_path, *fixture)
    native = tmp_path / "native"
    manifest = prepare(source, native)
    result = execute_native(native, native_engine, timeout=30)
    console = (native / "native-console.txt").read_text(encoding="utf-8")
    if result["status"] == "blocked" or "via the API is not licensed" in console:
        pytest.skip(f"Native engine unavailable ({result.get('reason', 'license')})")
    assert result["status"] == "success", console
    captured = collect_native(native)
    first = capture_python(source)
    assert captured["sink_artifacts"].get(output_id) == first["sink_artifacts"][output_id], console
    assert captured["nodes"][input_id]["outputs"]["Output"]["columns"] == (
        first["nodes"][input_id]["outputs"]["Output"]["columns"]
    )
