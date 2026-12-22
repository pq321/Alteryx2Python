"""Regression tests for corporate sensitivity-label resilience, --verbose, --semantics, and batch-convert."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import pandas as pd
import pytest

from alteryx2python.cli import main
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parity.migration import prepare_migration
from alteryx2python.parity.runner import file_hash, verify_manifest, write_json
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.tools.dbfileinput import read_excel_data
from alteryx2python.tools.dbfileoutput import write_xlsx, xlsx_output_options
from alteryx2python.workflow_generator import WorkflowBuilder


def _inject_sensitivity_label(xlsx_path: Path, label: str = "Confidential-UBS") -> None:
    """Simulate Microsoft Purview / AIP stamping custom XML metadata onto an existing .xlsx."""
    original_bytes = xlsx_path.read_bytes()
    tmp = xlsx_path.with_suffix(".labeled.tmp")
    with ZipFile(xlsx_path, "r") as src, ZipFile(tmp, "w") as dst:
        for info in src.infolist():
            dst.writestr(info, src.read(info.filename))
        dst.writestr(
            "docProps/custom.xml",
            f'<?xml version="1.0" encoding="UTF-8"?><Properties><property name="MSIP_Label">{label}</property></Properties>',
        )
    tmp.replace(xlsx_path)
    assert xlsx_path.read_bytes() != original_bytes


def _mutate_xlsx_cell(xlsx_path: Path, value: str) -> None:
    from openpyxl import load_workbook

    wb = load_workbook(xlsx_path)
    try:
        ws = wb.active
        ws["A2"] = value
        wb.save(xlsx_path)
    finally:
        wb.close()


def test_sensitivity_label_metadata_does_not_break_compare_or_deliver_and_verbose_logs(tmp_path, capsys):
    src_xlsx = tmp_path / "ConfirmSuppressionReport.xlsx"
    write_xlsx(
        src_xlsx,
        pd.DataFrame({"OrderRef": ["TC-001", "TC-002"], "Code": ["000345", "009999"], "Amount": [10.5, 20.25]}),
        sheet="Sheet1",
    )
    workflow = tmp_path / "confirm.yxmd"
    workflow.write_text(
        f"""<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput" />
      <Properties>
        <Configuration>
          <File FileFormat="25">{src_xlsx.name}|||Sheet1$</File>
        </Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileInput" />
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput" />
      <Properties>
        <Configuration>
          <File FileFormat="25">out.xlsx|||Sheet1</File>
          <FormatSpecificOptions>
            <OutputOption>Overwrite</OutputOption>
            <MipSensitivity>Confidential</MipSensitivity>
            <MipTenantId>corporate-tenant-id</MipTenantId>
          </FormatSpecificOptions>
        </Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileOutput" />
    </Node>
  </Nodes>
  <Connections>
    <Connection><Origin ToolID="1" Connection="Output" /><Destination ToolID="2" Connection="Input" /></Connection>
  </Connections>
