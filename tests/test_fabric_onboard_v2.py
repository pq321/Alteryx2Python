"""Fabric deployment bundles and mounted-file execution regressions."""

import csv
import importlib
import json
import tomllib
import os
import sys
from pathlib import Path
import traceback
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pandas as pd
import pytest
from openpyxl import Workbook, load_workbook

from alteryx2python.cli import main
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.platform_onboard import onboard_package
from alteryx2python.runtime import executor
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.blobinput import read_blob_rows
from alteryx2python.tools.dynamicinput import read_file_list
from alteryx2python.tools.table_files import mounted_input_path, wildcard_files
from alteryx2python.workflow_generator import WorkflowBuilder
from alteryx2python.yxdb_file import read_yxdb_records


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write_config(package, config):
    from alteryx2python.generator.config_extractor import _toml_scalar

    lines = [f"{key} = {_toml_scalar(value)}" for key, value in config.items()]
    (package / "config.toml").write_text("\n".join(lines), encoding="utf-8")


def _compile(root, builder, name):
    workflow = root / f"{name}.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    package = root / name
    ModularPackageGenerator().generate(XmlWorkflowParser().parse(workflow), optimization_level=2, target="fabric").write(package)
    return package


def _csv_input(builder, path):
    return builder._node("DbFileInput", f'<File FileFormat="0">{path}</File>', (100, 100))


