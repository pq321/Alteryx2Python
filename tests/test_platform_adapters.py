"""Execute generated packages against mounted-file and mocked Delta adapters."""

from copy import deepcopy
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

from openpyxl import load_workbook
import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


EXPECTED_ROWS = [("trade", "desk", "amount"), ("T03", "EMEA", 22), ("T01", "APAC", 7)]


def _compile(builder, root, name):
    workflow = XmlWorkflowParser().parse_xml(builder.render(), root / "source.yxmd")
    ModularPackageGenerator().generate(workflow, target="portable").write(root / name)


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    root = tmp_path_factory.mktemp("platform_package")
    builder = WorkflowBuilder()
    trades = builder._node(
        "DbFileInput",
        '<File FileFormat="25">trades.xlsx|||Trades$</File>'
        "<FormatSpecificOptions><HeaderRow>True</HeaderRow></FormatSpecificOptions>",
        (50, 50),
    )
    desks = builder._node(
        "DbFileInput",
        '<File FileFormat="0">desks.csv</File><FormatSpecificOptions>'
        "<HeaderRow>True</HeaderRow><Delimeter>,</Delimeter><CodePage>65001</CodePage>"
        "</FormatSpecificOptions>",
        (50, 150),
    )
    joined = builder.add_join("trade", "trade")
    sorted_rows = builder.add_sort([("amount", "Descending")])
    selected = builder.add_select(
        [("trade", "True"), ("desk", "True"), ("amount", "True")], include_unknown=False,
    )
    builder.nodes_xml[-1] = builder.nodes_xml[-1].replace('<OrderChanged value="False"', '<OrderChanged value="True"')
    workbook = builder._node(
        "DbFileOutput",
        '<File FileFormat="25">result.xlsx|||Joined</File>'
        "<FormatSpecificOptions><OutputOption>OverwriteFile</OutputOption></FormatSpecificOptions>",
        (600, 100),
    )
    builder.connect(trades, joined, target_anchor="Left")
    builder.connect(desks, joined, target_anchor="Right")
    builder.connect(joined, sorted_rows, source_anchor="Join")
    builder.connect(sorted_rows, selected)
    builder.connect(selected, workbook)
    builder.connect(selected, builder.add_csv_output("result.csv"))
    lookup = builder.add_text_input(["desk"], [["APAC"], ["EMEA"]])
    builder.connect(lookup, builder.add_csv_output("lookup.csv"))
    _compile(builder, root, "platform_package")

    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(root))
        yield SimpleNamespace(
            api=importlib.import_module("platform_package"),
            fabric=importlib.import_module("platform_package.adapters.fabric_onelake"),
            databricks=importlib.import_module("platform_package.adapters.databricks"),
            io=importlib.import_module("platform_package.io_utils"),
        )


def _write_inputs(root):
    root.mkdir(parents=True)
    pd.DataFrame({"trade": ["T01", "T02", "T03"], "amount": [7, 13, 22]}).to_excel(
        root / "trades.xlsx", sheet_name="Trades", index=False,
    )
    (root / "desks.csv").write_text("trade,desk\nT01,APAC\nT03,EMEA\nT04,AMER\n", encoding="utf-8")


def _workbook_data(path):
    book = load_workbook(path)
    try:
        return {
            sheet.title: [tuple((cell.value, cell.data_type, cell.number_format) for cell in row) for row in sheet.rows]
            for sheet in book
        }
    finally:
        book.close()


def _by_filename(entries, filename):
    return next(key for key, entry in entries.items() if entry["path"] == filename)


def _as_pandas(frame):
    return frame if isinstance(frame, pd.DataFrame) else frame.to_pandas()


