"""Scalar Select matrix and mixed-schema Union/AutoField regressions."""

from datetime import date, datetime, time
from decimal import Decimal
from itertools import product
import subprocess
import sys
from types import SimpleNamespace
import warnings

import pandas as pd
import pytest

from alteryx2python.generator.native_fields import coerce, project_batch_schema
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.source_linker import SourceLinker
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.autofield import _auto_convert, autofield_tool
from alteryx2python.tools.field_contracts import coerce_field, field_text
from alteryx2python.tools.select import select_tool
from alteryx2python.tools.union import union_tool
from alteryx2python.workflow_generator import WorkflowBuilder


WIDTHS = {
    "Bool": 1, "Byte": 1, "Int16": 2, "Int32": 4, "Int64": 8,
    "FixedDecimal": "19.2", "Float": 4, "Double": 8, "String": 24,
    "WString": 24, "V_String": 24, "V_WString": 24, "Date": 10,
    "Time": 8, "DateTime": 19, "Blob": None, "SpatialObj": None,
}
OPAQUE = {"Blob", "SpatialObj"}
TEXT = ("String", "WString", "V_String", "V_WString")
INTEGER = {
    "Byte": (0, 255), "Int16": (-32768, 32767),
    "Int32": (-(2**31), 2**31 - 1), "Int64": (-(2**63), 2**63 - 1),
}
MONEY = [24992001.38, 50033509.39, 24974489.46, 50000000.09, 122369402.99]
# Classic 2025.1.2.165, RecordCopier (AlteryxRecordInfo.Net / RecordLib).
# UBS XLSX serialization has different spellings for these same doubles.
MONEY_TEXT = ["24992001.38", "50033509.39", "24974489.46", "50000000.09", "122369402.99"]
FLOAT_VALUES = [3.0, 0.1 + 0.2, 1e-7, 1e16, -0.0, float("nan"), float("inf"),
                -float("inf"), None, 12.7, 12.5, -12.5, 0.0, 1.0, -1.0, 2.0]
TEXT_VALUES = [
    "True", "False", "true", "false", "1", "0", "-1", "T", "F", "Yes", "No", "", None,
    "abc", "12.7", "12.5", "-12.5", " 42 ", "00042", "1,234.50", "$42", "é€中",
    "2024-02-30", "TBD", "2024-02-29", "2024-09-20 14:30:05", "14:30:05",
    "2024-02-29oops", "12345678901234567890123456789",
]


def _frame(columns, declarations):
    frame = pd.DataFrame(columns)
    frame.attrs["alteryx_schema"] = [
        {"name": name, "type": kind, "size": WIDTHS[kind]} for name, kind in declarations.items()
    ]
    return frame


@pytest.fixture(scope="module")
def source_frames():
    values = {
        "Bool": [True, False, None],
        **{kind: [minimum, maximum, 0, 1, None] for kind, (minimum, maximum) in INTEGER.items()},
        "FixedDecimal": [Decimal(value) for value in ("12.70", "12.50", "-12.50", "1.20", "-0.00")]
        + [None],
        "Float": [*FLOAT_VALUES, *MONEY],
        "Double": [*FLOAT_VALUES, *MONEY],
        **{kind: TEXT_VALUES for kind in TEXT},
        "Date": [date(2024, 9, 20), date(2024, 2, 29), "2024-09-20", None],
        "Time": [time(0), time(14, 30, 5), "14:30:05", None],
        "DateTime": [datetime(2024, 9, 20), datetime(2024, 9, 20, 14, 30, 5), None],
        "Blob": [b"abc", b"\x00\xff", b"", None],
        "SpatialObj": [{"type": "Point", "coordinates": [1, 2]}, None],
    }
    storage = {"Float": "float32", "Double": "float64", "Bool": "boolean", "Byte": "UInt8",
               **{kind: kind for kind in INTEGER if kind != "Byte"}}
    frames = {kind: _frame({"value": pd.Series(cells, dtype=storage.get(kind, object),
                                             index=range(10, 10 + len(cells)))}, {"value": kind})
              for kind, cells in values.items()}
    frames["DateTime64"] = _frame({"value": pd.Series(values["DateTime"], dtype="datetime64[ns]")},
                                  {"value": "DateTime"})
    return frames


