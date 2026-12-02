import importlib

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_tool_node
from alteryx2python.tools.registry import TOOL_REGISTRY
from alteryx2python.workflow_generator import WorkflowBuilder


@pytest.fixture(params=[0, 2], ids=["O0", "O2"])
def run_both(request, tmp_path, monkeypatch):
    def run(builder, tool, data, anchor="Output"):
        source = builder._node("DbFileInput", '<File FileFormat="25">feed.xlsx|||Sheet1</File>', (20, 40))
        builder.connect(source, tool)
        builder.connect(tool, builder.add_csv_output("result.csv"), source_anchor=anchor)
        workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "drift.yxmd")
        node = next(node for node in workflow.nodes if node.node_id == str(tool))
        phase_one = run_tool_node(
            TOOL_REGISTRY.get(node.tool_type), {"Input": data}, node.config["normalized"], WorkflowContext(),
        ).outputs[anchor]

        artifact = ModularPackageGenerator().generate(workflow, optimization_level=request.param)
        package = tmp_path / f"batch_c_{tmp_path.name}"
        artifact.write(package)
        monkeypatch.syspath_prepend(str(tmp_path))
        phase_two = importlib.import_module(package.name).transform({f"input_{source}": data})
        pd.testing.assert_frame_equal(phase_one, phase_two)
        return phase_two

    return run


def test_formula_coerces_mixed_arithmetic_and_compares_case_insensitively(run_both):
    data = pd.DataFrame({
        "Qty": pd.Series([2, "2", None], dtype=object),
        "Desk": ["Z", "a", None],
        "OtherDesk": ["b", "B", "a"],
    })
    builder = WorkflowBuilder()
    tool = builder.add_formula([
        ("Added", "V_WString", "12", '[Qty] + "1"'),
        ("Difference", "Int32", "4", '[Qty] - "1"'),
        ("SameQty", "Bool", "1", "[Qty] = 2"),
        ("BeforeB", "Bool", "1", '"b" > [Desk]'),
        ("BeforeOther", "Bool", "1", "[Desk] < [OtherDesk]"),
    ])
    result = run_both(builder, tool, data)
    assert result["Added"].tolist() == ["3", "21", "1"]
    assert result["Difference"].tolist() == [1, 1, pd.NA]
    assert result["SameQty"].tolist() == [True, True, False]
    assert result["BeforeB"].tolist() == result["BeforeOther"].tolist() == [False, True, False]


@pytest.mark.parametrize("expression, expected", [
    ('[Desk] < "b"', ["a", "A"]),
    ('([Qty] + "1") = 3 AND [Desk] < "b"', ["A"]),
], ids=["string-order", "mixed-numeric"])
def test_filter_uses_mixed_numeric_comparison_and_string_ordering(run_both, expression, expected):
    data = pd.DataFrame({"Qty": pd.Series([2, "2", 2], dtype=object), "Desk": ["Z", "a", "A"]})
    builder = WorkflowBuilder()
    tool = builder.add_filter(expression)
    assert run_both(builder, tool, data, "True")["Desk"].tolist() == expected


def test_formula_only_evaluates_selected_branches(run_both):
    data = pd.DataFrame({"UseValue": [False, True], "RawValue": ["N/A", "2"]})
    builder = WorkflowBuilder()
    tool = builder.add_formula([
        ("Conditional", "Int32", "4", "IF [UseValue] THEN -[RawValue] ELSE 0 ENDIF"),
        ("Ratio", "Double", "8", "IF [UseValue] THEN 10 / [RawValue] ELSE 0 ENDIF"),
        ("ElseIf", "Int32", "4", "IF ![UseValue] THEN 7 ELSEIF 10 / [RawValue] > 0 THEN 8 ELSE 9 ENDIF"),
        ("Conjunction", "Bool", "1", "[UseValue] AND 10 / [RawValue] > 0"),
        ("Disjunction", "Bool", "1", "![UseValue] OR 10 / [RawValue] < 0"),
    ])
    result = run_both(builder, tool, data)
    assert result["Conditional"].tolist() == [0, -2]
    assert result["Ratio"].tolist() == [0.0, 5.0]
    assert result["ElseIf"].tolist() == [7, 8]
    assert result["Conjunction"].tolist() == [False, True]
    assert result["Disjunction"].tolist() == [True, False]


def test_formula_regex_replace_accepts_null_arguments(run_both):
    data = pd.DataFrame({"Memo": ["aBa", None, ""]})
    builder = WorkflowBuilder()
    tool = builder.add_formula([
        ("NullPattern", "V_WString", "24", 'REGEX_Replace([Memo], Null(), "X")'),
        ("NullReplacement", "V_WString", "24", 'REGEX_Replace([Memo], "a", Null())'),
    ])
    result = run_both(builder, tool, data)
    assert result["NullPattern"].isna().all()
    assert result["NullReplacement"].tolist() == ["B", "", ""]