def test_compiled_package_file_mode_parity_and_default_profile(generated, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "deltalake", None)
    monkeypatch.setitem(sys.modules, "pyspark", None)
    local_inputs, local_outputs = tmp_path / "local-inputs", tmp_path / "local-outputs"
    _write_inputs(local_inputs)
    config = generated.io.load_config(input_dir=local_inputs, output_dir=local_outputs)
    config.pop("profile", None)
    baseline = generated.api.run_pipeline(config)
    assert {Path(path).name for path in baseline["outputs"].values()} == {"result.csv", "result.xlsx", "lookup.csv"}
    assert (local_outputs / "result.csv").read_text(encoding="utf-8-sig").splitlines() == [
        ",".join(map(str, row)) for row in EXPECTED_ROWS
    ]
    expected_workbook = _workbook_data(local_outputs / "result.xlsx")
    assert [tuple(cell[0] for cell in row) for row in expected_workbook["Joined"]] == EXPECTED_ROWS

    explicit_local_outputs = tmp_path / "explicit-local"
    explicit = generated.io.load_config(input_dir=local_inputs, output_dir=explicit_local_outputs)
    explicit["profile"] = {"adapter": "local_fs"}
    generated.api.run_pipeline(explicit)

    for kind, root_key, root in (
        ("fabric_onelake", "files_root", tmp_path / "lakehouse" / "default" / "Files"),
        ("databricks", "volume_root", tmp_path / "Volumes" / "main" / "default" / "files"),
    ):
        _write_inputs(root / "incoming")
        mounted = deepcopy(config)
        mounted["runtime"].update({"input_dir": str(tmp_path / "absent"), "as_of": "2026-01-09"})
        mounted["profile"] = {"adapter": kind, "options": {
            root_key: str(root), "input_subdir": "incoming", "output_subdir": "reports",
        }}
        key = _by_filename(mounted["inputs"], "trades.xlsx")
        mounted["inputs"][key]["path"] = r"C:\old-alteryx-workflow\trades.xlsx"
        original = deepcopy(mounted)
        result = generated.api.run_pipeline(mounted)
        assert mounted == original
        assert result["output_dir"] == str(root / "reports")
        assert result["outputs"] == {key: root / "reports" / Path(path).name for key, path in baseline["outputs"].items()}
        for name in ("result.csv", "lookup.csv"):
            assert (root / "reports" / name).read_bytes() == (local_outputs / name).read_bytes()
        assert _workbook_data(root / "reports" / "result.xlsx") == expected_workbook

    for name in ("result.csv", "lookup.csv"):
        assert (explicit_local_outputs / name).read_bytes() == (local_outputs / name).read_bytes()
    assert _workbook_data(explicit_local_outputs / "result.xlsx") == expected_workbook


@pytest.fixture
def delta(monkeypatch):
    module = ModuleType("deltalake")
    module.DeltaTable = Mock()
    module.DeltaTable.return_value.to_pandas.return_value = pd.DataFrame({"trade": ["T01", "T03"], "desk": ["APAC", "EMEA"]})
    module.write_deltalake = Mock()
    monkeypatch.setitem(sys.modules, "deltalake", module)
    return module


def test_fabric_delta_with_mixed_files_and_bundled_references(generated, tmp_path, delta):
    files, tables = tmp_path / "Files", tmp_path / "Tables"
    _write_inputs(files / "incoming")
    config = generated.io.load_config()
    config["profile"] = {"adapter": "fabric_onelake", "options": {
        "workspace": "w", "lakehouse": "lh", "files_root": str(files), "tables_root": str(tables),
        "input_subdir": "incoming", "output_subdir": "reports", "default_format": "delta",
    }}
    config["inputs"][_by_filename(config["inputs"], "trades.xlsx")]["storage"] = "files"
    config["inputs"][_by_filename(config["inputs"], "desks.csv")]["delta_table"] = "desk_assignments"
    config["outputs"][_by_filename(config["outputs"], "result.xlsx")]["storage"] = "files"
    report = _by_filename(config["outputs"], "result.csv")
    lookup = _by_filename(config["outputs"], "lookup.csv")
    path = str(tmp_path / "external_delta")
    config["outputs"][report].update({"delta_path": path, "write_mode": "append"})
    next(iter(config["references"].values()))["storage"] = "delta"

    result = generated.api.run_pipeline(config)

    delta.DeltaTable.assert_called_once_with(str(tables / "desk_assignments"))
    assert (files / "reports" / "result.xlsx").is_file()
    assert result["outputs"][report] == path
    assert result["outputs"][lookup] == str(tables / lookup)
    writes = {call.args[0]: (call.args[1], call.kwargs["mode"]) for call in delta.write_deltalake.call_args_list}
    frame, mode = writes[path]
    assert list(_as_pandas(frame).itertuples(index=False, name=None)) == EXPECTED_ROWS[1:]
    assert mode == "append"
    lookup_frame, mode = writes[str(tables / lookup)]
    assert _as_pandas(lookup_frame)["desk"].tolist() == ["APAC", "EMEA"]
    assert mode == "overwrite"


