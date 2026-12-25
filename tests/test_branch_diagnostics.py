import json
from pathlib import Path
import subprocess
import sys

import pandas as pd

from alteryx2python.branch_diagnostics import analyze
from alteryx2python.cli import main
from alteryx2python.parity import branch_replay
from alteryx2python.parity.migration import prepare_migration
from alteryx2python.parity.runner import verify_manifest, write_json
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.workflow_generator import WorkflowBuilder
from alteryx2python.yxdb_writer import write_yxdb_table


def _save(builder, tmp_path):
    path = tmp_path / "trades.yxmd"
    path.write_text(builder.render(), encoding="utf-8")
    return path


def _broken_branches(tmp_path):
    b = WorkflowBuilder()
    source = b.add_text_input(["ID"], [[1], [2]])
    first = b.add_select([("MissingA", "True")])
    later = b.add_formula([("x", "Int32", "4", "[MissingC] + [MissingD]")])
    second = b.add_sort([("MissingB", "Ascending")])
    for start, end in [(source, first), (first, later), (source, second)]:
        b.connect(start, end)
    for node, name in [(later, "first"), (second, "second"), (source, "healthy")]:
        b.connect(node, b.add_csv_output(str(tmp_path / f"{name}.csv")))
    return _save(b, tmp_path)


def _join(builder, keys):
    left = builder.add_text_input(["ID", "Contract Number", "Desk"], [["A", "Z", "EQ"], ["A", "X", "FX"]])
    right = builder.add_text_input(["ID", "B/S"], [["A", "Buy"]])
    joins = "".join(f'<JoinInfo connection="#{i}">' + "".join(f'<Field field="{key}"/>' for key in fields)
                    + "</JoinInfo>" for i, fields in enumerate(keys, 1))
    node = builder._node("JoinMultiple",
        f'<JoinByRecPos value="False"/><JoinFields>{joins}</JoinFields><OutputJoinOnly value="True"/>'
        '<SelectConfiguration><Configuration><SelectFields>'
        '<SelectField field="Input_#2_ID" selected="False"/><SelectField field="*Unknown" selected="True"/>'
        '</SelectFields></Configuration></SelectConfiguration>', (100, 100))
    builder.connect(left, node)
    builder.connect(right, node)
    return node


def test_inspect_and_audit_cover_independent_and_blocked_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    path = _broken_branches(tmp_path)
    reports = tmp_path / "reports"
    args = ["demo", "inspect", str(path), "--output-dir", str(reports)]
    assert main(args) == 2
    folder = reports / "trades"
    static = json.loads((folder / "audit.json").read_bytes())
    assert static["execution"]["status"] == "not_requested"
    assert {f["field"] for f in static["diagnostics"]["findings"]} == {"MissingA", "MissingB", "MissingC", "MissingD"}
    assert main([*args, "--run"]) == 2
    audit = json.loads((folder / "audit.json").read_bytes())
    assert audit["diagnostics"]["by_code"]["execution_error"] == 2
    assert audit["execution"]["nodes"][-1]["status"] == "success"
    assert audit["diagnostics"]["blocked"][0]["root_nodes"] == ["2"]
    assert audit["diagnostics"]["recovered_schemas"][0]["basis"] == "inferred"
    assert not (tmp_path / "healthy.csv").exists()
    details = (folder / "blocker-details.md").read_text("utf-8")
    assert "MissingC" in details and "MissingD" in details and "potential" in details


def test_one_join_reports_all_ports_and_keys(tmp_path):
    b = WorkflowBuilder()
    join = _join(b, [["missing1", "missing2"], ["missing3"]])
    b.connect(join, b.add_csv_output("joined.csv"))
    folder = tmp_path / "out"
    assert main(["inspect", str(_save(b, tmp_path)), "--run", "--output-dir", str(folder)]) == 2
    report = json.loads((folder / "audit.json").read_bytes())["diagnostics"]
    assert report["by_code"]["join_key_count_mismatch"] == 1
    assert {(i["port"], i["field"]) for i in report["findings"] if i["code"] == "missing_field"} == {
        ("#1", "missing1"), ("#1", "missing2"), ("#2", "missing3")
    }


