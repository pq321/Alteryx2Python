import csv
import json
from pathlib import Path
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parity.migration import prepare_migration, resume_migration
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.tools.findreplace import findreplace_tool
from alteryx2python.workflow_generator import WorkflowBuilder


def test_findreplace_replaces_multiple_matches(workflow_context):
    targets = pd.DataFrame({"acct_holder": ["GLEN & ALLENS CO", "WOLFMAN CMPY"]})
    source = pd.DataFrame({"word": ["&", "CO", "CMPY"], "replacement": ["AND", "COMPANY", "COMPANY"]})

    output = findreplace_tool(
        {"Targets": targets, "Source": source},
        {
            "field_find": "acct_holder",
            "field_search": "word",
            "replace_found_field": "replacement",
            "find_mode": "FindAny",
            "replace_mode": "Replace",
            "replace_multiple_found": True,
        },
        workflow_context,
    )["Output"]

    assert output["acct_holder"].tolist() == ["GLEN AND ALLENS COMPANY", "WOLFMAN COMPANY"]


def test_findreplace_appends_lookup_fields_case_insensitive(workflow_context):
    targets = pd.DataFrame({"acct_holder": ["Colorado Department of Revenue", "WOLFMAN CO"]})
    source = pd.DataFrame({"gov_string": ["revenue", "treasury"], "gov_flag": ["Y", "Y"]})

    output = findreplace_tool(
        {"Targets": targets, "Source": source},
        {
            "field_find": "acct_holder",
            "field_search": "gov_string",
            "find_mode": "FindAny",
            "no_case": True,
            "replace_mode": "Append",
            "append_fields": ["gov_flag"],
        },
        workflow_context,
    )["Output"]

    assert output["gov_flag"].tolist() == ["Y", None]


def test_findreplace_appends_collision_with_next_free_suffix(workflow_context):
    targets = pd.DataFrame({"label": ["aa", "zz"], "alias": ["a", "c"], "alias2": ["b", "d"]})
    source = pd.DataFrame({"term": ["aa"], "alias": ["new"]})
    result = findreplace_tool(
        {"Targets": targets, "Source": source},
        {"field_find": "label", "field_search": "term", "find_mode": "FindAny",
         "replace_mode": "Append", "append_fields": ["alias"]},
        workflow_context,
    )["Output"]
    pd.testing.assert_frame_equal(result, targets.assign(alias3=pd.Series(["new", None], dtype=object)))


def test_findreplace_native_truth_table_reaches_independent_package(tmp_path):
    path = Path(__file__).parents[1] / "fixtures/native_contracts/findreplace_classic_2025_1.json"
    evidence = json.loads(path.read_text(encoding="utf-8"))
    builder = WorkflowBuilder()
    targets = builder.add_text_input(["label"], [["" if value is None else value] for value, in evidence["targets"]])
    source = builder.add_text_input(["term", "replacement"], evidence["lookup"], position=(54, 280))
    for filename, case in evidence["cases"].items():
        config = "".join(ET.tostring(item, encoding="unicode") for item in ET.fromstring(case["config"]))
        op = builder._node("FindReplace", config, (260, 80 * case["node_id"]))
        builder.connect(targets, op, target_anchor="Targets")
        builder.connect(source, op, target_anchor="Source")
        builder.connect(op, builder.add_csv_output(filename))
    workflow = tmp_path / "findreplace.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")

    case_dir = tmp_path / "case"
    prepare_migration(workflow, case_dir)
    result = resume_migration(case_dir)
    assert result["phase_one_vs_phase_two"] == result["standalone_execution"] == "match", result
    for filename, case in evidence["cases"].items():
        path = case_dir / "delivery/delivery-output" / filename
        with path.open(encoding="cp1252", newline="") as stream:
            assert list(csv.reader(stream)) == case["rows"], filename


@pytest.mark.parametrize(("find_mode", "replace_mode", "multiple", "message"), [
    ("FindEnd", "Replace", True, "unknown FindMode"),
    ("FindEntire", "Replace", True, "unknown FindMode"),
    ("typo", "Replace", True, "unknown FindMode"),
    (None, "Replace", True, "requires FindMode"),
    ("FindAny", None, True, "requires ReplaceMode"),
    ("FindAny", "Replace", False, "requires ReplaceMultipleFound"),
    ("FindAny", "Append", False, "No fields selected to append"),
])
def test_invalid_findreplace_configuration_survives_parse_and_blocks_both_phases(
    tmp_path, workflow_context, find_mode, replace_mode, multiple, message,
):
    builder = WorkflowBuilder()
    targets = builder.add_text_input(["label"], [["abc"]])
    lookup = builder.add_text_input(["term", "replacement"], [["abc", "xyz"]])
    fields = "<FieldFind>label</FieldFind><FieldSearch>term</FieldSearch><ReplaceFoundField>replacement</ReplaceFoundField>"
    if find_mode is not None:
        fields += f"<FindMode>{find_mode}</FindMode>"
    if replace_mode is not None:
        fields += f"<ReplaceMode>{replace_mode}</ReplaceMode>"
    if multiple:
        fields += '<ReplaceMultipleFound value="True" />'
    node_id = builder._node("FindReplace", fields, (250, 186))
    builder.connect(targets, node_id, target_anchor="Targets")
    builder.connect(lookup, node_id, target_anchor="Source")
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "invalid.yxmd")
    node = next(node for node in workflow.nodes if node.node_id == str(node_id))
    assert node.config["normalized"]["find_mode"] == (find_mode or "")
    assert any(message in warning for warning in workflow.warnings)
    with pytest.raises(ValueError, match=message):
        findreplace_tool(
            {"Targets": pd.DataFrame({"label": ["abc"]}),
             "Source": pd.DataFrame({"term": ["abc"], "replacement": ["xyz"]})},
            node.config["normalized"], workflow_context,
        )
    for generator in (ReadablePythonGenerator(), ModularPackageGenerator()):
        with pytest.raises(UnsupportedLowering, match=message):
            generator.generate(workflow)