def _isolated_python(tmp_path, script, *args):
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(script), *args], cwd=tmp_path,
        capture_output=True, encoding="utf-8", errors="replace", timeout=90, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture(scope="module", params=["strict", "modern"])
def emitted_matrix(request, tmp_path_factory, source_frames):
    """Execute emitted native_fields expressions without importing the project."""
    semantics = request.param
    root = tmp_path_factory.mktemp(semantics)
    pd.to_pickle(source_frames, root / "input.pkl")
    linker = SourceLinker()
    compiler = SimpleNamespace(linker=linker, semantics=semantics)
    cases = []
    for dtype, size in WIDTHS.items():
        expression = coerce(compiler, "values", dtype, size)
        cases.append(f"    {dtype!r}: lambda values: {expression},")
    script = root / "matrix.py"
    script.write_text(linker.render() + "\n" + """
import sys
import warnings
from pathlib import Path

assert sys.flags.isolated
casts = {
""" + "\n".join(cases) + """
}
root = Path(__file__).parent
results = {}
for label, frame in pd.read_pickle(root / "input.pkl").items():
    for target, cast in casts.items():
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            try:
                value = cast(frame["value"])
            except ValueError as error:
                value = str(error)
            results[label, target] = value, [str(item.message) for item in caught]
assert not any(name.split(".")[0] == "alteryx2python" for name in sys.modules)
pd.to_pickle(results, root / "result.pkl")
""", encoding="utf-8")
    _isolated_python(root, script)
    return semantics, pd.read_pickle(root / "result.pkl")


@pytest.mark.parametrize(("source", "target"), product([*WIDTHS, "DateTime64"], WIDTHS))
def test_select_conversion_matrix(source, target, source_frames, emitted_matrix):
    semantics, compiled = emitted_matrix
    input_frame = source_frames[source]
    context = WorkflowContext(runtime_config={"semantics": semantics})
    size = WIDTHS[target]
    settings = {"select_fields": [{"source": "value", "dtype": target, "size": size}]}
    emitted, expected_warnings = compiled[source, target]
    unsupported = source != target and (source in OPAQUE or target in OPAQUE)
    if unsupported:
        with pytest.raises(ValueError, match="Unsupported declared field conversion") as error:
            select_tool({"Input": input_frame}, settings, context)
        assert str(error.value) == emitted
        return
    with warnings.catch_warnings(record=True) as diagnostics:
        warnings.simplefilter("always")
        actual = select_tool({"Input": input_frame}, settings, context)["Output"]
    pd.testing.assert_series_equal(actual["value"], emitted, check_exact=True)
    assert [str(item.message) for item in diagnostics] == expected_warnings
    assert actual.attrs["alteryx_schema"] == [{"name": "value", "type": target, "size": size}]


def _cells(series):
    return [None if pd.isna(value) else value for value in series]


# One non-null value and one null per pair from Classic 2025.1.2.165's
# AlteryxRecordInfoNet.RecordCopier. Both axes follow the scalar WIDTHS order.
CLASSIC_VALUES = (
    True, 42, -42, 42000, 9007199254740993, Decimal("-12.5000"), 12.7, -12.5,
    "12.7", "T", "2024-02-29", "12:34:56", "2024-09-20", "12:34:56",
    "2024-09-20 12:34:56",
)
CLASSIC_TEXT = (
    ("True", "1", "1", "1", "1", None, "1", "1", "True", "True", "True", "True", None, None, None),
    ("True", "42", "42", "42", "42", "42.00", "42", "42", "42", "42", "42", "42", None, None, None),
    ("True", None, "-42", "-42", "-42", "-42.00", "-42", "-42", "-42", "-42", "-42", "-42", None, None, None),
    ("True", None, None, "42000", "42000", "42000.00", "42000", "42000", "42000", "42000", "42000", "42000", None, None, None),
    ("True", None, None, None, "9007199254740993", "9007199254740993.00", "9.007199e+15", "9.00719925474099e+15", "9007199254740993", "9007199254740993", "9007199254740993", "9007199254740993", None, None, None),
    ("True", None, "-12", "-12", "-12", "-12.50", "-12.5", "-12.5", "-12.5000", "-12.5000", "-12.5000", "-12.5000", None, None, None),
    ("True", "13", "13", "13", "13", "12.70", "12.7", "12.6999998092651", "12.7", "12.7", "12.7", "12.7", None, None, None),
    ("True", None, "-13", "-13", "-13", "-12.50", "-12.5", "-12.5", "-12.5", "-12.5", "-12.5", "-12.5", None, None, None),
    ("True", "12", "12", "12", "12", "12.70", "12.7", "12.7", "12.7", "12.7", "12.7", "12.7", None, None, None),
    ("True", None, None, None, None, None, None, None, "T", "T", "T", "T", None, None, None),
    ("True", None, "2024", "2024", "2024", None, "2024", "2024", "2024-02-29", "2024-02-29", "2024-02-29", "2024-02-29", "2024-02-29", None, "2024-02-29 00:00:00"),
    ("True", "12", "12", "12", "12", None, "12", "12", "12:34:56", "12:34:56", "12:34:56", "12:34:56", None, "12:34:56", None),
    ("True", None, "2024", "2024", "2024", None, "2024", "2024", "2024-09-20", "2024-09-20", "2024-09-20", "2024-09-20", "2024-09-20", None, "2024-09-20 00:00:00"),
    ("True", "12", "12", "12", "12", None, "12", "12", "12:34:56", "12:34:56", "12:34:56", "12:34:56", None, "12:34:56", None),
    ("True", None, "2024", "2024", "2024", None, "2024", "2024", "2024-09-20 12:34:56", "2024-09-20 12:34:56", "2024-09-20 12:34:56", "2024-09-20 12:34:56", "2024-09-20", "12:34:56", "2024-09-20 12:34:56"),
)


