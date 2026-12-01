"""RegEx and DateTime rules calibrated against Designer 2025.1 Classic and AMP."""

from pathlib import Path
import subprocess
import sys

import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


@pytest.mark.parametrize("optimization_level", [0, 2])
def test_regex_datetime_designer_2025_1(tmp_path: Path, optimization_level: int):
    builder = WorkflowBuilder()
    source = builder.add_text_input(
        ["ID", "Raw", "DateText"], [[1, "a", "February 03, 2024"], [2, "alpha", "bad date"], [3, "z", "x"]]
    )
    label = builder.add_formula(
        [("Label", "V_String", "64", 'IF [ID]=3 THEN Null() ELSE [Raw] ENDIF')]
    )
    builder.connect(source, label)

    def add_tool(tool, config, input_node, filename):
        node = builder._node(tool, config, (400, 100))
        builder.connect(input_node, node)
        output_node = builder.add_csv_output(filename + ".csv")
        builder.connect(node, output_node)
        return node, f"output_{output_node}"

    _, match = add_tool("RegEx", '<Field>Label</Field><RegExExpression value="^a"/><Method>Match</Method>'
                        '<Match><Field>Matched</Field><ErrorUnmatched value="False"/></Match>', label, "match")
    replacements = {}
    for copy_unmatched in (True, False):
        _, result = add_tool(
            "RegEx", '<Field>Label</Field><RegExExpression value="(a)"/><Method>Replace</Method>'
            f'<Replace expression="$1X"><CopyUnmatched value="{copy_unmatched}"/></Replace>',
            label, f"replace_{copy_unmatched}",
        )
        replacements[copy_unmatched] = result
    date, parsed = add_tool(
        "DateTime", '<IsFrom value="False"/><InputFieldName>DateText</InputFieldName><Language>English</Language>'
        '<Format>Month dd, yyyy</Format><OutputFieldName>Parsed</OutputFieldName>', source, "parse",
    )
    _, formatted = add_tool(
        "DateTime", '<IsFrom value="True"/><InputFieldName>Parsed</InputFieldName><Language>English</Language>'
        '<Format>yyyy-MM-dd</Format><OutputFieldName>Formatted</OutputFieldName>', date, "format",
    )
    source_path = tmp_path / "regex_datetime.yxmd"
    source_path.write_text(builder.render(), encoding="utf-8")
    ir = XmlWorkflowParser().parse(source_path)
    ModularPackageGenerator().generate(ir, optimization_level=optimization_level).write(tmp_path / "target_package")
    script = f"""
from pathlib import Path
import sys
import pandas as pd
sys.path.insert(0, str(Path.cwd()))
from target_package import runner
from target_package.io_utils import load_config

expected = {{
    {match!r}: ("Matched", [True, False, None]),
    {replacements[True]!r}: ("Label", ["aX", "aXlphaX", None]),
    {replacements[False]!r}: ("Label", ["aX", "aXaX", None]),
    {parsed!r}: ("Parsed", ["2024-02-03", None, None]),
    {formatted!r}: ("Formatted", ["2024-02-03", None, None]),
}}
write_output = runner.write_output_table
observed = set()
def verify_output(frame, config, key, **kwargs):
    column, oracle = expected[key]
    actual = [None if pd.isna(value) else value for value in frame[column]]
    assert actual == oracle, (key, actual, oracle)
    observed.add(key)
    return write_output(frame, config, key, **kwargs)

runner.write_output_table = verify_output
runner.run_pipeline(load_config(output_dir=Path.cwd() / "outputs"))
assert observed == expected.keys()
assert not any(name.startswith("alteryx2python") for name in sys.modules)
"""
    completed = subprocess.run([sys.executable, "-I", "-c", script], cwd=tmp_path, text=True, capture_output=True)
    assert completed.returncode == 0, completed.stderr