def test_onboard_flattens_paths_and_writes_upload_checklist(tmp_path):
    windows_path = r"C:\Users\Test\Downloads\trades.xlsx"
    unc_path = r"\\Ubsprod\share\trades.xlsx"
    config = {
        "inputs": {
            "workbook": {"path": "inputs/119/trades.xlsx", "format": "excel", "sheet_name": "Main",
                         "parameter": "book"},
            "same_workbook": {"path": unc_path, "format": "excel", "sheet_name": "Other", "external_path": True},
            "same_windows_workbook": {"path": windows_path, "format": "excel", "sheet_name": "Main",
                                      "external_path": True},
            "daily": {"path": "inputs/121/daily_?.csv", "format": "csv"},
            "selected": {"path": "unused_default.csv", "format": "csv", "parameter": "selection"},
            "handoff": {"path": "/work/cache/handoff.csv", "format": "csv", "generated_from_output": "stage"},
        },
        "outputs": {
            "stage": {"path": "C:/Users/Test/Downloads/handoff.csv", "format": "csv"},
            "result": {"path": r"\\Ubsprod\share\report.xlsx", "format": "excel", "parameter": "out",
                       "initial_workbook": r"C:\work\templates\report_seed.xlsx"},
            "email": {"path": "", "format": "email_smtp"},
            "shared_seed": {"path": "reports/shared.xlsx", "format": "excel",
                            "initial_workbook": "inputs/7/trades.xlsx"},
        },
        "operations": {
            "dynamic_input_1": {"template": r"C:\Users\Test\Downloads\template.xlsx|||Main$", "parameter": "template"},
            "directory_2": {"directory": r"\\Ubsprod\share\reports", "file_spec": "*.*"},
            "directory_3": {"directory": "/old/reports", "file_spec": "*.csv"},
            "directory_4": {"directory": "nested/reports", "file_spec": "*.csv"},
            "blob_input_5": {"options": [r"C:\old\doc.bin", "", "none", True, False, 0, False]},
        },
        "parameters": {
            "book": windows_path + "|||Main$",
            "out": r"\\Ubsprod\share\report.xlsx|||Report$",
            "template": "inputs/7/template.xlsx|||Main$",
            "selection": "inputs/12/chosen.csv",
            "formula_path": r"C:\old\value.csv",
            "network_path": r"\\Ubsprod\share\value.csv",
            "label": "region/east",
        },
        "references": {"path_table": {"path": "references/paths.csv"}},
    }
    package = tmp_path / "generated"
    references = package / "references"
    references.mkdir(parents=True)
    for filename in ("runner.py", "pipeline.py"):
        (package / filename).touch()
    _write_config(package, config)
    reference = references / "paths.csv"
    with reference.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerows([
            ["SalesPath", "DocumentPath"], [unc_path, r"C:\old\doc.bin"], [windows_path, "local.bin"],
        ])

    bundle = tmp_path / "fabric"
    report = onboard_package(package, bundle, platform="fabric")
    mounted = _read_json(bundle / report["config"])
    assert tomllib.loads((package / "config.toml").read_text(encoding="utf-8")) == config
    assert _read_json(bundle / report["package"] / "config.fabric.yaml") == mounted
    assert _read_json(bundle / "deployment.json") == report
    mount_map = mounted["profile"]["input_map"]
    windows_mounted = mount_map["files"]["c:/users/test/downloads/trades.xlsx"]
    unc_mounted = mount_map["files"]["//ubsprod/share/trades.xlsx"]
    assert windows_mounted != unc_mounted
    assert mounted["inputs"]["same_windows_workbook"]["path"] == windows_mounted
    assert mounted["inputs"]["same_workbook"]["path"] == unc_mounted
    assert mounted["inputs"]["selected"]["path"] == "unused_default.csv"
    assert [entry["path"] for entry in mounted["outputs"].values()] == ["handoff.csv", "report.xlsx", "", "shared.xlsx"]
    assert mounted["outputs"]["result"]["initial_workbook"] == "report_seed.xlsx"
    seed_mounted = mounted["outputs"]["shared_seed"]["initial_workbook"]
    assert len({seed_mounted, windows_mounted, unc_mounted}) == 3
    assert mounted["parameters"] == {
        **config["parameters"], "book": windows_mounted + "|||Main$", "out": "report.xlsx|||Report$",
        "template": mount_map["files"]["inputs/7/template.xlsx"] + "|||Main$", "selection": "chosen.csv",
    }
    operations = mounted["operations"]
    assert operations["dynamic_input_1"]["template"] == "template.xlsx|||Main$"
    assert operations["blob_input_5"]["options"][0] == "doc.bin"
    mapped_directories = [operations[f"directory_{i}"]["directory"] for i in (2, 3, 4)]
    assert len(set(mapped_directories)) == 3
    assert all((bundle / "input" / folder).is_dir() for folder in mapped_directories)
    assert mounted["references"] == config["references"]
    assert (bundle / report["package"] / "references/paths.csv").read_bytes() == reference.read_bytes()
    with ZipFile(bundle / report["wheel"]) as wheel:
        assert wheel.read(f"{report['import_name']}/references/paths.csv") == reference.read_bytes()
        assert json.loads(wheel.read(f"{report['import_name']}/config.fabric.yaml")) == mounted

    assert report["input_dir"] == "input"
    assert all(path.is_dir() for path in (bundle / report["input_dir"]).rglob("*"))
    required = {item["filename"]: item for item in report["required_inputs"]}
    assert required[windows_mounted]["input_keys"] == ["workbook", "same_windows_workbook"]
    assert required[windows_mounted]["source_paths"] == [windows_path + "|||Main$", windows_path]
    assert required[unc_mounted]["sheet_names"] == ["Other"]
    assert required[seed_mounted]["output_keys"] == ["shared_seed"]
    assert required[mounted["inputs"]["daily"]["path"]]["wildcard"]
    assert required["doc.bin"]["input_keys"] == ["blob_input_5"]
    assert report["required_input_inventories"] == ["dynamic_input_1"]
    assert report["required_inputs_doc"] == "REQUIRED_INPUTS.md"
    doc = (bundle / report["required_inputs_doc"]).read_text(encoding="utf-8")
    uploads, handoffs = doc.split("## Runtime-generated handoffs")
    assert uploads.count(f"`{windows_mounted}`") == 1
    assert "wildcard pattern" in uploads and f"Source: `{unc_path}`" in uploads
    assert "handoff.csv" not in uploads
    assert "`chosen.csv`" in uploads and "unused_default.csv" not in uploads
    assert "`report_seed.xlsx` (excel, workbook template for outputs `result`)" in uploads
    assert "`handoff.csv` for `handoff` is generated at runtime by `stage`. Do not upload." in handoffs
    for label in ("DynamicInput", "Directory", "BlobInput", f"{report['package']}/references/paths.csv"):
        assert label in doc
    warnings = report["path_warnings"]
    for label in ("same folder", "formula_path", "network_path", "SalesPath", "DocumentPath"):
        assert any(label in warning for warning in warnings)
    assert any("SalesPath" in warning and "2 data row(s)" in warning and "INPUT_SUBDIR / <basename>" in warning
               for warning in warnings)
    assert all(warning in doc for warning in warnings)


