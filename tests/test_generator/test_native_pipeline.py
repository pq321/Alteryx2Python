"""Synthetic, end-to-end differential coverage for native lowering stages."""
import ast
from copy import deepcopy
from importlib import import_module
import sys

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.ir.models import AnchorIR, EdgeIR, NodeIR, WorkflowIR
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.tools.registry import TOOL_REGISTRY


def _node(node_id, kind, config, schema=None):
    metadata = TOOL_REGISTRY.get(kind)
    return NodeIR(
        node_id=node_id, source_tool_id=node_id, tool_type=kind, tool_name=kind,
        config={"normalized": deepcopy(config)},
        input_anchors=[AnchorIR(name, "input") for name in metadata.input_anchors],
        output_anchors=[AnchorIR(name, "output") for name in metadata.output_anchors],
        expected_output_schema=schema or {},
    )


def _text(node_id, fields, rows):
    return _node(node_id, "TextInput", {"fields": fields, "rows": rows})


def _workflow(tmp_path, nodes, connections):
    edges = [EdgeIR(str(index), source, anchor, target, port)
             for index, (source, anchor, target, port) in enumerate(connections)]
    for node in nodes:
        node.incoming_edges = [edge.edge_id for edge in edges if edge.target_node_id == node.node_id]
        node.outgoing_edges = [edge.edge_id for edge in edges if edge.source_node_id == node.node_id]
    return WorkflowIR(
        workflow_id="synthetic-native-pipeline", workflow_name="Synthetic pipeline",
        source_file=str(tmp_path / "workflow.yxmd"), source_hash="synthetic",
        parser_version="test", migration_spec_version="test", nodes=nodes, edges=edges,
    )


def _standalone_source(source):
    tree = ast.parse(source)
    assert "checkpoints" not in source
    for node in ast.walk(tree):
        modules = ([node.module or ""] if isinstance(node, ast.ImportFrom) else
                   [alias.name for alias in node.names] if isinstance(node, ast.Import) else [])
        assert not any(name.startswith(("alteryx2python", "alteryx_runtime")) for name in modules)


def _compare(workflow, tmp_path):
    baseline = run_workflow_graph(deepcopy(workflow), WorkflowContext())
    artifact = ReadablePythonGenerator().generate(workflow)
    _standalone_source(artifact.source)
    namespace = {"__file__": str(tmp_path / "verify.py")}
    exec(artifact.verification_source, namespace)
    checkpoints = {}
    namespace["run_workflow"](input_dir=tmp_path, output_dir=tmp_path / "verification", checkpoints=checkpoints)
    assert set(checkpoints) == set(baseline.node_results)
    for node_id, result in baseline.node_results.items():
        assert set(checkpoints[node_id]) == set(result.outputs), node_id
        for anchor, expected in result.outputs.items():
            actual = checkpoints[node_id][anchor]
            try:
                pd.testing.assert_frame_equal(actual, expected, check_exact=True)
                assert actual.attrs.get("alteryx_schema", []) == expected.attrs.get("alteryx_schema", [])
            except AssertionError as exc:
                raise AssertionError(f"Checkpoint {node_id}/{anchor}: {exc}") from exc
    return artifact, checkpoints


def _unary(tmp_path, kind, fields, rows, config, schema=None, upstream=None):
    nodes = [_text("seed", fields, rows)]
    edges = []
    source, anchor = "seed", "Output"
    for node, output_anchor in upstream or []:
        nodes.append(node)
        edges.append((source, anchor, node.node_id, "Input"))
        source, anchor = node.node_id, output_anchor
    nodes.append(_node("result", kind, config, schema))
    edges.append((source, anchor, "result", "Input"))
    return _compare(_workflow(tmp_path, nodes, edges), tmp_path)[1]


def _compile_with_references(workflow, tmp_path, monkeypatch, level):
    package = tmp_path / f"schema_{tmp_path.name}"
    artifact = ModularPackageGenerator().generate(workflow, optimization_level=level, semantics="modern")
    artifact.write(package)
    monkeypatch.syspath_prepend(str(tmp_path))
    transform = import_module(package.name).transform
    keys = artifact.config_spec.reference_key_by_node
    return lambda **tables: transform({}, references={keys[k]: frame for k, frame in tables.items()})


@pytest.mark.parametrize("level", [0, 2])
@pytest.mark.parametrize("order", [False, True])
def test_stale_select_uses_saved_output_and_current_headers(tmp_path, monkeypatch, level, order):
    fields = [{"source": "TRADE DATE"}, {"source": "BICCODE", "rename": "BIC"}]
    fields.extend({"source": f"F{n}", "dtype": "Int32"} for n in range(18, 30))
    schema = {"Output": {"fields": [{"name": "BIC"}, {"name": "TRADE DATE"}]}}
    workflow = _workflow(tmp_path, [
        _text("seed", ["Trade Date", "BicCode"], [["Monday", "ABC"]]),
        _node("result", "Select", {"order_changed": order, "select_fields": fields}, schema),
    ], [("seed", "Output", "result", "Input")])
    with pytest.warns(RuntimeWarning, match="stale Select fields.*F18.*F29"):
        _, frames = _compare(workflow, tmp_path)
    source = frames["seed"]["Output"]
    transform = _compile_with_references(workflow, tmp_path, monkeypatch, level)
    with pytest.warns(RuntimeWarning, match="stale Select fields.*F18.*F29"):
        result = transform(seed=source)
    assert list(result) == (["BIC", "Trade Date"] if order else ["Trade Date", "BIC"])
    assert result.to_dict("records") == [{"Trade Date": "Monday", "BIC": "ABC"}]
    pd.testing.assert_frame_equal(result, frames["result"]["Output"])
    with pytest.warns(RuntimeWarning, match="stale Select fields.*F19"):
        restored = transform(seed=source.assign(F18="42"))
    assert restored["F18"].tolist() == [42]
    assert str(restored["F18"].dtype) == "Int64"  # Modern storage preserves wide values.
    assert next(field for field in restored.attrs["alteryx_schema"] if field["name"] == "F18")["type"] == "Int32"
    with pytest.warns(RuntimeWarning), pytest.raises(KeyError, match="BICCODE"):
        transform(seed=source.drop(columns="BicCode"))


