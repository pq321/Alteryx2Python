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


def test_cached_columns_do_not_reserve_renames_and_live_columns_return(workflow_context):
    inputs = {"Input": pd.DataFrame({"BICCODE": ["L"], "stamm": ["A"]}),
              "Input_2": pd.DataFrame({"BICCODE": ["R"]}),
              "Input_3": pd.DataFrame({"BICCODE": ["M"]})}
    cfg = {"join_by_record_position": True, "order_changed": True, "select_fields": [
        {"source": "Input_#2_biccode", "rename": "CP", "explicit_rename": True},
        {"source": "Input_#1_OLD", "rename": "CP"},
        {"source": "Input_#1_CUSTOMER NO", "rename": "stamm", "selected": False},
        {"source": "Input_#1_PRODUCT CODE", "rename": "Product"},
        {"source": "Input_#3_BICCODE", "rename": "Region"},
        {"source": "*Unknown"},
    ]}
    with pytest.warns(RuntimeWarning, match="OLD -> CP.*PRODUCT CODE -> Product") as warnings:
        out = joinmultiple_tool(inputs, cfg, workflow_context)["Output"]
    assert "CUSTOMER NO" not in str(warnings[0].message)
    assert list(out) == ["CP", "Region", "BICCODE", "stamm"]
    assert out.iloc[0].tolist() == ["R", "M", "L", "A"]
    inputs["Input"]["PRODUCT CODE"] = "New"
    with pytest.warns(RuntimeWarning, match="OLD"):
        assert joinmultiple_tool(inputs, cfg, workflow_context)["Output"]["Product"].tolist() == ["New"]
    inputs["Input"]["OLD"] = "Now live"
    with pytest.raises(ValueError, match="Duplicate JoinMultiple output name: CP"):
        joinmultiple_tool(inputs, cfg, workflow_context)


@pytest.mark.parametrize("sizes, mode, expected", [
    ((4, 2, 2), "Error", 16), ((20, 1, 1), "Error", 20), ((3, 3, 2), "Error", None),
    ((5, 4, 1), "Error", None), ((3, 3, 2), "Warn", 18), ((3, 3, 2), "Allow", 18),
])
def test_multidimensional_limit_is_per_matching_group(workflow_context, sizes, mode, expected):
    inputs = {port: pd.DataFrame({"K": ["x"] * size + ["y"], f"v{i}": range(size + 1)})
              for i, (port, size) in enumerate(zip(("Input", "Input_2", "Input_3"), sizes))}
    cfg = {"cartesian_mode": mode, "output_join_only": False,
           "joins": [{"connection": f"#{i}", "fields": ["K"]} for i in range(1, 4)]}
    if expected is None:
        with pytest.raises(ValueError, match="multidimensional groups exceed 16"):
            joinmultiple_tool(inputs, cfg, workflow_context)
        return
    if mode == "Warn":
        with pytest.warns(RuntimeWarning, match="largest 18"):
            result = joinmultiple_tool(inputs, cfg, workflow_context)
    else:
        result = joinmultiple_tool(inputs, cfg, workflow_context)
    assert len(result["Output"]) == expected + 1


def test_three_way_composite_keys_follow_connection_order_and_nulls(workflow_context):
    inputs = {port: pd.DataFrame({"K": ["A", "A", None, "", "a"], "D": ["d"] * 5,
                                label: ["b", "a", "null", "empty", "lower"]})
              for port, label in zip(("Input", "Input_2", "Input_3"), ("C", "A1", "B"))}
    cfg = {"input_connection_names": {"Input": "#3", "Input_2": "#1", "Input_3": "#2"},
           "joins": [{"connection": f"#{i}", "fields": ["k", "D"]} for i in range(1, 4)],
           "output_join_only": False, "sorted_grouping": True}
    result = joinmultiple_tool(inputs, cfg, workflow_context)["Output"]
    assert result["C"].tolist() == ["null", "empty", *(["b"] * 4), *(["a"] * 4), "lower"]
    assert result["A1"].tolist()[2:10] == ["b", "b", "a", "a"] * 2
    assert result["B"].tolist()[2:10] == ["b", "a"] * 4