def test_classic_record_copier_reference_matrix():
    scalar_types = [kind for kind in WIDTHS if kind not in OPAQUE]
    for source, value, reference in zip(scalar_types, CLASSIC_VALUES, CLASSIC_TEXT, strict=True):
        frame = _frame({"value": pd.Series([value, None], dtype="float32" if source == "Float" else object)},
                       {"value": source})
        for target, expected in zip(scalar_types, reference, strict=True):
            size = 19 if target in TEXT else WIDTHS[target]
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                result = coerce_field(frame["value"], target, size)
            assert [field_text(cell, target) for cell in result] == [expected, None], (source, target)


@pytest.mark.parametrize("kind", TEXT)
@pytest.mark.parametrize("semantics", ["strict", "modern"])
def test_float_text_values(kind, semantics):
    values = pd.Series([*FLOAT_VALUES[:9], *MONEY], dtype="float64")
    assert _cells(coerce_field(values, kind, 40, semantics=semantics)) == [
        "3", "0.3", "0.0000001", "1.e+16", "-0", None, "1.#INF", "-1.#INF", None, *MONEY_TEXT,
    ]
    values = pd.Series([*FLOAT_VALUES[:9], MONEY[0]], dtype="float32")
    assert _cells(coerce_field(values, kind, 40, semantics=semantics)) == [
        "3", "0.3", "1.e-07", "1.e+16", "-0", None, "1.#INF", "-1.#INF", None, "2.4992e+07",
    ]


def test_boxed_native_nan_is_distinct_from_null():
    source = _frame({"value": pd.Series([float("nan"), -float("nan"), None], dtype=object)}, {"value": "Double"})
    assert _cells(coerce_field(source["value"], "V_WString")) == ["1.#QNAN", "-1.#IND", None]


def test_native_numeric_special_cases():
    with pytest.warns(RuntimeWarning, match="Int64 conversion overflow"):
        integers = coerce_field(pd.Series([1e20, -2.0**63, float("inf"), None]), "Int64")
    assert _cells(integers) == [-(2**63), -(2**63), -(2**63), None]
    floats = coerce_field(pd.Series([3.4028234663852886e38, 3.5e38, -3.5e38, None]), "Float")
    assert _cells(floats) == [3.4028234663852886e38, float("inf"), -float("inf"), None]


@pytest.mark.parametrize("kind", TEXT)
def test_text_width_and_encoding(kind):
    values = pd.Series(["é€中国", "abcde", None, ""], dtype="string")
    with pytest.warns(RuntimeWarning, match="truncated"):
        strict = coerce_field(values, kind, 3)
    with pytest.warns(RuntimeWarning, match="preserved without truncation"):
        modern = coerce_field(values, kind, 3, semantics="modern")
    assert _cells(strict) == ["é??" if kind in {"String", "V_String"} else "é€中", "abc", None, ""]
    assert _cells(modern) == ["é€中国", "abcde", None, ""]