@pytest.fixture
def generated_imports(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(tmp_path))
    initial = set(sys.modules)
    yield
    for name in set(sys.modules) - initial:
        if name.startswith(("ayx_v2_", "v2_mounted")):
            sys.modules.pop(name)


def test_fabric_wheel_reads_workbook_template_from_mounted_input(tmp_path, monkeypatch, generated_imports):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Code"], [["sample"]])
    sink = builder._node(
        "DbFileOutput", '<File FileFormat="25">result.xlsx|||Results</File>'
        "<FormatSpecificOptions><OutputOption>Overwrite</OutputOption></FormatSpecificOptions>",
        (200, 100),
    )
    builder.connect(source, sink)
    package = _compile(tmp_path, builder, "seeded_export")
    config = tomllib.loads((package / "config.toml").read_text(encoding="utf-8"))
    case_config = tmp_path / "case.json"
    case_config.write_text(json.dumps({"outputs": {
        next(iter(config["outputs"])): {"initial_workbook": r"C:\old\templates\seed.xlsx"},
    }}), encoding="utf-8")

    mount = tmp_path / "Files"
    inputs = mount / "input"
    inputs.mkdir(parents=True)
    seed = Workbook()
    seed.active.title = "Template"
    seed.active["A1"] = "keep this sheet"
    seed.save(inputs / "seed.xlsx")
    seed.close()

    bundle = tmp_path / "deployment"
    report = onboard_package(package, bundle, platform="fabric", package_name="ayx_v2_seeded_export",
                             files_root=str(mount), input_subdir="input", output_subdir="output",
                             case_config=case_config)
    installed = tmp_path / "installed"
    with ZipFile(bundle / report["wheel"]) as wheel:
        wheel.extractall(installed)
    monkeypatch.syspath_prepend(str(installed))
    config = _read_json(installed / report["import_name"] / "config.fabric.yaml")
    importlib.import_module(report["import_name"]).run_pipeline(config)

    output = load_workbook(mount / "output" / "result.xlsx")
    try:
        assert output["Template"]["A1"].value == "keep this sheet"
        assert list(output["Results"].values) == [("Code",), ("sample",)]
    finally:
        output.close()