@pytest.mark.parametrize("level", [0, 2])
@pytest.mark.parametrize("through_select, selection", [
    (False, [{"source": "B/S"}, {"source": "Input_#1_B/S"}, {"source": "*Unknown"}]),
    (False, [{"source": "Input_#1_B/S"}, {"source": "*Unknown"}]),
    (True, [{"source": "Input_#1_B/S", "rename": "Side"}, {"source": "CP"}]),
])
def test_join_multiple_single_selected_side(tmp_path, monkeypatch, level, through_select, selection):
    keys = ["TRADE NO", "VALUE DATE"]
    inputs = [
        _text("trades", [*keys, "B/S"], [["T1", "Jan", "Buy"]]),
        _text("counterparties", [*keys, "B/S", "BICCODE"], [["T1", "Jan", "Sell", "ABC"]]),
        _text("amounts", [*keys, "CONFIRMED AMT"], [["T1", "Jan", "100"]]),
    ]
    join = _node("merged", "JoinMultiple", {
        "joins": [{"connection": f"#{i}", "fields": keys} for i in (1, 2, 3)],
        "output_join_only": False, "order_changed": True,
        "select_fields": [
            {"source": "Input_#1_TRADE NO"}, {"source": "Input_#3_CONFIRMED AMT"},
            {"source": "Input_#2_BICCODE", "rename": "CP"}, {"source": "Input_#1_B/S"},
            {"source": "Input_#2_B/S", "selected": False}, {"source": "*Unknown", "selected": False},
        ],
    })
    select = _node("result", "Select", {"order_changed": False, "select_fields": selection})
    nodes = [*inputs, join]
    edges = [(node.node_id, "Output", "merged", "Input") for node in inputs]
    if through_select:
        nodes.append(_node("intermediate", "Select", {"select_fields": [
            {"source": name} for name in ("TRADE NO", "CP", "B/S")
        ]}))
        edges.append(("merged", "Output", "intermediate", "Input"))
    edges.append((nodes[-1].node_id, "Output", "result", "Input"))
    workflow = _workflow(tmp_path, [*nodes, select], edges)
    _, frames = _compare(workflow, tmp_path)
    expected = {"TRADE NO": "T1", "CONFIRMED AMT": 100, "CP": "ABC", "B/S": "Buy"}
    assert list(frames["merged"]["Output"]) == list(expected)
    if through_select:
        expected = {"CP": "ABC", "Side": "Buy"}
    transform = _compile_with_references(workflow, tmp_path, monkeypatch, level)
    result = transform(**{node.node_id: frames[node.node_id]["Output"] for node in inputs})
    assert list(result) == list(expected)
    assert result.to_dict("records") == [expected]


def test_select_chain_keeps_evidence_for_missing_fields(tmp_path, monkeypatch):
    workflow = _workflow(tmp_path, [
        _text("seed", ["Trade"], [["A"]]),
        _node("first", "Select", {"order_changed": False, "select_fields": [
            {"source": "Trade"}, {"source": "F18", "dtype": "Int32"},
        ]}, {"fields": [{"name": "Trade"}]}),
        _node("second", "Select", {"order_changed": False, "select_fields": [
            {"source": "Trade", "rename": "Trade ID"}, {"source": "*Unknown"},
        ]}),
    ], [("seed", "Output", "first", "Input"), ("first", "Output", "second", "Input")])
    transform = _compile_with_references(workflow, tmp_path, monkeypatch, 2)
    with pytest.warns(RuntimeWarning, match="stale Select fields.*F18"):
        assert transform(seed=pd.DataFrame({"Trade": ["A"]})).to_dict("records") == [{"Trade ID": "A"}]


@pytest.mark.parametrize("level", [0, 2])
def test_join_multiple_mixed_date_storage_in_generated_package(tmp_path, monkeypatch, level):
    keys = ["TRADE NO", "VALUE DATE"]
    rows = [["T1", "2026-12-25"], ["T1", "2026-12-26"]]
    sources = [_text(name, keys, rows) for name in ("trades", "dates", "amounts")]
    cast = _node("as_date", "Select", {"select_fields": [
        {"source": "TRADE NO"}, {"source": "VALUE DATE", "dtype": "Date"},
    ]})
    join = _node("merged", "JoinMultiple", {
        "joins": [{"connection": f"#{i}", "fields": keys} for i in (1, 2, 3)],
        "output_join_only": False, "sorted_grouping": False,
    })
    workflow = _workflow(tmp_path, [*sources, cast, join], [
        ("dates", "Output", "as_date", "Input"),
        *((name, "Output", "merged", "Input") for name in ("trades", "as_date", "amounts")),
    ])
    _, frames = _compare(workflow, tmp_path)
    transform = _compile_with_references(workflow, tmp_path, monkeypatch, level)
    out = transform(**{node.node_id: frames[node.node_id]["Output"] for node in sources})
    pd.testing.assert_frame_equal(out, frames["merged"]["Output"])
    assert out["VALUE DATE"].tolist() == [pd.Timestamp(day) for _, day in rows]
    assert out["Input_#2_VALUE DATE"].tolist() == [day for _, day in rows]
    assert out["Input_#3_VALUE DATE"].tolist() == out["VALUE DATE"].tolist()