def test_bool_coercion():
    assert _cells(coerce_field(pd.Series(TEXT_VALUES[:14]), "Bool")) == [
        True, False, True, False, True, False, False, True, False, False, False, False, None, False,
    ]
    values = pd.Series([0, 1, -1, 2, 0.0, None], dtype=object)
    assert _cells(coerce_field(values, "Bool")) == [False, True, True, True, False, None]
    flags = pd.Series([True, False, None], dtype="boolean")
    assert _cells(coerce_field(flags, "V_WString")) == ["True", "False", None]
    for kind in ("Byte", "Int16", "Int32", "Int64", "Double"):
        assert _cells(coerce_field(flags, kind)) == [1, 0, None]
    with pytest.warns(RuntimeWarning, match="FixedDecimal conversion"):
        assert _cells(coerce_field(flags, "FixedDecimal")) == [None, None, None]


@pytest.mark.parametrize("target", INTEGER)
def test_integer_limits_rounding_and_invalid_values(target):
    low, high = INTEGER[target]
    values = pd.Series([str(low), str(high), low - 1, high + 1, "12.7", 12.7, 12.5, -12.5,
                        Decimal("12.50"), " 42 ", "00042", "1,234", "$42", "", None, "abc"],
                       dtype=object)
    with pytest.warns(RuntimeWarning, match="overflow/invalid"):
        strict = coerce_field(values, target)
    assert _cells(strict) == [
        low, high, None, None, 12, 13, 13, None if target == "Byte" else -13,
        12, 42, 42, 1, None, None, None, None,
    ]
    with pytest.warns(RuntimeWarning) as caught:
        modern = coerce_field(values, target, semantics="modern")
    assert any("legacy Alteryx bounds" in str(item.message) for item in caught)
    assert _cells(modern) == [
        low, high, low - 1, high + 1, 12, 12, 12, -12, 12, 42, 42, None, None, None, None, None,
    ]


@pytest.mark.parametrize(("size", "expected"), [
    ("19.2", ["12.35", "-1.24", "2.67", "0.12", "99999.00"]),
    ("10.4", ["12.3450", "-1.2350", "2.6750", "0.1250", "99999.0000"]),
    ("5.0", ["12", "-1", "3", "0", "99999"]),
])
def test_fixed_decimal_precision_scale_and_rounding(size, expected):
    values = pd.Series(["12.345", Decimal("-1.235"), 2.675, 0.125, "99999", None, "", float("nan"),
                        float("inf"), "123456789012345678901"], dtype=object)
    with pytest.warns(RuntimeWarning, match="FixedDecimal conversion overflow"):
        result = coerce_field(values, "FixedDecimal", size)
    assert [str(value) for value in result[:5]] == expected
    assert result.iloc[5:].isna().all()
    assert result.iloc[0] + result.iloc[1] == Decimal(expected[0]) + Decimal(expected[1])
    assert _cells(coerce_field(result.iloc[:5], "Double")) == list(map(float, expected))
    assert _cells(coerce_field(result.iloc[:5], "String", 30)) == expected


@pytest.mark.parametrize("storage", [object, "datetime64[ns]"])
def test_temporal_casts_are_independent_of_pandas_storage(storage):
    times = pd.Series([datetime(2024, 9, 20), datetime(2024, 9, 20, 14, 30, 5), None], dtype=storage)
    assert _cells(coerce_field(times, "V_WString")) == ["2024-09-20 00:00:00", "2024-09-20 14:30:05", None]
    assert _cells(coerce_field(times, "Time")) == ["00:00:00", "14:30:05", None]
    dates = coerce_field(times, "Date")
    assert _cells(dates) == ["2024-09-20", "2024-09-20", None]
    assert _cells(coerce_field(dates, "DateTime")) == ["2024-09-20 00:00:00"] * 2 + [None]
    source = pd.Series(["2024-02-30", "TBD", "", None, "2024-02-29", "2024-02-29oops"])
    assert _cells(coerce_field(source, "Date")) == [None, None, None, None, "2024-02-29", "2024-02-29"]


def test_batch_select_uses_the_same_field_contract():
    frame = _frame({"value": [MONEY[0]]}, {"value": "Double"})
    result = project_batch_schema(
        frame, '<SelectField field="value" type="V_WString" size="30" />', [], None,
    )
    assert result["value"].tolist() == MONEY_TEXT[:1]
    assert result.attrs["alteryx_schema"] == [{"name": "value", "type": "V_WString", "size": 30}]