@pytest.mark.parametrize("batch", [False, True])
def test_onboard_cli_flags_and_notebook_load_cell(tmp_path, capsys, generated_imports, monkeypatch, batch):
    builder = WorkflowBuilder()
    builder.connect(_csv_input(builder, "orders*.csv"), builder.add_csv_output("result.csv"))
    package = _compile(tmp_path, builder, "v2_batch" if batch else "v2_single")
    deployment = tmp_path / "deployment"
    output_subdir = "/lakehouse/default/Files/EUC-42028/input"
    assert main([
        "onboard", str(tmp_path if batch else package), "--platform", "fabric", "--output-dir", str(deployment),
        "--input-subdir", "Files/EUC-42028/input", "--output-subdir", output_subdir, "--json",
        *(["--no-wheel"] if batch else []),
    ]) == 0
    report = json.loads(capsys.readouterr().out)
    if batch:
        report = report["workflows"][0]
    assert (deployment / report["required_inputs_doc"]).is_file()
    assert (deployment / report["input_dir"]).is_dir()
    assert any("same folder" in warning for warning in report["path_warnings"])
    options = _read_json(deployment / report["config"])["profile"]["options"]
    assert options["input_subdir"] == "Files/EUC-42028/input"
    assert options["output_subdir"] == output_subdir

    parameter_cell, load_cell, execute_cell = _read_json(deployment / report["notebook"])["cells"][1:4]
    namespace = {}
    exec(parameter_cell["source"], namespace)
    assert namespace["FILES_ROOT"] is None
    assert namespace["INPUT_SUBDIR"] is None
    assert "writable sibling" in parameter_cell["source"]
    namespace["PACKAGE_SEARCH_DIR"] = str((deployment / (report["wheel"] or report["package"])).parent)
    namespace["OUTPUT_SUBDIR"] = "Files/EUC-42028-output"
    name = report["import_name"]
    if batch:
        legacy = tmp_path / "legacy" / name
        legacy.mkdir(parents=True)
        (legacy / "__init__.py").touch()
        with monkeypatch.context() as context:
            context.setattr(sys, "path", list(sys.path))
            legacy_namespace = {**namespace, "PACKAGE_SEARCH_DIR": str(legacy.parent)}
            try:
                with pytest.raises(RuntimeError, match=r"Re-onboard and deploy the Fabric package, then restart the session\."):
                    exec(load_cell["source"], legacy_namespace)
                (legacy / "_fabric_runtime.py").write_text("import missing_fabric_runtime_test_dependency\n", encoding="utf-8")
                importlib.invalidate_caches()
                with pytest.raises(ModuleNotFoundError) as exc:
                    exec(load_cell["source"], legacy_namespace)
                assert exc.value.name == "missing_fabric_runtime_test_dependency"
            finally:
                sys.modules.pop(name, None)
    else:
        wheel = (deployment / report["wheel"]).resolve()
        second = wheel.with_name(f"{name}-replacement.whl")
        second.touch()
        with pytest.raises(RuntimeError) as exc:
            exec(load_cell["source"], namespace)
        assert str(exc.value) == f"Multiple wheels for {name}: {', '.join(sorted([wheel.name, second.name]))}"
        second.unlink()
    exec(load_cell["source"], namespace)
    config = namespace["config"]
    options = config["profile"]["options"]
    assert options["input_subdir"] == "EUC-42028/input"
    assert options["output_subdir"] == "EUC-42028-output"
    assert Path(config["runtime"]["input_dir"]).as_posix() == "/lakehouse/default/Files/EUC-42028/input"
    assert Path(config["runtime"]["output_dir"]).as_posix() == "/lakehouse/default/Files/EUC-42028-output"
    if batch:
        assert report["wheel"] is None
        assert Path(namespace["_fabric"].__file__).parent == deployment / report["package"]
        return
    second.touch()
    loaded = namespace["package_module"]
    exec(load_cell["source"], namespace)
    assert namespace["package_module"] is loaded
    assert Path(loaded.__loader__.archive) == wheel

    for value, expected in [
        ("/lakehouse/default/Files/EUC-42028-output", "EUC-42028-output"),
        ("/lakehouse/default/Files/Files/x", "Files/x"),
        ("Files", "Files"),
        ("Files/x", "x"),
    ]:
        namespace["OUTPUT_SUBDIR"] = value
        exec(load_cell["source"], namespace)
        assert namespace["config"]["profile"]["options"]["output_subdir"] == expected
        assert Path(namespace["runtime"]["output_dir"]).as_posix() == f"/lakehouse/default/Files/{expected}"

    alias = tmp_path / "lakehouse" / "output"
    canonical = tmp_path / "synfs" / "output"
    outside = tmp_path / "private.csv"
    resolve = Path.resolve
    mount_resolutions = {alias: canonical, alias / "escape.csv": outside}

    def resolve_mount(path, *args, **kwargs):
        assert path != Path("main.default.result")
        return mount_resolutions[path] if path in mount_resolutions else resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_mount)
    namespace["runtime"]["output_dir"] = str(alias)
    namespace["runtime"]["return_frames"] = True
    outputs = {
        "report": canonical / "report.csv",
        "outside": outside,
        "escape": alias / "escape.csv",
        "traversal": alias / ".." / "private.csv",
        "table": "main.default.result",
        "empty": None,
    }

    def run_pipeline(config):
        assert config["runtime"]["return_frames"] is False
        return {"outputs": outputs, "output_records": [
            {"destination": str(outputs["escape"]), "kind": "file", "format": "csv", "consumed": False},
        ]}

    monkeypatch.setattr(loaded, "run_pipeline", run_pipeline)
    exec(execute_cell["source"], namespace)
    captured = capsys.readouterr()
    assert "[final] <output> [csv]" in captured.err
    assert "escape.csv" not in captured.err
    assert namespace["runtime"]["return_frames"] is True
    assert json.loads(captured.out)["outputs"] == {
        "report": "report.csv", "outside": "<output>", "escape": "<output>", "traversal": "<output>",
        "table": "<output>", "empty": None,
    }


