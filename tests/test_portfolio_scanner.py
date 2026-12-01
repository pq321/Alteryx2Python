"""Portfolio fixtures use workflow metadata and never require Designer."""
import csv
import json
import os
import stat
import struct
import subprocess
import sys
import zipfile
import zlib
from pathlib import Path

import pytest

from alteryx2python._portfolio_assets import filesystem_path
from alteryx2python._portfolio_reports import write_reports
from alteryx2python.portfolio_scanner import scan_portfolio

BASE = "AlteryxBasePluginsGui."


def node(number, tool, config="", *, plugin=None, macro=None, children=""):
    plugin = plugin if plugin is not None else f"{BASE}{tool}.{tool}"
    engine = f'<EngineSettings Macro="{macro}"/>' if macro else ""
    nested = f"<ChildNodes>{children}</ChildNodes>" if children else ""
    return (
        f'<Node ToolID="{number}"><GuiSettings Plugin="{plugin}"/>'
        f"<Properties><Configuration>{config}</Configuration></Properties>{engine}{nested}</Node>"
    )


def document(*nodes, properties="", name="PrivateWorkflowName"):
    return (
        f'<AlteryxDocument name="{name}"><Nodes>{"".join(nodes)}</Nodes>'
        f"<Connections/><Properties>{properties}</Properties></AlteryxDocument>"
    ).encode()


def formula(expression, number=1):
    return node(number, "Formula", f'<FormulaFields><FormulaField field="SecretColumn" expression="{expression}"/></FormulaFields>')


def save(directory, name, data):
    result = directory / name
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_bytes(data)
    return result


def archive(directory, name, entries):
    path = directory / name
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for member, data in entries:
            bundle.writestr(member, data)
    return path


def reports(portfolio, output):
    write_reports(portfolio, output)
    local, shared = [json.loads((output / (name + ".json")).read_text(encoding="utf-8"))
                     for name in ("portfolio-scan", "portfolio-aggregate-summary")]
    return local, shared


def by_file(data):
    return {row["path"].split("::")[-1].replace("\\", "/").rsplit("/", 1)[-1]: row
            for row in data["workflows"]}


def test_raw_assets_and_static_dimensions(tmp_path):
    root = tmp_path / "inputs"
    save(root, "script.yxmd", document(
        node(1, "DbFileInput", "<File FileFormat='0'>relative/*.csv</File>"
             "<FormatSpecificOptions><HeaderRow>True</HeaderRow></FormatSpecificOptions>"),
        node(2, "DbFileOutput", "<File FileFormat='19'>out.yxdb</File>"),
        node(3, "DynamicInput", "<InputConfiguration><Configuration><File FileFormat='25'>monthly.xlsx|||Sheet</File>"
             "<FormatSpecificOptions><FirstRowData>True</FirstRowData></FormatSpecificOptions>"
             "</Configuration></InputConfiguration>"),
        node(4, "BlobInput", "<FileName>images/img?.bin</FileName>"),
        node(5, "DbFileInput", "<File FileFormat='97'>odbc:DSN=internal;Driver=Snowflake</File>"
             "<DCMConnectionId>private-id</DCMConnectionId>"),
        node(6, "ControlContainer",
             children=formula("Uppercase([SecretColumn]) + Uppercase([SecretColumn])", 7)),
        properties='<RunWithE2 value="True"/>',
    ))
    save(root, "app.yxwz", document(
        node(1, "", plugin="", macro="Cleanse.yxmc"),
        node(2, "", plugin="", macro="Imputation.yxmc"),
        node(3, "RunCommand", "<Command>never-run.cmd</Command>"),
        properties=(
            "<RuntimeProperties><Questions/><Actions/></RuntimeProperties>"
            "<Events><Event><When>AfterRun</When><Command>never-run.cmd</Command></Event></Events>"
        ),
    ))
    save(root, "definition.yxmc", document(formula("IsNull([SecretColumn])")))
    local, shared = reports(scan_portfolio([root]), tmp_path / "results")
    assert shared["assets"]["by_type"] == {".yxmd": 1, ".yxwz": 1, ".yxmc": 1, ".yxzp": 0, ".zip": 0}
    assert shared["assets"]["engines"] == {"Classic": {"count": 1, "percent": 50.0},
                                            "AMP": {"count": 1, "percent": 50.0}}
    assert shared["assets"]["features"] == {
        "Actions": 1, "AnalyticApp": 1, "ControlContainer": 1, "Events": 1, "Questions": 1,
    }
    rows = by_file(local)
    assert rows["script.yxmd"]["nodes"] == 7
    assert rows["script.yxmd"]["io"][0]["wildcard"]
    assert rows["script.yxmd"]["io"][0]["option_keys"] == ["HeaderRow"]
    assert rows["script.yxmd"]["io"][2]["file_format"] == "25"
    assert {row["connection"] for row in shared["external_connections"]} == {"DCM", "ODBC", "Snowflake"}
    assert any(row["effect"] == "after_run_event" for row in shared["side_effects"])
    assert {row["macro"] for row in shared["system_macros"]} == {"DataCleansing", "Imputation"}
    assert {row["function"]: row["occurrences"] for row in shared["functions"]} == {
        "UPPERCASE": 2, "ISNULL": 1,
    }
    assert rows["app.yxwz"]["wave"] == 3
    assert next(row for row in local["tools"] if row["tool_type"] == "Formula")["native"]
    assert next(row for row in local["tools"] if row["tool_type"] == "ControlContainer")["native"]
    assert {"category": "format", "item": "19", "complex": False} in rows["script.yxmd"]["blockers"]