@pytest.mark.parametrize("grouping, expected", [(True, ["Z", "A", "B"]), (False, ["B", "Z", "A"])])
def test_join_multiple_sorts_only_requested_groups_before_dropping_keys(tmp_path, monkeypatch, grouping, expected):
    from alteryx2python.parser.xml_parser import XmlWorkflowParser
    from alteryx2python.workflow_generator import WorkflowBuilder

    b = WorkflowBuilder()
    left = b.add_text_input(["Desk", "Contract"], [["FX", "B"], ["EQ", "Z"], ["EQ", "A"]])
    right = b.add_text_input(["Desk"], [["EQ"], ["FX"]])
    join = b._node("JoinMultiple", """
        <JoinFields><JoinInfo connection="#1"><Field field="Desk"/></JoinInfo>
        <JoinInfo connection="#2"><Field field="Desk"/></JoinInfo></JoinFields>
        <OutputJoinOnly value="True"/>
        <SelectConfiguration><Configuration><SelectFields>
        <SelectField field="Input_#1_Desk" selected="False"/>
        <SelectField field="Input_#2_Desk" selected="False"/>
        <SelectField field="*Unknown" selected="True"/>
        </SelectFields></Configuration></SelectConfiguration>""", (100, 100))
    b.connect(left, join)
    b.connect(right, join)
    xml = b.render().replace("<RuntimeProperties>", f'<RunWithE2 value="True"/><SortedGrouping value="{grouping}"/>'
                                                   '<RuntimeProperties>')
    workflow = XmlWorkflowParser().parse_xml(xml, tmp_path / "order.yxmd")
    _, frames = _compare(workflow, tmp_path)
    assert frames[str(join)]["Output"]["Contract"].tolist() == expected
    transform = _compile_with_references(workflow, tmp_path, monkeypatch, 2)
    result = transform(**{str(node): frames[str(node)]["Output"] for node in (left, right)})
    assert result["Contract"].tolist() == expected


@pytest.mark.parametrize("level", [0, 2])
def test_join_multiple_and_unique_preserve_actual_spelling_and_first_contract(tmp_path, monkeypatch, level):
    join = _node("merged", "JoinMultiple", {
        "joins": [{"connection": "#1", "fields": ["TRADE DATE"]},
                  {"connection": "#2", "fields": ["trade date"]}],
        "output_join_only": True,
        "select_fields": [
            {"source": "Input_#1_TRADE DATE"},
            {"source": "Input_#1_CONTRACT", "rename": "Contract Number"},
            {"source": "Input_#2_trade date", "selected": False},
            {"source": "*Unknown"},
        ],
    })
    workflow = _workflow(tmp_path, [
        _text("trades", ["Trade Date", "Contract"], [["Jan", "Z"], ["Jan", "A"]]),
        _text("dates", ["Trade Date", "Market"], [["Jan", "CH"]]),
        join, _node("dedup", "Unique", {"unique_fields": ["TRADE DATE"]}),
        _node("result", "Select", {"select_fields": [
            {"source": "trade date"}, {"source": "contract number", "rename": "Contract ID"},
            {"source": "MARKET"},
        ]}),
    ], [("trades", "Output", "merged", "Input"), ("dates", "Output", "merged", "Input"),
        ("merged", "Output", "dedup", "Input"), ("dedup", "Unique", "result", "Input")])
    _, frames = _compare(workflow, tmp_path)
    assert list(frames["merged"]["Output"]) == ["Trade Date", "Contract Number", "Market"]
    assert frames["dedup"]["Duplicates"]["Contract Number"].tolist() == ["A"]
    transform = _compile_with_references(workflow, tmp_path, monkeypatch, level)
    trades = frames["trades"]["Output"]
    for data, contract in [(trades, "Z"), (trades.iloc[::-1], "A")]:
        result = transform(trades=data, dates=frames["dates"]["Output"])
        if level == 0:
            result = next(table for table in result.values() if "Contract ID" in table)
        assert result.to_dict("records") == [{"Trade Date": "Jan", "Contract ID": contract, "Market": "CH"}]


@pytest.mark.parametrize(
    "selection, order, empty",
    [
        ([{"source": "quantity", "rename": "units", "dtype": "Int16"},
          {"source": "discard", "selected": False}, {"source": "*Unknown"}], ["label", "units"], False),
        ([{"source": "*Unknown"}, {"source": "quantity", "rename": "units"},
          {"source": "discard", "selected": False}], ["units", "label"], False),
        ([{"source": "quantity", "rename": "units", "dtype": "Int32"},
          {"source": "label", "rename": "tag", "dtype": "V_WString", "size": 12}], ["tag", "units"], False),
        ([{"source": "quantity", "rename": "units", "dtype": "Int64"}], ["units"], True),
    ],
    ids=["typed-wildcard", "wildcard-first", "typed-renamed-order", "typed-empty"],
)
def test_select_wildcards_renames_types_and_expected_order(tmp_path, selection, order, empty):
    checkpoints = _unary(
        tmp_path, "Select", ["quantity", "discard", "label"],
        [] if empty else [["7", "unused", "oak"], [None, "ignored", "birch"]],
        {"select_fields": selection}, {"Output": {"fields": [{"name": name} for name in order]}},
    )
    assert list(checkpoints["result"]["Output"].columns) == order


@pytest.mark.parametrize("dtype,size,rows", [
    ("Double", None, [["2.5", "cedar"], [None, "fir"], ["4", "elm"]]),
    ("FixedDecimal", "8.2", [["12.345", "pine"], [None, "ash"], ["-4.125", "oak"]]),
    ("Date", None, [["2024-02-03", "maple"], [None, "birch"], ["2023-11-09", "fir"]]),
])
def test_select_declared_types_survive_downstream_rename_and_wildcard(tmp_path, dtype, size, rows):
    declared = _node("declared", "Select", {"select_fields": [
        {"source": "raw", "rename": "converted", "dtype": dtype, "size": size},
        {"source": "label", "dtype": "V_WString", "size": 16},
    ]})
    _unary(tmp_path, "Select", ["raw", "label"], rows,
           {"select_fields": [{"source": "converted", "rename": "metric"}, {"source": "*Unknown"}]},
           upstream=[(declared, "Output")])