def test_mounted_wildcard_uses_only_concrete_paths(tmp_path, monkeypatch, generated_imports):
    pattern = "daily_rsrs_crm_list*.csv"
    builder = WorkflowBuilder()
    builder.connect(_csv_input(builder, pattern), builder.add_csv_output("result.csv"))
    package = _compile(tmp_path, builder, "v2_mounted_wildcard")
    io_utils = importlib.import_module(package.name + ".io_utils")
    config = tomllib.loads((package / "config.toml").read_text(encoding="utf-8"))
    key, entry = next(iter(config["inputs"].items()))

    base = tmp_path / "lakehouse" / "default" / "Files" / "inputs"
    canonical = tmp_path / "synfs" / "lakehouse" / "default" / "Files" / "inputs"
    actual = base / "CRM"
    actual.mkdir(parents=True)
    (canonical / actual.name).mkdir(parents=True)
    (base / base.name).mkdir()
    for path, value in [(base / "daily_rsrs_crm_list_decoy.csv", "decoy"),
                        (actual / "DAILY_RSRS_CRM_LIST_B.CSV", "b"),
                        (actual / "daily_rsrs_crm_list_a.csv", "a")]:
        path.write_text(f"Code\n{value}\n", encoding="utf-8")
        (canonical / path.relative_to(base)).write_text(f"Code\n{value}\n", encoding="utf-8")
    config["runtime"] = {
        "input_dir": str(base), "fallback_to_input_dir": True, "input_map": {"directories": {".": "crm"}},
    }

    def reject_wildcards(probe):
        def guarded(path, *args, **kwargs):
            if not isinstance(path, int) and any(mark in os.fsdecode(path) for mark in "*?"):
                raise PermissionError(f"OneLake cannot probe {path}")
            return probe(path, *args, **kwargs)
        return guarded

    iterdir = Path.iterdir

    def reject_ancestors(path):
        if path.absolute() in base.parents or path.absolute() in canonical.parents:
            raise PermissionError(f"OneLake cannot list {path}")
        return iterdir(path)

    monkeypatch.setattr(os, "stat", reject_wildcards(os.stat))
    monkeypatch.setattr(os, "lstat", reject_wildcards(os.lstat))
    monkeypatch.setattr(Path, "iterdir", reject_ancestors)
    pattern_path = mounted_input_path(pattern, base / pattern, base, config["runtime"]["input_map"])
    assert pattern_path == actual / pattern
    assert [file.name for file in wildcard_files(pattern_path, base=base)] == [
        "daily_rsrs_crm_list_a.csv", "DAILY_RSRS_CRM_LIST_B.CSV",
    ]
    assert io_utils.read_input_table(config, key)["Code"].tolist() == ["a", "b"]
    entry["path"] = (base / "crm" / "daily_rsrs_crm_list_?.csv").as_posix()
    assert io_utils.read_input_table(config, key)["Code"].tolist() == ["a", "b"]
    config["runtime"]["input_map"] = {}
    entry["path"] = f"{base.name}/missing*.csv"
    with pytest.raises(FileNotFoundError, match="as --input-dir"):
        io_utils.read_input_table(config, key)
    entry["path"] = "crm*/" + pattern
    with pytest.raises(ValueError, match="Wildcards must be in the input filename"):
        io_utils.read_input_table(config, key)
    with pytest.raises(ValueError, match="Wildcards must be in the input filename"):
        mounted_input_path(str(base / entry["path"]), base / entry["path"], base)

    resolve = Path.resolve
    mount_resolutions = {base: canonical, base / "crm": canonical / "crm"}

    def resolve_mount(path, *args, **kwargs):
        if any(mark in path.name for mark in "*?"):
            pytest.fail(f"OneLake cannot resolve {path}")
        return mount_resolutions[path] if path in mount_resolutions else resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_mount)
    for source_root, input_root in [(canonical, base), (base, canonical)]:
        source = source_root / "crm" / "daily_rsrs_crm_list_?.csv"
        config["runtime"]["input_dir"] = str(input_root)
        entry["path"] = str(source)
        assert io_utils.read_input_table(config, key)["Code"].tolist() == ["a", "b"]
        assert mounted_input_path(str(source), source, input_root) == canonical / "CRM" / source.name