UNION_CASES = {
    "integer_float": ("Int16", 2, "Double", 2.5, "Double", [2.0, 2.5]),
    "integer_text": ("Int64", 9007199254740993, "V_String", "Y", "V_String", ["9007199254740993", "Y"]),
    "date_text": ("Date", date(2024, 9, 20), "V_WString", "TBD", "V_WString", ["2024-09-20", "TBD"]),
    "date_datetime": ("Date", "2024-09-20", "DateTime", "2024-09-20 14:30:05", "DateTime",
                      ["2024-09-20 00:00:00", "2024-09-20 14:30:05"]),
    "bool_integer": ("Bool", True, "Int16", 2, "Int16", [1, 2]),
    "bool_text": ("Bool", False, "V_WString", "?", "V_WString", ["False", "?"]),
    "decimal_double": ("FixedDecimal", Decimal("5.25"), "Double", 3.125, "Double", [5.25, 3.125]),
}


def _union_inputs(mode, empty=False):
    left, right, left_types, right_types = {}, {}, {}, {}
    for name, (kind_a, a, kind_b, b, _, _) in UNION_CASES.items():
        right_name = name if mode == "ByName" else f"right_{name}"
        left[name], left_types[name] = pd.Series([] if empty else [a], dtype=object), kind_a
        right[right_name], right_types[right_name] = pd.Series([b], dtype=object), kind_b
    left["missing"] = pd.Series([] if empty else [2**63 - 1], dtype=object)
    left_types["missing"] = "Int64"
    return _frame(left, left_types), _frame(right, right_types)


@pytest.mark.parametrize("mode", ["ByName", "ByPos"])
@pytest.mark.parametrize("empty", [False, True])
def test_union_widens_values_and_retains_contracts(mode, empty):
    left, right = _union_inputs(mode, empty)
    result = union_tool({"A": left, "B": right},
                        {"mode": mode, "by_name_error_mode": "Ignore"}, WorkflowContext())["Output"]
    assert result.columns.tolist() == [*UNION_CASES, "missing"]
    for name, (*_, kind, expected) in UNION_CASES.items():
        observed = result[name].tolist()
        expected = expected[1:] if empty else expected
        assert observed == expected
        assert list(map(type, observed)) == list(map(type, expected))
        assert next(field["type"] for field in result.attrs["alteryx_schema"] if field["name"] == name) == kind
    assert result["missing"].tolist() == ([None] if empty else [2**63 - 1, None])


@pytest.mark.parametrize(("values", "storage", "expected"), [
    (["00123", "9"], "object", ["00123", "9"]),
    (["0", "255"], "UInt8", [0, 255]),
    (["-1", "256"], "Int16", [-1, 256]),
    (["-32769", "32768"], "Int32", [-32769, 32768]),
    (["2147483648", "9223372036854775807", None], "Int64", [2147483648, 9223372036854775807, None]),
    (["9223372036854775808"], "object", ["9223372036854775808"]),
    ([1, "2.5", None], "float64", [1.0, 2.5, None]),
    (["true", "False", None], "boolean", [True, False, None]),
    (["2024-02-29", "2024-09-20"], "string", ["2024-02-29", "2024-09-20"]),
    (["2024-02-30", "2024-09-20"], "object", ["2024-02-30", "2024-09-20"]),
    ([None, None], "object", [None, None]),
    ([], "object", []),
])
def test_autofield_inference(values, storage, expected):
    source = pd.Series(values, dtype=object)
    result = _auto_convert(source)
    assert str(result.dtype) == storage
    assert _cells(result) == expected


def test_autofield_replaces_stale_schema():
    frame = _frame({"amount": ["1", "2.5"], "code": ["00123", "00321"], "day": ["2024-02-29", None]},
                   {"amount": "V_String", "code": "V_String", "day": "V_WString"})
    result = autofield_tool({"Input": frame}, {"fields": ["*Unknown"]}, WorkflowContext())["Output"]
    assert result.attrs["alteryx_schema"] == [
        {"name": "amount", "type": "Double", "size": 8},
        {"name": "code", "type": "V_String", "size": 24},
        {"name": "day", "type": "Date", "size": 10},
    ]