@pytest.mark.parametrize("empty, descending", [(False, False), (False, True), (True, False)])
def test_sort_multiple_keys_and_stable_ties(tmp_path, empty, descending):
    _unary(tmp_path, "Sort", ["category", "priority", "original"],
           [] if empty else [["b", "3", "first"], ["a", "2", "middle"],
                             ["b", "3", "second"], [None, "1", "null"]],
           {"sort_fields": [{"field": "category", "order": "Ascending"},
                            {"field": "priority", "order": "Descending" if descending else "Ascending"}]})


@pytest.mark.skipif(sys.platform != "win32", reason="Dictionary Sort uses Windows collation")
def test_sort_reads_saved_dictionary_locale_and_preserves_product_codes_in_both_phases(tmp_path):
    from alteryx2python.parser.xml_parser import XmlWorkflowParser
    from alteryx2python.workflow_generator import WorkflowBuilder

    products = ["11", "6", "5", "JGBSLF", "05", "a10", "a2", "A", "a", "-1", "-10"]
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Prod", "Original"], [[prod, pos] for pos, prod in enumerate(products)])
    for lcid in (1033, 0):
        node = builder._node("Sort", f'<SortInfo locale="{lcid}"><Field field="Prod" order="Ascending"/></SortInfo>',
                             (250, 100 + 100 * (lcid == 0)))
        builder.connect(source, node)
    path = tmp_path / "sort.yxmd"
    path.write_text(builder.render(), encoding="utf-8")
    workflow = XmlWorkflowParser().parse(path)
    _, checkpoints = _compare(workflow, tmp_path)
    dictionary = checkpoints["2"]["Output"]
    assert dictionary["Prod"].tolist() == ["-10", "-1", "5", "05", "6", "11", "a", "a2", "a10", "A", "JGBSLF"]
    assert dictionary["Original"].iloc[2:4].tolist() == [2, 4]
    assert checkpoints["3"]["Output"]["Prod"].tolist() == sorted(products)


@pytest.mark.parametrize("mode,n", [("First", 2), ("Last", 2), ("Sample", 2), ("Sample", 3),
                                  ("Random", 3), ("NPercent", 50), ("Sample", 0)])
@pytest.mark.parametrize("grouped", [False, True])
def test_sample_modes_grouped_and_ungrouped(tmp_path, mode, n, grouped):
    _unary(tmp_path, "Sample", ["batch", "reading"],
           [["west", "9"], ["east", "2"], ["west", "7"], [None, "3"], ["east", "8"], ["west", "4"]],
           {"mode": mode, "n": n, "group_fields": ["batch"] if grouped else []})


@pytest.mark.parametrize("mode", ["First", "Last", "Skip", "Sample", "Random", "NPercent"])
@pytest.mark.parametrize("grouped", [False, True])
def test_sample_empty_inputs_keep_schema(tmp_path, mode, grouped):
    _unary(tmp_path, "Sample", ["region", "measurement"], [],
           {"mode": mode, "n": 2, "group_fields": ["region"] if grouped else []})


@pytest.mark.parametrize("mode", ["EveryNth", "sample", ""])
def test_sample_rejects_unknown_modes_in_runtime_and_compilers(tmp_path, mode):
    from alteryx2python.parser.tool_parsers.sample_parser import parse_sample_config

    parsed = parse_sample_config({"Mode": {"text": mode}, "N": {"text": "2"}})
    assert parsed.normalized_config["mode"] == mode
    assert parsed.warnings and "Unsupported Sample Mode" in parsed.warnings[0]
    workflow = _workflow(
        tmp_path,
        [_text("seed", ["id"], [["1"]]), _node("result", "Sample", parsed.normalized_config)],
        [("seed", "Output", "result", "Input")],
    )
    with pytest.raises(ValueError, match="Unsupported Sample Mode"):
        run_workflow_graph(deepcopy(workflow), WorkflowContext())
    for generator in (ReadablePythonGenerator(), ModularPackageGenerator()):
        with pytest.raises(UnsupportedLowering, match="Unsupported Sample Mode"):
            generator.generate(workflow)


@pytest.mark.parametrize("group_fields", [[], ["region"]])
def test_sample_skip_first_rows(tmp_path, group_fields):
    checkpoints = _unary(
        tmp_path, "Sample", ["region", "id"],
        [["west", "a"], ["east", "b"], ["west", "c"], ["east", "d"], ["west", "e"]],
        {"mode": "Skip", "n": 2, "group_fields": group_fields},
    )
    assert checkpoints["result"]["Output"]["id"].tolist() == (["e"] if group_fields else ["c", "d", "e"])


def test_sample_random_is_a_chance_per_row(tmp_path):
    rows = [[str(index)] for index in range(1000)]
    result = _unary(tmp_path, "Sample", ["id"], rows, {"mode": "Random", "n": 10})["result"]["Output"]
    assert 50 < len(result) < 150
    assert result["id"].astype(int).is_monotonic_increasing
    all_rows = _unary(tmp_path, "Sample", ["id"], rows, {"mode": "Random", "n": 1})["result"]["Output"]
    assert all_rows["id"].astype(int).tolist() == list(range(1000))


@pytest.mark.parametrize("groups,expected", [([], [1, 2, 3, 4, 5]), (["group"], [2, 4, 1, 3, 5])])
def test_sample_percent_rounds_half_up_and_sorts_groups(tmp_path, groups, expected):
    rows = [[str(index), "B" if index % 2 else "A"] for index in range(1, 10)]
    result = _unary(tmp_path, "Sample", ["id", "group"], rows,
                    {"mode": "NPercent", "n": 50, "group_fields": groups})
    assert result["result"]["Output"]["id"].tolist() == expected


