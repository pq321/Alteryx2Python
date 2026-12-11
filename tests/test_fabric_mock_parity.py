import hashlib
import json
from pathlib import Path
from shutil import copyfile
import sys
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest
from openpyxl import Workbook, load_workbook

from alteryx2python import fabric_mock
from alteryx2python.fabric_mock import compare_fabric_outputs, verify_fabric_deployment
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.platform_onboard import onboard_package
from alteryx2python.workflow_generator import WorkflowBuilder, escape


def _compile(tmp_path, builder):
    xml = builder.render() if isinstance(builder, WorkflowBuilder) else builder
    workflow = XmlWorkflowParser().parse_xml(xml, tmp_path / "workflow.yxmd")
    artifact = ModularPackageGenerator().generate(workflow)
    package = tmp_path / "package"
    artifact.write(package)
    return package, artifact.config_spec


def _write_config(package, *, yaml, toml):
    (package / "config.yaml").write_text(json.dumps(yaml), encoding="utf-8")
    (package / "config.toml").write_text(toml, encoding="utf-8")


def _workbook(path, year):
    workbook = Workbook()
    workbook.remove(workbook.active)
    for sheet in ("Colt Data", "EMEA Data", "Processed_Data", "ConSupRep_Data"):
        workbook.create_sheet(sheet).append(["Year", year])
    workbook.save(path)
    workbook.close()


def _blob_workbook_workflow(source_dir, *, early_read=False):
    builder = WorkflowBuilder()
    filename = r"Static\ConfirmSuppressionReport.xlsm"
    late = builder._node(
        "BlobInput", "<FileName/><ModifyMethod>Path</ModifyMethod>"
        "<ModifyFilename_Field>FilePath_Input</ModifyFilename_Field>", (400, 100),
    )
    data = builder.add_text_input(["year"], [[2026]])
    barrier = builder._node("BlockUntilDone", "", (100, 100))
    builder.connect(data, barrier)
    writer_anchor, reader_anchor = "Output", "Output2"
    early = None
    if early_read:
        early = builder._node(
            "BlobInput", f"<FileName>{filename}</FileName><ModifyMethod>None</ModifyMethod>", (200, 20),
        )
        early_sink = builder._node(
            "BlobOutput", "<FileName>early.xlsm</FileName><BlobField>Blob</BlobField>", (400, 20),
        )
        builder.connect(barrier, early, source_anchor="Output")
        builder.connect(early, early_sink)
        writer_anchor, reader_anchor = "Output2", "Output3"
    writers = {}
    for index, sheet in enumerate(("Colt Data", "EMEA Data", "Processed_Data", "ConSupRep_Data")):
        refresh = builder.add_formula([("year", "V_WString", "4", f"ToString([year] + {index})")])
        output = builder._node(
            "DbFileOutput", f'<File FileFormat="25">{filename}|||{sheet}</File>'
            "<FormatSpecificOptions><OutputOption>OverwriteSheet</OutputOption></FormatSpecificOptions>", (300, 100),
        )
        builder.connect(barrier, refresh, source_anchor=writer_anchor)
        builder.connect(refresh, output)
        writers[str(output)] = (sheet, str(2026 + index))
    source_path = builder.add_formula([
        ("FilePath_Input", "V_WString", "1024", r'[User.DevPath] + "Static\\ConfirmSuppressionReport.xlsm"'),
    ])
    dated_name = "ConfirmSuppressionReport_20261201.xlsm"
    publish_path = builder.add_formula([("FilePath_Output", "V_WString", "1024", f'"{dated_name}"')])
    published = builder._node(
        "BlobOutput", "<FileName/><ModifyMethod>Path</ModifyMethod>"
        "<ModifyFilename_Field>FilePath_Output</ModifyFilename_Field><BlobField>Blob</BlobField>", (600, 100),
    )
    builder.connect(barrier, source_path, source_anchor=reader_anchor)
    builder.connect(source_path, late)
    builder.connect(late, publish_path)
    builder.connect(publish_path, published)
    root = ET.fromstring(builder.render())
    constants = ET.SubElement(root.find("Properties"), "Constants")
    constant = ET.SubElement(constants, "Constant")
    ET.SubElement(constant, "Namespace").text = "User"
    ET.SubElement(constant, "Name").text = "DevPath"
    ET.SubElement(constant, "Value").text = source_dir.as_posix() + "/"
    return ET.tostring(root, encoding="unicode"), writers, str(late), str(early), dated_name