@pytest.mark.parametrize("legacy", [False, True], ids=["native-methods", "legacy-method"])
def test_crosstab_resolves_all_configured_fields_case_insensitively(run_both, legacy):
    data = pd.DataFrame({"DESK": ["Rates", "Rates", "Rates"], "METRIC": ["PnL", "PnL", "Risk"], "VALUE": [2, 3, 7]})
    builder = WorkflowBuilder()
    if legacy:
        tool = builder._node(
            "CrossTab",
            '<GroupFields><Field field="Desk" /></GroupFields><HeaderField field="Metric" /><DataField field="Value" />',
            (250, 186),
        )
    else:
        tool = builder.add_crosstab("Desk", "Metric", "Value", method="Sum")
    result = run_both(builder, tool, data)
    assert result.to_dict("records") == [{"Desk": "Rates", "PnL": 2 if legacy else 5, "Risk": 7}]


def test_regex_match_requires_a_whole_match_and_preserves_nulls(run_both):
    data = pd.DataFrame({"Memo": ["a1", "prefix a1", "a1 a2", "", None]})
    builder = WorkflowBuilder()
    tool = builder.add_regex("Memo", r"a\d", method="Match")
    result = run_both(builder, tool, data)
    assert result["Memo_Matched"].tolist() == [True, False, False, False, pd.NA]


@pytest.mark.parametrize("copy_unmatched", [True, False])
def test_regex_replace_expands_all_matches_and_respects_copy_unmatched(run_both, copy_unmatched):
    data = pd.DataFrame({"Memo": ["before a1 / a2 after", "plain", "", None]})
    builder = WorkflowBuilder()
    tool = builder._node(
        "RegEx",
        '<Field>Memo</Field><RegExExpression value="a([0-9])" /><Method>Replace</Method>'
        f'<Replace expression="[$1]"><CopyUnmatched value="{copy_unmatched}" /></Replace>',
        (250, 186),
    )
    result = run_both(builder, tool, data)
    expected = ["before [1] / [2] after", "plain"] if copy_unmatched else ["[1][2]", ""]
    assert result["Memo"].iloc[:3].tolist() == [*expected, ""]
    assert pd.isna(result["Memo"].iloc[3])


@pytest.mark.parametrize("mask, valid, canonical", [
    ("Month dd, yyyy", "February 29, 2024", "2024-02-29"),
    ("yyyy-MM-dd HH:mm:ss", "2024-02-29 13:14:15", "2024-02-29 13:14:15"),
], ids=["english-date", "combined-mask"])
def test_datetime_parses_temporal_masks_and_returns_null_for_invalid_text(run_both, mask, valid, canonical):
    data = pd.DataFrame({"Raw": [valid, "February 30, 2024", "", None]})
    builder = WorkflowBuilder()
    tool = builder._node(
        "DateTime",
        '<IsFrom value="False" /><InputFieldName>Raw</InputFieldName>'
        f'<Language>English</Language><Format>{mask}</Format><OutputFieldName>Parsed</OutputFieldName>',
        (250, 186),
    )
    result = run_both(builder, tool, data)
    assert result["Parsed"].iloc[0] == canonical
    assert result["Parsed"].iloc[1:].isna().all()


def test_datetime_formats_combined_mask(run_both):
    data = pd.DataFrame({"Raw": ["2024-02-29 13:14:15", "invalid", None]})
    builder = WorkflowBuilder()
    tool = builder.add_datetime("Raw", "Formatted", "yyyy/MM/dd HH:mm:ss")
    result = run_both(builder, tool, data)
    assert result["Formatted"].iloc[0] == "2024/02/29 13:14:15"
    assert result["Formatted"].iloc[1:].isna().all()


@pytest.mark.parametrize("grouped", [False, True], ids=["sequence", "grouped-sequence"])
def test_string_recordid_pads_values_and_restarts_for_each_group(run_both, grouped):
    data = pd.DataFrame({"Desk": ["Rates", "FX", "Rates"]}, index=[10, 20, 30])
    builder = WorkflowBuilder()
    groups = '<GroupFields><Field name="Desk" /></GroupFields>' if grouped else ""
    tool = builder._node(
        "RecordID",
        "<FieldName>ID</FieldName><StartValue>7</StartValue><FieldType>String</FieldType>"
        f"<FieldSize>6</FieldSize><Position>0</Position>{groups}",
        (250, 186),
    )
    result = run_both(builder, tool, data)
    assert list(result.columns) == ["ID", "Desk"]
    expected = ["000007", "000007", "000008"] if grouped else ["000007", "000008", "000009"]
    assert result["ID"].tolist() == expected
