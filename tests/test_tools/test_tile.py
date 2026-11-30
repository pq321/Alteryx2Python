import pandas as pd

from alteryx2python.tools.tile import tile_tool


def test_tile_equal_records_assigns_tiles(workflow_context):
    output = tile_tool(
        {"Input": pd.DataFrame({"value": [10, 20, 30, 40]})},
        {"method": "EqualRecords", "num_tiles": 2},
        workflow_context,
    )["Output"]

    assert output["Tile_Num"].tolist() == [1, 1, 2, 2]


def test_tile_manual_cutoffs_assigns_bins(workflow_context):
    output = tile_tool(
        {"Input": pd.DataFrame({"AVERAGE SALE": [5, 25, 75, 125]})},
        {"method": "Manual", "field": "AVERAGE SALE", "cutoffs": [10, 50, 100]},
        workflow_context,
    )["Output"]

    assert output["Tile_Num"].tolist() == [1, 2, 3, 4]


def test_equal_records_respects_saved_sort_and_ties(workflow_context):
    frame = pd.DataFrame({"group": [1] * 3 + [2] * 7, "index": range(10)})
    output = tile_tool(
        {"Input": frame},
        {"method": "EqualRecords", "num_tiles": 5, "sort_field": "group", "equal_records_group_field": "group"},
        workflow_context,
    )["Output"]

    assert output["index"].tolist() == [3, 4, 5, 6, 7, 8, 9, 0, 1, 2]
    assert output["Tile_Num"].tolist() == [1] * 7 + [4] * 3
    assert output["Tile_SequenceNum"].tolist() == list(range(1, 8)) + [1, 2, 3]