def test_text_input_import_preserves_padding_and_non_ascii_space(tmp_path):
    from alteryx2python.parser.tool_parsers.textinput_parser import parse_textinput_config

    values = ["", " \t\n", "\u3000", "\xa0", " a ", "a\tb"]
    config = parse_textinput_config({
        "Fields": {"Field": {"attributes": {"name": "text"}}},
        "Data": {"r": [{"c": {"text": value}} for value in values]},
    }).normalized_config
    workflow = _workflow(tmp_path, [_node("text", "TextInput", config)], [])
    _, checkpoints = _compare(workflow, tmp_path)
    assert checkpoints["text"]["Output"]["text"].tolist() == ["", None, *values[2:]]


@pytest.mark.parametrize("keys,empty", [([], False), (["tag"], False), (["tag", "zone"], False), (["tag"], True)])
def test_unique_checks_both_anchors_and_preserves_indices(tmp_path, keys, empty):
    checkpoints = _unary(tmp_path, "Unique", ["tag", "zone", "weight"],
                         [] if empty else [["p", "n", "1"], ["q", "s", "2"], ["p", "n", "1"],
                                           [None, "n", "3"], [None, "n", "3"], ["p", "s", "4"]],
                         {"unique_fields": keys})
    assert set(checkpoints["result"]) == {"Unique", "Duplicates"}


@pytest.mark.parametrize("groups,position,dtype,empty", [([], 0, "Int16", False), (["team"], 1, "Int32", False),
                                                        (["team", "zone"], 0, "Int64", False), (["team"], 1, "Int64", True)])
def test_recordid_groups_start_type_and_position(tmp_path, groups, position, dtype, empty):
    _unary(tmp_path, "RecordID", ["team", "zone", "item"],
           [] if empty else [["a", "x", "p"], ["b", "x", "q"], ["a", "y", "r"], [None, "x", "s"], ["a", "x", "t"]],
           {"field_name": "sequence", "start_value": -3, "position": position,
            "field_type": dtype, "group_fields": groups})


def test_recordid_after_unique_handles_nonconsecutive_indices(tmp_path):
    _unary(tmp_path, "RecordID", ["family", "item"],
           [["a", "x"], ["a", "x"], ["b", "y"], ["a", "z"], ["b", "y"]],
           {"field_name": "ordinal", "start_value": 11, "group_fields": ["family"], "position": 1},
           upstream=[(_node("distinct", "Unique", {"unique_fields": ["item"]}), "Unique")])


@pytest.mark.parametrize("modes,groups,empty", [([mode], ["squad"] if index % 2 else [], False)
                                               for index, mode in enumerate(["Ordinal", "Dense", "Standard", "Competition", "Fractional"]) ]
                         + [(["Ordinal", "Dense", "Fractional"], ["squad"], False), (["Dense"], ["squad"], True)],
                         ids=["ordinal", "dense-grouped", "standard", "competition-grouped", "fractional", "multiple-modes", "empty"])
def test_rank_ties_modes_and_grouping(tmp_path, modes, groups, empty):
    _unary(tmp_path, "Rank", ["squad", "points", "name"],
           [] if empty else [["r", "5", "c"], ["s", "5", "b"], ["r", "5", "a"],
                             ["s", "9", "d"], [None, None, "e"], ["r", "2", "f"]],
           {"ranking_modes": modes, "group_fields": groups,
            "sort_fields": [{"field": "points", "order": "Descending"}, {"field": "name", "order": "Ascending"}]})


def test_rank_modified_competition_uses_last_position_in_tie(tmp_path):
    rows = [["22"]] * 7 + [["21"]] * 7 + [["20"]] * 3 + [["19"]] * 3
    result = _unary(tmp_path, "Rank", ["Units Sold"], rows, {
        "ranking_modes": ["Standard", "Competition"],
        "sort_fields": [{"field": "Units Sold", "order": "Descending"}],
    })["result"]["Output"]
    assert result["Rank_Standard"].tolist() == [1] * 7 + [8] * 7 + [15] * 3 + [18] * 3
    assert result["Rank_Competition"].tolist() == [7] * 7 + [14] * 7 + [17] * 3 + [20] * 3


def test_crosstab_reads_all_saved_actions_and_uses_designer_headings(tmp_path):
    from alteryx2python.parser.tool_parsers.crosstab_parser import parse_crosstab_config

    config = parse_crosstab_config({
        "GroupFields": {"Field": {"attributes": {"field": "Batch"}}},
        "HeaderField": {"attributes": {"field": "Header"}},
        "DataField": {"attributes": {"field": "Value"}},
        "Methods": {"Method": [{"attributes": {"method": "Count"}}, {"attributes": {"method": "Sum"}}]},
    }).normalized_config
    inputs = [["b", "Z Top", "4"], ["a", "a/b", "1"], ["a", "Z Top", "2"], ["a", "a/b", "3"],
              ["a", "Z Top", None], ["b", "a/b", "8"], ["b", "z top", "3"]]
    result = _unary(tmp_path, "CrossTab", ["Batch", "Header", "Value"], inputs, config)["result"]["Output"]
    assert result.columns.tolist() == ["Batch", "Sum_a_b", "Count_a_b", "Sum_Z_Top", "Count_Z_Top"]
    assert result.to_numpy().tolist() == [["a", 4, 2.0, 2, 1.0], ["b", 8, 1.0, 7, 2.0]]


def test_crosstab_percentages_and_totals_include_zero_and_sparse_groups(tmp_path):
    options = {"group_fields": ["Batch"], "header_field": "Header", "data_field": "Value",
               "methods": ["Sum", "XRow", "XCol", "TotCol", "TotRow"]}
    inputs = [["b", "Y", "0"], ["a", "X", "1"], ["a", "Y", "3"], ["c", "X", "-1"], ["c", "Y", "1"]]
    output = _unary(tmp_path, "CrossTab", ["Batch", "Header", "Value"], inputs, options)["result"]["Output"]
    assert output.columns.tolist() == ["Batch", "Sum_X", "XRow_X", "XCol_X", "Sum_Y", "XRow_Y", "XCol_Y", "Total"]
    assert output.to_numpy().tolist() == [
        ["a", 1, 25.0, None, 3, 75.0, 75.0, 4.0],
        ["b", None, None, None, 0, None, 0.0, 0.0],
        ["c", -1, None, None, 1, None, 25.0, 0.0],
        [None, 0, 0.0, None, 4, 100.0, 100.0, 4.0],
    ]


