import pandas as pd
import pytest

from alteryx2python.tools.joinmultiple import joinmultiple_tool
from alteryx2python.tools.select import project_select


def test_joinmultiple_joins_by_fields(workflow_context):
    output = joinmultiple_tool(
        {
            "Input": pd.DataFrame({"Name": ["Ada", "Grace"], "A": [1, 2]}),
            "Input_2": pd.DataFrame({"Name": ["Ada"], "B": [3]}),
            "Input_3": pd.DataFrame({"Name": ["Ada"], "C": [4]}),
        },
        {
            "joins": [
                {"connection": "#1", "fields": ["Name"]},
                {"connection": "#2", "fields": ["Name"]},
                {"connection": "#3", "fields": ["Name"]},
            ]
        },
        workflow_context,
    )["Output"]

    assert len(output.index) == 1
    assert list(output) == ["Name", "A", "Input_#2_Name", "B", "Input_#3_Name", "C"]
    assert output.loc[0, "Name"] == "Ada"
    assert output.loc[0, "C"] == 4


def test_joinmultiple_joins_by_record_position(workflow_context):
    output = joinmultiple_tool(
        {
            "Input": pd.DataFrame({"Name": ["Ada"]}),
            "Input_2": pd.DataFrame({"Score": [3]}),
        },
        {"join_by_record_position": True},
        workflow_context,
    )["Output"]

    assert output.to_dict("records") == [{"Name": "Ada", "Score": 3}]


@pytest.mark.parametrize("other, expected", [
    ({"selected": False}, {"B/S": "Buy"}),
    ({"rename": "Side"}, {"B/S": "Buy", "Side": "Sell"}),
    ({"selected": True}, {"Input_#1_B/S": "Buy", "b/s": "Sell"}),
])
def test_joinmultiple_qualifies_only_live_collisions(workflow_context, other, expected):
    output = joinmultiple_tool(
        {"Input": pd.DataFrame({"B/S": ["Buy"]}), "Input_2": pd.DataFrame({"b/s": ["Sell"]})},
        {"join_by_record_position": True, "output_join_only": False,
         "expected_output_schema": {"fields": [{"name": "Input_#1_B/S"}, {"name": "B/S"}]},
         "select_fields": [
             {"source": "Input_#1_B/S", "rename": "Input_#1_B/S", "explicit_rename": True},
             {"source": "Input_#2_B/S", **other},
         ]}, workflow_context,
    )["Output"]
    assert output.to_dict("records") == [expected]


def test_select_qualified_reference_requires_matching_join_input(workflow_context):
    frame = joinmultiple_tool(
        {"Input": pd.DataFrame({"B/S": ["Buy"]}), "Input_2": pd.DataFrame({"B/S": ["Sell"]})},
        {"join_by_record_position": True, "output_join_only": True,
         "select_fields": [{"source": "Input_#1_B/S", "selected": False}, {"source": "*Unknown"}]},
        workflow_context,
    )["Output"]
    assert project_select(frame, ["Input_#2_b/s"]).to_dict("records") == [{"B/S": "Sell"}]
    for source in (frame, pd.DataFrame({"B/S": ["Buy"]})):
        with pytest.raises(KeyError, match="Input_#1_B/S"):
            project_select(source, ["Input_#1_B/S"])


def test_joinmultiple_all_rows_aligns_keys_from_later_inputs(workflow_context):
    result = joinmultiple_tool(
        {
            "Input": pd.DataFrame({"key": ["A"], "shared": ["first"]}),
            "Input_2": pd.DataFrame({"key": ["B"], "shared": ["second"]}),
            "Input_3": pd.DataFrame({"key": ["B"], "score": [10]}),
        },
        {
            "output_join_only": False,
            "joins": [{"connection": f"#{index}", "fields": ["key"]} for index in range(1, 4)],
            "select_fields": [
                {"source": "Input_#2_key", "selected": False},
                {"source": "Input_#3_key", "selected": False},
                {"source": "*Unknown", "selected": True},
            ],
        },
        workflow_context,
    )["Output"]

    assert list(result.columns) == ["key", "shared", "Input_#2_shared", "score"]
    assert result.astype(object).where(result.notna(), None).values.tolist() == [
        ["A", "first", None, None],
        [None, None, "second", 10],
    ]