def test_fabric_event_lifecycle_and_legacy_packages(tmp_path, generated_imports, monkeypatch, capsys):
    builder = WorkflowBuilder()
    builder.connect(builder.add_text_input(["Code"], [["run"]]), builder.add_csv_output("result.csv"))
    root = ET.fromstring(builder.render())
    events = ET.SubElement(root.find("Properties"), "Events")
    for timing, program in [
        ("AfterRun", r"_externals\1\AlteryxLogOther.bat"),
        ("AfterRun", r"_externals\1\ALTERYXLOGTEST.BAT"),
        ("AfterErrorsWarnings", "explicitly_selected.cmd"),
    ]:
        ET.SubElement(events, "Event", When=timing, Command=program)
    workflow = XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), tmp_path / "events.yxmd")
    artifact = ModularPackageGenerator().generate(workflow, log_event_ids=("2",), target="portable")
    package = tmp_path / "source_package"
    artifact.write(package)
    assert [(hook["kind"], hook["when"]) for hook in artifact.config_spec.events] == [
        ("command", "after"), ("logging", "after"), ("logging", "failure_or_warnings"),
    ]

    for legacy in (False, True):
        if legacy:
            io_file = package / "io_utils.py"
            source = io_file.read_text(encoding="utf-8").replace("NON_BLOCKING_WORKFLOW_EVENTS = True", "")
            io_file.write_text(
                source + '\ndef workflow_lifecycle(config):\n    raise AssertionError("Legacy hook ran")\n',
                encoding="utf-8",
            )
        bundle = tmp_path / f"bundle_{legacy}"
        report = onboard_package(
            package, bundle, platform="fabric", package_name=f"v2_events_{legacy}",
            files_root=str(tmp_path), input_subdir="input", output_subdir=f"output_{legacy}",
        )
        assert any("Windows-only command" in warning and "AlteryxLogOther.bat" in warning
                   for warning in report["path_warnings"])
        assert "Workflow event 0" in (bundle / report["required_inputs_doc"]).read_text(encoding="utf-8")
        config = _read_json(bundle / report["config"])
        assert config["runtime"]["non_blocking_events"] is True
        notebook = _read_json(bundle / report["notebook"])
        namespace = {}
        exec(notebook["cells"][1]["source"], namespace)
        namespace["PACKAGE_SEARCH_DIR"] = str((bundle / report["wheel"]).parent)
        exec(notebook["cells"][2]["source"], namespace)
        exec(notebook["cells"][3]["source"], namespace)
        output = capsys.readouterr()
        assert "run" in (tmp_path / f"output_{legacy}" / "result.csv").read_text(encoding="utf-8")
        if legacy:
            assert json.loads(output.out)["warnings"] == 3
            assert "Skipping workflow event 0 (after)" in output.err
            assert "Skipping workflow event 1 (after)" in output.err
            assert "Skipping workflow event 2 (failure_or_warnings)" in output.err
        else:
            assert json.loads(output.out)["warnings"] == 1
            assert "Workflow event 0 (after) failed: Command is not in allowed_commands" in output.err
            assert '"event_id": "1"' in output.err
            generated_io = importlib.import_module(report["import_name"] + ".io_utils")

    def assert_primary(run):
        primary = RuntimeError("primary pipeline failure")

        def raise_primary(*args, **kwargs):
            raise primary

        with pytest.raises(RuntimeError) as raised:
            run(raise_primary)
        assert raised.value is primary
        assert traceback.extract_tb(raised.tb)[-1].name == "raise_primary"

    strict_config = {"events": {"hooks": artifact.config_spec.events}, "runtime": {"input_dir": str(tmp_path)}}

    def generated(run):
        with generated_io.workflow_lifecycle(strict_config):
            run()

    def native(run):
        monkeypatch.setattr(executor, "_run_workflow_graph", run)
        executor.run_workflow_graph(workflow, WorkflowContext())

    assert_primary(generated)
    assert_primary(native)