def test_four_sheet_blob_handoff_copies_fresh_workbook_in_cli_and_fabric(tmp_path, monkeypatch, capsys):
    input_dir = tmp_path / "inputs"
    static = input_dir / "Static"
    static.mkdir(parents=True)
    seed = static / "ConfirmSuppressionReport.xlsm"
    _workbook(seed, 2023)
    seed_bytes = seed.read_bytes()
    xml, writers, _, _, dated_name = _blob_workbook_workflow(tmp_path)
    package, spec = _compile(tmp_path, xml)
    case_config = tmp_path / "case_config.json"
    case_config.write_text(json.dumps({"outputs": {
        spec.output_key_by_node[node]: {"initial_workbook": str(seed)} for node in writers
    }}), encoding="utf-8")

    def check_each_run(standalone, fabric):
        assert (fabric.parent / "input" / seed.name).read_bytes() == seed_bytes
        for output in (standalone, fabric):
            refreshed = output / seed.name
            workbook = load_workbook(refreshed, read_only=True)
            try:
                assert set(workbook.sheetnames) == {sheet for sheet, _ in writers.values()}
                for sheet, year in writers.values():
                    assert workbook[sheet]["A2"].value == year
            finally:
                workbook.close()
            assert (output / dated_name).read_bytes() == refreshed.read_bytes()
            assert (output / dated_name).read_bytes() != seed_bytes
        return compare_fabric_outputs(standalone, fabric)

    monkeypatch.setattr(fabric_mock, "compare_fabric_outputs", check_each_run)
    result = verify_fabric_deployment(package, input_dir, case_config=case_config, as_of="2026-12-01T09:00:00")
    assert result["status"] == "match", result["differences"]

    mount = tmp_path / "Files"
    (mount / "input").mkdir(parents=True)
    copyfile(seed, mount / "input" / seed.name)
    bundle = tmp_path / "bundle"
    report = onboard_package(package, bundle, platform="fabric", package_name="four_sheet_handoff",
                             files_root=str(mount), input_subdir="input", output_subdir="output",
                             case_config=case_config)
    cells = json.loads((bundle / report["notebook"]).read_text(encoding="utf-8"))["cells"]
    assert [cell["id"] for cell in cells] == ["overview", "parameters", "load", "execute"]
    namespace = {}
    exec(cells[1]["source"], namespace)
    assert namespace["RETURN_FRAMES"] is True
    namespace.update(PACKAGE_SEARCH_DIR=str((bundle / report["wheel"]).parent),
                     AS_OF="2026-12-01T09:00:00")
    exits = []
    context = {"isForPipeline": False}
    monkeypatch.setitem(sys.modules, "notebookutils", SimpleNamespace(
        runtime=SimpleNamespace(context=context), notebook=SimpleNamespace(exit=exits.append),
    ))
    monkeypatch.setattr(sys, "path", list(sys.path))
    try:
        exec(cells[2]["source"], namespace)
        capsys.readouterr()
        exec(cells[3]["source"], namespace)
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        listing = captured.err.split("Written outputs (2 files)\n", 1)[1]
        assert listing.index(f"[final] {mount.as_posix()}/output/{dated_name}") < listing.index(
            f"[handoff] {mount.as_posix()}/output/{seed.name}"
        )
        assert "output_" not in listing
        assert exits == []
        assert {name: frame.shape for name, frame in namespace["frames"].items()} == {
            sheet: (1, 1) for sheet, _ in writers.values()
        }
        for sheet in namespace["frames"]:
            assert f"{sheet!r}: 1 rows x 1 cols written -> frames[{sheet!r}]" in listing

        context["isForPipeline"] = True
        exec(cells[3]["source"], namespace)
        captured = capsys.readouterr()
        assert json.loads(captured.out) == summary
        assert exits == [captured.out.strip()]
        assert namespace["frames"] == namespace["result"]["frames"] == {}
        assert "-> frames[" not in captured.err
    finally:
        for module in tuple(sys.modules):
            if module == report["import_name"] or module.startswith(report["import_name"] + "."):
                sys.modules.pop(module)


