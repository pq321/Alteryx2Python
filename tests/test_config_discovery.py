from io import BytesIO
import json
import os
from pathlib import Path
from threading import Event
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from alteryx2python.cli import main
from alteryx2python._source_checkpoint import SourceCheckpoint
from alteryx2python.config_patterns import extract_patterns
from alteryx2python.workflow_generator import WorkflowBuilder


def _source(name="PRIVATE", *, header="True"):
    builder = WorkflowBuilder()
    source = builder.add_text_input([name], [["PRIVATE_ROW"]])
    formula = builder.add_formula([("PRIVATE_OUT", "V_WString", "100",
                                    f'IIF([{name}] = "PRIVATE_VALUE", [{name}], "PRIVATE_OTHER")')])
    builder.connect(source, formula)
    builder.connect(formula, builder.add_csv_output(f"{name}.csv"))
    return builder.render().replace("<HeaderRow>True", f"<HeaderRow>{header}")


def _load(path):
    return json.loads(path.read_bytes())


def test_nested_discovery_deduplicates_and_redacts(tmp_path, capsys, monkeypatch):
    root = tmp_path / "PRIVATE"
    root.mkdir()
    (root / "PRIVATE.yxmd").write_text(_source(), encoding="utf-8", newline="\n")
    nested = BytesIO()
    with ZipFile(nested, "w") as archive:
        archive.writestr("PRIVATE_COPY.yxmd", _source())
        archive.writestr("PRIVATE_APP.yxwz", _source("PRIVATE_TWO", header="False"))
        archive.writestr("_externals/PRIVATE_INPUT.xlsx", b"PRIVATE_PAYLOAD")
        archive.writestr("PRIVATE_MACRO.yxmc", _source("PRIVATE_MACRO"))
    with ZipFile(root / "PRIVATE.yxzp", "w") as archive:
        archive.writestr("nested.zip", nested.getvalue())
    original = ZipFile.open

    def definitions_only(self, member, *args, **kwargs):
        assert not member.filename.endswith(".xlsx")
        return original(self, member, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "open", definitions_only)
    out = tmp_path / "discovery"
    assert main(["discover-configs", str(root), "--include-zip", "--with-audit", "--output-dir", str(out)]) == 0
    aggregate = out / "aggregate"
    assert "PRIVATE" not in capsys.readouterr().out
    for path in aggregate.iterdir():
        assert b"PRIVATE" not in path.read_bytes()
    assert b"PRIVATE" in (out / "internal/workflow-details.json").read_bytes()
    profile = _load(aggregate / "configuration-patterns.json")
    assert profile["totals"]["workflows"] == 2 and profile["totals"]["macros"] == 1
    assert profile["totals"]["duplicate_definitions"] == 1
    formula, = [p for p in profile["patterns"] if p["tool"] == "Formula"]
    assert formula["workflows"] == 2 and formula["macros"] == 1
    assert formula["compilation"] == {"compiled": 2, "not_attempted": 1}
    expr = dict(formula["settings"])["Configuration/FormulaFields/FormulaField/@expression"]
    assert "IIF" in expr and expr.count("field_1") == 2 and expr.count("string") == 2
    options = _load(aggregate / "option-frequency.json")
    assert {p["value"] for p in options if p["path"].endswith("/HeaderRow")} == {True, False}
    assert len([p for p in profile["patterns"] if p["tool"] == "DbFileOutput"]) == 2
    assert main(["discover-configs", str(root), "--output-dir", str(out)]) == 2


def test_unknown_tools_and_keys_survive_parser_failure(tmp_path, capsys, monkeypatch):
    def reject(*args):
        raise ValueError("PRIVATE_ERROR")

    monkeypatch.setattr("alteryx2python.config_discovery.XmlWorkflowParser.parse_xml", reject)
    source = tmp_path / "PRIVATE.yxmd"
    root = ET.fromstring(_source())
    for index, node in enumerate(root.findall("Nodes/Node")):
        plugin = f"PRIVATE_PLUGIN{index}" if index < 2 else "JupyterCode"
        node.find("GuiSettings").set("Plugin", plugin)
        config = node.find("Properties/Configuration")
        config.clear()
        ET.SubElement(config, "PRIVATE_TAG", PRIVATE_ATTR="PRIVATE_KEY").text = "PRIVATE_VALUE"
        if index == 2:
            ET.SubElement(config, "productionModeScript").text = "raise Exception('PRIVATE_SCRIPT')"
    ET.ElementTree(root).write(source, encoding="utf-8")
    (tmp_path / "bad.yxmd").write_text("<bad", encoding="utf-8")
    output = tmp_path / "result"
    assert main(["discover-configs", str(tmp_path), "--with-audit", "--output-dir", str(output)]) == 1
    totals = json.loads(capsys.readouterr().out)
    assert totals["parser_failures"] == totals["scan_errors"] == 1
    assert totals["tools"] == totals["nodes"] == 3
    for file in (output / "aggregate").iterdir():
        assert b"PRIVATE" not in file.read_bytes()
    assert "PRIVATE_TAG" in (output / "internal/workflow-details.json").read_text(encoding="utf-8")


