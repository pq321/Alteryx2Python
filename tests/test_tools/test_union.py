from decimal import Decimal
import subprocess
import sys

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.tool_parsers.union_parser import parse_union_config
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.tools.union import union_tool
from alteryx2python.workflow_generator import WorkflowBuilder


def test_union_by_name_all_outputs_combined_rows(workflow_context):
    first = pd.DataFrame({"RecordID": [1], "Value": ["EQ"]})
    second = pd.DataFrame({"Value": ["BUYER-1"], "TargetField": ["Buyer_ID"]})

    result = union_tool(
        {"Input": first, "Input_2": second},
        {"mode": "ByName", "by_name_output_mode": "All"},
        workflow_context,
    )

    assert list(result["Output"].columns) == ["RecordID", "Value", "TargetField"]
    assert result["Output"].to_dict("records") == [
        {"RecordID": 1.0, "Value": "EQ", "TargetField": None},
        {"RecordID": None, "Value": "BUYER-1", "TargetField": "Buyer_ID"},
    ]


def _byname_workflow(tmp_path, *, error_mode="Warning", output_mode="All", matching_fields=False):
    builder = WorkflowBuilder()
    first = builder.add_text_input(["Code"], [["A"]])
    second = (
        builder.add_text_input(["Code"], [["B"]]) if matching_fields
        else builder.add_text_input(["Code", "Extra"], [["B", "value"]])
    )
    union = builder._node(
        "Union",
        f"<Mode>ByName</Mode><ByName_ErrorMode>{error_mode}</ByName_ErrorMode>"
        f"<ByName_OutputMode>{output_mode}</ByName_OutputMode>",
        (250, 150),
    )
    builder.connect(first, union)
    builder.connect(second, union)
    builder.connect(union, builder.add_csv_output("union.csv"))
    source = tmp_path / "union.yxmd"
    source.write_text(builder.render(), encoding="utf-8")
    return XmlWorkflowParser().parse(source), str(union)


@pytest.mark.parametrize("error_mode, output_mode, matching_fields, expected_columns", [
    ("Warning", "All", False, ["Code", "Extra"]),
    ("Ignore", "Subset", False, ["Code"]),
    ("Error", "All", False, None),
    ("Error", "All", True, ["Code"]),
])
def test_union_by_name_field_policy_both_phases(
    tmp_path, workflow_context, error_mode, output_mode, matching_fields, expected_columns,
):
    workflow, union = _byname_workflow(
        tmp_path, error_mode=error_mode, output_mode=output_mode, matching_fields=matching_fields,
    )
    message = "Union inputs have different fields"
    if expected_columns is None:
        with pytest.raises(ValueError, match=message):
            run_workflow_graph(workflow, workflow_context)
    else:
        phase_one = run_workflow_graph(workflow, workflow_context)
        assert list(phase_one.node_results[union].outputs["Output"].columns) == expected_columns
    package = tmp_path / "package"
    ModularPackageGenerator().generate(workflow).write(package)
    destination = tmp_path / "output"
    result = subprocess.run(
        [sys.executable, "-I", str(package), "--output-dir", str(destination)],
        capture_output=True, text=True, check=False,
    )

    if expected_columns is None:
        assert result.returncode != 0
        assert message in result.stderr
        assert not (destination / "union.csv").exists()
        return
    assert result.returncode == 0, result.stderr
    output = pd.read_csv(destination / "union.csv")
    assert list(output.columns) == expected_columns
    assert output["Code"].tolist() == ["A", "B"]
    assert (message in workflow_context.warnings) == (error_mode == "Warning")
    assert (message in result.stderr) == (error_mode == "Warning")


@pytest.mark.parametrize("options, invalid_field", [
    ({"output_mode": "Combine"}, "ByName_OutputMode"),
    ({"error_mode": "Warn"}, "ByName_ErrorMode"),
])
def test_union_rejects_unknown_by_name_enums(tmp_path, workflow_context, options, invalid_field):
    workflow, _ = _byname_workflow(tmp_path, **options)
    with pytest.raises(ValueError, match=invalid_field):
        run_workflow_graph(workflow, workflow_context)
    with pytest.raises(UnsupportedLowering, match=invalid_field):
        ModularPackageGenerator().generate(workflow)
    with pytest.raises(UnsupportedLowering, match=invalid_field):
        ReadablePythonGenerator().generate(workflow)


def test_union_by_pos_uses_expected_output_schema(workflow_context):
    first = pd.DataFrame({"Field1": ["a"]})
    second = pd.DataFrame({"Concat_Field1": ["b"]})

    result = union_tool(
        {"Input": first, "Input_2": second},
        {
            "mode": "ByPos",
            "expected_output_schema": {"fields": [{"name": "Concat_Field1"}]},
        },
        workflow_context,
    )

    assert list(result["Output"].columns) == ["Concat_Field1"]
    assert result["Output"]["Concat_Field1"].tolist() == ["a", "b"]