def test_native_blob_read_isolation_and_phase_one_two_replay(tmp_path):
    from alteryx2python.expressions.evaluator import evaluate_expression
    from alteryx2python.expressions.parser import parse_expression
    from alteryx2python.parity.migration import prepare_migration, resume_migration
    from alteryx2python.parity.runner import _blob_path_values, verify_manifest

    (tmp_path / "Static").mkdir()
    seed = tmp_path / "Static" / "ConfirmSuppressionReport.xlsm"
    _workbook(seed, 2023)
    seed_bytes = seed.read_bytes()
    xml, writers, late, early, dated_name = _blob_workbook_workflow(tmp_path, early_read=True)
    source = tmp_path / "workflow.yxmd"
    source.write_text(xml, encoding="utf-8")
    workflow = XmlWorkflowParser().parse(source)
    owner = next(iter(writers))
    assert xml.index(f'ToolID="{late}"') < xml.index(f'ToolID="{owner}"')
    assert _blob_path_values(workflow, late, "FilePath_Input", as_of=None) is None

    case = tmp_path / "case"
    prepare_migration(source, case)
    native = case / "native"
    manifest = verify_manifest(native)
    assert set(manifest["sink_files"][node] for node in writers) == {f"native-sink-{owner}.xlsm"}
    document = ET.parse(native / manifest["instrumented_file"])
    early_file = document.findtext(f".//Node[@ToolID='{early}']/Properties/Configuration/FileName")
    assert early_file and (native / manifest["sink_files"][owner]) != Path(early_file)
    assert Path(early_file).read_bytes() == seed_bytes
    formula = document.find(f".//FormulaField[@field='__capture_blob_path_{late}']")
    expression = parse_expression(formula.attrib["expression"])
    redirected = evaluate_expression(expression, {"FilePath_Input": str(seed).upper().replace("/", "\\")})
    assert redirected == (native / manifest["sink_files"][owner]).as_posix()
    unrelated = (tmp_path / "other" / seed.name).as_posix()
    assert evaluate_expression(expression, {"FilePath_Input": unrelated}) == unrelated

    result = resume_migration(case)
    assert result["phase_one_outcome"] == "success", result
    delivery = case / "delivery"
    config = json.loads((delivery / "case_config.json").read_text(encoding="utf-8"))
    for node in (early, late):
        alias = config["operations"][f"blob_input_{node}"]["path_aliases"][str(seed.resolve())]
        assert Path(alias).read_bytes() == seed_bytes
    captured = delivery / "phase-one-output"
    phase_one_workbook, = captured.glob(f"python-sink-*-{owner}.xlsm")
    early_sink = next(node.node_id for node in workflow.nodes if node.config.get("normalized", {}).get("file_name") == "early.xlsm")
    phase_one_early, = captured.glob(f"python-sink-*-{early_sink}.xlsm")
    phase_one_late, = captured.glob(f"blob-*/{dated_name}")
    assert phase_one_early.read_bytes() == seed_bytes
    assert phase_one_late.read_bytes() == phase_one_workbook.read_bytes() != seed_bytes
    output = delivery / "delivery-output"
    assert (output / "early.xlsm").read_bytes() == seed_bytes
    assert (output / dated_name).read_bytes() == (output / seed.name).read_bytes() != seed_bytes
    for refreshed in (phase_one_workbook, output / seed.name):
        workbook = load_workbook(refreshed, read_only=True)
        try:
            assert {sheet: workbook[sheet]["A2"].value for sheet, _ in writers.values()} == dict(writers.values())
        finally:
            workbook.close()
    assert seed.read_bytes() == seed_bytes


