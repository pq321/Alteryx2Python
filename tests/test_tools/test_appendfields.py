import pandas as pd
import pytest

from alteryx2python.parser.tool_parsers.appendfields_parser import parse_appendfields_config
from alteryx2python.tools.appendfields import appendfields_tool


def test_appendfields_allows_cartesian_append(workflow_context):
    targets = pd.DataFrame({"id": [1, 2]})
    source = pd.DataFrame({"label": ["A", "B"]})

    output = appendfields_tool(
        {"Targets": targets, "Source": source},
        {"cartesian_mode": "Allow"},
        workflow_context,
    )["Output"]

    assert output.to_dict("records") == [
        {"id": 1, "label": "A"},
        {"id": 1, "label": "B"},
        {"id": 2, "label": "A"},
        {"id": 2, "label": "B"},
    ]


@pytest.mark.parametrize(("targets", "source"), [(2, 2), (2, 16), (17, 2)])
def test_appendfields_error_mode_limits_only_source_rows(workflow_context, targets, source):
    output = appendfields_tool(
        {"Targets": pd.DataFrame({"id": range(targets)}), "Source": pd.DataFrame({"label": range(source)})},
        {"cartesian_mode": "Error"},
        workflow_context,
    )["Output"]
    assert len(output) == targets * source
    assert not workflow_context.warnings


@pytest.mark.parametrize("mode", ["Allow", "wArN", "error", "Never"])
def test_appendfields_cartesian_mode_above_limit(workflow_context, mode):
    inputs = {"Targets": pd.DataFrame({"id": range(2)}), "Source": pd.DataFrame({"label": range(17)})}
    config = {"cartesian_mode": mode}
    message = "There were more than 16 records in the source."
    if mode == "error":
        with pytest.raises(ValueError, match=message):
            appendfields_tool(inputs, config, workflow_context)
    elif mode == "Never":
        with pytest.raises(ValueError, match="Unsupported AppendFields CartesianMode"):
            appendfields_tool(inputs, config, workflow_context)
    else:
        assert len(appendfields_tool(inputs, config, workflow_context)["Output"]) == 34
        assert workflow_context.warnings == ([message] if mode == "wArN" else [])


@pytest.mark.parametrize(("mode", "expected"), [
    ("unique", {"Report": "data", "Root": "source"}),
    ("explicit-prefix", {"Report": "data", "Source_Root": "source"}),
    ("collision", {"Report": "data", "Root": "target", "Source_Root": "source"}),
    ("target-omitted", {"Report": "data", "Root": "source"}),
    ("target-renamed", {"Report": "data", "Prior": "target", "Root": "source"}),
    ("source-first", {"Root": "source", "Report": "data", "Target_Root": "target"}),
])
def test_appendfields_distinguishes_references_from_output_names(workflow_context, mode, expected):
    target = {"Report": ["data"]}
    if mode not in {"unique", "explicit-prefix"}:
        target["Root"] = ["target"]
    source_selection = {"field": "Source_Root"}
    if mode == "explicit-prefix":
        source_selection["rename"] = "Source_Root"
    selections = [source_selection, {"field": "*Unknown", "selected": "True"}]
    if mode == "target-omitted":
        selections.insert(0, {"field": "Target_Root", "selected": "False"})
    if mode == "target-renamed":
        selections.insert(0, {"field": "Target_Root", "rename": "Prior"})
    selection = {
        "SelectConfiguration": {"Configuration": {
            "OrderChanged": {"attributes": {"value": str(mode == "source-first")}},
            "SelectFields": {"SelectField": [{"attributes": field} for field in selections]},
        }},
    }
    config = parse_appendfields_config(selection).normalized_config
    output = appendfields_tool(
        {"Targets": pd.DataFrame(target), "Source": pd.DataFrame({"Root": ["source"]})},
        config,
        workflow_context,
    )["Output"]
    assert list(output.columns) == list(expected)
    assert output.to_dict("records") == [expected]


def test_missing_source_reference_cannot_rename_literal_target_column(workflow_context):
    result = appendfields_tool(
        {"Targets": pd.DataFrame({"Source_Root": ["target"]}),
         "Source": pd.DataFrame({"Other": ["source"]})},
        {"select_fields": [{"source": "Source_Root", "rename": "Root"},
                           {"source": "*Unknown"}]},
        workflow_context,
    )
    assert result["Output"].to_dict("records") == [{"Source_Root": "target", "Other": "source"}]
