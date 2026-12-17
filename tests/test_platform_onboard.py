"""Offline wheel, launcher, and batch migration tests for generated packages."""

import base64
import csv
import hashlib
import importlib
import json
import tomllib
import sys
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pandas as pd
import pytest

from alteryx2python.cli import main
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.platform_onboard import build_pure_wheel, onboard_batch, onboard_package
from alteryx2python.workflow_generator import WorkflowBuilder


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _workflow(path, *, with_reference=False):
    builder = WorkflowBuilder()
    source = builder._node(
        "DbFileInput",
        '<File FileFormat="0">orders.csv</File>'
        '<FormatSpecificOptions><CodePage>65001</CodePage></FormatSpecificOptions>',
        (54, 186),
    )
    if with_reference:
        reference = builder.add_text_input(["Code"], [["C"], ["D"]])
        union = builder.add_union()
        builder.connect(source, union)
        builder.connect(reference, union)
        source = union
    sink = builder.add_csv_output("result.csv")
    builder.connect(source, sink)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(builder.render(), encoding="utf-8")
    return path


def _compile(tmp_path, *, with_reference=False):
    workflow_path = _workflow(tmp_path / "Order Desk.yxmd", with_reference=with_reference)
    workflow = XmlWorkflowParser().parse(workflow_path)
    package = tmp_path / "standalone_orders"
    ModularPackageGenerator().generate(workflow, optimization_level=2, target="portable").write(package)
    return package


@pytest.fixture
def import_paths(monkeypatch):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    initial_modules = set(sys.modules)
    yield
    for name in tuple(sys.modules.keys() - initial_modules):
        if name.startswith(("ayx_", "standalone_orders")):
            del sys.modules[name]


def _notebook(path):
    notebook = _read_json(path)
    assert (notebook["nbformat"], notebook["nbformat_minor"]) == (4, 5)
    assert notebook["metadata"]["kernelspec"] == {
        "name": "python3", "display_name": "Python 3 (ipykernel)", "language": "python",
    }
    assert notebook["metadata"]["language_info"] == {"name": "python"}
    cells = notebook["cells"]
    assert [cell["cell_type"] for cell in cells] == ["markdown", "code", "code", "code"]
    assert len({cell["id"] for cell in cells}) == 4
    assert cells[1]["metadata"] == {"tags": ["parameters"]}
    assert all(cell["outputs"] == [] and cell["execution_count"] is None for cell in cells[1:])
    if importlib.util.find_spec("nbformat") is not None:
        import nbformat

        nbformat.validate(nbformat.from_dict(notebook))
    return notebook


def _execute_notebook(notebook, overrides):
    namespace = {}
    for cell in notebook["cells"]:
        if cell["cell_type"] == "code":
            exec(compile(cell["source"], cell["id"], "exec"), namespace)
            if "parameters" in cell["metadata"].get("tags", []):
                namespace.update(overrides)
    return namespace


def _output_bytes(result):
    return {key: Path(path).read_bytes() for key, path in result["outputs"].items()}


def test_build_pure_wheel_direct_import(tmp_path, import_paths):
    package = _compile(tmp_path)
    wheel = build_pure_wheel(package, tmp_path / "wheelhouse", package_name="9 JSON", version="1.2.3")
    assert wheel.name == "ayx_9_json-1.2.3-py3-none-any.whl"
    prefix = "ayx_9_json-1.2.3.dist-info"
    with ZipFile(wheel) as archive:
        assert b"Root-Is-Purelib: true\nTag: py3-none-any" in archive.read(f"{prefix}/WHEEL")
        assert b"Name: ayx-9-json\nVersion: 1.2.3" in archive.read(f"{prefix}/METADATA")
        records = {
            name: (digest, size)
            for name, digest, size in csv.reader(archive.read(f"{prefix}/RECORD").decode().splitlines())
        }
        assert set(records) == set(archive.namelist())
        assert records.pop(f"{prefix}/RECORD") == ("", "")
        for name, (digest, size) in records.items():
            data = archive.read(name)
            expected = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            assert (digest, size) == (f"sha256={expected}", str(len(data)))
        assert archive.read("ayx_9_json/config.toml") == (package / "config.toml").read_bytes()
        assert archive.read("ayx_9_json/manifest.json") == (package / "manifest.json").read_bytes()
        assert "ayx_9_json/adapters/local_fs.py" in records

    sys.path.insert(0, str(wheel))
    module = importlib.import_module("ayx_9_json")
    assert str(wheel) in module.__file__
    config = tomllib.loads((package / "config.toml").read_text(encoding="utf-8"))
    config["runtime"] = {"input_dir": str(tmp_path), "output_dir": str(tmp_path / "out")}
    (tmp_path / "orders.csv").write_text("Code\nA\nB\n", encoding="utf-8")
    frame = pd.DataFrame({"Code": ["A", "B"]})
    pd.testing.assert_frame_equal(module.transform({next(iter(config["inputs"])): frame}), frame)
    result = module.run_pipeline(config)
    assert list(pd.read_csv(next(iter(result["outputs"].values())))["Code"]) == ["A", "B"]


