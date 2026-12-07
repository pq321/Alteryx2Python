import subprocess
import sys

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.workflow_generator import WorkflowBuilder
from alteryx2python.yxdb_file import read_yxdb_frame
from alteryx2python.yxdb_writer import write_yxdb_table


@pytest.mark.parametrize("amp", [False, True], ids=["classic", "amp"])
def test_dynamic_yxdb_preserves_declared_fields_and_record_limit(tmp_path, amp):
    pytest.importorskip("yxdb")
    fields = [
        {"name": "key", "type": "Int32", "size": "4"},
        {"name": "text", "type": "V_WString", "size": "16"},
    ]
    for name, rows in (
        ("a.yxdb", [(4, None), (40, "over limit")]),
        ("b.yxdb", [(7, ""), (70, "over limit")]),
    ):
        frame = pd.DataFrame(rows, columns=["key", "text"], dtype=object)
        frame.attrs["alteryx_schema"] = fields
        write_yxdb_table(tmp_path / name, frame, amp=amp)

    builder = WorkflowBuilder()
    paths = builder.add_text_input(["path"], [["b.yxdb"], ["a.yxdb"], ["b.yxdb"]])
    reader = builder._node("DynamicInput", """
        <InputConfiguration><Configuration>
          <File FileFormat="19" RecordLimit="1" OutputFileName="FileNameWithExtension">a.yxdb</File>
        </Configuration></InputConfiguration>
        <Mode>ReadList</Mode><ReadList_Field>path</ReadList_Field><ReadList_Type>Path</ReadList_Type>
    """, (100, 50))
    sink = builder._node("DbFileOutput", '<File FileFormat="19">output.yxdb</File>', (200, 50))
    builder.connect(paths, reader)
    builder.connect(reader, sink)
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "dynamic.yxmd")
    expected = [(4, None, "a.yxdb"), (7, "", "b.yxdb")]

    result = run_workflow_graph(workflow, WorkflowContext())
    phase_one = result.node_results[str(reader)].outputs["Output"]
    assert list(phase_one.itertuples(index=False, name=None)) == expected
    assert [field["type"] for field in phase_one.attrs["alteryx_schema"]] == ["Int32", "V_WString", "V_WString"]
    assert list(read_yxdb_frame(tmp_path / "output.yxdb").itertuples(index=False, name=None)) == expected

    package = tmp_path / "package"
    artifact = ModularPackageGenerator().generate(workflow)
    artifact.write(package)
    target = tmp_path / "generated"
    execution = subprocess.run(
        [sys.executable, "-I", str(package), "--input-dir", str(tmp_path), "--output-dir", str(target)],
        capture_output=True, text=True, timeout=30,
    )
    assert execution.returncode == 0, execution.stderr
    generated = read_yxdb_frame(target / "output.yxdb")
    assert list(generated.itertuples(index=False, name=None)) == expected
    assert [field["type"] for field in generated.attrs["alteryx_schema"]] == ["Int32", "V_WString", "V_WString"]