@pytest.mark.parametrize("flag,value,expected", [
    (0, "a,,b;c", ["a", "", "b;c"]),
    (1, 'x,"y,z",w', ["x", '"y,z"', "w"]),
    (2, "x,(y,z),w", ["x", "(y,z)", "w"]),
    (8, "x,'y,z',w", ["x", "'y,z'", "w"]),
    (16, "a,,b", ["a", "b", None]),
    (32, "x,[y,z],w", ["x", "[y,z]", "w"]),
])
def test_text_to_columns_applies_each_imported_advanced_flag(tmp_path, flag, value, expected):
    config = {"field": "value", "root_name": "part", "num_fields": 3, "flags": flag,
              "delimiters": ",;", "split_to_rows": False, "error_handling": "Last"}
    result = _unary(tmp_path, "TextToColumns", ["value"], [[value], [None]], config)
    assert result["result"]["Output"][["part1", "part2", "part3"]].to_numpy().tolist() == [expected, [None] * 3]


def test_text_to_rows_imports_single_field_configuration_without_quote_flag(tmp_path):
    from alteryx2python.parser.tool_parsers.texttocolumns_parser import parse_texttocolumns_config

    config = parse_texttocolumns_config({
        "Field": {"text": "value"}, "NumFields": {"attributes": {"value": "1"}},
        "Flags": {"attributes": {"value": "0"}}, "Delimeters": {"attributes": {"value": ","}},
    }).normalized_config
    result = _unary(tmp_path, "TextToColumns", ["value"], [["a,,b"], [None]], config)
    assert result["result"]["Output"]["value"].tolist() == ["a", "", "b", None]


def test_text_to_columns_honors_saved_overflow_policy(tmp_path):
    config = {"field": "value", "root_name": "part", "num_fields": 2, "flags": 0,
              "delimiters": ",", "split_to_rows": False}
    with pytest.warns(RuntimeWarning, match="excess delimiters"):
        result = _unary(tmp_path, "TextToColumns", ["value"], [["a,b,c"]], {**config, "error_handling": "Warn"})
    assert result["result"]["Output"]["part2"].tolist() == ["b"]
    result = _unary(tmp_path, "TextToColumns", ["value"], [["a,b,c"]], {**config, "error_handling": "Ignore"})
    assert result["result"]["Output"]["part2"].tolist() == ["b"]
    with pytest.raises(ValueError, match="excess delimiters"):
        _unary(tmp_path, "TextToColumns", ["value"], [["a,b,c"]], {**config, "error_handling": "Error"})


@pytest.mark.parametrize("groups,empty", [([], False), (["series"], False), (["series", "zone"], False), (["series"], True)])
def test_runningtotal_multiple_fields_grouping_and_nulls(tmp_path, groups, empty):
    _unary(tmp_path, "RunningTotal", ["series", "zone", "delta", "extra"],
           [] if empty else [["a", "u", "2", "1.5"], ["b", "u", "bad", "2"],
                             ["a", "v", "3", None], [None, "u", "4", "3.5"], ["a", "u", "-1", "1"]],
           {"group_by_fields": groups, "running_total_fields": ["delta", "extra"]})


@pytest.mark.parametrize("actions,grouped,empty", [
    (["Sum", "Count", "Avg", "Min", "Max"], False, False),
    (["Median", "StdDev", "Variance", "First", "Last"], True, False),
    (["Mode", "Longest", "Shortest", "CountBlank", "CountNonBlank", "Concat"], False, False),
    (["Sum", "Count", "First", "Last"], False, True),
    (["Sum", "Count"], True, True),
])
def test_summarize_aggregates_groups_and_empty(tmp_path, actions, grouped, empty):
    text_actions = {"Longest", "Shortest", "CountBlank", "CountNonBlank", "Concat", "Mode"}
    fields = ([{"field": "cluster", "action": "GroupBy", "rename": "bucket"}] if grouped else [])
    fields += [{"field": "label" if action in text_actions else "value", "action": action,
                "rename": "metric_" + action, "separator": "|", "concat_start": "[", "concat_end": "]"}
               for action in actions]
    _unary(tmp_path, "Summarize", ["cluster", "value", "label"],
           [] if empty else [["c", "2", "elm"], ["d", "8", ""], ["c", "4", "oak"],
                             [None, None, None], ["d", "6", "elm"], ["c", "4", "elm"]],
           {"summarize_fields": fields})


@pytest.mark.parametrize("grouped", [False, True])
def test_summarize_distinguishes_null_empty_and_duplicate_values(tmp_path, grouped):
    fields = [{"field": "batch", "action": "GroupBy"}] if grouped else []
    actions = ["Count", "CountNonNull", "CountNull", "CountDistinct", "CountDistinctNonNull"]
    fields += [{"field": "label", "action": action, "rename": action} for action in actions]
    rows = [["a", None], ["a", ""], ["a", "x"], ["a", "x"], ["a", None], ["b", None]]
    result = _unary(tmp_path, "Summarize", ["batch", "label"], rows, {"summarize_fields": fields})
    expected = [(5, 3, 2, 3, 2), (1, 0, 1, 1, 0)] if grouped else [(6, 3, 3, 3, 2)]
    assert list(result["result"]["Output"][actions].itertuples(index=False, name=None)) == expected


def test_summarize_group_fields_interspersed_with_aggregates(tmp_path):
    _unary(tmp_path, "Summarize", ["label", "value", "district"],
           [["a", "3", "west"], ["a", "2", "west"], ["b", "9", "east"]],
           {"summarize_fields": [{"field": "value", "action": "Sum", "rename": "total"},
                                 {"field": "district", "action": "GroupBy", "rename": "area"},
                                 {"field": "label", "action": "GroupBy", "rename": "group"}]})