def test_package_only_opens_xml_and_propagates_nested_macro_gaps(tmp_path, monkeypatch):
    source = tmp_path / "inputs"
    source.mkdir()
    path = archive(source, "sales.yxzp", [
        ("sales.yxmd", document(node(1, "", plugin="", macro=r"_externals\PrivateLabor.yxmc"))),
        ("_externals/PrivateLabor.yxmc", document(node(1, "", plugin="", macro="nested/Helper.yxmc"))),
        ("_externals/nested/Helper.yxmc", document(formula("PrivateCalc([SecretColumn])"))),
        ("_externals/private-input.xlsx", b"must never open"),
        ("_externals/private-input.csv", b"must never open"),
        ("_externals/private-input.yxdb", b"must never open"),
    ])
    real_open = zipfile.ZipFile.open
    opened = []

    def watch_open(self, name, *args, **kwargs):
        opened.append(name.filename)
        return real_open(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", watch_open)
    retained = tmp_path / "retained"
    local, shared = reports(scan_portfolio([path], keep_extracted=retained), tmp_path / "out")
    assert opened == ["sales.yxmd", "_externals/PrivateLabor.yxmc", "_externals/nested/Helper.yxmc"]
    assert {file.name for file in retained.rglob("*") if file.is_file()} == {
        "sales.yxmd", "PrivateLabor.yxmc", "Helper.yxmc",
    }
    predictor = shared["unlock"]["ranking"][0]
    assert predictor["category"] == "function" and predictor["newly_green"] == 1
    assert shared["functions"][0]["workflow_hits"] == 1
    assert shared["waves"] == {"1": 0, "2": 1, "3": 0}
    assert by_file(local)["PrivateLabor.yxmc"]["macro_calls"][0]["location"] == "packaged_externals"
    assert all(row["workflow_hits"] == 1 for row in local["custom_macros"])


def test_default_extraction_is_cleaned_and_scan_errors_are_individual(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    root = tmp_path / "assets"
    malformed = save(root, "broken.yxzp", b"no central directory")
    save(root, "broken.yxmd", b"<bad")
    zip_path = archive(root, "tricky.zip", [
        ("../escape.yxmc", document()),
        (r"C:\escape.yxmd", document()),
        ("NUL.yxmd", document()),
        ("bad.yxmc", b"bad XML"),
        ("good.yxmd", document(name="干净的工作流")),
    ])
    assert malformed.is_file() and zip_path.is_file()
    progress = []
    portfolio = scan_portfolio([root, root / "missing"], workers=3,
                               progress=lambda done, total: progress.append((done, total)))
    assert not list(tmp_path.glob("portfolio-*"))
    local, shared = reports(portfolio, tmp_path / "out")
    assert progress == [(0, 3), (1, 3), (2, 3), (3, 3)]
    assert shared["assets"]["scan_errors"] == 7
    assert [row["name"] for row in local["workflows"] if row["status"] == "scanned"] == ["干净的工作流"]
    assert all(row["wave"] == 3 for row in local["workflows"] if row["status"] == "scan_error")
    assert not (tmp_path / "escape.yxmc").exists()


def test_encrypted_and_symlink_members_do_not_hide_healthy_members(tmp_path):
    symlink = zipfile.ZipInfo("link.yxmc")
    symlink.create_system = 3
    symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
    mismatch = zipfile.ZipInfo("_externals/pretend.yxmc")
    original_name = mismatch.filename.encode("cp437")
    unicode_path = b"\x01" + struct.pack("<I", zlib.crc32(original_name)) + b"_externals/business.csv"
    mismatch.extra = struct.pack("<HH", 0x7075, len(unicode_path)) + unicode_path
    path = archive(tmp_path, "mixed.yxzp", [
        ("locked.yxmd", document()), ("good.yxmd", document()), (symlink, b"../target"),
        (mismatch, b"excluded business data"),
    ])
    data = bytearray(path.read_bytes())
    # Mark the first local and central records as encrypted. Their payload must not be read.
    for magic, offset in [(b"PK\x03\x04", 6), (b"PK\x01\x02", 8)]:
        flags = data.index(magic) + offset
        struct.pack_into("<H", data, flags, struct.unpack_from("<H", data, flags)[0] | 1)
    path.write_bytes(data)
    result = scan_portfolio([path])
    assert {record.asset.member: record.error for record in result.observations} == {
        "_externals/business.csv": "ZIP member extension disagrees with its Unicode name",
        "good.yxmd": "", "link.yxmc": "ZIP workflow member is a symlink",
        "locked.yxmd": "Encrypted ZIP workflow member",
    }


def test_deduplicates_same_stem_raw_and_unpacked_tree_and_retains_changed_content(tmp_path):
    workflow = document(node(1, "", plugin="", macro="_externals/Local.yxmc"))
    macro = document(formula("Length([SecretColumn])"))
    save(tmp_path, "demo.YXMD", workflow)
    save(tmp_path, "demo/demo.yxmd", workflow)
    save(tmp_path, "demo/_externals/Local.yxmc", macro)
    pkg = archive(tmp_path, "Demo.yxzp", [("demo.yxmd", workflow), ("_externals/Local.yxmc", macro)])
    save(tmp_path, "demo/demo.yxwz", document(formula("Private([SecretColumn])")))
    local, shared = reports(scan_portfolio([tmp_path, pkg, tmp_path / "demo"]), tmp_path / "out")
    assert shared["assets"]["by_type"] == {".yxmd": 1, ".yxwz": 1, ".yxmc": 1, ".yxzp": 1, ".zip": 0}
    assert shared["assets"]["duplicates"] == 3
    assert {(row["source"], bool(row["duplicate_of"])) for row in local["workflows"]} == {
        ("raw", True), ("raw", False), ("yxzp", False),
    }
    assert len([row for row in local["workflows"] if row["duplicate_of"]]) == 3
    assert next(row for row in shared["functions"] if row["function"] == "LENGTH")["occurrences"] == 1


def test_wave_unlock_combines_blockers_and_counts_shared_macro_once(tmp_path):
    for filename in ("a.yxmd", "b.yxmd"):
        save(tmp_path, filename, document(node(1, "", plugin="", macro="Unshipped.yxmc")))
    save(tmp_path, "both.yxmd", document(
        node(1, "", plugin="", macro="Unshipped.yxmc"), formula("Soundex([SecretColumn])", 2)))
    save(tmp_path, "green.yxmd", document(formula("Lowercase([SecretColumn])")))
    save(tmp_path, "syntax.yxmd", document(formula("Soundex([SecretColumn]) + (")))
    save(tmp_path, "script.yxmd", document(node(1, "Download", plugin="AlteryxConnectorGui.Download.Download")))
    local, shared = reports(scan_portfolio([tmp_path]), tmp_path / "out")
    assert shared["waves"] == {"1": 1, "2": 3, "3": 2}
    assert local["unlock"]["ranking"] == [
        {"category": "macro", "item": "unshipped.yxmc", "workflow_hits": 3, "newly_green": 2},
        {"category": "function", "item": "SOUNDEX", "workflow_hits": 2, "newly_green": 0},
    ]
    assert [step["cumulative_green"] for step in shared["unlock"]["curve"]] == [3, 4]
    assert shared["unlock"]["curve"][0]["item"] == "Private macro #1"
    assert shared["expression_issues"][0]["workflow_hits"] == 1


def test_expression_inventory_for_each_supported_tool(tmp_path):
    path = save(tmp_path, "all.yxmd", document(
        formula("Length([SecretColumn])"),
        node(2, "Filter", "<Mode>Custom</Mode><Expression>IsNull([SecretColumn])</Expression>"),
        node(3, "MultiRowFormula", "<Expression>Uppercase([Row-1:SecretColumn])</Expression>"),
        node(4, "MultiFieldFormula", "<Expression>Lowercase([_CurrentField_])</Expression>"),
        node(5, "GenerateRows", "<Expression_Init>ToNumber(0)</Expression_Init>"
             "<Expression_Cond>Contains([SecretColumn], 'text')</Expression_Cond>"
             "<Expression_Loop>Round([SecretColumn], 1)</Expression_Loop>"),
    ))
    local, shared = reports(scan_portfolio([path]), tmp_path / "out")
    assert len(local["workflows"][0]["expressions"]) == 7
    assert {row["function"] for row in shared["functions"]} == {
        "LENGTH", "ISNULL", "UPPERCASE", "LOWERCASE", "TONUMBER", "CONTAINS", "ROUND",
    }


def test_custom_macro_cycles_and_conflicting_package_names_are_blocking(tmp_path):
    save(tmp_path, "loop.yxmd", document(node(1, "", plugin="", macro="a.yxmc")))
    save(tmp_path, "a.yxmc", document(node(1, "", plugin="", macro="b.yxmc")))
    save(tmp_path, "b.yxmc", document(node(1, "", plugin="", macro="a.yxmc")))
    archive(tmp_path, "conflict.yxzp", [
        ("conflict.yxmd", document(node(1, "", plugin="", macro="same.yxmc"))),
        ("_externals/a/same.yxmc", document()),
        ("_externals/b/same.yxmc", document()),
    ])
    local, _ = reports(scan_portfolio([tmp_path]), tmp_path / "out")
    rows = by_file(local)
    assert rows["loop.yxmd"]["wave"] == rows["conflict.yxmd"]["wave"] == 3
    assert rows["loop.yxmd"]["blockers"] == [{"category": "macro_structure", "item": "cycle", "complex": True}]
    assert rows["conflict.yxmd"]["macro_calls"][0]["location"] == "ambiguous_packaged"


def test_legacy_zip_encoding_and_long_windows_paths(tmp_path):
    path = archive(tmp_path, "legacy.yxzp", [("AA.yxmc", document())])
    raw = path.read_bytes().replace(b"AA.yxmc", bytes.fromhex("b2e2") + b".yxmc")
    path.write_bytes(raw)
    long_relative = "/".join(["folder" * 13] * 4)
    long_path = tmp_path / "long.zip"
    with zipfile.ZipFile(long_path, "w") as bundle:
        bundle.writestr(f"{long_relative}/测试.yxmd", document())
    raw_dir = filesystem_path(tmp_path / long_relative)
    raw_dir.mkdir(parents=True)
    (raw_dir / "raw.yxwz").write_bytes(document())
    retained = tmp_path / "extract"
    result = scan_portfolio([tmp_path], zip_encoding="gb18030", keep_extracted=retained)
    assert {row.asset.member.rsplit("/", 1)[-1] if row.asset.member else row.asset.path.name
            for row in result.unique} == {"测.yxmc", "测试.yxmd", "raw.yxwz"}
    assert all(not row.error for row in result.unique)


def test_external_report_whitelists_labels_and_cli_writes_five_files(tmp_path):
    root = tmp_path / "PrivateDirectoryName"
    source = save(root, "PrivateWorkflowFile.yxmd", document(
        formula("PrivateFn(Length([SecretColumn]), 'SecretExpressionValue')"),
        node(2, "", plugin="", macro=r"C:\SecretFolder\SecretMacroFile.yxmc"),
        node(3, "DbFileInput", "<File FileFormat='VeryPrivateFormat'>C:\\Hidden\\PrivateDataInput.csv</File>"
             "<FormatSpecificOptions><SecretOption>PrivateValue</SecretOption></FormatSpecificOptions>"),
        node(4, "", plugin="Acme.ConfidentialPlugin"),
    ))
    output = tmp_path / "reports"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    cli = subprocess.run([sys.executable, "-m", "alteryx2python", "scan-portfolio",
                          str(source), str(root / "PrivateMissingFile.yxmd"),
                          "--output", str(output), "--workers", "2", "--top", "2"],
                         capture_output=True, text=True, env=env, check=True)
    assert json.loads(cli.stdout)["status"] == "completed_with_errors"
    assert "inputs processed" in cli.stderr
    assert {file.name for file in output.iterdir()} == {
        "portfolio-scan.json", "portfolio-scan.md", "workflows.csv",
        "portfolio-aggregate-summary.json", "portfolio-aggregate-summary.md",
    }
    secrets = ("PrivateDirectoryName", "PrivateWorkflowName", "PrivateWorkflowFile", "SecretColumn",
               "SecretMacroFile", "SecretFolder", "SecretExpressionValue", "ConfidentialPlugin",
               "SecretOption", "PrivateValue", "PrivateFn", "VeryPrivateFormat", "PrivateDataInput",
               "PrivateMissingFile")
    for file in output.glob("portfolio-aggregate-summary.*"):
        content = file.read_text(encoding="utf-8").casefold()
        assert not any(secret.casefold() in content for secret in secrets)
        assert "private tool #" in content
        assert "private option #" in content
    assert "SecretColumn" in (output / "portfolio-scan.json").read_text(encoding="utf-8")
    with (output / "workflows.csv").open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert {row["status"] for row in rows} == {"scanned", "scan_error"}
    assert all(row["wave"] == "3" for row in rows)