</AlteryxDocument>
""",
        encoding="utf-8",
    )

    case = tmp_path / "case"
    prepare_migration(workflow, case, include_probes=False, target_backend=True)
    native = case / "native"
    manifest = verify_manifest(native)

    # Simulate corporate DLP/Purview labeling the staged input workbook right after prepare_migration.
    staged_xlsx = next(Path(p) for p in manifest["inputs_sha256"] if p.lower().endswith(".xlsx"))
    raw_before = file_hash(staged_xlsx)
    _inject_sensitivity_label(staged_xlsx, "Internal-Input-Label")
    assert file_hash(staged_xlsx) != raw_before
    verify_manifest(native)  # Must succeed despite ZIP metadata change!

    # Write Designer native sink output and receipt.
    native_sink = native / manifest["sink_files"]["2"]
    write_xlsx(
        native_sink,
        pd.DataFrame({"OrderRef": ["TC-001", "TC-002"], "Code": ["000345", "009999"], "Amount": [10.5, 20.25]}),
        sheet="Sheet1",
    )
    write_json(
        case / "designer-run.json",
        [{"workflow": str(native / manifest["instrumented_file"]), "status": "outputs_ready", "output_files": [str(native_sink)]}],
    )

    # First compare records designer-evidence.json and matches with --verbose progress.
    assert main(["demo", "compare", "--case", str(case), "--verbose", "--timeout", "180"]) == 0
    captured = capsys.readouterr()
    assert "[compare] [1/4]" in captured.err
    assert "[compare] [2/4]" in captured.err
    assert "[compare] [3/4]" in captured.err
    assert "[compare] [4/4]" in captured.err

    # Now stamp Purview sensitivity labels onto BOTH the native sink AND generated -O2 output!
    report_ref = json.loads((case / "presentation-result.json").read_text(encoding="utf-8"))["report"]
    report = json.loads(Path(report_ref).read_text(encoding="utf-8"))
    o2_out = Path(report["sinks"][0]["targets"]["o2"]["path"])
    _inject_sensitivity_label(native_sink, "Confidential-Native-Sink")
    _inject_sensitivity_label(o2_out, "Confidential-Target-Output")

    # Both deliver AND re-running compare must STILL pass (content preserved, only label metadata changed)!
    assert main(["demo", "deliver", "--case", str(case), "--paths-only", "--verbose"]) == 0
    assert "sensitivity label" in capsys.readouterr().err.lower()
    assert main(["demo", "compare", "--case", str(case), "--verbose"]) == 0
    assert "sensitivity label" in capsys.readouterr().err.lower()

    # Actual worksheet data tampering must still be caught with clear file diagnostics!
    _mutate_xlsx_cell(native_sink, "TAMPERED")
    assert main(["demo", "compare", "--case", str(case)]) == 2
    err_out = capsys.readouterr().out
    assert "Native sink artifacts changed after capture" in err_out
    assert native_sink.name in err_out


@pytest.mark.parametrize("level", [0, 2])
def test_semantics_strict_vs_modern_on_truncation_unicode_and_byte_overflow(tmp_path, level):
    src_csv = tmp_path / "orders.csv"
    src_csv.write_text(
        "OrderRef,City,Account,SmallCode\n"
        "TC-AT4549-c36cda2a-ff5d-40d1-bf2f-fa9c83,Zürich € 中文,000345,300\n",
        encoding="utf-8",
    )
    workflow = tmp_path / "semantics.yxmd"
    workflow.write_text(
        f"""<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput" />
      <Properties>
        <Configuration>
          <File FileFormat="0">{src_csv.name}</File>
          <FormatSpecificOptions><CodePage>65001</CodePage></FormatSpecificOptions>
        </Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileInput" />
    </Node>
    <Node ToolID="7">
      <GuiSettings Plugin="AlteryxBasePluginsGui.AlteryxSelect.AlteryxSelect" />
      <Properties>
        <Configuration>
          <OrderChanged value="False" />
          <CommaDecimal value="False" />
          <SelectFields>
            <SelectField field="OrderRef" selected="True" type="V_String" size="19" />
            <SelectField field="City" selected="True" type="String" size="20" />
            <SelectField field="Account" selected="True" type="V_WString" size="10" />
            <SelectField field="SmallCode" selected="True" type="Byte" size="1" />
            <SelectField field="*Unknown" selected="True" />
          </SelectFields>
        </Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxSelect" />
    </Node>
    <Node ToolID="3">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput" />
      <Properties>
        <Configuration>
          <File FileFormat="0">out.csv</File>
          <FormatSpecificOptions><CodePage>65001</CodePage></FormatSpecificOptions>
        </Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileOutput" />
    </Node>
  </Nodes>
  <Connections>
    <Connection><Origin ToolID="1" Connection="Output" /><Destination ToolID="7" Connection="Input" /></Connection>
    <Connection><Origin ToolID="7" Connection="Output" /><Destination ToolID="3" Connection="Input" /></Connection>
  </Connections>
</AlteryxDocument>
""",
        encoding="utf-8",
    )
    ir = XmlWorkflowParser().parse(workflow)

    def run_pkg(semantics: str) -> tuple[dict[str, object], list[str]]:
        pkg_dir = tmp_path / f"pkg_{semantics}_{level}"
        ModularPackageGenerator().generate(ir, optimization_level=level, semantics=semantics).write(pkg_dir)
        probe = f"""
import json, sys, warnings
from pathlib import Path
import pandas as pd

sys.path.insert(0, {str(pkg_dir.parent)!r})
from {pkg_dir.name}.io_utils import load_config
from {pkg_dir.name} import runner

captured = []
orig = runner.write_output_table
def hook(frame, config, key, **kwargs):
    captured.append(frame.copy())
    return orig(frame, config, key, **kwargs)
runner.write_output_table = hook
with warnings.catch_warnings(record=True) as caught:
    warnings.simplefilter("always")
    runner.run_pipeline(load_config(input_dir=Path({str(tmp_path)!r}), output_dir=Path({str(tmp_path / f"out_{semantics}_{level}")!r})))