def _compiled_result(tmp_path, builder, tables, level, semantics="strict"):
    package = tmp_path / "compiled"
    workflow_path = tmp_path / "workflow.yxmd"
    workflow_path.write_text(builder.render(), encoding="utf-8")
    ir = XmlWorkflowParser().parse(workflow_path)
    ModularPackageGenerator().generate(ir, optimization_level=level, semantics=semantics).write(package)
    pd.to_pickle(tables, tmp_path / "tables.pkl")
    script = tmp_path / "invoke.py"
    script.write_text("""
import sys
from pathlib import Path
import pandas as pd

root = Path(__file__).parent
sys.path.insert(0, str(root))
from compiled.pipeline import transform

assert sys.flags.isolated
result = transform(pd.read_pickle(root / "tables.pkl"))
assert not any(name.split(".")[0] == "alteryx2python" for name in sys.modules)
pd.to_pickle(result, root / "output.pkl")
""", encoding="utf-8")
    _isolated_python(tmp_path, script)
    return pd.read_pickle(tmp_path / "output.pkl")


def _add_compiler_input(builder, name, position):
    return builder._node("DbFileInput", f'<File FileFormat="0">{name}.csv</File>', position)


@pytest.mark.parametrize("level", [0, 2])
@pytest.mark.parametrize("mode", ["ByName", "ByPos"])
def test_compiled_union_values_and_schema(tmp_path, level, mode):
    left, right = _union_inputs(mode)
    builder = WorkflowBuilder()
    a = _add_compiler_input(builder, "left", (0, 0))
    b = _add_compiler_input(builder, "right", (0, 100))
    union = builder._node("Union", f"<Mode>{mode}</Mode><ByName_ErrorMode>Ignore</ByName_ErrorMode>", (200, 0))
    builder.connect(a, union)
    builder.connect(b, union)
    actual = _compiled_result(tmp_path, builder, {f"input_{a}": left, f"input_{b}": right}, level)
    expected = union_tool({"Input": left, "Input_2": right},
                          {"mode": mode, "by_name_error_mode": "Ignore"}, WorkflowContext())["Output"]
    pd.testing.assert_frame_equal(actual, expected, check_exact=True)
    assert actual.attrs == expected.attrs


@pytest.mark.parametrize("level", [0, 2])
def test_compiled_autofield_and_select(tmp_path, level):
    frame = pd.DataFrame({"code": ["00123", "00234", None], "units": ["-1", "256", None],
                          "flag": ["t", "n", None], "day": ["2024-02-29", "TBD", None]})
    builder = WorkflowBuilder()
    source = _add_compiler_input(builder, "source", (0, 0))
    auto = builder._node("AutoField", '<Fields><Field field="units" selected="True"/></Fields>', (100, 0))
    select = builder.add_select([(name, "True") for name in frame], False,
                                field_types={"flag": ("Bool", 1), "day": ("Date", 10)})
    builder.connect(source, auto)
    builder.connect(auto, select)
    actual = _compiled_result(tmp_path, builder, {f"input_{source}": frame}, level)
    auto_config = {"fields": ["units"]}
    select_config = {"select_fields": [{"source": name, "dtype": {"flag": "Bool", "day": "Date"}.get(name)}
                                       for name in frame]}
    context = WorkflowContext()
    inferred = autofield_tool({"Input": frame}, auto_config, context)["Output"]
    expected = select_tool({"Input": inferred}, select_config, context)["Output"]
    pd.testing.assert_frame_equal(actual, expected, check_exact=True)


@pytest.mark.parametrize("level", [0, 2])
def test_compiled_modern_select_uses_native_text_and_preserves_legacy_overflow(tmp_path, level):
    frame = _frame(
        {"price": MONEY, "label": ["é€中tail"] * len(MONEY),
         "count": ["-1", "256", "12.5", "1", "9223372036854775808"]},
        {"price": "Double", "label": "V_WString", "count": "V_WString"},
    )
    types = {"price": ("V_WString", 30), "label": ("V_String", 3), "count": ("Byte", 1)}
    builder = WorkflowBuilder()
    source = _add_compiler_input(builder, "source", (0, 0))
    select = builder.add_select([(name, "True") for name in frame], False, field_types=types)
    builder.connect(source, select)
    actual = _compiled_result(tmp_path, builder, {f"input_{source}": frame}, level, semantics="modern")
    config = {"select_fields": [{"source": name, "dtype": kind, "size": size}
                                for name, (kind, size) in types.items()]}
    context = WorkflowContext(runtime_config={"semantics": "modern"})
    with pytest.warns(RuntimeWarning) as caught:
        expected = select_tool({"Input": frame}, config, context)["Output"]
    assert len(caught) == 2
    pd.testing.assert_frame_equal(actual, expected, check_exact=True)
    assert actual["price"].tolist() == MONEY_TEXT
    assert actual["label"].tolist() == ["é€中tail"] * len(MONEY)
    assert actual["count"].tolist() == [-1, 256, 12, 1, 9223372036854775808]