def test_seeded_workbook_handoff_matches_from_stale_output(tmp_path, monkeypatch):
    inputs, stale = tmp_path / "source", tmp_path / "stale"
    inputs.mkdir()
    stale.mkdir()
    _workbook(inputs / "seed.xlsx", 2026)
    _workbook(stale / "report.xlsx", 2023)
    builder = WorkflowBuilder()
    table = builder.add_text_input(["value"], [[17]])
    first = builder._node(
        "DbFileOutput", '<File FileFormat="25">report.xlsx|||Processed_Data</File>'
        "<FormatSpecificOptions><OutputOption>OverwriteSheet</OutputOption></FormatSpecificOptions>", (0, 0),
    )
    second = builder._node(
        "DbFileOutput", '<File FileFormat="25">report.xlsx|||ConSupRep_Data</File>'
        "<FormatSpecificOptions><OutputOption>OverwriteSheet</OutputOption></FormatSpecificOptions>", (0, 0),
    )
    reader = builder._node("DbFileInput", '<File FileFormat="25">report.xlsx|||Processed_Data$</File>', (0, 0))
    builder.connect(table, first)
    builder.connect(table, second)
    builder.connect(reader, builder.add_csv_output("handoff.csv"))
    package, spec = _compile(tmp_path, builder)
    assert spec.inputs[spec.input_key_by_node[str(reader)]]["generated_from_output"] == spec.output_key_by_node[str(first)]
    case_config = tmp_path / "case_config.json"
    case_config.write_text(json.dumps({"outputs": {
        spec.output_key_by_node[str(tool)]: {"initial_workbook": "source/seed.xlsx|||Colt Data$"}
        for tool in (first, second)
    }}), encoding="utf-8")
    bundle = tmp_path / "deployment"
    deployment = onboard_package(package, bundle, platform="fabric", case_config=case_config)
    assert deployment["required_inputs"][0]["source_paths"] == [str(inputs / "seed.xlsx") + "|||Colt Data$"]

    def check_seed(expected, actual):
        workbook = load_workbook(actual / "report.xlsx")
        try:
            assert workbook.sheetnames == ["Colt Data", "EMEA Data", "Processed_Data", "ConSupRep_Data"]
            assert workbook["EMEA Data"]["B1"].value == 2026
            assert workbook["Processed_Data"]["A2"].value == 17
            assert workbook["ConSupRep_Data"]["A2"].value == 17
        finally:
            workbook.close()
        assert (actual / "handoff.csv").read_text(encoding="utf-8-sig").splitlines() == ["value", "17"]
        return compare_fabric_outputs(expected, actual)

    monkeypatch.setattr(fabric_mock, "compare_fabric_outputs", check_seed)
    result = verify_fabric_deployment(bundle, inputs, stale_output_dir=stale, as_of="2026-12-01T09:00:00")
    assert result["status"] == "match", result["differences"]
    assert result["compared_outputs"] == ["handoff.csv", "report.xlsx"]

    changed = tmp_path / "changed"
    changed.mkdir()
    workbook = load_workbook(stale / "report.xlsx")
    workbook["EMEA Data"]["B1"] = 2026
    workbook.save(changed / "report.xlsx")
    workbook.close()
    difference, = compare_fabric_outputs(stale, changed)["differences"]
    assert (difference["output"], difference["sheet"], difference["cell"]) == ("report.xlsx", "EMEA Data", "B1")


def test_same_basename_directory_and_dynamic_input(tmp_path):
    source = tmp_path / "source"
    for year, name in ((2023, "data.csv"), (2026, "Data.CSV")):
        path = source / str(year) / name
        path.parent.mkdir(parents=True)
        path.write_text(f"Year\n{year}\n", encoding="utf-8")
    builder = WorkflowBuilder()
    for year in (2023, 2026):
        reader = builder._node("DbFileInput", f'<File FileFormat="0">{year}/data.csv</File>', (0, 0))
        builder.connect(reader, builder.add_csv_output(f"report_{year}.csv"))
    wildcard = builder._node("DbFileInput", '<File FileFormat="0">2026/*.csv</File>', (0, 0))
    builder.connect(wildcard, builder.add_csv_output("wildcard_report.csv"))
    directory = builder._node("Directory", "<Directory>2026</Directory><FileSpec>*.csv</FileSpec>", (0, 0))
    dynamic = builder._node(
        "DynamicInput", "<Mode>ReadList</Mode><ReadList_Field>FullPath</ReadList_Field><ReadList_Type>Path</ReadList_Type>"
        '<InputConfiguration><Configuration><File FileFormat="0">2026/data.csv</File>'
        "</Configuration></InputConfiguration>", (0, 0),
    )
    builder.connect(directory, dynamic)
    builder.connect(dynamic, builder.add_csv_output("directory_report.csv"))
    package, _ = _compile(tmp_path, builder)
    result = verify_fabric_deployment(package, source, as_of="2026-12-01T09:00:00")
    assert result["status"] == "match", result["differences"]
    assert result["compared_outputs"] == ["directory_report.csv", "report_2023.csv", "report_2026.csv",
                                          "wildcard_report.csv"]
    assert result["source_input_sha256"] == {
        path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in source.glob("*/*")
    }


