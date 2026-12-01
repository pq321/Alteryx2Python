"""Exercise the generated adapter boundary without importing the compiler at runtime."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


@pytest.mark.parametrize("level", [0, 2])
def test_generated_adapters_and_source_mapping(tmp_path: Path, level: int):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Amount"], [[10], [15]])
    formula = builder.add_formula([("Adjusted", "Int32", "4", "[Amount] + 1")])
    sink = builder.add_csv_output("result.csv")
    builder.connect(source, formula)
    builder.connect(formula, sink)
    workflow = tmp_path / "list.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    artifact = ModularPackageGenerator().generate(XmlWorkflowParser().parse(workflow), optimization_level=level)
    artifact.write(tmp_path / "generated")
    entry = next(item for item in artifact.manifest["nodes"] if item["node_id"] == str(formula))
    assert entry["file"] == "transforms.py"
    assert artifact.files[entry["file"]].splitlines()[entry["line"] - 1].startswith(f"def {entry['function']}(")
    assert "result.csv" not in artifact.files["transforms.py"]
    assert json.loads(artifact.files["config.yaml"])["profile"]["adapter"] == "local_fs"

    worker = f"""
import sys
from pathlib import Path
import pandas as pd
sys.path.insert(0, str(Path.cwd()))
from generated.io_utils import load_config
from generated.pipeline import run_pipeline

class MemoryAdapter:
    def read_table(self, section, key, label):
        assert section == "references"
        return pd.DataFrame({{"Amount": [4, 7]}})

    def write_table(self, frame, key, label):
        assert frame["Adjusted"].tolist() == [5, 8]
        return "memory/" + key

traces = []
config = load_config()
config["profile"] = {{"adapter": "local_fs"}}
results = run_pipeline(config, adapter=MemoryAdapter(){', trace_hook=lambda node, anchor, frame: traces.append((node, anchor))' if level == 0 else ''})
assert list(results["outputs"].values()) == ["memory/output_{sink}"]
assert traces == {[(str(source), "Output"), (str(formula), "Output")] if level == 0 else []!r}
assert not any(name.startswith("alteryx2python") for name in sys.modules)
config["profile"] = {{"adapter": "fabric_onelake", "options": {{"workspace": "w", "lakehouse": "l"}}}}
try:
    run_pipeline(config)
except NotImplementedError as error:
    assert "Bind OneLake table" in str(error)
else:
    raise AssertionError("The Fabric scaffold did not report missing bindings")
"""
    result = subprocess.run([sys.executable, "-I", "-c", worker], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
