import pandas as pd

from alteryx2python.tools.dynamicrename import dynamicrename_tool


def test_dynamicrename_applies_current_field_formula(workflow_context):
    frame = pd.DataFrame({"result_exceptions_0_assetClass": ["EQ"], "RecordID": [1]})

    result = dynamicrename_tool(
        {"Targets": frame},
        {
            "rename_mode": "Formula",
            "expression": 'Replace([_CurrentField_], "result_exceptions_0_", "")',
        },
        workflow_context,
    )

    assert result["Output"].to_dict("records") == [{"assetClass": "EQ", "RecordID": 1}]


def test_dynamicrename_maps_numeric_records_to_string_column_names(workflow_context):
    data = pd.DataFrame({"1": [10], "2": [20], "unspecified": [3]})
    names = pd.DataFrame({"old": [1, 2], "new": ["exposure", "spread"]})
    output = dynamicrename_tool(
        {"Targets": data, "Source": names},
        {
            "rename_mode": "RightInputRows",
            "options": {"InputMode": "Mapped", "OldName": "old", "NewName": "new"},
        },
        workflow_context,
    )["Output"]

    assert output.to_dict("records") == [{"exposure": 10, "spread": 20, "unspecified": 3}]