def test_compiled_mounted_fabric_reads_windows_paths_from_textinput(tmp_path, generated_imports):
    mount = tmp_path / "Files"
    inputs = mount / "shortcut" / "input"
    inputs.mkdir(parents=True)
    sales_path = r"\\Ubsprod\share\legacy\sales.csv"
    doc_path = r"C:\old\doc.bin"
    (inputs / "sales.csv").write_text("amount\n41\n", encoding="utf-8")
    (inputs / "second.csv").write_text("amount\n42\n", encoding="utf-8")
    (inputs / "orders.csv").write_text("order\n123\n", encoding="utf-8")
    (inputs / "selected.csv").write_text("order\n456\n", encoding="utf-8")
    (inputs / "doc.bin").write_bytes(b"\x00\x04\xff")
    (inputs / "second.bin").write_bytes(b"second")

    builder = WorkflowBuilder()
    dynamic_source = builder.add_text_input(["Path"], [[sales_path], ["inputs/119/second.csv"]])
    dynamic = builder._node(
        "DynamicInput", "<Mode>ReadList</Mode><ReadList_Field>Path</ReadList_Field><ReadList_Type>Path</ReadList_Type>"
        '<InputConfiguration><Configuration><File FileFormat="0">template.csv</File>'
        "</Configuration></InputConfiguration>", (200, 100),
    )
    builder.connect(dynamic_source, dynamic)
    builder.connect(dynamic, builder.add_csv_output("sales_result.csv"))
    blob_source = builder.add_text_input(["Path"], [[doc_path], ["inputs/121/second.bin"]])
    blob = builder._node(
        "BlobInput", "<FileName/><ModifyMethod>Path</ModifyMethod><ModifyFilename_Field>Path</ModifyFilename_Field>",
        (200, 200),
    )
    builder.connect(blob_source, blob)
    builder.connect(blob, builder._node("DbFileOutput", '<File FileFormat="19">blob_result.yxdb</File>', (300, 200)))
    builder.connect(_csv_input(builder, "orders.csv"), builder.add_csv_output("orders_result.csv"))
    builder.connect(_csv_input(builder, "default.csv"), builder.add_csv_output("selected_result.csv"))
    package = _compile(tmp_path, builder, "v2_mounted")
    config = tomllib.loads((package / "config.toml").read_text(encoding="utf-8"))
    for entry in config["inputs"].values():
        if entry["path"] == "default.csv":
            entry.update(parameter="selection", expected_suffix=".csv")
        else:
            entry["path"] = "inputs/119/orders.csv"
    config["parameters"]["selection"] = r"Inputs\121\selected.csv"
    assert len(config["references"]) == 2
    config["profile"] = {
        "adapter": "fabric_onelake",
        "options": {"files_root": str(mount), "input_subdir": "shortcut/input", "output_subdir": "writable"},
    }
    result = importlib.import_module(package.name).run_pipeline(config)
    output = mount / "writable"
    assert result["output_dir"] == str(output)
    assert sorted(pd.read_csv(output / "sales_result.csv")["amount"]) == [41, 42]
    assert pd.read_csv(output / "orders_result.csv")["order"].tolist() == [123]
    assert pd.read_csv(output / "selected_result.csv")["order"].tolist() == [456]
    _, rows = read_yxdb_records(output / "blob_result.yxdb")
    assert rows == [[doc_path, b"\x00\x04\xff"], ["inputs/121/second.bin", b"second"]]
    assert len(list(inputs.iterdir())) == 6

    with pytest.raises(OSError):
        read_file_list(pd.DataFrame({"Path": [sales_path]}), "Path", "template.csv", {"header": 0}, inputs)
    with pytest.raises(OSError):
        read_blob_rows(pd.DataFrame({"Path": [doc_path]}), inputs, "", "Path", "path", True, False, 0, True)


def test_mounted_operation_paths_keep_live_absolute_files_and_handle_template_actions(tmp_path):
    inputs = tmp_path / "input"
    inputs.mkdir()
    (inputs / "daily_sales.csv").write_text("amount\n1\n", encoding="utf-8")
    data = read_file_list(
        pd.DataFrame({"prefix": ["daily_"]}), "prefix", r"C:\old\sales.csv", {"header": 0}, inputs,
        action="Prefix", fallback_to_input_dir=True,
    )
    assert data["amount"].tolist() == [1]

    (inputs / "data.bin").write_bytes(b"fallback")
    live = tmp_path / "data.bin"
    live.write_bytes(b"literal")
    for path, expected in ((live, b"literal"), (tmp_path / "missing" / "data.bin", b"fallback")):
        data = read_blob_rows(None, inputs, str(path), "", "none", True, False, 0, True, fallback_to_input_dir=True)
        assert data["Blob"].tolist() == [expected]