def test_summarize_numeric_group_key_with_decimal_values(tmp_path):
    _unary(tmp_path, "Summarize", ["bucket", "amount"],
           [["1", "2.5"], ["2", "1.5"], ["1", "4.25"]],
           {"summarize_fields": [{"field": "bucket", "action": "GroupBy", "rename": "group"},
                                 {"field": "amount", "action": "Sum", "rename": "total"}]})


@pytest.mark.parametrize("scenario,selected", [("mixed", False), ("mixed", True), ("left-empty", True),
                                               ("right-empty", False), ("no-match", True), ("null-and-duplicates", False)])
def test_join_all_anchors_selections_and_unmatched_rows(tmp_path, scenario, selected):
    left_rows, right_rows = [["b", "2"], ["a", "1"], ["orphan", "7"]], [["a", "red"], ["b", "blue"], ["unused", "gray"]]
    if scenario == "left-empty":
        left_rows = []
    elif scenario == "right-empty":
        right_rows = []
    elif scenario == "no-match":
        right_rows = [["other", "pink"]]
    elif scenario == "null-and-duplicates":
        left_rows, right_rows = [["a", "2"], ["a", "3"], [None, "4"]], [["a", "red"], [None, "none"], ["a", "blue"]]
    config = {"joins": [{"connection": "Left", "field": "code"}, {"connection": "Right", "field": "reference"}]}
    if selected:
        config["select_fields"] = [{"source": "Right_color", "rename": "shade"},
                                   {"source": "Left_weight", "rename": "mass"},
                                   {"source": "Right_reference", "selected": False}]
    nodes = [_text("left", ["code", "weight"], left_rows), _text("right", ["reference", "color"], right_rows),
             _node("joined", "Join", config)]
    _compare(_workflow(tmp_path, nodes, [("left", "Output", "joined", "Left"), ("right", "Output", "joined", "Right")]), tmp_path)


@pytest.mark.parametrize("mode,custom,empty", [("ByName", False, False), ("ByName", True, False),
                                            ("ByPos", False, False), ("ByPos", True, False), ("ByName", False, True)])
def test_union_name_position_alignment_and_custom_stream_order(tmp_path, mode, custom, empty):
    nodes = [_text("alpha", ["label", "value"], [] if empty else [["one", "2"]]),
             _text("beta", ["value", "other"], [["3", "two"], [None, "three"]])]
    config = {"mode": mode}
    if custom:
        config.update(output_order=["#second", "#first"], input_connection_names={"Input": "#first", "Input_2": "#second"})
    schema = {"fields": [{"name": "first"}, {"name": "second"}]} if mode == "ByPos" else {}
    nodes.append(_node("combined", "Union", config, schema))
    _compare(_workflow(tmp_path, nodes, [("alpha", "Output", "combined", "Input"),
                                       ("beta", "Output", "combined", "Input")]), tmp_path)


def test_union_custom_order_from_edge_connection_names(tmp_path):
    nodes = [_text("alpha", ["label"], [["one"]]), _text("beta", ["label"], [["two"]]),
             _node("combined", "Union", {"mode": "ByName", "output_order": ["#second", "#first"]})]
    workflow = _workflow(tmp_path, nodes, [("alpha", "Output", "combined", "Input"),
                                          ("beta", "Output", "combined", "Input")])
    for edge, name in zip(workflow.edges, ("#first", "#second")):
        edge.metadata["raw"] = {"attributes": {"name": name}}
    _, checkpoints = _compare(workflow, tmp_path)
    assert checkpoints["combined"]["Output"]["label"].tolist() == ["two", "one"]


@pytest.mark.parametrize("scenario", ["collision", "target-empty", "source-empty", "typed-selection",
                                      "typed-source-empty", "wildcard-selection"])
def test_appendfields_collisions_empty_and_typed_selections(tmp_path, scenario):
    targets = [] if scenario == "target-empty" else [["west", "2"], ["east", "3"]]
    source = [] if scenario in {"source-empty", "typed-source-empty"} else [["unit", "7"]]
    if scenario == "typed-selection":
        source.append(["batch", "9"])
    config = {"cartesian_mode": "Error" if scenario == "collision" else "Allow"}
    if scenario in {"typed-selection", "typed-source-empty", "wildcard-selection"}:
        config["select_fields"] = [{"source": "Target_count", "rename": "quantity", "dtype": "Int16"},
                                   {"source": "Source_count", "rename": "factor", "dtype": "Double"},
                                   {"source": "Source_name", "selected": False}]
        if scenario == "wildcard-selection":
            config["select_fields"].append({"source": "*Unknown"})
    nodes = [_text("targets", ["name", "count"], targets), _text("source", ["name", "count"], source),
             _node("appended", "AppendFields", config)]
    _compare(_workflow(tmp_path, nodes, [("targets", "Output", "appended", "Targets"),
                                       ("source", "Output", "appended", "Source")]), tmp_path)


