import pandas as pd
import pytest

from alteryx2python.tools.regex import regex_tool


def test_regex_replace_uses_capture_references(workflow_context):
    frame = pd.DataFrame({"Address": ["Main,New York,NY 10001"]})

    output = regex_tool(
        {"Input": frame},
        {
            "field": "Address",
            "regex_expression": r"(.*),(.*),(.*)\s(\d{5})",
            "method": "Replace",
            "replace_expression": "$4: $2, $3",
            "case_insensitive": True,
        },
        workflow_context,
    )["Output"]

    assert output["Address"].tolist() == ["10001: New York, NY"]


def test_regex_parse_complex_outputs_groups(workflow_context):
    frame = pd.DataFrame({"Name": ["ada lovelace"]})

    output = regex_tool(
        {"Input": frame},
        {
            "field": "Name",
            "regex_expression": r"([a-z]+)\s([a-z]+)",
            "method": "ParseComplex",
            "parse_complex_fields": ["First Name", "Last Name"],
            "case_insensitive": True,
        },
        workflow_context,
    )["Output"]

    assert output[["First Name", "Last Name"]].to_dict("records") == [
        {"First Name": "ada", "Last Name": "lovelace"}
    ]


@pytest.mark.parametrize("split, mode, rows, warnings", [
    (True, "Warn", [("a", "A"), ("a", "B"), ("b", None)], 0),
    (False, "Warn", [("a", "x{A}{B}", "A"), ("b", "nothing", None)], 1),
    (False, "Ignore", [("a", "x{A}{B}", "A"), ("b", "nothing", None)], 0),
])
def test_tokenize_preserves_native_rows_and_nulls(workflow_context, split, mode, rows, warnings):
    frame = pd.DataFrame({"Id": ["a", "b"], "Item": ["x{A}{B}", "nothing"]})
    result = regex_tool({"Input": frame}, {
        "field": "Item", "method": "ParseSimple", "regex_expression": r"\{([^}]+)\}",
        "parse_simple": {"split_to_rows": split, "root_name": "Piece", "num_fields": 1, "error_handling": mode},
    }, workflow_context)["Output"]
    assert list(result) == (["Id", "Item"] if split else ["Id", "Item", "Piece1"])
    assert list(result.itertuples(index=False, name=None)) == rows
    assert len(workflow_context.warnings) == warnings