@pytest.mark.parametrize(
    "platform,root_parameter,adapter,platform_options",
    [
        ("fabric", "FILES_ROOT", "fabric_onelake", {
            "workspace": "", "lakehouse": "", "files_root": "/lakehouse/default/Files",
            "tables_root": "/lakehouse/default/Tables", "default_format": "files",
        }),
        ("databricks", "VOLUME_ROOT", "databricks", {
            "catalog": "main", "schema": "default", "volume_root": "/Volumes/main/default/files",
            "default_format": "volumes",
        }),
    ],
)
def test_notebook_outputs_match_standalone_bytes(tmp_path, import_paths, platform, root_parameter, adapter, platform_options):
    package = _compile(tmp_path, with_reference=True)
    src_files = {path.relative_to(package): path.read_bytes() for path in package.rglob("*") if path.is_file()}
    source_config = tomllib.loads((package / "config.toml").read_text(encoding="utf-8"))
    assert source_config["references"]
    output_dir = tmp_path / platform
    report = onboard_package(package, output_dir, platform=platform)
    assert _read_json(output_dir / "deployment.json") == report
    assert report["workflow_name"] == "Order Desk"
    assert report["import_name"] == "ayx_order_desk"
    for key in ("inputs", "outputs", "parameters"):
        assert report[key] == source_config.get(key, {})
    config_path = output_dir / report["config"]
    assert _read_json(config_path) == {
        **source_config,
        "build_digest": report["build_digest"],
        "profile": {
            "adapter": adapter,
            "options": {**platform_options, "input_subdir": "", "output_subdir": "", "write_mode": "overwrite"},
            "input_map": {"directories": {}, "files": {"orders.csv": "orders.csv"}},
        },
    }
    wheel = output_dir / report["wheel"]
    with ZipFile(wheel) as archive:
        for path, content in src_files.items():
            assert (package / path).read_bytes() == content
            if path.as_posix() == "__init__.py":
                content += f"\n__deployment_build__ = {report['build_digest']!r}\n".encode()
            assert (output_dir / report["package"] / path).read_bytes() == content
            assert archive.read(f"{report['import_name']}/{path.as_posix()}") == content
        assert archive.read(f"{report['import_name']}/{config_path.name}") == config_path.read_bytes()
        if platform == "fabric":
            runtime_member = f"{report['import_name']}/_fabric_runtime.py"
            runtime_bytes = (output_dir / report["package"] / "_fabric_runtime.py").read_bytes()
            assert archive.read(runtime_member) == runtime_bytes
            record = next(name for name in archive.namelist() if name.endswith(".dist-info/RECORD"))
            assert any(row[0] == runtime_member for row in csv.reader(archive.read(record).decode().splitlines()))
            assert not (package / "_fabric_runtime.py").exists()
    assert (output_dir / report["package"] / config_path.name).read_bytes() == config_path.read_bytes()

    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "orders.csv").write_text("Code\nA\nB\n", encoding="utf-8")
    sys.path.insert(0, str(tmp_path))
    standalone = importlib.import_module(package.name)
    as_of = "2026-12-02T09:00:00"
    source_config["runtime"] = {"input_dir": str(inputs), "output_dir": str(tmp_path / "baseline"), "as_of": as_of}
    expected = standalone.run_pipeline(source_config)
    assert list(pd.read_csv(next(iter(expected["outputs"].values())))["Code"]) == ["A", "B", "C", "D"]

    notebook = _notebook(output_dir / report["notebook"])
    namespace = _execute_notebook(notebook, {
        "ADAPTER_OVERRIDE": "local_fs", "PACKAGE_SEARCH_DIR": str(wheel.parent), root_parameter: str(tmp_path),
        "INPUT_SUBDIR": "inputs", "OUTPUT_SUBDIR": "notebook-output",
        "AS_OF": as_of,
    })
    assert _output_bytes(namespace["result"]) == _output_bytes(expected)
    assert namespace["summary"]["stages"] > 0
    assert namespace["config"]["profile"]["adapter"] == "local_fs"
    assert namespace["config"]["parameters"] == source_config["parameters"]
    assert namespace["config"]["runtime"] == {**source_config["runtime"], "output_dir": str(tmp_path / "notebook-output")}
    assert str(wheel) in sys.modules[report["import_name"]].__file__