def test_union_honors_configured_output_order(workflow_context):
    first = pd.DataFrame({"Field1": ["body"]})
    second = pd.DataFrame({"Field1": ["header"]})

    result = union_tool(
        {"Input": first, "Input_2": second},
        {
            "mode": "ByPos",
            "output_order": ["#1", "#2"],
            "input_connection_names": {"Input": "#2", "Input_2": "#1"},
        },
        workflow_context,
    )

    assert result["Output"]["Field1"].tolist() == ["header", "body"]


@pytest.mark.parametrize("mode", ["Manual", "ManualDelayed"])
def test_union_manual_reads_saved_connection_mapping(mode, workflow_context):
    config = parse_union_config({
        "Mode": mode,
        "MultiMetaInfo": {"MetaInfo": [
            {"attributes": {"name": "#1"}, "RecordInfo": {"Field": [
                {"attributes": {"name": "Name", "column": "1"}},
                {"attributes": {"name": "Quantity", "column": "2"}},
            ]}},
            {"attributes": {"name": "#2"}, "RecordInfo": {"Field": [
                {"attributes": {"name": "Count", "column": "2"}},
            ]}},
        ]},
    }).normalized_config
    config["input_connection_names"] = {"Input": "#1", "Input_2": "#2"}

    result = union_tool(
        {"Input": pd.DataFrame({"Name": ["one"], "Quantity": [5]}),
         "Input_2": pd.DataFrame({"Count": [7]})},
        config,
        workflow_context,
    )["Output"]

    assert result.to_dict("records") == [
        {"Name": "one", "Quantity": 5},
        {"Name": None, "Quantity": 7},
    ]
    assert isinstance(result.at[1, "Quantity"], int)

@pytest.mark.parametrize("mode", ["ByName", "ByPos", "Manual"])
def test_union_promotes_mixed_keys_to_text_before_stacking(mode, workflow_context):
    right_name = "code" if mode == "ByName" else "lookup"
    left = pd.DataFrame({"code": pd.Series([123, 9007199254740993, None], dtype="Int64")})
    right = pd.DataFrame({right_name: ["00123", "", "ABC"]})
    config = {"mode": mode}
    if mode == "Manual":
        config["manual_inputs"] = {
            "#1": [{"column": 1, "name": "code"}],
            "#2": [{"column": 1, "name": right_name}],
        }

    output = union_tool({"Input": left, "Input_2": right}, config, workflow_context)["Output"]

    assert output["code"].tolist() == ["123", "9007199254740993", None, "00123", "", "ABC"]
    assert left["code"].iloc[0] == 123


def test_union_uses_text_declaration_on_empty_input(workflow_context):
    numbers = pd.DataFrame({"code": [123], "quantity": [10]})
    text = pd.DataFrame({"code": pd.Series(dtype=object), "quantity": pd.Series(dtype="int64")})
    text.attrs["alteryx_schema"] = [{"name": "code", "type": "V_WString", "size": 30}]

    output = union_tool({"Input": numbers, "Input_2": text}, {"mode": "ByName"}, workflow_context)["Output"]

    assert output.to_dict("records") == [{"code": "123", "quantity": 10}]
    assert output.attrs["alteryx_schema"] == [{"name": "code", "type": "V_WString", "size": 30}]

def test_union_formats_values_using_designer_text_widths(workflow_context):
    numeric = pd.DataFrame({
        "integer": pd.Series([-2147483648], dtype="Int32"),
        "fraction": pd.Series([1.23456789], dtype="float32"),
        "exponent": [1e20],
        "decimal": [Decimal("123.2500")],
        "flag": [False],
    })
    declarations = [("integer", "Int32", 4), ("fraction", "Float", 4), ("exponent", "Double", 8),
                    ("decimal", "FixedDecimal", "16.4"), ("flag", "Bool", 1)]
    numeric.attrs["alteryx_schema"] = [
        {"name": name, "type": kind, "size": size} for name, kind, size in declarations
    ]
    text = pd.DataFrame({column: ["X"] for column in numeric})
    text.attrs["alteryx_schema"] = [{"name": column, "type": "String", "size": 1} for column in text]

    output = union_tool({"Input": numeric, "Input_2": text}, {"mode": "ByName"}, workflow_context)["Output"]

    assert output.iloc[0].tolist() == ["-214748364", "1.234568", "1.e+20", "123.2500", "False"]
    assert [(field["type"], field["size"]) for field in output.attrs["alteryx_schema"]] == [
        ("V_String", 10), ("V_String", 13), ("V_String", 23), ("V_String", 16), ("V_String", 5),
    ]