row = captured[0].iloc[0]
def norm(v):
    return None if pd.isna(v) else (v.item() if hasattr(v, "item") else v)
print(json.dumps({{
    "row": {{k: norm(row[k]) for k in captured[0].columns}},
    "warnings": [str(w.message) for w in caught],
}}, ensure_ascii=True))
"""
        proc = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr
        parsed = json.loads(proc.stdout)
        return parsed["row"], parsed["warnings"]

    strict_row, _ = run_pkg("strict")
    assert strict_row["OrderRef"] == "TC-AT4549-c36cda2a-"
    assert strict_row["Account"] == "000345"
    assert strict_row["SmallCode"] is None

    modern_row, modern_warns = run_pkg("modern")
    assert modern_row["OrderRef"] == "TC-AT4549-c36cda2a-ff5d-40d1-bf2f-fa9c83"
    assert modern_row["City"] == "Zürich € 中文"
    assert modern_row["Account"] == "000345"
    assert modern_row["SmallCode"] == 300
    assert any("preserved without truncation" in msg for msg in modern_warns)
    assert any("preserved as Int64" in msg for msg in modern_warns)


def test_batch_convert_folder_and_yxzp_embeds_macros_without_splitting(tmp_path, capsys):
    drop = tmp_path / "portfolio"
    macros_dir = drop / "shared_macros"
    desk_a = drop / "desk_a"
    desk_b = drop / "desk_b"
    packaged = drop / "packaged"
    for d in (macros_dir, desk_a, desk_b, packaged):
        d.mkdir(parents=True)

    macro_xml = """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.MacroInput.MacroInput" />
      <Properties>
        <Configuration>
          <Name>Input</Name>
          <Abbrev>I</Abbrev>
          <UseFileInput value="False" />
          <TextInput>
            <Configuration>
              <NumRows value="1" />
              <Fields><Field name="TradeID" /><Field name="Amt" /></Fields>
              <Data><r><c>T0</c><c>1</c></r></Data>
            </Configuration>
          </TextInput>
        </Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxMacroInput" />
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxBasePluginsGui.Formula.Formula" />
      <Properties>
        <Configuration>
          <FormulaFields>
            <FormulaField field="DoubleAmt" type="Double" size="8" expression="[Amt] * 2" />
          </FormulaFields>
        </Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxFormula" />
    </Node>
    <Node ToolID="3">
      <GuiSettings Plugin="AlteryxBasePluginsGui.MacroOutput.MacroOutput" />
      <Properties>
        <Configuration><Name>Output</Name><Abbrev>O</Abbrev></Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxMacroOutput" />
    </Node>
  </Nodes>
  <Connections>
    <Connection><Origin ToolID="1" Connection="Output" /><Destination ToolID="2" Connection="Input" /></Connection>
    <Connection><Origin ToolID="2" Connection="Output" /><Destination ToolID="3" Connection="Input" /></Connection>
  </Connections>
  <Properties>
    <MetaInfo><Name>DoubleTrade</Name></MetaInfo>
    <RuntimeProperties>
      <ModuleType>Macro</ModuleType>
      <MacroCustomHelp value="False" />
      <MacroDynamicOutputFields value="False" />
      <MacroImageStd value="39" />
    </RuntimeProperties>
  </Properties>
</AlteryxDocument>
"""
    macro_file = macros_dir / "DoubleTrade.yxmc"
    macro_file.write_text(macro_xml, encoding="utf-8")

    wf_with_macro = desk_a / "trade_recon.yxmd"
    wf_with_macro.write_text(
        """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput" />
      <Properties>
        <Configuration>
          <NumRows value="2" />
          <Fields><Field name="TradeID" /><Field name="Amt" /></Fields>
          <Data>
            <r><c>T1</c><c>10</c></r>
            <r><c>T2</c><c>25</c></r>
          </Data>
        </Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxTextInput" />
    </Node>
    <Node ToolID="2">
      <GuiSettings />
      <Properties><Configuration /></Properties>
      <EngineSettings Macro="DoubleTrade.yxmc" />
    </Node>
    <Node ToolID="3">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput" />
      <Properties>
        <Configuration><File FileFormat="0">recon_out.csv</File></Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileOutput" />
    </Node>
  </Nodes>
  <Connections>
    <Connection><Origin ToolID="1" Connection="Output" /><Destination ToolID="2" Connection="Input" /></Connection>
    <Connection><Origin ToolID="2" Connection="Output" /><Destination ToolID="3" Connection="Input" /></Connection>
  </Connections>