def test_databricks_source_widgets_and_folder_only_deployment(tmp_path, import_paths, capsys):
    package = _compile(tmp_path)
    output = tmp_path / "databricks"
    assert main([
        "onboard", str(package), "--platform", "databricks", "--output-dir", str(output),
        "--catalog", "team", "--schema", "reporting", "--no-wheel", "--json",
    ]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["wheel"] is None
    notebook = _notebook(output / report["notebook"])
    source = (output / report["notebook_py"]).read_text(encoding="utf-8")
    assert source.startswith("# Databricks notebook source\n# MAGIC %md\n")
    source_cells = source.split("\n\n# COMMAND ----------\n\n")
    assert [cell.rstrip() for cell in source_cells[1:]] == [cell["source"].rstrip() for cell in notebook["cells"][1:]]

    config_path = output / report["config"]
    config = _read_json(config_path)
    config["profile"]["options"]["default_format"] = "delta"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    (tmp_path / "orders.csv").write_text("Code\nA\nB\n", encoding="utf-8")
    widget_values = {
        "CONFIG_PATH": str(config_path), "PACKAGE_SEARCH_DIR": str(output / "packages"),
        "ADAPTER_OVERRIDE": "local_fs", "VOLUME_ROOT": str(tmp_path), "OUTPUT_SUBDIR": "source-out",
        "CATALOG": "processing",
    }
    created = {}
    exits = []
    dbutils = SimpleNamespace(
        widgets=SimpleNamespace(getAll=lambda: widget_values, text=created.__setitem__),
        notebook=SimpleNamespace(exit=exits.append),
    )
    namespace = {"dbutils": dbutils}
    exec(compile(source, "databricks-source", "exec"), namespace)
    assert created["SCHEMA"] == "reporting"
    options = namespace["config"]["profile"]["options"]
    assert options["catalog"] == "processing"
    assert options["default_format"] == "delta"
    assert namespace["config"]["parameters"] == {}
    output_path = tmp_path / "source-out" / "result.csv"
    receipt = json.loads(exits[0])
    assert receipt["stages"] == 0
    assert receipt["outputs"] == {next(iter(config["outputs"])): "result.csv"}
    assert receipt["build_digest"] == report["build_digest"]
    assert output_path.is_file()


def test_batch_convert_platform_and_onboard_cli(tmp_path, capsys):
    source = tmp_path / "workflows"
    for desk in ("north", "south"):
        _workflow(source / desk / "Accounts.yxmd")
    compiled = tmp_path / "compiled"
    assert main([
        "batch-convert", str(source), "--output-dir", str(compiled), "-O", "both", "--platform", "fabric", "--target", "portable",
    ]) == 0
    capsys.readouterr()
    batch = _read_json(compiled / "batch-manifest.json")
    assert batch["summary"]["converted"] == 2
    assert _read_json(compiled / "batch-report.json")["platform_deployment"] == batch["platform_deployment"]
    fabric = compiled / "deploy_fabric"
    assert _read_json(fabric / "deployment_manifest.json") == batch["platform_deployment"]

    databricks = tmp_path / "databricks"
    assert main([
        "onboard", str(compiled), "--platform", "databricks", "--output-dir", str(databricks), "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out) == _read_json(databricks / "deployment_manifest.json")
    for output in (fabric, databricks):
        report = _read_json(output / "deployment_manifest.json")
        assert report["summary"] == {"onboarded": 2, "skipped": 2, "failed": 0}
        assert {Path(item["source"]).name for item in report["skipped"]} == {"o0"}
        assert [item["import_name"] for item in report["workflows"]] == ["ayx_accounts", "ayx_accounts_2"]
        assert len({Path(item["wheel"]).name for item in report["workflows"]}) == 2
        assert len({Path(item["notebook"]).name for item in report["workflows"]}) == 2
        for item in report["workflows"]:
            assert Path(item["source"]).name == "o2"
            _notebook(output / item["notebook"])
            assert (output / item["wheel"]).is_file()
            assert (output / item["config"]).is_file()
            assert _read_json(output / item["deployment"])["import_name"] == item["import_name"]


def test_batch_records_incomplete_and_invalid_packages(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _compile(source)
    for name in ("incomplete", "invalid"):
        package = source / name
        package.mkdir()
        (package / "pipeline.py").touch()
        (package / "runner.py").touch()
    (source / "invalid" / "config.toml").write_text("{", encoding="utf-8")
    output = tmp_path / "onboarded"
    report = onboard_batch(source, output, platform="fabric")
    assert report["status"] == "completed_with_blockers"
    assert report["summary"] == {"onboarded": 1, "skipped": 1, "failed": 1}
    assert Path(report["skipped"][0]["source"]).name == "incomplete"
    assert Path(report["failed"][0]["source"]).name == "invalid"
    assert report == _read_json(output / "deployment_manifest.json")


def test_batch_convert_onboards_nested_workflow_packages_independently(tmp_path):
    source = tmp_path / "workflows"
    _workflow(source / "Desk.yxmd")
    _workflow(source / "Desk" / "Detail.yxmd")
    output = tmp_path / "converted"
    assert main(["batch-convert", str(source), "--output-dir", str(output), "--platform", "fabric"]) == 0
    deployment = output / "deploy_fabric"
    report = _read_json(deployment / "deployment_manifest.json")
    desk, detail = report["workflows"]
    assert desk["import_name"] == "ayx_desk"
    assert detail["import_name"] == "ayx_detail"
    assert Path(detail["source"]).parent == Path(desk["source"])
    assert not (deployment / desk["package"] / Path(detail["source"]).name).exists()
    with ZipFile(deployment / desk["wheel"]) as archive:
        assert not any(name.startswith("ayx_desk/Detail/") for name in archive.namelist())


@pytest.mark.parametrize(("platform", "adapter", "root_parameter"), [
    ("fabric", "fabric_onelake", "FILES_ROOT"),
    ("databricks", "databricks", "VOLUME_ROOT"),
])
def test_onboarded_notebook_runs_real_platform_adapter_with_zero_divergence(
    tmp_path, import_paths, platform, adapter, root_parameter,
):
    """End-to-end P1+P2 guarantee: executing the generated Fabric/Databricks notebook with its real adapter matches local Python byte-for-byte."""
    package = _compile(tmp_path)
    output_dir = tmp_path / f"deploy_{platform}"
    report = onboard_package(package, output_dir, platform=platform)
    wheel = output_dir / report["wheel"]

    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "orders.csv").write_text("Code\nA\nB\n", encoding="utf-8")

    source_config = tomllib.loads((package / "config.toml").read_text(encoding="utf-8"))
    as_of = "2026-12-02T09:00:00"
    source_config["runtime"] = {"input_dir": str(inputs), "output_dir": str(tmp_path / "baseline"), "as_of": as_of}

    sys.path.insert(0, str(tmp_path))
    standalone = importlib.import_module(package.name)
    expected = standalone.run_pipeline(source_config)

    notebook = _notebook(output_dir / report["notebook"])
    namespace = _execute_notebook(notebook, {
        "ADAPTER_OVERRIDE": "",  # Exercise real FabricOneLakeAdapter / DatabricksAdapter!
        "PACKAGE_SEARCH_DIR": str(wheel.parent),
        root_parameter: str(tmp_path),
        "INPUT_SUBDIR": "inputs",
        "OUTPUT_SUBDIR": f"{platform}_output",
        "AS_OF": as_of,
    })
    assert namespace["config"]["profile"]["adapter"] == adapter
    assert _output_bytes(namespace["result"]) == _output_bytes(expected)