@pytest.mark.parametrize("mode", ["Warn", "Error", "Never", ""])
def test_appendfields_limit_in_generated_code(tmp_path, monkeypatch, mode):
    import importlib
    from xml.etree import ElementTree as ET

    from alteryx2python.parser.xml_parser import XmlWorkflowParser
    from alteryx2python.workflow_generator import WorkflowBuilder

    builder = WorkflowBuilder()
    invalid = mode not in {"Warn", "Error"}
    source_size = 1 if invalid else 17
    targets = builder.add_text_input(["id"], [["one"], ["two"]])
    source = builder.add_text_input(["label"], [[str(index)] for index in range(source_size)])
    append = builder._node("AppendFields", f"<CartesianMode>{mode}</CartesianMode>", (1, 0))
    sink = builder.add_csv_output(str(tmp_path / "baseline.csv"))
    builder.connect(targets, append, target_anchor="Targets")
    builder.connect(source, append, target_anchor="Source")
    builder.connect(append, sink)
    root = ET.fromstring(builder.render())
    properties = root.find("Properties")
    cancel = properties.find("CancelOnError")
    if cancel is None:
        cancel = ET.SubElement(properties, "CancelOnError")
    cancel.set("value", "False")
    workflow = XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), tmp_path / "workflow.yxmd")

    if invalid:
        for generator in (ReadablePythonGenerator(), ModularPackageGenerator()):
            with pytest.raises(UnsupportedLowering, match="Unsupported AppendFields CartesianMode"):
                generator.generate(deepcopy(workflow))
        return

    script = ReadablePythonGenerator().generate(deepcopy(workflow))
    package = ModularPackageGenerator().generate(deepcopy(workflow))
    namespace = {"__file__": str(tmp_path / "standalone.py")}
    exec(script.source, namespace)
    package_name = "append_" + mode.lower()
    package.write(tmp_path / package_name)
    monkeypatch.syspath_prepend(str(tmp_path))
    runner = importlib.import_module(package_name)
    io_utils = importlib.import_module(f"{package_name}.io_utils")
    package_file = tmp_path / "package.csv"
    output_key = package.config_spec.output_key_by_node[str(sink)]
    config = io_utils.load_config(output_dir=tmp_path, overrides={"outputs": {output_key: {"path": package_file.name}}})
    script_dir = tmp_path / "script"
    script_file = script_dir / "baseline.csv"
    context = WorkflowContext()
    message = "There were more than 16 records in the source."
    if mode == "Error":
        with pytest.raises(ValueError, match=message):
            run_workflow_graph(workflow, context)
        assert context.errors == [message]
        with pytest.raises(ValueError, match=message):
            namespace["run_workflow"](input_dir=tmp_path, output_dir=script_dir)
        with pytest.raises(ValueError, match=message):
            runner.run_pipeline(config)
    else:
        run_workflow_graph(workflow, context)
        assert context.warnings == [message]
        with pytest.warns(RuntimeWarning, match=message):
            namespace["run_workflow"](input_dir=tmp_path, output_dir=script_dir)
        with pytest.warns(RuntimeWarning, match=message):
            runner.run_pipeline(config)

    baseline = pd.read_csv(tmp_path / "baseline.csv")
    assert len(baseline) == 34
    pd.testing.assert_frame_equal(pd.read_csv(script_file), baseline)
    pd.testing.assert_frame_equal(pd.read_csv(package_file), baseline)


def test_branch_rejoin_and_delivery_sink_match_runtime(tmp_path):
    expected = tmp_path / "baseline" / "branches.csv"
    nodes = [
        _text("seed", ["lane", "score", "token"],
              [["x", "4", "a"], ["y", "1", "b"], ["x", "4", "a"], ["y", "8", "c"], ["y", "1", "b"]]),
        _node("split", "Unique", {"unique_fields": ["token"]}),
        _node("ordered", "Sort", {"sort_fields": [{"field": "score", "order": "Descending"}]}),
        _node("duplicates", "RecordID", {"field_name": "repeat_index", "start_value": 5, "position": 1}),
        _node("rejoin", "Union", {"mode": "ByName", "output_order": ["duplicates", "distinct"],
                                   "input_connection_names": {"Input": "distinct", "Input_2": "duplicates"}}),
        _node("sink", "DbFileOutput", {"file": str(expected), "file_attributes": {"FileFormat": "0"},
                                       "format_specific_options": {"Delimeter": ";", "LineEndStyle": "LF", "CodePage": "65001"}}),
    ]
    connections = [("seed", "Output", "split", "Input"), ("split", "Unique", "ordered", "Input"),
                   ("split", "Duplicates", "duplicates", "Input"), ("ordered", "Output", "rejoin", "Input"),
                   ("duplicates", "Output", "rejoin", "Input"), ("rejoin", "Output", "sink", "Input")]
    artifact, checkpoints = _compare(_workflow(tmp_path, nodes, connections), tmp_path)
    assert not checkpoints["split"]["Unique"].empty
    assert not checkpoints["split"]["Duplicates"].empty
    assert (tmp_path / "verification" / expected.name).read_bytes() == expected.read_bytes()
    namespace = {"__file__": str(tmp_path / "delivery.py")}
    exec(artifact.source, namespace)
    delivered = tmp_path / "delivered"
    namespace["run_workflow"](input_dir=tmp_path, output_dir=delivered)
    assert (delivered / expected.name).read_bytes() == expected.read_bytes()


@pytest.mark.parametrize("mode", ["ByName", "ByPos"])
def test_union_promotion_reaches_join_in_generated_python(tmp_path, mode):
    text_column = "code" if mode == "ByName" else "code_from_text"
    nodes = [
        _text("number", ["code"], [["123"], ["9007199254740993"], [None]]),
        _text("text", [text_column], [["00123"], ["ABC"]]),
        _node("stack", "Union", {"mode": mode}),
        _text("keys", ["lookup"], [["123"], ["9007199254740993"], ["00123"], ["ABC"], ["unmatched"]]),
        _node("match", "Join", {"joins": [
            {"connection": "Left", "field": "code"}, {"connection": "Right", "field": "lookup"},
        ]}),
    ]
    edges = [
        ("number", "Output", "stack", "Input"),
        ("text", "Output", "stack", "Input"),
        ("stack", "Output", "match", "Left"),
        ("keys", "Output", "match", "Right"),
    ]

    _, checkpoints = _compare(_workflow(tmp_path, nodes, edges), tmp_path)

    assert checkpoints["stack"]["Output"]["code"].tolist() == ["123", "9007199254740993", None, "00123", "ABC"]
    assert checkpoints["match"]["Join"]["Right_lookup"].tolist() == ["00123", "123", "9007199254740993", "ABC"]
    assert checkpoints["match"]["Left"]["code"].tolist() == [None]
    assert checkpoints["match"]["Right"]["lookup"].tolist() == ["unmatched"]