@pytest.mark.parametrize("spark_source", ["explicit", "active", "fallback"])
def test_databricks_delta_with_spark_or_deltalake(generated, tmp_path, monkeypatch, delta, spark_source):
    volume = tmp_path / "volume"
    _write_inputs(volume / "incoming")
    config = generated.io.load_config()
    options = {"catalog": "sales", "schema": "reporting", "volume_root": str(volume),
               "input_subdir": "incoming", "output_subdir": "reports", "write_mode": "append"}
    config["profile"] = {"adapter": "databricks", "options": options}
    desks = _by_filename(config["inputs"], "desks.csv")
    config["inputs"][desks]["table"] = "desk_assignments"
    report = _by_filename(config["outputs"], "result.csv")
    config["outputs"][report].update({"table": "other.finance.joined", "storage": "delta"})
    next(iter(config["references"].values()))["delta_table"] = "must_stay_bundled"
    spark = Mock()
    spark.read.table.return_value.toPandas.return_value = delta.DeltaTable.return_value.to_pandas.return_value
    sql_module = ModuleType("pyspark.sql")
    active = Mock(return_value=spark if spark_source == "active" else None)
    sql_module.SparkSession = SimpleNamespace(getActiveSession=active)
    monkeypatch.setitem(sys.modules, "pyspark.sql", sql_module)
    if spark_source == "explicit":
        options["spark"] = spark
    if spark_source == "fallback":
        config["inputs"][desks]["delta_path"] = str(tmp_path / "desk_source")
        config["outputs"][report]["write_mode"] = "overwrite"

    result = generated.api.run_pipeline(config)

    assert (volume / "reports" / "lookup.csv").read_text(encoding="utf-8-sig").splitlines() == ["desk", "APAC", "EMEA"]
    assert (volume / "reports" / "result.xlsx").is_file()
    if spark_source == "fallback":
        delta.DeltaTable.assert_called_once_with(str(tmp_path / "desk_source"))
        path, frame = delta.write_deltalake.call_args.args
        assert path == str(volume / "tables" / "other.finance.joined")
        assert delta.write_deltalake.call_args.kwargs == {"mode": "overwrite"}
        assert result["outputs"][report] == path
    else:
        delta.DeltaTable.assert_not_called()
        delta.write_deltalake.assert_not_called()
        spark.read.table.assert_called_once_with("sales.reporting.desk_assignments")
        frame, = spark.createDataFrame.call_args.args
        writer = spark.createDataFrame.return_value.write
        writer.format.assert_called_once_with("delta")
        writer.format.return_value.mode.assert_called_once_with("append")
        writer.format.return_value.mode.return_value.saveAsTable.assert_called_once_with("other.finance.joined")
        assert result["outputs"][report] == "other.finance.joined"
    assert list(_as_pandas(frame).itertuples(index=False, name=None)) == EXPECTED_ROWS[1:]
    assert active.call_count == (0 if spark_source == "explicit" else 2)


def test_databricks_delta_default_and_file_storage_override(generated, tmp_path, monkeypatch, delta):
    monkeypatch.setitem(sys.modules, "pyspark.sql", None)
    path = str(tmp_path / "external")
    config = {"inputs": {"file": {"storage": "volumes"}, "table": {"delta_path": path}}}
    read_local = Mock()
    adapter = generated.databricks.DatabricksAdapter(
        config=config, volume_root=tmp_path, default_format="delta", read_local=read_local,
    )
    assert adapter.read_table("inputs", "file", "file label") is read_local.return_value
    assert read_local.call_args.kwargs["config_override"]["runtime"]["input_dir"] == tmp_path
    assert adapter.read_table("inputs", "table", "table label") is delta.DeltaTable.return_value.to_pandas.return_value
    delta.DeltaTable.assert_called_once_with(path)


def test_fabric_delta_dependency_is_optional(generated, monkeypatch):
    monkeypatch.setitem(sys.modules, "deltalake", None)
    adapter = generated.fabric.FabricOneLakeAdapter(workspace="w", lakehouse="lh", default_format="delta")
    with pytest.raises(ImportError, match="pip install deltalake"):
        adapter.read_table("inputs", "incoming", "Input Data")
    with pytest.raises(NotImplementedError, match="missing.*FabricOneLakeAdapter"):
        adapter.run_operation("missing")


