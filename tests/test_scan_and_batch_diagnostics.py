from io import BytesIO
import json
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile

from alteryx2python.batch_convert import batch_convert
from alteryx2python.cli import main
from alteryx2python.generator.package_compiler import ModularPackageGenerator, PackageArtifact
from alteryx2python.portfolio import MAX_XML_BYTES, scan_portfolio
from alteryx2python.workflow_generator import WorkflowBuilder


def _workflow(extra=None):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["ID"], [["1"]])
    if extra:
        source = extra(builder, source)
    builder.connect(source, builder.add_csv_output("output.csv"))
    return builder.render()


def _macro(builder, reference):
    node = builder.next_tool_id
    builder.next_tool_id += 1
    builder.nodes_xml.append(
        f'<Node ToolID="{node}"><GuiSettings Plugin=""><Position x="0" y="0"/></GuiSettings>'
        f'<Properties><Configuration/></Properties><EngineSettings Macro="{reference}"/></Node>'
    )
    return str(node)


def _zip(path, entries):
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)


def _assert_location(blocker, file):
    assert re.fullmatch(rf"alteryx2python/{re.escape(file)}:[1-9]\d*", blocker["location"])


def test_compile_failure_keeps_static_blockers_and_ranks_reports(tmp_path):
    sources = tmp_path / "inputs"
    sources.mkdir()

    def add_blockers(builder, source):
        _macro(builder, "Missing.yxmc")
        _macro(builder, "Present.yxmc")
        formula = builder.add_formula([("Result", "Int32", "4", "UnknownFunction([ID])")])
        builder.connect(source, formula)
        builder._node(
            "JupyterCode", "<productionModeScript>Alteryx.unsupportedApi()</productionModeScript>", (0, 0),
        )
        return formula

    def add_nested_missing(builder, source):
        _macro(builder, "Support/NestedMissing.yxmc")
        return source

    (sources / "Present.yxmc").write_text(_workflow(add_nested_missing), encoding="utf-8")
    for name in ("Alpha.yxmd", "Beta.yxmd"):
        (sources / name).write_text(_workflow(add_blockers), encoding="utf-8")

    scan = tmp_path / "scan"
    assert main(["scan-portfolio", str(sources), "--output-dir", str(scan)]) == 0
    rows = json.loads((scan / "local-details.json").read_bytes())["rows"]
    report = batch_convert([sources], tmp_path / "batch", jobs=2)
    for entries in (rows, report["workflows"]):
        assert len(entries) == 2
        for entry in entries:
            primary = entry["blockers"][0]
            assert (primary["stage"], primary["category"], primary["error_type"], primary["node_id"]) == (
                "macro_resolve", "missing_macro", "UnsupportedLowering", "2",
            )
            assert primary["tool_type"].startswith("Macro_")
            assert primary["macro_chain"] == ["Missing.yxmc"]
            _assert_location(primary, "generator/ir_optimizer.py")
            assert entry["missing_macros"] == ["Missing.yxmc", "Support/NestedMissing.yxmc"]
            nested = next(item for item in entry["blockers"] if item.get("reference") == "Support/NestedMissing.yxmc")
            assert nested["macro_chain"] == ["Present.yxmc", "Support/NestedMissing.yxmc"]
            formula = next(item for item in entry["blockers"] if item["category"] == "expression_or_formula")
            assert (formula["node_id"], formula["tool_type"]) == ("4", "Formula")
            assert formula["code"] == "unregistered_expression_functions"
            assert "UNKNOWNFUNCTION" in formula["detail"]
            python = next(item for item in entry["blockers"] if item["category"] == "python_tool")
            assert (python["node_id"], python["tool_type"], python["stage"]) == ("5", "JupyterCode", "lower")
            assert "Alteryx.unsupportedApi" in python["detail"]
            _assert_location(python, "generator/python_tool.py")

    assert report["workflows"][0]["error"]["type"] == "UnsupportedLowering"
    assert any(item["code"] == "unresolved_macro" and item["node_id"] == "2" for item in rows[0]["findings"])
    summary = json.loads((scan / "summary.json").read_bytes())
    assert summary["missing_macros"] == {"Missing.yxmc": 2, "Support/NestedMissing.yxmc": 2}
    for payload in (summary, json.loads((tmp_path / "batch/batch-report.json").read_bytes())):
        top = payload["blocker_summary"]["categories"][0]
        assert top == {"category": "missing_macro", "workflow_count": 2, "primary_workflow_count": 2,
                       "occurrences": 4, "examples": ["Alpha.yxmd", "Beta.yxmd"]}
    scan_md = (scan / "blocker-summary.md").read_text(encoding="utf-8")
    batch_md = (tmp_path / "batch/batch-report.md").read_text(encoding="utf-8")
    assert "Support/NestedMissing.yxmc | 2" in scan_md
    assert batch_md.index("Blocker Summary (Pareto by Category & Stage)") < batch_md.index("| Workflow | Status")
    assert re.search(r"Alpha\.yxmd .*macro_resolve \| missing_macro \| alteryx2python/.+:\d+ \| 3 \|", batch_md)


