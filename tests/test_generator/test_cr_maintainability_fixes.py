"""Regression tests for bugs and readability gaps uncovered in blind CR testing."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pandas as pd

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.platform_onboard import onboard_package
from alteryx2python.tools.dbfileoutput import write_xlsx
from alteryx2python.tools.table_files import write_structured_file
from alteryx2python.workflow_generator import WorkflowBuilder
from alteryx2python.yxdb_writer import write_yxdb_table


def _build_and_compile(tmp_path: Path, builder: WorkflowBuilder, *, name: str = "wf.yxmd"):
    yxmd = tmp_path / name
    yxmd.write_text(builder.render(), encoding="utf-8")
    workflow = XmlWorkflowParser().parse(yxmd)
    return ModularPackageGenerator().generate(workflow, optimization_level=2)


def _add_csv_input(builder: WorkflowBuilder, file_path: str) -> int:
    config = (
        f'<File RecordLimit="" SearchSubDirs="False" FileFormat="0" OutputFileName="">{file_path}</File>'
        "<FormatSpecificOptions>"
        "<HeaderRow>True</HeaderRow><Delimeter>,</Delimeter><CodePage>65001</CodePage>"
        "</FormatSpecificOptions>"
    )
    return builder._node("DbFileInput", config, (54, 186))


def _windows_ace_lines(path: Path) -> list[str]:
    output = subprocess.check_output(["icacls", str(path)], text=True)
    aces: list[str] = []
    prefix = str(path)
    for raw in output.splitlines():
        line = raw.strip()
        if not line or line.startswith("Successfully processed"):
            continue
        if line.startswith(prefix):
            line = line[len(prefix) :].strip()
        if line:
            aces.append(line)
    return aces


def test_atomic_writers_preserve_windows_acl_inheritance_and_cleanup(tmp_path: Path):
    frame = pd.DataFrame({"Trade_ID": ["T1", "T2"], "Exposure": [100.5, 250.0]})
    reference_file = tmp_path / "reference.txt"
    reference_file.write_text("ok", encoding="utf-8")

    xlsx_path = tmp_path / "summary.xlsx"
    json_path = tmp_path / "summary.json"
    parquet_path = tmp_path / "summary.parquet"
    yxdb_path = tmp_path / "summary.yxdb"

    write_xlsx(xlsx_path, frame, sheet="Summary")
    write_structured_file(json_path, frame, "json")
    write_structured_file(parquet_path, frame, "parquet")
    write_yxdb_table(yxdb_path, frame)

    # Also test bulk write_xlsx (>= 5000 rows fast path)
    bulk_path = tmp_path / "bulk.xlsx"
    bulk_frame = pd.DataFrame({"Id": range(5005), "Val": [1.5] * 5005})
    write_xlsx(bulk_path, bulk_frame, sheet="Bulk")

    # No leftover sibling temp files
    assert not list(tmp_path.glob(".*.tmp*"))

    if sys.platform == "win32":
        expected_aces = _windows_ace_lines(reference_file)
        assert expected_aces and all("(I)" in ace for ace in expected_aces)
        for target in (xlsx_path, bulk_path, json_path, parquet_path, yxdb_path):
            actual_aces = _windows_ace_lines(target)
            assert actual_aces == expected_aces, (
                f"Atomic writer broke Windows ACL inheritance on {target}:\n"
                f"expected={expected_aces}\nactual={actual_aces}"
            )


def test_onboard_preserves_windows_acl_inheritance(tmp_path: Path):
    builder = WorkflowBuilder()
    src = builder.add_text_input(["Amount"], [[10], [20]])
    sink = builder.add_csv_output("out.csv")
    builder.connect(src, sink)
    artifact = _build_and_compile(tmp_path, builder)
    pkg_dir = tmp_path / "pkg"
    artifact.write(pkg_dir)

    out_dir = tmp_path / "fabric_out"
    deployment = onboard_package(pkg_dir, out_dir, platform="fabric")
    wheel = out_dir / deployment["wheel"]
    assert wheel.is_file()
    if sys.platform == "win32":
        probe = wheel.parent / "probe.txt"
        probe.write_text("ok", encoding="utf-8")
        assert _windows_ace_lines(wheel) == _windows_ace_lines(probe)


def test_config_toml_takes_precedence_and_supports_column_aliases(tmp_path: Path):
    builder = WorkflowBuilder()
    src = _add_csv_input(builder, "trades.csv")
    sel = builder.add_select(
        [("Trade_ID", "True"), ("Exec_Price", "True")],
        include_unknown=False,
        field_types={"Exec_Price": ("Double", "8")},
    )
    sink = builder.add_csv_output("out.csv")
    builder.connect(src, sel)
    builder.connect(sel, sink)

    artifact = _build_and_compile(tmp_path, builder)
    assert artifact.manifest["config_file"] == "config.toml"
    assert "column_aliases" in artifact.files["config.toml"]

    pkg_dir = tmp_path / "pkg"
    artifact.write(pkg_dir)

    # Modify ONLY config.toml (leaving config.yaml untouched) to add column_aliases
    input_key = next(iter(artifact.config_spec.inputs))
    cfg_path = pkg_dir / "config.toml"
    cfg_text = cfg_path.read_text(encoding="utf-8")
    cfg_text = cfg_text.replace(
        f"[inputs.{input_key}]",
        f'[inputs.{input_key}]\ncolumn_aliases = {{ "Execution_ID" = "Trade_ID", "Unit_Price" = "Exec_Price" }}',
    )
    cfg_path.write_text(cfg_text, encoding="utf-8")

    # 1. Renamed v2 feed succeeds and preserves alteryx_schema with internal names
    v2_dir = tmp_path / "v2_in"
    v2_dir.mkdir()
    (v2_dir / "trades.csv").write_text("Execution_ID,Unit_Price\nTRD-1,42.5\n", encoding="utf-8")
    v2_out = tmp_path / "v2_out"
    res = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(pkg_dir), "--input-dir", str(v2_dir), "--output-dir", str(v2_out)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert (v2_out / "out.csv").read_text(encoding="utf-8").splitlines() == ["Trade_ID,Exec_Price", "TRD-1,42.5"]

    # 2. Canonical v1 feed still succeeds without changing config.toml
    v1_dir = tmp_path / "v1_in"
    v1_dir.mkdir()
    (v1_dir / "trades.csv").write_text("Trade_ID,Exec_Price\nTRD-1,42.5\n", encoding="utf-8")
    v1_out = tmp_path / "v1_out"
    res_v1 = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(pkg_dir), "--input-dir", str(v1_dir), "--output-dir", str(v1_out)],
        capture_output=True,
        text=True,
    )
    assert res_v1.returncode == 0, res_v1.stderr
    assert (v1_out / "out.csv").read_bytes() == (v2_out / "out.csv").read_bytes()

    # 3. Collision (both alias and canonical column present) raises explicit ValueError
    dup_dir = tmp_path / "dup_in"
    dup_dir.mkdir()
    (dup_dir / "trades.csv").write_text("Execution_ID,Trade_ID,Unit_Price\nA,B,42.5\n", encoding="utf-8")
    res_dup = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(pkg_dir), "--input-dir", str(dup_dir), "--output-dir", str(tmp_path / "dup_out")],
        capture_output=True,
        text=True,
    )
    assert res_dup.returncode != 0
    assert "column alias collision" in res_dup.stderr

    # 4. Missing source (neither alias nor canonical column present) raises explicit ValueError
    miss_dir = tmp_path / "miss_in"
    miss_dir.mkdir()
    (miss_dir / "trades.csv").write_text("Unknown_ID,Unit_Price\nA,42.5\n", encoding="utf-8")
    res_miss = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(pkg_dir), "--input-dir", str(miss_dir), "--output-dir", str(tmp_path / "miss_out")],
        capture_output=True,
        text=True,
    )
    assert res_miss.returncode != 0
    assert "column alias source 'Execution_ID' not found" in res_miss.stderr


def test_readable_conditional_formulas_compact_specs_and_accurate_audit(tmp_path: Path):
    builder = WorkflowBuilder()
    src = builder.add_text_input(
        ["Region", "Status", "Days", "Exposure"],
        [
            ["EMEA", "FAILED", 12, 100000.0],
            ["APAC", "SETTLED", 0, 250.0],
            ["EMEA", "PARTIAL", 4, 5000.0],
        ],
    )
    formula = builder.add_formula(
        [
            (
                "Break_Type",
                "V_WString",
                "64",
                'IF [Status] = "PARTIAL" THEN "PARTIAL_SETTLE" '
                'ELSEIF [Status] = "FAILED" OR [Status] = "PENDING" THEN '
                '(IF [Days] > 0 THEN "SETTLEMENT_FAIL" ELSE "PENDING_NOT_DUE" ENDIF) '
                'ELSE "SETTLED_OK" ENDIF',
            ),
            (
                "Penalty",
                "Double",
                "8",
                'Round(IF [Break_Type] = "PARTIAL_SETTLE" OR [Break_Type] = "SETTLEMENT_FAIL" '
                'THEN [Exposure] * 0.0005 * [Days] ELSE 0 ENDIF, 0.01)',
            ),
        ]
    )
    select = builder.add_select(
        [("Region", "True"), ("Break_Type", "True"), ("Exposure", "True"), ("Penalty", "True")],
        include_unknown=False,
    )
    summarize = builder.add_summarize(
        [
            ("Region", "GroupBy", "Region"),
            ("Break_Type", "GroupBy", "Break_Type"),
            ("Break_Type", "Count", "Exception_Count"),
            ("Exposure", "Sum", "Total_Exposure"),
            ("Penalty", "Sum", "Total_Penalty"),
        ]
    )
    sort = builder.add_sort([("Region", "Ascending"), ("Total_Exposure", "Descending")])
    sink = builder.add_csv_output("summary.csv")
    builder.connect(src, formula)
    builder.connect(formula, select)
    builder.connect(select, summarize)
    builder.connect(summarize, sort)
    builder.connect(sort, sink)

    artifact = _build_and_compile(tmp_path, builder)
    transforms_src = artifact.files["transforms.py"]
    audit_src = artifact.files["audit_utils.py"]

    # 1. Multi-branch conditional formulas lower to readable if/elif/else helpers without redundant formula_truth
    assert "def _calc_break_type(row):" in transforms_src
    assert "def _calc_penalty(row):" in transforms_src
    assert "elif " in transforms_src
    assert "_numeric_formula_truth" not in transforms_src

    # 2. Compact vertical Select & Summarize specs without noisy defaults
    assert "'Region'," in transforms_src
    assert "'forced': False" not in transforms_src
    assert "'concat_start'" not in transforms_src
    assert "summarize_fields = [" in transforms_src

    # 3. Audit descriptions reflect real Summarize and Sort configurations (never "Sort by []")
    import ast

    audit_tree = ast.parse(audit_src)
    stage_audit = next(
        ast.literal_eval(node.value)
        for node in audit_tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "_STAGE_AUDIT" for t in node.targets)
    )
    summaries = " | ".join(summary for _, summary in stage_audit.values())
    assert "Sort by []" not in summaries
    assert "Sort by [Region Asc, Total_Exposure Desc]" in summaries
    assert "Summarize by [Region, Break_Type] -> [Count(Break_Type), Sum(Exposure), Sum(Penalty)]" in summaries

    # 4. Execute generated package standalone and confirm exact results
    pkg_dir = tmp_path / "pkg"
    artifact.write(pkg_dir)
    out_dir = tmp_path / "out"
    res = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(pkg_dir), "--output-dir", str(out_dir)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    df = pd.read_csv(out_dir / "summary.csv")
    assert df["Region"].tolist() == ["APAC", "EMEA", "EMEA"]
    assert df["Break_Type"].tolist() == ["SETTLED_OK", "SETTLEMENT_FAIL", "PARTIAL_SETTLE"]
    assert df["Total_Penalty"].tolist() == [0.0, 600.0, 10.0]