def test_missing_default_disabled_and_context_are_distinct():
    root = ET.fromstring(_source())
    sink = root.find(".//Node[@ToolID='3']/Properties/Configuration")
    before = list(extract_patterns(root))[-1]
    flag = ET.SubElement(sink, "Disable", value="False")
    explicit = list(extract_patterns(root))[-1]
    flag.set("value", "True")
    disabled = list(extract_patterns(root))[-1]
    assert before["pattern"] != explicit["pattern"] != disabled["pattern"]
    ET.SubElement(root.find("Properties"), "CancelOnError", value="False")
    changed = list(extract_patterns(root))[-1]
    assert changed["pattern"] == disabled["pattern"] and changed["topology"] != disabled["topology"]


def test_review_aggregate_without_original_sources(tmp_path, monkeypatch):
    source = tmp_path / "PRIVATE.yxmd"
    source.write_text(_source(), encoding="utf-8")
    out = tmp_path / "scan"
    assert main(["discover-configs", str(source), "--output-dir", str(out)]) == 0
    profile = out / "aggregate/configuration-patterns.json"
    pattern = next(item for item in _load(profile)["patterns"] if item["tool"] == "Formula")
    pid, tid = pattern["id"], next(iter(pattern["contexts"]))
    source.unlink()
    # Only one node has a matching pattern and context. Other nodes remain unverified.
    monkeypatch.setattr("alteryx2python.config_evidence._output_keys", lambda path: [((pid, tid), "match")])
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "acceptance.json").write_text("{}", encoding="utf-8")
    local = tmp_path / "local"
    assert main(["discover-configs", "--profile", str(profile), "--evidence-dir", str(evidence),
                 "--output-dir", str(local)]) == 0
    report = _load(local / "coverage.json")
    assert report["totals"]["matched_patterns"] == report["totals"]["matched_nodes"] == 1
    assert report["totals"]["matched_workflows"] == 0
    assert {row["tool"] for row in report["backlog"]} == {"TextInput", "DbFileOutput"}
    monkeypatch.setattr("alteryx2python.config_evidence._output_keys",
                        lambda path: [((pid, tid), "match"), ((pid, tid), "mismatch")])
    conflicts = tmp_path / "conflicts"
    assert main(["discover-configs", "--profile", str(profile), "--evidence-dir", str(evidence),
                 "--output-dir", str(conflicts)]) == 0
    report = _load(conflicts / "coverage.json")
    assert report["totals"]["matched_nodes"] == 0
    assert report["backlog"][0]["differences"] == [tid]
    modified = _load(profile)
    modified["patterns"][0]["engine"] = "modified"
    profile.write_text(json.dumps(modified), encoding="utf-8")
    assert main(["discover-configs", "--profile", str(profile), "--output-dir", str(tmp_path / "bad")]) == 2


