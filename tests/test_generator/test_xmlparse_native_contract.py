"""Designer 2025.1 Classic and AMP XMLParse output regressions."""

from pathlib import Path
import subprocess
import sys

import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


@pytest.mark.parametrize("optimization_level", [0, 2])
def test_xmlparse_native_shapes(tmp_path: Path, optimization_level: int):
    builder = WorkflowBuilder()
    source = builder.add_text_input(
        ["ID", "XmlText"],
        [[1, '<root> head <item code="a">  alpha  </item><item>beta<qty>4</qty> tail </item> end </root>'],
         [2, '<root><group><item> nested </item></group></root>'],
         [3, '<root><other /></root>']],
    )
    malformed = builder.add_text_input(
        ["ID", "XmlText"], [[1, "<root><item>before</item></root>"],
                            [2, "<root><bad></root>"], [3, "not XML"]]
    )

    def parse(label, input_id, options):
        node = builder._node("XMLParse", "<XMLField>XmlText</XMLField>" + options, (400, 150))
        builder.connect(input_id, node)
        sink = builder.add_csv_output(label + ".csv")
        builder.connect(node, sink)
        return f"output_{sink}"

    root = parse("root", source, '<ParseRoot value="True"/>')
    outer = parse("outer", source, '<ParseRoot value="True"/><ChildValues value="False"/><OuterXML value="True"/>')
    explicit = parse("explicit", source, '<XMLElement>item</XMLElement><OuterXML value="True"/>')
    missing = parse("missing", source, '<XMLElement>missing</XMLElement><OuterXML value="True"/>')
    auto = parse("auto", source, "")
    ignored = parse("ignored", malformed, '<ParseRoot value="True"/><IgnoreErrors value="True"/>')
    workflow = tmp_path / "xmlparse.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    ir = XmlWorkflowParser().parse(workflow)
    ModularPackageGenerator().generate(ir, optimization_level=optimization_level).write(tmp_path / "target_package")
    check = f"""
from pathlib import Path
import sys
import pandas as pd
sys.path.insert(0, str(Path.cwd()))
from target_package import runner
from target_package.io_utils import load_config

expected = {{
    {root!r}: (["root", "item", "item_code", "item_2", "group", "other"],
              [[" head  end ", "  alpha  ", "a", "beta tail ", None, None],
               ["", None, None, None, "", None], ["", None, None, None, None, ""]]),
    {outer!r}: (["root", "root_OuterXML"],
               [[" head  end ", '<root> head <item code="a">  alpha  </item><item>beta<qty>4</qty> tail </item> end </root>'],
                ["", "<root><group><item> nested </item></group></root>"],
                ["", "<root><other/></root>"]]),
    {explicit!r}: (["item", "code", "item_OuterXML", "qty", "qty_OuterXML"],
                  [["  alpha  ", "a", '<item code="a">  alpha  </item>', None, None],
                   ["beta tail ", None, "<item>beta<qty>4</qty> tail </item>", "4", "<qty>4</qty>"],
                   [" nested ", None, "<item> nested </item>", None, None],
                   [None, None, None, None, None]]),
    {missing!r}: (["missing"], [[None], [None], [None]]),
    {auto!r}: (["item", "code", "qty"], [["  alpha  ", "a", None], ["beta tail ", None, "4"],
                                        [" nested ", None, None], [None, None, None]]),
    {ignored!r}: (["root", "item", "bad"], [["", "before", None], [None, None, None], [None, None, None]]),
}}
write_output = runner.write_output_table
observed = set()
def verify(frame, config, key, **kwargs):
    fields, values = expected[key]
    assert frame.columns.tolist() == ["ID", "XmlText", *fields]
    rows = [[None if pd.isna(value) else value for value in row]
            for row in frame[fields].itertuples(index=False, name=None)]
    assert rows == values, (key, rows, values)
    observed.add(key)
    return write_output(frame, config, key, **kwargs)

runner.write_output_table = verify
runner.run_pipeline(load_config(output_dir=Path.cwd() / "outputs"))
assert observed == expected.keys()
assert not any(name.startswith("alteryx2python") for name in sys.modules)
"""
    result = subprocess.run([sys.executable, "-I", "-c", check], cwd=tmp_path, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert 'No XML Elements named "missing" were found.' in result.stderr
