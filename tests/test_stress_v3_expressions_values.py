"""Designer 2025.1 value regressions through native, Phase 1 and standalone packages."""

from decimal import Decimal
import json
from pathlib import Path
import re
import subprocess
import sys
from uuid import UUID
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.expressions.evaluator import evaluate_expression
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.native_runner import DEFAULT_ENGINE_CMD, run_native
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.yxdb_file import read_yxdb_frame


AS_OF = "2024-02-29 12:34:56"
STRING = "V_WString"
ENGINES = ["phase1", "O0", "O2", "native"]
ALPHABET = ("abc", "", "   ", None, "Zürich € 中文", " A.a\tb\n ")


def field(name, expression, kind=STRING, size=None):
    return name, expression, kind, size or {STRING: "256", "Double": "8", "Bool": "1",
                                            "Int64": "8", "Date": "10"}[kind]


def matrix(*cases):
    return [item[0] for item in cases], {item[0][0]: item[1] for item in cases}


def add_node(root, tool, config):
    nodes = root.find("Nodes")
    number = len(nodes) + 1
    node = ET.SubElement(nodes, "Node", ToolID=str(number))
    gui = ET.SubElement(node, "GuiSettings", Plugin=f"AlteryxBasePluginsGui.{tool}.{tool}")
    ET.SubElement(gui, "Position", x=str(number * 100), y="100")
    properties = ET.SubElement(node, "Properties")
    properties.append(config)
    ET.SubElement(node, "EngineSettings", EngineDll="AlteryxBasePluginsEngine.dll",
                  EngineDllEntryPoint=f"Alteryx{tool}")
    if number > 1:
        connection = ET.SubElement(root.find("Connections"), "Connection")
        ET.SubElement(connection, "Origin", ToolID=str(number - 1), Connection="Output")
        ET.SubElement(connection, "Destination", ToolID=str(number), Connection="Input")


def formula_config(formulas):
    config = ET.Element("Configuration")
    definitions = ET.SubElement(config, "FormulaFields")
    for name, expression, kind, size in formulas:
        ET.SubElement(definitions, "FormulaField", field=name, expression=expression, type=kind, size=size)
    return config


def workflow(path, columns, rows, *tools, native=False):
    root = ET.Element("AlteryxDocument", yxmdVer="2025.1")
    ET.SubElement(root, "Nodes")
    ET.SubElement(root, "Connections")
    properties = ET.SubElement(root, "Properties")
    ET.SubElement(properties, "RunWithE2", value="False")
    config = ET.Element("Configuration")
    ET.SubElement(config, "NumRows", value=str(len(rows)))
    definitions = ET.SubElement(config, "Fields")
    for name, kind in columns:
        definition = ET.SubElement(definitions, "Field", name=name, type=kind)
        if kind == STRING:
            definition.set("size", "256")
    data = ET.SubElement(config, "Data")
    for values in rows:
        row = ET.SubElement(data, "r")
        for value in values:
            ET.SubElement(row, "c").text = None if value is None else str(value)
    add_node(root, "TextInput", config)
    for tool, settings in tools:
        add_node(root, tool, settings)
    config = ET.Element("Configuration")
    ET.SubElement(config, "File", FileFormat="19" if native else "0").text = (
        str(path.with_name("native.yxdb")) if native else "python.csv"
    )
    if not native:
        ET.SubElement(ET.SubElement(config, "FormatSpecificOptions"), "CodePage").text = "65001"
    add_node(root, "DbFileOutput", config)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
    return str(len(tools) + 1)


STANDALONE = """
from pathlib import Path
import sys

assert sys.flags.isolated
sys.path.insert(0, str(Path.cwd()))
from target import cli, runner

write_output = runner.write_output_table

def capture(frame, *args, **kwargs):
    frame.to_pickle('output.pkl')
    return write_output(frame, *args, **kwargs)

runner.write_output_table = capture
assert cli.main(['--as-of', sys.argv[1], '--output-dir', 'artifacts']) == 0
assert not any(k == 'alteryx2python' or k.startswith('alteryx2python.') for k in sys.modules)
"""


