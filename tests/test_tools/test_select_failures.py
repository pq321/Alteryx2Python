from typing import cast

import pandas as pd
import pytest

from alteryx2python.comparison.schema_diff import ensure_fields_exist
from alteryx2python.tools.select import select_tool


def test_select_requires_input_anchor(workflow_context):
    with pytest.raises(KeyError, match="Input anchor"):
        select_tool(inputs={}, config={"select_fields": [{"source": "account"}]}, context=workflow_context)


def test_select_requires_dataframe_input(workflow_context):
    with pytest.raises(TypeError, match="DataFrame"):
        select_tool(
            inputs=cast(dict[str, pd.DataFrame], {"Input": [1, 2, 3]}),
            config={"select_fields": [{"source": "account"}]},
            context=workflow_context,
        )


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({}, "non-empty select_fields list"),
        ({"select_fields": []}, "non-empty select_fields list"),
        ({"select_fields": ["account"]}, "dictionary"),
        ({"select_fields": [{}]}, "source field"),
    ],
)
def test_select_validates_config_shape(config, message, sample_frame, workflow_context):
    with pytest.raises((ValueError, TypeError), match=message):
        select_tool(inputs={"Input": sample_frame}, config=config, context=workflow_context)


def test_select_rejects_missing_input_field(sample_frame, workflow_context):
    with pytest.raises(KeyError, match="Missing input fields: missing_col"):
        select_tool(
            inputs={"Input": sample_frame},
            config={"select_fields": [{"source": "missing_col"}]},
            context=workflow_context,
        )


@pytest.mark.parametrize("saved", [[], ["SOURCE"], ["ALIAS"]])
def test_missing_required_selection_is_not_stale(sample_frame, workflow_context, saved):
    config = {"select_fields": [{"source": "source", "rename": "alias"}],
              "expected_output_schema": {"fields": [{"name": name} for name in saved]}}
    with pytest.raises(KeyError, match="Missing input fields: source"):
        select_tool({"Input": sample_frame}, config, workflow_context)


def test_select_prefers_exact_match_and_refuses_ambiguous_case(workflow_context):
    frame = pd.DataFrame({"Id": [1], "ID": [2]})
    config = {"select_fields": [{"source": "Id"}], "expected_output_schema": {"fields": [{"name": "X"}]}}
    assert select_tool({"Input": frame}, config, workflow_context)["Output"]["Id"].tolist() == [1]
    config["select_fields"] = [{"source": "id"}]
    with pytest.raises(KeyError, match="Ambiguous input field"):
        select_tool({"Input": frame}, config, workflow_context)


def test_select_rejects_duplicate_output_names(sample_frame, workflow_context):
    with pytest.raises(ValueError, match="Duplicate output field names"):
        select_tool(
            inputs={"Input": sample_frame},
            config={
                "select_fields": [
                    {"source": "account", "rename": "dup"},
                    {"source": "amount", "rename": "dup"},
                ]
            },
            context=workflow_context,
        )


def test_select_rejects_unsupported_dtype(sample_frame, workflow_context):
    with pytest.raises(ValueError, match="Unsupported Select dtype conversion"):
        select_tool(
            inputs={"Input": sample_frame},
            config={"select_fields": [{"source": "amount", "dtype": "decimal"}]},
            context=workflow_context,
        )


def test_ensure_fields_exist_accepts_present_columns(sample_frame):
    ensure_fields_exist(sample_frame, ["account", "amount"])


def test_ensure_fields_exist_raises_for_missing_columns(sample_frame):
    with pytest.raises(KeyError, match="Missing input fields: x, y"):
        ensure_fields_exist(sample_frame, ["x", "y"])


def test_select_preserves_series_values_when_dtype_unspecified(sample_frame, workflow_context):
    result = select_tool(
        inputs={"Input": sample_frame},
        config={"select_fields": [{"source": "flag"}]},
        context=workflow_context,
    )

    assert result["Output"]["flag"].tolist() == [True, False, True]
    assert str(result["Output"]["flag"].dtype) == "bool"
