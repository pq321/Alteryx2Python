"""Exercise the Session 3 tools through isolated standalone compiler output."""
import json
from pathlib import Path
import subprocess
import sys
from xml.etree import ElementTree as ET

import pytest

from alteryx2python.expressions.functions import normalize_regex_pattern
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser


SCENARIOS = Path(__file__).parent / "fixtures" / "stress_s3"
GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "stress_s3" / "business_rows.json").read_text(
    encoding="utf-8"
))

CHECK_PACKAGE = """
from collections import Counter
from decimal import Decimal
import json
from pathlib import Path
import sys

import pandas as pd

sys.path.insert(0, str(Path.cwd()))
from target.io_utils import load_config
from target import runner

checks = json.loads(Path("checks.json").read_text(encoding="utf-8"))
seen = set()

def scalar(value):
    if pd.isna(value):
        return None
    if isinstance(value, Decimal):
        return format(value, "f")
    return value.item() if hasattr(value, "item") else value

write_output_table = runner.write_output_table

def verify_output(frame, config, key, **kwargs):
    label = Path(config["outputs"][key]["filename"]).stem
    check = checks.get(label)
    if check is not None:
        assert set(check.get("present", [])) <= set(frame.columns), label
        assert not set(check.get("absent", [])) & set(frame.columns), label
        for column in check.get("fixed_decimal", []):
            assert all(isinstance(value, Decimal) for value in frame[column].dropna()), label
        values = frame[check["columns"]]
        if "keys" in check:
            values = values[values.iloc[:, 0].isin(check["keys"])]
        actual = [tuple(scalar(cell) for cell in row) for row in values.itertuples(index=False, name=None)]
        expected = [tuple(row) for row in check["rows"]]
        assert Counter(actual) == Counter(expected), (label, actual, expected)
        seen.add(label)
    return write_output_table(frame, config, key, **kwargs)

runner.write_output_table = verify_output
runner.run_pipeline(load_config(output_dir=Path.cwd() / "actual"))
assert seen == set(checks)
assert not any(key == "alteryx2python" or key.startswith("alteryx2python.") for key in sys.modules)
"""



@pytest.mark.parametrize("scenario", sorted(GOLDEN))
@pytest.mark.parametrize("amp", [False, True], ids=["classic", "amp"])
@pytest.mark.parametrize("level", [0, 2])
def test_compiled_business_rows(tmp_path, scenario, amp, level):
    root = ET.parse(SCENARIOS / f"{scenario}.yxmd").getroot()
    root.find("Properties/RunWithE2").set("value", str(amp))
    (tmp_path / "checks.json").write_text(json.dumps(GOLDEN[scenario]), encoding="utf-8")
    workflow = tmp_path / "scenario.yxmd"
    workflow.write_bytes(ET.tostring(root, encoding="utf-8", xml_declaration=True))
    ir = XmlWorkflowParser().parse(workflow)
    ModularPackageGenerator().generate(ir, optimization_level=level).write(tmp_path / "target")
    result = subprocess.run([sys.executable, "-I", "-c", CHECK_PACKAGE], cwd=tmp_path,
                            capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    assert result.returncode == 0, result.stderr
    if scenario == "confirmation_parsing_stress":
        assert result.stderr.count("had too many parts to fit") == 1
        assert result.stderr.count("Text To Columns found excess delimiters") == 1
    expected_files = {
        Path(node.text).name for node in root.findall("./Nodes/Node/Properties/Configuration/File")
    }
    assert {path.name for path in (tmp_path / "actual").iterdir()} == expected_files


@pytest.mark.parametrize(("native", "python"), [
    (r"[A-Z](?<Account>\d+)", r"[A-Z](?P<Account>\d+)"),
    (r"\(\?<Literal>", r"\(\?<Literal>"),
    (r"[](?<abc>]", r"[](?<abc>]"),
    (r"(?<!REJECT )(?<=ID:)(?<Account>\d+)", r"(?<!REJECT )(?<=ID:)(?P<Account>\d+)"),
])
def test_regex_pattern_normalizes_only_named_group_syntax(native, python):
    assert normalize_regex_pattern(native) == python


@pytest.mark.parametrize("level", [0, 2])
def test_padleft_and_padright_preserve_nulls_and_pad_empty_strings(tmp_path, level):
    workflow = tmp_path / "pad_null.yxmd"
    workflow.write_text(
        """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput" />
      <Properties>
        <Configuration>
          <NumRows value="3" />
          <Fields><Field name="RowID" /><Field name="RefRaw" /></Fields>
          <Data>
            <r><c>1</c><c>42</c></r>
            <r><c>2</c><c>&lt;blank&gt;</c></r>
            <r><c>3</c><c /></r>
          </Data>
        </Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxTextInput" />
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxBasePluginsGui.Formula.Formula" />
      <Properties>
        <Configuration>
          <FormulaFields>
            <FormulaField field="Ref" type="V_WString" size="16" expression='IF [RefRaw] = "&lt;blank&gt;" THEN "" ELSE [RefRaw] ENDIF' />
            <FormulaField field="LeftPad" type="V_WString" size="16" expression='PadLeft([Ref], 6, "0")' />
            <FormulaField field="RightPad" type="V_WString" size="16" expression='PadRight([Ref], 6, "0")' />
          </FormulaFields>
        </Configuration>
      </Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxFormula" />
    </Node>
    <Node ToolID="3">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput" />
      <Properties>
        <Configuration><File FileFormat="0">out.csv</File></Configuration>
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
    ir = XmlWorkflowParser().parse(workflow)
    ModularPackageGenerator().generate(ir, optimization_level=level).write(tmp_path / "target")
    verify = """
from pathlib import Path
import sys
import pandas as pd

sys.path.insert(0, str(Path.cwd()))
from target.io_utils import load_config
from target import runner

captured = []
orig = runner.write_output_table
def hook(frame, config, key, **kwargs):
    captured.append(frame.copy())
    return orig(frame, config, key, **kwargs)

runner.write_output_table = hook
runner.run_pipeline(load_config(output_dir=Path.cwd() / "out"))
frame = captured[0]
def norm(v):
    return None if pd.isna(v) else str(v)
assert [norm(v) for v in frame["LeftPad"]] == ["000042", "000000", None], list(frame["LeftPad"])
assert [norm(v) for v in frame["RightPad"]] == ["420000", "000000", None], list(frame["RightPad"])
"""
    result = subprocess.run([sys.executable, "-I", "-c", verify], cwd=tmp_path,
                            capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    assert result.returncode == 0, result.stderr