</AlteryxDocument>
""",
        encoding="utf-8",
    )

    builder = WorkflowBuilder()
    src = builder.add_text_input(["Code"], [["00042"]])
    sink = builder.add_csv_output("simple.csv")
    builder.connect(src, sink)
    (desk_b / "simple_flow.yxmd").write_text(builder.render(), encoding="utf-8")

    # Package a .yxzp containing a workflow + its own internal .yxmc macro.
    yxzp_path = packaged / "bundled.yxzp"
    with ZipFile(yxzp_path, "w") as zf:
        zf.writestr("DoubleTrade.yxmc", macro_xml)
        zf.writestr("bundled_flow.yxmd", wf_with_macro.read_text(encoding="utf-8"))

    out_dir = tmp_path / "converted"
    rc = main([
        "batch-convert",
        str(drop),
        "--output-dir", str(out_dir),
        "--optimization-level", "both",
        "--semantics", "modern",
        "--jobs", "2",
        "--verbose",
    ])
    assert rc == 0
    captured = capsys.readouterr()
    assert "[batch-convert] 3 sources discovered (0 checkpointed)" in captured.err

    report = json.loads((out_dir / "batch-report.json").read_text(encoding="utf-8"))
    assert report["summary"]["total"] == 3
    assert report["summary"]["converted"] == 3
    assert report["summary"]["blocked"] == 0
    assert report["native_equivalence"] == "unverified"
    assert (out_dir / "batch-report.md").is_file()

    # Verify NO standalone package was created for DoubleTrade.yxmc!
    package_names = [p.name for p in (out_dir / "packages").rglob("*") if p.is_dir()]
    assert not any("DoubleTrade" in name for name in package_names)

    # Verify the workflow calling DoubleTrade.yxmc embedded the macro and executes cleanly offline!
    recon_entry = next(w for w in report["workflows"] if Path(w["source"]).name == "trade_recon.yxmd")
    assert len(recon_entry["embedded_macros"]) == 1
    o2_pkg = Path(recon_entry["packages"]["o2"]["path"])
    run_out = tmp_path / "recon_run_out"
    proc = subprocess.run(
        [sys.executable, "-I", str(o2_pkg / "cli.py"), "--output-dir", str(run_out)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    df = pd.read_csv(run_out / "recon_out.csv")
    assert list(df["DoubleAmt"]) == [20.0, 50.0]


def test_write_only_excel_roundtrip_and_mip_sensitivity_options(tmp_path):
    sheet, header = xlsx_output_options(
        {"format_specific_options": {"OutputOption": "Overwrite", "MipSensitivity": "Confidential", "MipTenantId": "tid-1"}},
        "Sheet1$",
    )
    assert (sheet, header) == ("Sheet1", True)

    target = tmp_path / "fast.xlsx"
    source_df = pd.DataFrame({
        "ID": ["0001", "0002"],
        "Note": ["hello\r\nworld", None],
        "Qty": [10, 20],
        "Rate": [1.25, 2.5],
    })
    write_xlsx(target, source_df, sheet="Sheet1")
    loaded = read_excel_data(target, sheet_name="Sheet1")
    assert list(loaded["ID"]) == ["0001", "0002"]
    assert loaded.loc[0, "Note"] == "hello\nworld"
    assert pd.isna(loaded.loc[1, "Note"])
    assert list(loaded["Qty"]) == [10, 20]

    # Exercise the streaming write_only=True path (>= 5,000 rows).
    streaming_target = tmp_path / "streaming_5k.xlsx"
    big_df = pd.DataFrame({
        "ID": [f"00{i:04d}" for i in range(5005)],
        "Note": ["a\r\nb" if i == 0 else None if i == 1 else "ok" for i in range(5005)],
        "Qty": list(range(5005)),
    })
    write_xlsx(streaming_target, big_df, sheet="Sheet1")
    big_loaded = read_excel_data(streaming_target, sheet_name="Sheet1")
    assert len(big_loaded) == 5005
    assert big_loaded.loc[0, "ID"] == "000000"
    assert big_loaded.loc[0, "Note"] == "a\nb"
    assert pd.isna(big_loaded.loc[1, "Note"])
    assert big_loaded.loc[5004, "Qty"] == 5004