def test_notebook_build_parameter_and_clock_guards(tmp_path, monkeypatch, capsys):
    package = tmp_path / "minimal"
    package.mkdir()
    (package / "pipeline.py").write_text("def transform(*args): pass\n", encoding="utf-8")
    (package / "runner.py").write_text("def run_pipeline(config): return {}\n", encoding="utf-8")
    (package / "cli.py").write_text(
        'def validate_parameters(values, *, defaults):\n    return {**values, "amount": int(values["amount"])}\n',
        encoding="utf-8",
    )
    _write_config(package, yaml={"parameters": {"amount": 1, "as_of": "app", "as_of_2": ""}},
                  toml='[parameters]\namount = 2\nas_of = "app"\nas_of_2 = ""\n')
    with pytest.raises(ValueError, match=r"config.toml and config.yaml disagree in: parameters"):
        onboard_package(package, tmp_path / "invalid", platform="fabric")
    _write_config(package, yaml={"parameters": {"amount": 1, "as_of": "app", "as_of_2": "", "upload": ""}},
                  toml='[parameters]\namount = 1\nas_of = "app"\nas_of_2 = ""\nupload = ""\n')
    (package / "manifest.json").write_text(
        '{"clock_parameter":"as_of_2","file_parameters":["upload"]}', encoding="utf-8",
    )
    case_config = tmp_path / "case.json"
    case_config.write_text('{"parameters":{"amount":"3","upload":"C:/replay/only.csv"}}', encoding="utf-8")
    bundle = tmp_path / "bundle"
    report = onboard_package(package, bundle, platform="fabric", case_config=case_config)
    assert report["parameters"] == {"amount": "3", "as_of": "app", "as_of_2": "", "upload": ""}
    notebook = json.loads((bundle / report["notebook"]).read_text(encoding="utf-8"))
    replacement_root = tmp_path / "replacement"
    replacement = onboard_package(package, replacement_root, platform="fabric", input_subdir="new",
                                  case_config=case_config)
    wheel = replacement_root / replacement["wheel"]
    assert wheel.name != Path(report["wheel"]).name
    config_path = tmp_path / "config.yaml"
    config = json.loads((bundle / report["config"]).read_text(encoding="utf-8"))
    config_path.write_text(json.dumps({**config, "build_digest": "custom-config-build"}), encoding="utf-8")
    namespace = {}
    exec(notebook["cells"][1]["source"], namespace)
    monkeypatch.setattr(sys, "path", list(sys.path))
    name = report["import_name"]
    namespace.update(PACKAGE_SEARCH_DIR=str(wheel.parent), CONFIG_PATH=str(config_path), FILES_ROOT=str(tmp_path),
                     RUN_PARAMS_JSON='{"amount":"7"}', AS_OF="2026-12-01T09:00:00")
    try:
        with pytest.warns(UserWarning) as reported:
            exec(notebook["cells"][2]["source"], namespace)
        messages = [str(warning.message) for warning in reported]
        assert any(f"Using replacement wheel {wheel.name}" in message for message in messages)
        assert any(f"Loaded {name} build '{replacement['build_digest']}'" in message for message in messages)
        assert any("Config build 'custom-config-build'" in message for message in messages)
        exec(notebook["cells"][3]["source"], namespace)
        summary = json.loads(capsys.readouterr().out)
        assert summary["build_digest"] == replacement["build_digest"]
        assert summary["expected_build_digest"] == report["build_digest"]
        assert summary["config"]["build_digest"] == "custom-config-build"
        assert namespace["config"]["parameters"] == {
            "amount": 7, "as_of": "app", "as_of_2": namespace["AS_OF"], "upload": "",
        }
        assert namespace["runtime"]["as_of"] == namespace["AS_OF"]
        namespace.update(RUN_PARAMS_JSON='{"extra": 1}', CONFIG_PATH="")
        with pytest.warns(UserWarning) as reported, pytest.raises(ValueError, match="Unknown RUN_PARAMS_JSON.*extra"):
            exec(notebook["cells"][2]["source"], namespace)
        assert any(replacement["build_digest"] in str(w.message) and "Restart the kernel" in str(w.message)
                   for w in reported)
    finally:
        for module in tuple(sys.modules):
            if module == name or module.startswith(name + "."):
                sys.modules.pop(module)
    (bundle / "deployment.json").write_text(json.dumps({**report, "wheel": str(wheel)}), encoding="utf-8")
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    with pytest.raises(RuntimeError, match="Fabric deployment build mismatch"):
        verify_fabric_deployment(bundle, inputs)