def test_compiler_checkpoints_and_internal_errors(tmp_path, monkeypatch):
    def odbc_input(builder, source):
        return builder._node("DbFileInput", '<File FileFormat="23">odbc:DSN=CorpDB</File>', (0, 0))

    source = tmp_path / "OdbcSource.yxmd"
    source.write_text(_workflow(odbc_input), encoding="utf-8")
    report = batch_convert([source], tmp_path / "batch")
    error = report["workflows"][0]["error"]
    assert (error["stage"], error["category"], error["node_id"], error["tool_type"]) == (
        "config_extract", "io_format_or_connector", "2", "DbFileInput",
    )
    _assert_location(error, "generator/config_extractor.py")

    def broken_generate(self, *args, **kwargs):
        raise AttributeError("broken compiler")

    monkeypatch.setattr(ModularPackageGenerator, "generate", broken_generate)
    rows, _ = scan_portfolio([source], jobs=1)
    assert rows[0]["kind"] == "workflow"
    primary = rows[0]["blockers"][0]
    assert (primary["stage"], primary["category"], primary["error_type"]) == (
        "lower", "internal_compiler_error", "AttributeError",
    )
    _assert_location(primary, "workflow_audit.py")
    assert any(item["code"] == "database_connection_binding" for item in rows[0]["findings"])


def test_parse_and_validate_have_distinct_stages(tmp_path):
    invalid = tmp_path / "bad.yxmd"
    invalid.write_text("<AlteryxDocument", encoding="utf-8")
    empty = tmp_path / "empty.yxmd"
    empty.write_text(WorkflowBuilder().render(), encoding="utf-8")
    rows, _ = scan_portfolio([invalid, empty], jobs=2)
    assert [(item["blockers"][0]["stage"], item["blockers"][0]["category"]) for item in rows] == [
        ("parse", "source_workflow_issue"), ("validate_ir", "source_workflow_issue"),
    ]
    _assert_location(rows[0]["blockers"][0], "parser/xml_parser.py")
    _assert_location(rows[1]["blockers"][0], "portfolio.py")


def test_nested_data_archive_is_skipped_in_scan_and_batch(tmp_path):
    data = BytesIO()
    _zip(data, {"inputs.csv": "ID\n1", "template.xlsx": b"business data"})
    archive = tmp_path / "Office.yxzp"
    _zip(archive, {"Project.yxmd": _workflow(), "assets/DB_UBS_Exception_reports.zip": data.getvalue()})
    rows, summary = scan_portfolio([archive], jobs=2)
    assert summary["workflow_count"] == 1
    assert summary["scan_errors"] == 0
    assert summary["skipped_asset_count"] == 1
    skipped = next(item for item in rows if item["kind"] == "skipped_asset")
    assert skipped["members"] == ["assets/DB_UBS_Exception_reports.zip"]
    report = batch_convert([archive], tmp_path / "batch", jobs=2)
    assert report["summary"]["total"] == report["summary"]["converted"] == 1
    assert report["summary"]["blocked"] == 0
    assert report["skipped_assets"][0]["members"] == skipped["members"]

    top_level = tmp_path / "BusinessData.zip"
    top_level.write_bytes(data.getvalue())
    rows, summary = scan_portfolio([top_level], jobs=1)
    assert summary["scan_errors"] == 1
    assert rows[0]["findings"][0]["code"] == "archive_no_workflow"