def test_fabric_delta_writes_dataframes_without_native_arrow_export(generated, tmp_path, monkeypatch, delta):
    monkeypatch.delattr(pd.DataFrame, "__arrow_c_stream__", raising=False)
    adapter = generated.fabric.FabricOneLakeAdapter(tables_root=tmp_path, default_format="delta")
    source = pd.DataFrame({"amount": [7, 22]}, index=[2, 4])

    assert adapter.write_table(source, "trades", "Trade data") == str(tmp_path / "trades")
    path, arrow = delta.write_deltalake.call_args.args
    assert path == str(tmp_path / "trades")
    assert arrow.column_names == ["amount"]
    pd.testing.assert_frame_equal(arrow.to_pandas(), source.reset_index(drop=True))


def test_mounted_operations_and_explicit_injection(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    directory = builder._node("Directory", "<Directory>scan</Directory><FileSpec>*.csv</FileSpec>", (50, 50))
    checked = builder.add_formula([("exists", "Bool", "1", "FileExists([FullPath])")])
    selected = builder.add_select([("FileName", "True"), ("exists", "True")], include_unknown=False)
    builder.connect(directory, checked)
    builder.connect(checked, selected)
    builder.connect(selected, builder.add_csv_output("files.csv"))
    _compile(builder, tmp_path, "platform_directory_package")
    monkeypatch.syspath_prepend(str(tmp_path))
    package = importlib.import_module("platform_directory_package")
    io = importlib.import_module("platform_directory_package.io_utils")
    adapters = importlib.import_module("platform_directory_package.adapters.local_fs")
    config = io.load_config(input_dir=tmp_path / "unused", output_dir=tmp_path / "local")
    root = tmp_path / "mount"
    (root / "incoming" / "scan").mkdir(parents=True)
    (root / "incoming" / "scan" / "one.csv").touch()
    for kind, root_key in (("fabric_onelake", "files_root"), ("databricks", "volume_root")):
        config["profile"] = {"adapter": kind, "options": {root_key: root, "input_subdir": "incoming", "output_subdir": kind}}
        package.run_pipeline(config)
        assert (root / kind / "files.csv").read_text(encoding="utf-8-sig").splitlines() == ["FileName,exists", "one.csv,True"]

    operation, = config["operations"]
    adapter = adapters.LocalFilesystemAdapter(
        None, lambda frame, key, label: io.write_output_table(frame, config, key),
        {operation: lambda: pd.DataFrame({"FileName": ["virtual.csv"], "FullPath": ["virtual.csv"]}),
         "file_exists": lambda filename: filename == "virtual.csv"},
    )
    package.run_pipeline(config, adapter=adapter)
    assert (tmp_path / "local" / "files.csv").read_text(encoding="utf-8-sig").splitlines() == ["FileName,exists", "virtual.csv,True"]


def test_fabric_abfss_listing_and_operation_delegation(generated, monkeypatch):
    root = "abfss://example@onelake.dfs.fabric.microsoft.com/lakehouse/Files"
    directory = f"{root}/incoming/scan"
    listing = Mock(return_value=[
        SimpleNamespace(name="one.csv", path=f"{directory}/one.csv", size=12, isDir=False),
        SimpleNamespace(name="skip.txt", path=f"{directory}/skip.txt", size=4, isDir=False),
    ])
    monkeypatch.setitem(sys.modules, "notebookutils", SimpleNamespace(fs=SimpleNamespace(ls=listing)))
    read_blob = Mock()
    fallback = Mock()
    adapter = generated.fabric.FabricOneLakeAdapter(
        config={"operations": {"directory": {"directory": "scan", "file_spec": "*.csv"}}},
        files_root=root, input_subdir="incoming", operations={"blob": read_blob, "directory": fallback},
    )
    assert adapter.list_files("directory")[["FileName", "Size"]].to_dict("records") == [{"FileName": "one.csv", "Size": 12}]
    listing.assert_called_once_with(directory)
    frame = pd.DataFrame()
    assert adapter.read_blob("blob", frame) is read_blob.return_value
    read_blob.assert_called_once_with(frame)
    monkeypatch.setitem(sys.modules, "notebookutils", None)
    assert adapter.list_files("directory") is fallback.return_value