def test_join_cache_warns_without_alias_or_declaration_blockers(tmp_path):
    b = WorkflowBuilder()
    join = _join(b, [["ID"], ["ID"]])
    b.connect(join, b.add_csv_output("result.csv"))
    path = _save(b, tmp_path)
    path.write_text(path.read_text("utf-8").replace("<SelectFields>", """<SelectFields>
        <SelectField field="Input_#2_B/S" selected="True" rename="CP"/>
        <SelectField field="Input_#1_CUSTOMER NO" selected="True" rename="CP" type="Int32" size="0"/>
        <SelectField field="Input_#1_PRODUCT CODE" selected="True" type="Unknown" size="N/A"/>
        <SelectField field="Input_#1_INACTIVE" selected="False" rename="CP"/>"""), encoding="utf-8")
    for mode in ("--summary", "--run"):
        directory = tmp_path / mode[2:]
        assert main(["inspect", str(path), mode, "--output-dir", str(directory)]) == 0
        report = json.loads((directory / "audit.json").read_bytes())["diagnostics"]
        assert report["by_evidence"]["warning"] == 2
        assert {f["field"] for f in report["findings"] if f["evidence"] == "warning"} == {
            "Input_#1_CUSTOMER NO", "Input_#1_PRODUCT CODE",
        }
        assert not {"missing_field", "duplicate_output", "invalid_declaration"}.intersection(report["by_code"])
    package = tmp_path / "package"
    assert main(["readable", str(path), "--output", str(package)]) == 0
    run = subprocess.run([sys.executable, "-I", "cli.py"], cwd=package, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert "CUSTOMER NO -> CP" in run.stderr and "PRODUCT CODE" in run.stderr
    assert pd.read_csv(package / "output/result.csv")["CP"].tolist() == ["Buy", "Buy"]


def test_failed_formula_collects_independent_assignments_and_skips_dependents(tmp_path):
    b = WorkflowBuilder()
    src = b.add_text_input(["ID"], [[1]])
    formula = b.add_formula([
        ("X", "Int32", "4", "[BadA] + 1"),
        ("Y", "Int32", "4", "[X] + 1"),
        ("Z", "Int32", "4", "[BadB] * 2"),
    ])
    b.connect(src, formula)
    folder = tmp_path / "out"
    assert main(["inspect", str(_save(b, tmp_path)), "--run", "--output-dir", str(folder)]) == 2
    report = json.loads((folder / "audit.json").read_bytes())["diagnostics"]
    assert [f["field"] for f in report["findings"] if f["code"] == "assignment_error"] == ["X", "Z"]
    assert report["by_code"]["missing_field"] == 2


def test_static_select_uses_join_projection_and_declared_types(tmp_path):
    b = WorkflowBuilder()
    join = _join(b, [["ID"], ["ID"]])
    select = b.add_select([("Input_#2_B/S", "True"), ("ID", "True")],
                          field_types={"ID": ("V_String", 20)})
    b.connect(join, select)
    b.connect(select, b.add_formula([("Total", "Double", "8", "[id] * 2")]))
    folder = tmp_path / "out"
    assert main(["inspect", str(_save(b, tmp_path)), "--summary", "--output-dir", str(folder)]) == 0
    report = json.loads((folder / "audit.json").read_bytes())["diagnostics"]
    assert report["by_code"] == {"text_in_arithmetic": 1}


def test_recovery_uses_native_schema_first_and_keeps_dynamic_columns_unknown(tmp_path):
    b = WorkflowBuilder()
    src = b.add_text_input(["ID", "Value"], [["A", "B"]])
    pivot = b.add_crosstab("ID", "ID", "Value", "First")
    select = b.add_select([("Current", "True"), ("Old", "True")])
    b.connect(src, pivot)
    b.connect(pivot, select)
    workflow = XmlWorkflowParser().parse(_save(b, tmp_path))
    assert analyze(workflow)["unresolved_schemas"][0]["node_id"] == str(pivot)
    context = WorkflowContext()
    context.record_node(node_id=str(pivot), tool_type="CrossTab", status="failed", source_tool_id=str(pivot),
                        inputs={}, outputs={}, config={"error_message": "bad input"})
    workflow.nodes[1].expected_output_schema = {"fields": [{"name": "Old"}]}
    saved = analyze(workflow, context)
    assert [i["field"] for i in saved["findings"] if i["code"] == "missing_field"] == ["Current"]
    probes = {(str(pivot), "Output"): pd.DataFrame(columns=["Current"])}
    observed = analyze(workflow, context, probes)
    assert [i["field"] for i in observed["findings"] if i["code"] == "missing_field"] == ["Old"]
    assert observed["recovered_schemas"][0]["basis"] == "designer_probe"


def test_replay_timeout_preserves_original_failure(tmp_path, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(branch_replay.subprocess, "run", timeout)
    report = {"status": "mismatch", "as_of": "2026-01-01", "semantics": "modern"}
    result = branch_replay.diagnose_case(tmp_path, report, {}, 1, None)
    assert result["diagnostics"]["failure"]["type"] == "TimeoutExpired"
    assert report["status"] == "mismatch"


def test_replay_uses_frozen_input_without_reopening_original(tmp_path):
    b = WorkflowBuilder()
    source = tmp_path / "input.csv"
    source.write_bytes(b"ID\r\n1\r\n2\r\n")
    node = b._node("DbFileInput", f'<File FileFormat="0">{source}</File>'
                   '<FormatSpecificOptions><HeaderRow>True</HeaderRow><Delimeter>,</Delimeter>'
                   '<CodePage>65001</CodePage></FormatSpecificOptions>', (20, 20))
    b.connect(node, b.add_csv_output("result.csv"))
    case = tmp_path / "case"
    prepare_migration(_save(b, tmp_path), case, include_probes=False, target_backend=True)
    source.write_bytes(b"Changed\r\n3\r\n")
    replay = branch_replay._replay(case, "modern", "2026-01-01", {})
    assert replay["execution"]["nodes"][0]["output_rows"] == {"Output": 2}
    assert not (tmp_path / "result.csv").exists()


def _compare(tmp_path, path, contents):
    case = tmp_path / "case"
    prepare_migration(path, case, include_probes=False, target_backend=True)
    native = case / "native"
    manifest = verify_manifest(native)
    files = []
    for name in manifest["sink_files"].values():
        (native / name).write_bytes(contents)
        files.append(str(native / name))
    write_json(case / "designer-run.json", [{
        "workflow": str(native / manifest["instrumented_file"]), "status": "outputs_ready", "output_files": files,
    }])
    assert main(["demo", "compare", "--case", str(case)]) == 1
    directory = case / "compare"
    result = json.loads((directory / "acceptance.json").read_bytes())
    assert not result["business_pass"]
    audit = json.loads((directory / "branch-diagnostics.json").read_bytes())
    assert "Branch diagnostics" in (directory / "comparison-summary.md").read_text("utf-8")
    assert "failure" not in audit["diagnostics"], audit
    return result, audit


def test_failed_target_collects_later_errors_without_replacing_outputs(tmp_path):
    result, audit = _compare(tmp_path, _broken_branches(tmp_path), b"ID\r\n1\r\n2\r\n")
    assert result["targets"]["o2"]["status"] == "failed"
    assert audit["diagnostics"]["by_code"]["execution_error"] == 2
    assert audit["execution"]["nodes"][-1]["status"] == "success"
    assert not (tmp_path / "healthy.csv").exists()


def test_mismatch_flags_multiple_order_sensitive_columns_without_changing_unique(tmp_path):
    b = WorkflowBuilder()
    join = _join(b, [["ID"], ["ID"]])
    unique = b.add_unique("ID")
    b.connect(join, unique)
    sink = b.add_csv_output("result.csv")
    b.connect(unique, sink, source_anchor="Unique")
    result, audit = _compare(tmp_path, _save(b, tmp_path), b"ID,Contract Number,Desk,B/S\r\nA,X,EQ,Buy\r\n")
    assert result["targets"]["o2"]["status"] == "success"
    assert result["status"] == "mismatch"
    assert audit["diagnostics"]["by_code"]["repeated_join_keys"] == 1
    risks = {item["field"]: item for item in audit["diagnostics"]["findings"]
             if item["code"] == "order_sensitive_unique"}
    assert set(risks) == {"Contract Number", "Desk"}
    assert risks["Contract Number"]["upstream_join_multiple"] == [str(join)]
    assert risks["Contract Number"]["mismatched_sinks"] == [str(sink)]
    assert risks["Contract Number"]["groups"] == 1
    assert "mismatched_sinks" not in risks["Desk"]


def test_order_trace_checks_captured_rows_and_retention_without_changing_verdict(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    b = WorkflowBuilder()
    join = _join(b, [["ID"], ["ID"]])
    unique = b.add_unique("ID")
    b.connect(join, unique)
    b.connect(unique, b.add_csv_output("result.csv"), source_anchor="Unique")
    path = tmp_path / "trades.yxwz"
    path.write_text(b.render(), encoding="utf-8")
    assert main(["demo", "inspect", str(path), "--output-dir", str(tmp_path / "reports")]) == 0
    assert main(["demo", "designer", "--trace-order", "--prepare-only"]) == 0
    case = next((tmp_path / "reports").rglob("migration.json")).parent
    assert case.name.startswith("case-")
    native = case / "native"
    manifest = verify_manifest(native)
    assert manifest["probe_mode"] == "targeted" and len(manifest["probes"]) == 4
    left = pd.DataFrame({"ID": ["A", "A"], "Contract Number": ["Z", "X"], "Desk": ["EQ", "FX"]})
    right = pd.DataFrame({"ID": ["A"], "B/S": ["Buy"]})
    joined = left.iloc[::-1].assign(**{"B/S": "Buy"})
    frames = {"1": left, "2": right, str(join): joined, str(unique): joined.head(1)}
    files = []
    for probe in manifest["probes"]:
        target = native / probe["file"]
        write_yxdb_table(target, frames[probe["node_id"]], amp=probe["node_id"] != "1")
        files.append(str(target))
    sink = native / next(iter(manifest["sink_files"].values()))
    sink.write_bytes(b"ID,Contract Number,Desk,B/S\r\nA,X,FX,Buy\r\n")
    write_json(case / "designer-run.json", [{
        "workflow": str(native / manifest["instrumented_file"]), "status": "outputs_ready",
        "output_files": files + [str(sink)],
    }])
    assert main(["demo", "compare", "--case", str(case)]) == 1
    report = case / "compare"
    trace = json.loads((report / "order-trace.json").read_bytes())
    assert trace["checkpoints"]["1:Output"]["status"] == "match"
    assert trace["checkpoints"][f"{join}:Output"]["status"] == "order_only"
    assert trace["checkpoints"][f"{join}:Output"]["inputs_match"] is True
    assert trace["checkpoints"][f"{join}:Output"]["within_group_order_differences"] == 1
    assert trace["checkpoints"][f"{join}:Output"]["key_sequence_differs"] is False
    assert trace["checkpoints"][f"{join}:Output"]["first_different_row"] == 1
    item, = trace["unique"]
    assert item["common_groups"] == 1 and item["unmatched_groups"] == 0
    assert item["different_retained_groups_by_field"] == {"Contract Number": 1, "Desk": 1}
    assert item["same_candidates_different_first_by_field"] == {"Contract Number": 1, "Desk": 1}
    assert item["designer_vs_first_captured_by_field"] == {}
    assert '"FX"' not in json.dumps(trace)
    assert "order-trace.json" in (report / "comparison-summary.md").read_text("utf-8")
    assert json.loads((report / "acceptance.json").read_bytes())["status"] == "mismatch"
    hashes = json.loads((native / "designer-evidence.json").read_bytes())["output_sha256"]
    hashes[next(p["file"] for p in manifest["probes"] if p["node_id"] == str(join))] = "invalid"
    trace = branch_replay._replay(case, "modern", "2026-01-01", hashes)["diagnostics"]["order_trace"]
    assert trace["unique"][0]["unavailable"] == "missing_checkpoint"
    assert trace["checkpoints"][f"{join}:Output"]["reason"] == "unverified_capture"
    assert trace["checkpoints"]["1:Output"]["status"] == "match"


def test_retention_separates_risk_from_changed_candidates_and_nonfirst_picks():
    from alteryx2python.parity.order_trace import _compare_rows, _retention

    # Four ambiguous groups. One changes order, one changes multiplicity,
    # one keeps a non-first value and the last keeps the same value.
    candidates = pd.DataFrame({"key": [1, 1, 2, 2, 2, 3, 3, None, None],
                               "ref": ["a", "b", "a", "a", "b", "a", "b", "", None]})
    retained = candidates.iloc[[7, 6, 2, 0]]
    replay = candidates.iloc[[1, 0, 4, 2, 4, 5, 6, 7, 8]]
    output = replay.drop_duplicates("key")
    assert _compare_rows(candidates, replay)["status"] == "rows_differ"
    result = _retention(candidates, retained, replay, output, ["key"])
    assert result["common_groups"] == 4 and result["unmatched_groups"] == 0
    assert result["different_retained_groups_by_field"] == {"ref": 3}
    assert result["same_candidates_different_first_by_field"] == {"ref": 1}
    assert result["designer_vs_first_captured_by_field"] == {"ref": 1}