def test_size_diagnostics_include_member_observed_bytes_and_limit(tmp_path):
    size = MAX_XML_BYTES + 9
    standalone = tmp_path / "large.yxwz"
    with standalone.open("wb") as stream:
        stream.truncate(size)
    archive = tmp_path / "packed.yxzp"
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as packed:
        packed.write(standalone, "apps/large.yxwz")

    rows, _ = scan_portfolio([archive, standalone], jobs=2)
    report = batch_convert([archive, standalone], tmp_path / "batch", jobs=2)
    for entries in (rows, report["workflows"]):
        for entry in entries:
            oversized = entry["blockers"][0]
            archive_member = entry["source"].endswith(".yxzp")
            label = "Archive member 'apps/large.yxwz'" if archive_member else "Workflow definition 'large.yxwz'"
            assert oversized["message"] == (
                f"{label} is {size:,} bytes, exceeding the {MAX_XML_BYTES:,}-byte ({MAX_XML_BYTES // 1024**2} MiB) workflow definition limit"
            )
            assert oversized["stage"] == ("archive_extract" if archive_member else "parse")
            assert oversized["category"] == "archive_limit_or_asset"
            _assert_location(oversized, "portfolio.py")


def test_batch_writes_parent_package_before_nested_package(tmp_path, monkeypatch):
    sources = tmp_path / "inputs"
    (sources / "Desk").mkdir(parents=True)
    (sources / "Desk.yxmd").write_text(_workflow(), encoding="utf-8")
    (sources / "Desk/Detail.yxmd").write_text(_workflow(), encoding="utf-8")
    writes = []
    write = PackageArtifact.write

    def ordered_write(self, destination):
        written = write(self, destination)
        writes.append(Path(destination).name)
        return written

    monkeypatch.setattr(PackageArtifact, "write", ordered_write)
    report = batch_convert([sources], tmp_path / "batch", jobs=2)
    assert report["summary"]["converted"] == 2
    packages = tmp_path / "batch/packages"
    assert writes == ["Desk", "Detail"]
    assert (packages / "Desk/cli.py").is_file()
    assert (packages / "Desk/Detail/cli.py").is_file()

def test_scan_lists_missing_macro_only_at_its_own_call_site(tmp_path, monkeypatch):
    from alteryx2python.generator.source_linker import UnsupportedLowering

    def add_tools(builder, source):
        _macro(builder, "Required.yxmc")
        node = builder.next_tool_id
        builder.next_tool_id += 1
        builder.nodes_xml.append(
            f'<Node ToolID="{node}"><GuiSettings Plugin="Synthetic.NoImplementation"/>'
            '<Properties><Configuration/></Properties></Node>'
        )
        return source

    saved = tmp_path / "macro.yxmd"
    saved.write_text(_workflow(add_tools), encoding="utf-8")

    def generic_compiler_error(*args, **kwargs):
        error = UnsupportedLowering("Unsupported tool: Macro_Required")
        error.issues = [{"node_id": "2", "tool_type": "Macro_Required"}]
        raise error

    monkeypatch.setattr(ModularPackageGenerator, "generate", generic_compiler_error)
    results = tmp_path / "reports"
    assert main(["scan-portfolio", str(saved), "--output-dir", str(results)]) == 0
    row, = json.loads((results / "local-details.json").read_bytes())["rows"]
    for key in ("findings", "blockers"):
        assert {(item["node_id"], item["category"]) for item in row[key]} == {
            ("2", "missing_macro"), ("3", "unsupported_tool"),
        }
    assert row["missing_macros"] == ["Required.yxmc"]
    details = (results / "blocker-details.md").read_text(encoding="utf-8")
    assert "Unsupported tool: Macro_Required" not in details
    assert "Missing macro" in details or "Unresolved macro: Required.yxmc" in details