def test_default_inventory_never_follows_embedded_paths(tmp_path, monkeypatch, capsys):
    unc = r"\\PRIVATE_SERVER\share"
    root = ET.fromstring(_source())
    root.find(".//File").text = unc + r"\PRIVATE_OUTPUT.csv"
    root.find(".//Node/EngineSettings").set("Macro", unc + r"\PRIVATE_MACRO.yxmc")
    workflow = tmp_path / "PRIVATE.yxmd"
    ET.ElementTree(root).write(workflow, encoding="utf-8")
    touched = []

    def guard(original):
        def checked(path, *args, **kwargs):
            if "PRIVATE_SERVER" in str(path):
                touched.append(str(path))
                raise AssertionError("Unexpected external lookup")
            return original(path, *args, **kwargs)
        return checked

    def forbidden(*args, **kwargs):
        touched.append("audit")
        raise AssertionError("Full audit started during XML discovery")

    for owner, name in ((os, "stat"), (os, "scandir"), (Path, "open"), (Path, "resolve")):
        monkeypatch.setattr(owner, name, guard(getattr(owner, name)))
    for name in ("XmlWorkflowParser.parse_xml", "fingerprint_macro_sources", "audit_workflow"):
        monkeypatch.setattr("alteryx2python.config_discovery." + name, forbidden)
    output = tmp_path / "reports"
    assert main(["discover-configs", str(workflow), "--output-dir", str(output)]) == 0
    result = capsys.readouterr()
    assert not touched
    assert "1/1 sources" in result.err and "PRIVATE" not in result.err
    assert json.loads(result.out)["scan_mode"] == "xml"
    profile = _load(output / "aggregate/configuration-patterns.json")
    assert all(group["compilation"] == {"not_attempted": group["nodes"]} for group in profile["patterns"])
    assert "PRIVATE" not in json.dumps(profile)


def test_checkpoint_is_durable_before_slow_first_source_finishes(tmp_path, monkeypatch):
    from alteryx2python import config_discovery

    inputs = tmp_path / "inputs"
    inputs.mkdir()
    for name in ("a", "b"):
        (inputs / f"{name}.yxmd").write_text(_source(name), encoding="utf-8")
    output = tmp_path / "result"
    args = ["discover-configs", str(inputs), "--output-dir", str(output), "--jobs", "2"]
    inspect = config_discovery._inspect
    saved = Event()

    def delay(path, *args, **kwargs):
        if path.name == "a.yxmd":
            assert saved.wait(5), "Second file was blocked behind the first"
        return inspect(path, *args, **kwargs)

    append = SourceCheckpoint.append

    def interrupt(self, source, **kwargs):
        append(self, source, **kwargs)
        saved.set()
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(config_discovery, "_inspect", delay)
        patch.setattr(SourceCheckpoint, "append", interrupt)
        assert main(args) == 130
    assert _load(output / "progress.json")["status"] == "interrupted"
    assert Path(_load(output / "internal/checkpoint.jsonl")["source"]).name == "b.yxmd"
    assert main([*args, "--resume"]) == 0
    assert _load(output / "progress.json")["reused_sources"] == 1
    original = (output / "aggregate/configuration-patterns.json").read_bytes()
    assert main([*args, "--resume", "--with-audit"]) == 2
    (inputs / "b.yxmd").write_text(_source("b", header="False"), encoding="utf-8")
    assert main([*args, "--resume"]) == 0
    assert _load(output / "progress.json")["reused_sources"] == 1
    assert (output / "aggregate/configuration-patterns.json").read_bytes() != original


def test_zip_opt_in_and_package_cache(tmp_path, monkeypatch):
    root = tmp_path / "sources"
    root.mkdir()
    with ZipFile(root / "tools.yxzp", "w") as archive:
        archive.writestr("flow.yxmd", _source())
        archive.writestr("internal.yxmc", _source())
        archive.writestr("_externals/data.zip", b"not a workflow archive")
    with ZipFile(root / "extra.zip", "w") as archive:
        archive.writestr("extra.yxwz", _source("second"))
    args = ["discover-configs", str(root), "--cache-dir", str(tmp_path / "cache"), "--output-dir"]
    assert main([*args, str(tmp_path / "one")]) == 0
    assert _load(tmp_path / "one/progress.json")["definitions"] == 2

    def unexpected(*args, **kwargs):
        raise AssertionError("Cached package was extracted again")

    with monkeypatch.context() as patch:
        patch.setattr(ZipFile, "open", unexpected)
        assert main([*args, str(tmp_path / "two"), "--fast"]) == 0
    assert _load(tmp_path / "two/progress.json")["reused_sources"] == 1
    with ZipFile(root / "tools.yxzp", "w") as archive:
        archive.writestr("changed.yxmd", _source(header="False"))
    assert main([*args, str(tmp_path / "three"), "--skip-compile"]) == 0
    assert _load(tmp_path / "three/progress.json")["reused_sources"] == 0
    assert main([*args, str(tmp_path / "four"), "--include-zip"]) == 0
    assert _load(tmp_path / "four/progress.json")["total_sources"] == 2