def run_matrix(tmp_path, engine, columns, rows, *tools):
    path = tmp_path / "matrix.yxmd"
    target = workflow(path, columns, rows, *tools, native=engine == "native")
    if engine == "native":
        if not Path(DEFAULT_ENGINE_CMD).is_file():
            pytest.skip("Designer EngineCmd is unavailable")
        output = path.with_name("native.yxdb")
        result = run_native(path, output, timeout=30)
        if result.status == "blocked":
            pytest.skip(f"Designer EngineCmd did not supply a native capture: {result.detail}")
        assert result.ok, (result.detail, result.stdout, result.stderr)
        return read_yxdb_frame(output)
    ir = XmlWorkflowParser().parse(path)
    if engine == "phase1":
        context = WorkflowContext(runtime_config={"as_of": AS_OF})
        result = run_workflow_graph(ir, context, target_node_ids={target})
        return result.node_results[target].outputs["Output"]
    ModularPackageGenerator().generate(ir, optimization_level=int(engine[1:])).write(tmp_path / "target")
    result = subprocess.run([sys.executable, "-I", "-c", STANDALONE, AS_OF], cwd=tmp_path,
                            capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    assert result.returncode == 0, result.stderr
    return pd.read_pickle(tmp_path / "output.pkl")


def assert_columns(frame, expected):
    differences = {}
    for name, values in expected.items():
        if name not in frame:
            differences[name] = "missing column"
            continue
        actual = tuple(None if pd.isna(value) else value for value in frame[name])
        if actual != tuple(values):
            differences[name] = [(index, a, b) for index, (a, b) in enumerate(zip(actual, values)) if a != b]
            if len(actual) != len(values):
                differences[name].append(("rows", len(actual), len(values)))
    assert not differences, repr(differences)


@pytest.mark.parametrize("engine", ENGINES)
def test_numeric_to_string(tmp_path, engine):
    values = (24992001.38, 50033509.39, 0.005, 1.25, -0.0, 3.0, 1e12, 1e-6, None, -1.25)
    formulas, expected = matrix(
        (field("default", "ToString([x])"),
         ("24992001.38", "50033509.39", "0.005", "1.25", "-0", "3", "1000000000000", "0.000001", "", "-1.25")),
        (field("two", "ToString([x], 2)"),
         ("24992001.38", "50033509.39", "0.01", "1.25", "-0.00", "3.00", "1000000000000.00", "0.00", "", "-1.25")),
        (field("grouped", "ToString([x], 1, 1)"),
         ("24,992,001.4", "50,033,509.4", "0.0", "1.2", "-0.0", "3.0", "1,000,000,000,000.0", "0.0", "", "-1.2")),
        (field("locale", 'ToString([x], 2, 1, ",")'),
         ("24.992.001,38", "50.033.509,39", "0,01", "1,25", "-0,00", "3,00", "1.000.000.000.000,00", "0,00", "", "-1,25")),
        (field("literal_negative_zero", "ToString(-0.0)"), ("0",) * len(values)),
    )
    frame = run_matrix(tmp_path, engine, [("x", "Double")], [(value,) for value in values],
                       ("Formula", formula_config(formulas)))
    assert_columns(frame, expected)


@pytest.mark.parametrize("engine", ENGINES)
def test_text_to_number(tmp_path, engine):
    values = (None, "", "  42.5  ", "1,234.56", "$1,234.56", "(42.5)", "12.34abc", "abc",
              "00042", "1e5", "1.234,56", "12 345'678.25", "1e400")
    formulas, expected = matrix(
        (field("input", 'IF [x] = "<empty>" THEN "" ELSE [x] ENDIF'), values),
        (field("default", "ToNumber([input])", "Double"),
         (0, 0, 42.5, 1234.56, 0, 0, 12.34, 0, 42, 100000, 1.234, 12345678.25, None)),
        (field("locale", 'ToNumber([input], 1, 1, ",")', "Double"),
         (None, None, 425, 1.234, None, None, 1234, None, 42, 100000, 1234.56, 1234567825, None)),
    )
    rows = [("<empty>" if value == "" else value,) for value in values]
    frame = run_matrix(tmp_path, engine, [("x", STRING)], rows, ("Formula", formula_config(formulas)))
    assert_columns(frame, expected)


@pytest.mark.parametrize("engine", ENGINES)
def test_string_and_regex_matrix(tmp_path, engine):
    formulas, expected = matrix(
        (field("s", 'IF [x] = "<empty>" THEN "" ELSEIF [x] = "<spaces>" THEN "   " ELSE [x] ENDIF'), ALPHABET),
        (field("size", "Length([s])", "Int64"), (3, 0, 3, 0, 11, 8)),
        (field("trimmed", "Trim([s])"), ("abc", "", "", None, "Zürich € 中文", "A.a\tb")),
        (field("left_trim", "TrimLeft([s])"), ("abc", "", "", None, "Zürich € 中文", "A.a\tb\n ")),
        (field("right_trim", "TrimRight([s])"), ("abc", "", "", None, "Zürich € 中文", " A.a\tb")),
        (field("leading_zero", 'TrimLeft("00100", "0")'), ("100",) * 6),
        (field("trailing_zero", 'TrimRight("00100", "0")'), ("001",) * 6),
        (field("trim_chars", 'Trim("00100", "0")'), ("1",) * 6),
        (field("left_text", "Left([s], 1)"), ("a", "", " ", None, "Z", " ")),
        (field("right_text", "Right([s], 1)"), ("c", "", " ", None, "文", " ")),
        (field("substring", "Substring([s], 0, 2)"), ("ab", "", "  ", None, "Zü", " A")),
        (field("find", 'FindString([s], ".")', "Int64"), (-1, -1, -1, -1, -1, 2)),
        (field("reverse", "ReverseString([s])"), ("cba", "", "   ", None, "文中 € hcirüZ", " \nb\ta.A ")),
        (field("literal_dot", '"."'), (".",) * 6),
        (field("replace", 'Replace([s], [literal_dot], "*")'), ("abc", "", "   ", "", "Zürich € 中文", " A*a\tb\n ")),
        (field("replace_first", 'ReplaceFirst([s], "a", "!")'), ("!bc", "", "   ", None, "Zürich € 中文", " A.!\tb\n ")),
        (field("replace_char", 'ReplaceChar([s], "a.", "!")'), ("!bc", "", "   ", None, "Zürich € 中文", " A!!\tb\n ")),
        (field("word", "GetWord([s], 1)"), (None, None, None, None, "€", "b")),
        (field("words", "CountWords([s])", "Int64"), (1, 0, 0, 0, 3, 2)),
        (field("upper_text", "Uppercase([s])"), ("ABC", "", "   ", None, "ZÜRICH € 中文", " A.A\tB\n ")),
        (field("lower_text", "Lowercase([s])"), ("abc", "", "   ", None, "zürich € 中文", " a.a\tb\n ")),
        (field("title_text", "TitleCase([s])"), ("Abc", "", "   ", None, "Zürich € 中文", " A.a\tB\n ")),
        (field("left_pad", 'PadLeft([s], 3, "0x")'), ("abc", "000", "   ", None, "Zürich € 中文", ALPHABET[-1])),
        (field("right_pad", 'PadRight([s], 3, "0")'), ("abc", "000", "   ", None, "Zürich € 中文", ALPHABET[-1])),
        (field("starts", 'StartsWith([s], "A")', "Bool"), (True, False, False, False, False, False)),
        (field("ends", 'EndsWith([s], "C", 0)', "Bool"), (False,) * 6),
        (field("contains", 'Contains([s], "A", 0)', "Bool"), (False, False, False, False, False, True)),
        (field("matched", 'REGEX_Match([s], "ABC")', "Bool"), (True, False, False, False, False, False)),
        (field("match_sensitive", 'REGEX_Match([s], "ABC", 0)', "Bool"), (False,) * 6),
        (field("regex_count", 'REGEX_CountMatches([s], "a")', "Int64"), (1, 0, 0, 0, 0, 2)),
        (field("regex_replaced", 'REGEX_Replace([s], "(a)", "<$1>", 1)'),
         ("<a>bc", "", "   ", "", "Zürich € 中文", " <A>.<a>\tb\n ")),
        (field("char", "CharFromInt(8364)"), ("€",) * 6),
        (field("codepoint", "CharToInt([s])", "Int64"), (97, 0, 32, None, 90, 32)),
        (field("unquoted", "StripQuotes('\"quoted\"')"), ("quoted",) * 6),
        (field("ascii_hash", 'MD5_ASCII("abc")'), ("900150983cd24fb0d6963f7d28e17f72",) * 6),
        (field("wide_hash", 'MD5_UNICODE("abc")'), ("ce1473cf80c6b3fda8e3dfc006adc315",) * 6),
    )
    markers = {"": "<empty>", "   ": "<spaces>"}
    rows = [(markers.get(value, value),) for value in ALPHABET]
    frame = run_matrix(tmp_path, engine, [("x", STRING)], rows, ("Formula", formula_config(formulas)))
    assert_columns(frame, expected)


@pytest.mark.parametrize("engine", ENGINES)
def test_math_and_logic_matrix(tmp_path, engine):
    formulas, expected = matrix(
        (field("add", "[x] + 5", "Double"), (8, 5, None, 2)),
        (field("sub", "[x] - 5", "Double"), (-2, -5, None, -8)),
        (field("mul", "[x] * 0", "Double"), (0, 0, None, 0)),
        (field("div", "7 / [x]", "Double"), (7/3, None, None, -7/3)),
        (field("zero_div", "0 / [x]", "Double"), (0, None, None, 0)),
        (field("remainder", "Mod([x], 2)", "Double"), (1, 0, None, -1)),
        (field("mod_operator", "[x] % 2", "Double"), (1, 0, None, -1)),
        (field("power", "Pow([x], 2)", "Double"), (9, 0, None, 9)),
        (field("round_fraction", "Round([x] / 200, 0.01)", "Double"), (0.02, 0, None, -0.01)),
        (field("round_tens", "Round([x] * 5, 10)", "Double"), (20, 0, None, -10)),
        (field("up", "Ceil([x] / 2)", "Double"), (2, 0, None, -1)),
        (field("down", "Floor([x] / 2)", "Double"), (1, 0, None, -2)),
        (field("absolute", "Abs([x])", "Double"), (3, 0, None, 3)),
        (field("sqrt", "Sqrt([x] * 3)", "Double"), (3, 0, None, None)),
        (field("log", "Log([x] / 3)", "Double"), (0, None, None, None)),
        (field("log10", "Log10([x] / 3)", "Double"), (0, None, None, None)),
        (field("exp", "Exp([x] * 0)", "Double"), (1, 1, None, 1)),
        (field("min", "Min([x], 1)", "Double"), (1, 0, 1, -3)),
        (field("max", "Max([x], 1)", "Double"), (3, 1, 1, 1)),
        (field("mean", "Average([x], 1)", "Double"), (2, 0.5, 1, -1)),
        (field("bounded", "Bound([x], -1, 1)", "Double"), (1, 0, None, -1)),
        (field("bits_and", "BinaryAnd([x], 1)", "Int64"), (1, 0, None, 1)),
        (field("bits_or", "BinaryOr([x], 1)", "Int64"), (3, 1, None, -3)),
        (field("bits_xor", "BinaryXor([x], 1)", "Int64"), (2, 1, None, -4)),
        (field("bits_not", "BinaryNot([x])", "Int64"), (-4, -1, None, 2)),
        (field("if", 'IF [x] > 0 THEN "positive" ELSEIF IsNull([x]) THEN "missing" ELSE "other" ENDIF'),
         ("positive", "other", "missing", "other")),
        (field("iif", 'IIF([x] != 0 AND !IsNull([x]), "yes", "no")'), ("yes", "no", "no", "yes")),
        (field("switch", 'Switch([x], "default", 3, "three", 0, "zero")'), ("three", "zero", "default", "default")),
        (field("is_null", "IsNull([x])", "Bool"), (False, False, True, False)),
        (field("in_list", "[x] IN (0, 3)", "Bool"), (True, True, False, False)),
        (field("not_in", "[x] NOT IN (0, 3)", "Bool"), (False, False, True, True)),
        (field("between", "Between([x], 0, 3)", "Bool"), (True, True, None, False)),
        (field("eq_null", "[x] = Null()", "Bool"), (False, False, True, False)),
        (field("not_null", "NOT (IsNull([x]))", "Bool"), (True, True, False, True)),
        (field("and_false", "IsNull([x]) AND (1 = 0)", "Bool"), (False,) * 4),
        (field("or_true", "IsNull([x]) OR (1 = 1)", "Bool"), (True,) * 4),
    )
    frame = run_matrix(tmp_path, engine, [("x", "Double")], [(3,), (0,), (None,), (-3,)],
                       ("Formula", formula_config(formulas)))
    assert_columns(frame, expected)


@pytest.mark.parametrize("engine", ENGINES)
def test_datetime_matrix(tmp_path, engine):
    today = "2024-02-29"
    timestamp = today + " 12:34:56"
    rows = [(today,), (timestamp,), ("2023-01-31",), ("2024-01-31",), ("invalid",), (None,), ("<empty>",)]
    formulas, expected = matrix(
        (field("s", 'IF [x] = "<empty>" THEN "" ELSE [x] ENDIF'), [r[0] for r in rows[:-1]] + [""]),
        (field("date", "ToDate([s])"), (today, today, "2023-01-31", "2024-01-31", None, None, None)),
        (field("datetime", "ToDateTime([s])"),
         (today + " 00:00:00", timestamp, "2023-01-31 00:00:00", "2024-01-31 00:00:00", None, None, None)),
        (field("parse", 'DateTimeParse([s], "%Y-%m-%d")'),
         (today, today, "2023-01-31", "2024-01-31", None, None, None)),
        (field("format", 'DateTimeFormat([s], "%d/%m/%Y")'),
         ("29/02/2024", "29/02/2024", "31/01/2023", "31/01/2024", None, None, None)),
        (field("add", 'DateTimeAdd([s], 1, "months")'),
         ("2024-03-29 00:00:00", "2024-03-29 12:34:56", "2023-02-28 00:00:00", today + " 00:00:00", None, None, None)),
        (field("subtract_month", 'DateTimeAdd([s], -1, "months")'),
         ("2024-01-29 00:00:00", "2024-01-29 12:34:56", "2022-12-31 00:00:00", "2023-12-31 00:00:00", None, None, None)),
        (field("year", "DateTimeYear([s])", "Int64"), (2024, 2024, 2023, 2024, None, None, None)),
        (field("month", "DateTimeMonth([s])", "Int64"), (2, 2, 1, 1, None, None, None)),
        (field("day", "DateTimeDay([s])", "Int64"), (29, 29, 31, 31, None, None, None)),
        (field("hour", "DateTimeHour([s])", "Int64"), (0, 12, 0, 0, None, None, None)),
        (field("minute", "DateTimeMinutes([s])", "Int64"), (0, 34, 0, 0, None, None, None)),
        (field("second", "DateTimeSeconds([s])", "Int64"), (0, 56, 0, 0, None, None, None)),
    )
    for unit, stamp in {"firstofmonth": "2024-02-01 00:00:00", "lastofmonth": "2024-02-29 23:59:59",
                        "year": "2024-01-01 00:00:00", "day": today + " 00:00:00",
                        "hour": today + " 12:00:00"}.items():
        formulas.append(field(unit, f'DateTimeTrim("{timestamp}", "{unit}")'))
        expected[unit] = (stamp,) * len(rows)
    for unit, amount in {"years": 1, "months": 12, "days": 366, "hours": 8784,
                         "minutes": 527040, "seconds": 31622400}.items():
        name = "diff_" + unit
        formulas.append(field(name, f'DateTimeDiff("2024-02-29", "2023-02-28", "{unit}")', "Double"))
        expected[name] = (amount,) * len(rows)
    frame = run_matrix(tmp_path, engine, [("x", STRING)], rows, ("Formula", formula_config(formulas)))
    assert_columns(frame, expected)


@pytest.mark.parametrize("engine", ENGINES[:-1])
def test_as_of_and_uuid(tmp_path, engine):
    formulas, expected = matrix(
        (field("start", "DateTimeStart()"), (AS_OF,) * 2),
        (field("now", "DateTimeNow()"), (AS_OF,) * 2),
        (field("today", "DateTimeToday()"), (AS_OF[:10],) * 2),
    )
    formulas.append(field("uuid", "UuidCreate()"))
    frame = run_matrix(tmp_path, engine, [("id", "Int32")], [(1,), (2,)],
                       ("Formula", formula_config(formulas)))
    assert_columns(frame, expected)
    assert len(set(frame["uuid"])) == 2
    assert all(UUID(value).version == 4 for value in frame["uuid"])


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("empty", [False, True], ids=["rows", "empty"])
def test_sequential_formula_typed_fields(tmp_path, engine, empty):
    formulas, expected = matrix(
        (field("Trade Dat", "ToDate([Trade Dat])", "Date"), ("2024-02-29", None)),
        (field("A/B", "[A/B] + 1", "Double"), (3, None)),
        (field("A/B", "[A/B] * 2", "Double"), (6, None)),
        (field("total", "[A/B] + [100%]", "FixedDecimal", "19.2"), (Decimal("6.25"), None)),
        (field("label", 'IIF(IsNull([total]), Null(), "Zürich € 中文")', STRING, "6"), ("Zürich", None)),
        (field("all_null", "Null()", "Double"), (None, None)),
        (field("checked", "IsNull([all_null])", "Bool"), (True, True)),
    )
    columns = [("Trade Dat", STRING), ("A/B", "Double"), ("100%", "Double")]
    rows = [] if empty else [("2024-02-29 08:00:01", 2, 0.25), ("invalid", None, None)]
    frame = run_matrix(tmp_path, engine, columns, rows, ("Formula", formula_config(formulas)))
    assert_columns(frame, {key: () for key in expected} if empty else expected)
    assert all(isinstance(value, Decimal) for value in frame["total"].dropna())


def multifield_config(expression, *, copy, dtype=None):
    config = ET.Element("Configuration")
    ET.SubElement(config, "FieldType").text = "Numeric"
    fields = ET.SubElement(config, "Fields")
    for name in ("A/B", "100%"):
        ET.SubElement(fields, "Field", name=name, selected="True")
    ET.SubElement(config, "Expression").text = expression
    ET.SubElement(config, "CopyOutput", value=str(copy))
    ET.SubElement(config, "NewFieldAddOn").text = "copy_"
    ET.SubElement(config, "NewFieldAddOnPos").text = "Prefix"
    ET.SubElement(config, "ChangeFieldType", value=str(dtype is not None))
    if dtype:
        ET.SubElement(config, "OutputFieldType", type=dtype, size="7")
    return config


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("empty", [False, True], ids=["rows", "empty"])
def test_multifield_overwrite_copy_and_current_name(tmp_path, engine, empty):
    update = multifield_config("[_CurrentField_] + 1", copy=False)
    copy = multifield_config('[_CurrentFieldName_] + ":" + ToString([_CurrentField_])', copy=True, dtype=STRING)
    rows = [] if empty else [(1, 9), (None, None)]
    frame = run_matrix(tmp_path, engine, [("A/B", "Double"), ("100%", "Double")], rows,
                       ("MultiFieldFormula", update), ("MultiFieldFormula", copy))
    expected = {"A/B": (2, None), "100%": (10, None), "copy_A/B": ("A/B:2", "A/B:"),
                "copy_100%": ("100%:10", "100%:")}
    assert_columns(frame, {key: () for key in expected} if empty else expected)


def multirow_config(expression, name, boundary, *, update=False):
    config = ET.Element("Configuration")
    ET.SubElement(config, "Expression").text = expression
    ET.SubElement(config, "UpdateField", value=str(update))
    ET.SubElement(config, "UpdateField_Name" if update else "CreateField_Name").text = name
    if not update:
        ET.SubElement(config, "CreateField_Type").text = "Double"
        ET.SubElement(config, "CreateField_Size").text = "8"
    ET.SubElement(config, "NumRows", value="1")
    ET.SubElement(config, "OtherRows").text = boundary
    ET.SubElement(ET.SubElement(config, "GroupByFields"), "Field", field="group")
    return config


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(("boundary", "result"), [
    ("Empty", (20, 10, 40, 30)), ("NULL", (None,) * 4), ("Nearest", (30, 30, 70, 70)),
])
def test_grouped_multirow_neighbors_and_update(tmp_path, engine, boundary, result):
    neighbors = multirow_config("[Row-1:A/B] + [Row+1:A/B]", "neighbors", boundary)
    running = multirow_config("[Row-1:100%] + [A/B]", "100%", "Empty", update=True)
    rows = [("A", 10, 0), ("A", 20, 0), ("B", 30, 0), ("B", 40, 0)]
    tools = [("MultiRowFormula", neighbors), ("MultiRowFormula", running)]
    expected = {"neighbors": result, "100%": (10, 30, 30, 70)}
    if engine != "native":
        unsigned = multirow_config("[Row-1:A/B] + [Row1:A/B]", "unsigned", boundary)
        tools.append(("MultiRowFormula", unsigned))
        expected["unsigned"] = result
    frame = run_matrix(tmp_path, engine, [("group", STRING), ("A/B", "Double"), ("100%", "Double")], rows, *tools)
    assert_columns(frame, expected)


@pytest.mark.parametrize("engine", ENGINES[:-1])
def test_scalar_value_edges_through_formula(tmp_path, engine):
    cases = [
        ("ToString(True)", "1", STRING), ("ToString(False)", "0", STRING),
        ('ToString("")', "", STRING), ("ToString(Null())", "", STRING),
        ("ToString(IsNull(Null()))", "-1", STRING),
        ('ToString(18014398509481983, 0, 1)', "18,014,398,509,481,983", STRING),
        ('ToNumber("9223372036854775807")', 9223372036854775807, "Int64"),
        ("ToNumber(True)", 1, "Double"), ("ToNumber(False)", 0, "Double"),
        ("7 / 2", 3.5, "Double"), ("7.0 / 2", 3.5, "Double"),
        ("Mod(-7.5, 2)", -1, "Double"), ("Mod(7, -3)", 1, "Double"),
        ("Mod(1e309, 3)", None, "Double"), ("Exp(1000)", None, "Double"),
        ("Pow(-2, 0.5)", None, "Double"), ("Pow(0, 0)", 1, "Double"),
        ("2 ^ 3 ^ 2", 512, "Double"), ("ToString(1e309)", "1.#INF", STRING),
        ('"a" + ""', "a", STRING), ('"a" + Null()', "a", STRING),
        ('NulL() != "a"', True, "Bool"), ('"ABC" == "abc"', True, "Bool"),
        ("Null() AND (1 = 0)", False, "Bool"), ("Null() OR (1 = 1)", True, "Bool"),
        ("NOT Null()", True, "Bool"), ("IsEmpty(Null())", True, "Bool"),
        ('IsEmpty("")', True, "Bool"), ('IsEmpty(" ")', False, "Bool"),
        ('IIF("abc", "y", "n")', "n", STRING),
        ('Switch("a", "default", "A", "first", "a", "second")', "first", STRING),
        ('Substring("abcdef", 10, Null())', "", STRING),
        ('Substring("abcdef", Null(), 2)', "ab", STRING),
        ('Substring("abcdef", 2, Null())', "", STRING),
        ('Left("abc", Null())', "", STRING), ('Right("abc", Null())', "", STRING),
        ('FindString("abc", Null())', -1, "Int64"), ('GetWord("abc", Null())', None, STRING),
        ('Contains("abc", Null(), 0)', False, "Bool"),
        ('StartsWith("abc", Null())', False, "Bool"), ('EndsWith("abc", Null())', False, "Bool"),
        ('Replace("abc", Null(), "x")', "abc", STRING), ('Replace("abc", "b", Null())', "ac", STRING),
        ('ReplaceFirst("abc", "b", Null())', "ac", STRING),
        ('ReplaceChar("abc", "b", "**")', "a*c", STRING),
        ('ReplaceChar("abc", "b", Null())', "ac", STRING),
        ('PadLeft("abc", Null(), "0")', "abc", STRING), ('PadRight("abc", Null(), "0")', "abc", STRING),
        ('TitleCase("HELLO O\'NEIL")', "Hello O'neil", STRING),
        ('CharFromInt(55300)', None, STRING), ('CharToInt(CharFromInt(127944))', 127944, "Int64"),
        ('MD5_ASCII(Null())', "d41d8cd98f00b204e9800998ecf8427e", STRING),
        ('REGEX_Match("xabc", "abc")', False, "Bool"), ('REGEX_Match("abc", Null())', False, "Bool"),
        ('REGEX_CountMatches("a", Null())', None, "Int64"),
        ('REGEX_Replace("a", Null(), "b", 1)', None, STRING),
        ('REGEX_Replace("Aa", "a", Null(), 0)', "A", STRING),
        (r'REGEX_Replace("12", "(\d)", "<\1>", 0)', "<1><2>", STRING),
        (r'REGEX_CountMatches("aA", "(?<letter>a)", 0)', 1, "Int64"),
        (r'REGEX_CountMatches("â !中", "[[:alpha:]]")', 2, "Int64"),
        ('REGEX_Match("line1\nline2", "line1.line2")', False, "Bool"),
        ('REGEX_Match("line1\nline2", "(?s)line1.line2")', True, "Bool"),
        ('DateTimeDiff("2024-02-28", "2024-02-29", "days")', -1, "Double"),
        ('DateTimeDiff(Null(), "2024-02-29", "days")', None, "Double"),
        ('DateTimeTrim("", "firstofmonth")', None, STRING),
        ('DateTimeTrim(Null(), "year")', None, STRING),
        ('DateTimeFormat("2024-02-29", Null())', None, STRING),
        ('DateTimeParse("2023-02-29", "%Y-%m-%d")', None, STRING),
    ]
    formulas, expected = matrix(*[
        (field(f"case_{i}", expression, kind), (value,))
        for i, (expression, value, kind) in enumerate(cases)
    ])
    frame = run_matrix(tmp_path, engine, [("id", "Int32")], [(1,)], ("Formula", formula_config(formulas)))
    assert_columns(frame, expected)


def captured_scalar_cases():
    path = Path(__file__).parent / "fixtures" / "native_contracts" / "formula_full_2025_1.json"
    corpus = json.loads(path.read_text(encoding="utf-8"))
    for case in corpus["cases"]:
        name, expression = case["id"], case["expression"]
        if not name.startswith(("n_", "r_", "d_", "a_", "s_", "dt_", "b_", "c_", "m_")):
            continue
        if name.startswith("m_field_no_brackets") or re.search(
            r"\[\w+\]|Rand|UUID|DateTime(Now|Today|Start)|SmartRound|Convert(From|To)CodePage", expression, re.I
        ):
            continue
        classic, amp = (case["expected"][engine] for engine in ("classic", "amp"))
        if not case["display_wrapper"] or classic != amp or classic["status"] != "observed":
            continue
        if len(classic["values"]) == 1 and classic["values"][0]["kind"] == "string":
            yield pytest.param(case["evaluated_expression"], classic["values"][0]["value"], id=name)


@pytest.mark.parametrize(("expression", "expected"), list(captured_scalar_cases()))
def test_captured_classic_and_amp_scalar_values(expression, expected):
    assert evaluate_expression(parse_expression(expression), {}) == expected


@pytest.mark.parametrize("engine", ["O0", "O2"])
def test_compiled_against_captured_classic_and_amp_values(tmp_path, engine):
    # These capture groups include nullable results and native numeric display.
    prefixes = ("s_tonumber_", "m_round_half_even_", "dt_diff_", "dt_trim_", "s_charfromint_", "s_chartoint_",
                "m_md5", "m_bound", "m_binary_", "b_if_", "b_iif_", "m_isempty_", "a_tostring_")
    formulas, expected = matrix(*[
        (field(case.id, case.values[0]), (case.values[1],))
        for case in captured_scalar_cases() if case.id.startswith(prefixes)
    ])
    assert len(formulas) >= 100
    frame = run_matrix(tmp_path, engine, [("id", "Int32")], [(1,)], ("Formula", formula_config(formulas)))
    assert_columns(frame, expected)


@pytest.mark.parametrize("engine", ENGINES[:-1])
@pytest.mark.parametrize(("expression", "source", "kind", "expected", "compiled"), [
    ('Replace([s], "x", "y")', "ax", STRING, ("ay", ""), ("ay", None)),
    ('REGEX_Replace([s], "a", "z")', "A", STRING, ("z", ""), ("A", "")),
    ('Substring([s], -1, 2)', "abc", STRING, ("a", None), ("", None)),
    ('[s] + 1', "1.0", STRING, ("2.0", None), ("1.01", None)),
    ('[s] = 1', "1.0", "Bool", (True, False), (False, False)),
], ids=["replace-null", "regex-default-icase", "substring-negative-start", "mixed-add", "mixed-compare"])
def test_compiler_value_gaps(tmp_path, engine, expression, source, kind, expected, compiled):
    formulas = [field("s", f'IIF(IsNull([x]), Null(), "{source}")'), field("result", expression, kind)]
    frame = run_matrix(tmp_path, engine, [("x", STRING)], [("present",), (None,)],
                       ("Formula", formula_config(formulas)))
    values = tuple(None if pd.isna(value) else value for value in frame["result"])
    if engine != "phase1" and values == compiled:
        pytest.xfail(f"{engine} inlines {expression} as {compiled!r}; expected {expected!r}")
    assert values == expected


@pytest.mark.parametrize("engine", ENGINES[:-1])
def test_compiler_nullable_numeric_truth(tmp_path, engine):
    formulas = [field("flag", 'IIF([x], "yes", "no")')]
    try:
        frame = run_matrix(tmp_path, engine, [("x", "Int64")], [(1,), (None,), (0,)],
                           ("Formula", formula_config(formulas)))
    except AssertionError as error:
        if engine != "phase1" and "Invalid value 'False' for dtype 'Int64'" in str(error):
            pytest.xfail(f"{engine} fills nullable Int64 with False while lowering IIF")
        raise
    assert_columns(frame, {"flag": ("yes", "no", "no")})


@pytest.mark.parametrize("engine", ENGINES[:-1])
def test_grouped_multirow_empty_scalar_path(tmp_path, engine):
    config = multirow_config("[Row-1:A/B] + [Row+1:A/B]", "neighbors", "Nearest")
    frame = run_matrix(tmp_path, engine, [("group", STRING), ("A/B", "Double")], [],
                       ("MultiRowFormula", config))
    if engine != "phase1" and frame.empty and not len(frame.columns):
        pytest.xfail(f"{engine} reconstructs an empty DataFrame without the input or new field")
    assert_columns(frame, {"group": (), "A/B": (), "neighbors": ()})


@pytest.mark.parametrize("engine", ENGINES[:-1])
def test_multirow_fixed_decimal_scalar_contract(tmp_path, engine):
    config = multirow_config('IIF(IsNull([Row+1:A/B]), "2.675", "1.005")', "amount", "NULL")
    config.find("CreateField_Type").text = "FixedDecimal"
    config.find("CreateField_Size").text = "19.2"
    try:
        frame = run_matrix(tmp_path, engine, [("group", STRING), ("A/B", "Double")], [("a", 1), ("a", 2)],
                           ("MultiRowFormula", config))
    except NameError as error:
        if engine != "phase1" and error.name == "_coerce_value":
            pytest.xfail(f"{engine} does not import the FixedDecimal converter for the scalar MultiRow path")
        raise
    assert_columns(frame, {"amount": (Decimal("1.01"), Decimal("2.68"))})
    assert all(isinstance(value, Decimal) for value in frame["amount"])


def test_native_fixture_resolves_conflicting_boundary_assumptions():
    fixture = Path(__file__).parent / "fixtures" / "native_contracts" / "formula_full_2025_1.json"
    cases = {case["id"]: case for case in json.loads(fixture.read_text(encoding="utf-8"))["cases"]}
    # Match the unwrapped evaluator to the raw native value, including native true (-1 in predicate display).
    expected = {"n_null_concat": "x", "n_null_concat2": "x", "n_null_eq_null": True,
                "n_null_ne_1": True, "n_not_null": True, "a_tostring_1d25_1": "1.2"}
    for name, value in expected.items():
        case = cases[name]
        for native in case["expected"].values():
            assert native["status"] == "observed"
            assert native["values"][0]["value"] == ("-1" if value is True else value)
        assert evaluate_expression(parse_expression(case["expression"]), {}) == value