@pytest.mark.parametrize("level", [0, 2])
def test_compiled_strict_select_double_text_and_large_int_textinput_and_autofield_schema(tmp_path, level):
    """Verify strict modular Select Double->Text ('3'), '1,234'->Double (1.0), AutoField schema, and TextInput Int64 > 2^53."""
    from alteryx2python.parser.tool_parsers.summarize_parser import parse_summarize_config

    wf = tmp_path / "strict_compiler_gaps.yxmd"
    wf.write_text(
        """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2025.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput" />
      <Properties><Configuration>
        <Fields>
          <Field name="big_id" />
          <Field name="num_str" />
          <Field name="dbl" />
        </Fields>
        <Data>
          <r><c>9007199254740993</c><c>1,234</c><c>3.0</c></r>
          <r><c></c><c>42</c><c>12.5</c></r>
        </Data>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxTextInput" />
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxBasePluginsGui.AutoField.AutoField" />
      <Properties><Configuration><Fields><Field field="*Unknown" selected="True" /></Fields></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxAutoField" />
    </Node>
    <Node ToolID="3">
      <GuiSettings Plugin="AlteryxBasePluginsGui.AlteryxSelect.AlteryxSelect" />
      <Properties><Configuration>
        <OrderChanged value="False" />
        <SelectFields>
          <SelectField field="big_id" selected="True" type="Int64" size="8" />
          <SelectField field="num_str" selected="True" type="Double" size="8" />
          <SelectField field="dbl" selected="True" type="V_WString" size="20" />
          <SelectField field="*Unknown" selected="True" />
        </SelectFields>
      </Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxSelect" />
    </Node>
    <Node ToolID="4">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput" />
      <Properties><Configuration><File FileFormat="0">out.csv</File><FormatSpecificOptions><CodePage>65001</CodePage></FormatSpecificOptions></Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="AlteryxDbFileOutput" />
    </Node>
  </Nodes>
  <Connections>
    <Connection><Origin ToolID="1" Connection="Output" /><Destination ToolID="2" Connection="Input" /></Connection>
    <Connection><Origin ToolID="2" Connection="Output" /><Destination ToolID="3" Connection="Input" /></Connection>
    <Connection><Origin ToolID="3" Connection="Output" /><Destination ToolID="4" Connection="Input" /></Connection>
  </Connections>
</AlteryxDocument>
""",
        encoding="utf-8",
    )
    workflow = XmlWorkflowParser().parse(wf)
    pkg = tmp_path / f"pkg_o{level}"
    out = tmp_path / f"out_o{level}"
    ModularPackageGenerator().generate(workflow, optimization_level=level).write(pkg)
    proc = subprocess.run(
        [sys.executable, "-I", str(pkg / "cli.py"), "--input-dir", str(tmp_path), "--output-dir", str(out)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    lines = (out / "out.csv").read_text(encoding="utf-8-sig").strip().splitlines()
    assert lines == ["big_id,num_str,dbl", "9007199254740993,1,3", ",42,12.5"]

    parsed_sum = parse_summarize_config(
        {
            "SummarizeFields": {
                "SummarizeField": [
                    {"attributes": {"field": "x", "action": "Percentile", "rename": "p90"}, "Percentile": {"attributes": {"value": "90"}}},
                    {"attributes": {"field": "y", "action": "First", "rename": "f_y"}, "IgnoreNulls": {"attributes": {"value": "True"}}},
                ]
            }
        }
    ).normalized_config["summarize_fields"]
    assert parsed_sum[0]["percentile"] == 90.0
    assert parsed_sum[1]["ignore_nulls"] is True
