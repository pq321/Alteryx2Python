import pytest

from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.expressions.evaluator import evaluate_expression
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.generator.vectorized_lowering import try_lower_vectorized


def eval_expr(expression, row):
    return evaluate_expression(parse_expression(expression), row)


def test_expression_evaluates_literals_fields_and_arithmetic():
    row = {"Spend": 19.95, "Visits": 4}

    assert eval_expr('"Alteryx Sample Data"', row) == "Alteryx Sample Data"
    assert eval_expr("[Spend]/[Visits]", row) == pytest.approx(4.9875)
    assert eval_expr("ROUND([Spend]/[Visits], 1)", row) == pytest.approx(5.0)


def test_designer_logical_operators_have_equal_precedence():
    row = {"x": 2}
    assert eval_expr("[x] = 2 OR [x] = 3 AND [x] = 4", row) is False
    assert eval_expr("[x] = 3 AND [x] = 4 OR [x] = 2", row) is True
    assert eval_expr("[x] = 2 OR ([x] = 3 AND [x] = 4)", row) is True


@pytest.mark.parametrize(("expression", "expected"), [
    ("Null() + 1", None),
    ("1 + [Missing]", None),
    ("1 / 0", None),
    ("[Value] / [Missing]", None),
    ("IsNull(1 / 0)", True),
    ('Null() + "text"', "text"),
    ('"text" + Null()', "text"),
])
def test_expression_null_arithmetic(expression, expected):
    assert eval_expr(expression, {"Missing": None, "Value": 2}) == expected


@pytest.mark.parametrize(('expression', 'expected'), [
    ('FindString(Null(), "x")', -1),
    ('EndsWith(Null(), "x")', False),
    ('REGEX_CountMatches(Null(), "x")', 0),
    ('Round(12.26, 0 - 0.1)', 12.3),
    ('Substring("abc", 1)', 'bc'),
    ('Substring("abc", 0, 0 - 1)', ''),
    ('MD5_ASCII("é")', '3406877694691ddd1dfb0aca54681407'),
    ('MD5_ASCII("日本")', 'ea03fcb8c47822bce772cf6c07d0ebbb'),
])
def test_expression_edges_observed_in_designer_2025_1(expression, expected):
    assert eval_expr(expression, {}) == expected


def test_expression_evaluates_if_then_else_and_titlecase():
    assert eval_expr('IF [Latitude] > 39.7 THEN "North" ELSE "South" ENDIF', {"Latitude": 40.1}) == "North"
    assert eval_expr('IF [Latitude] > 39.7 THEN "North" ELSE "South" ENDIF', {"Latitude": 38.5}) == "South"
    assert eval_expr("Titlecase([City])", {"City": "new york"}) == "New York"


def test_expression_evaluates_filter_functions_and_boolean_logic():
    row = {"FieldKey": "result_name", "LastName": None, "Region": "southwest"}

    assert eval_expr('StartsWith([FieldKey], "result_")', row) is True
    assert eval_expr("!IsNull([LastName])", row) is False
    assert eval_expr('[Region]=="South" OR REGEX_Match(UPPERCASE([Region]), ".*WEST")', row) is True
    assert eval_expr('REGEX_Replace([FieldKey], "[^A-Za-z0-9_]", "_")', row) == "result_name"


def test_expression_accepts_symbolic_boolean_operators():
    assert eval_expr("True||False&&False", {}) is False
    assert eval_expr("True||(False&&[Missing]>0)", {}) is True
    assert eval_expr('IF !IsEmpty(Begin)&&!IsEmpty(Dash) THEN "range||" ELSE "" ENDIF',
                     {"Begin": "3", "Dash": "+"}) == "range||"


def test_expression_evaluates_mifid_reshape_functions():
    assert eval_expr('Replace([_CurrentField_], "result_exceptions_0_", "")', {"_CurrentField_": "result_exceptions_0_assetClass"}) == "assetClass"
    assert eval_expr('PadLeft(ToString([OutputOrder]), 3, "0") + "_" + [TargetField]', {"OutputOrder": 7, "TargetField": "Report_Status"}) == "007_Report_Status"
    assert eval_expr('PadLeft([Ref], 6, "0")', {"Ref": None}) is None
    assert eval_expr('PadLeft([Ref], 6, "0")', {"Ref": ""}) == "000000"
    assert eval_expr('PadRight([Ref], 6, "0")', {"Ref": None}) is None
    assert eval_expr('PadRight([Ref], 6, "0")', {"Ref": ""}) == "000000"
    assert eval_expr('IF IsEmpty([Value]) THEN "" ELSE ToString([Value]) ENDIF', {"Value": None}) == ""
    assert eval_expr('IF IsEmpty([Value]) THEN "" ELSE ToString([Value]) ENDIF', {"Value": 10}) == "10"


def test_expression_evaluates_multirow_sample_functions():
    row = {"Clicks": "2026-06-22 12:00:20", "Row-1:Clicks": "2026-06-22 12:00:00"}

    assert eval_expr("DateTimeDiff([Clicks],[Row-1:Clicks],'seconds')", row) == 20
    assert eval_expr("Average([Sales],[Row-1:Sales],[Row-2:Sales])", {"Sales": 10, "Row-1:Sales": 20, "Row-2:Sales": 30}) == 20
    assert eval_expr("trim([Row-1:DownloadData],'<>')", {"Row-1:DownloadData": "<headers>"}) == "headers"
    assert eval_expr("null()", {}) is None


def test_expression_evaluates_dynamicselect_name_helpers():
    assert eval_expr("LEFT([Name],6)=='datum_'", {"Name": "datum_price"}) is True
    assert eval_expr("RIGHT([Name],4) != 'type'", {"Name": "datum_price"}) is True


@pytest.mark.parametrize(("expression", "expected"), [
    (r'FileGetDir("C:\a\b\")', "C:\\a\\b\\"),
    ('FileGetDir("C:/a/b/c.txt")', "C:/a/b/"),
    ('FileGetDir(Null())', ""),
    (r'FileGetExt("C:\a\.bashrc")', ".bashrc"),
    (r'FileGetExt("C:\a\c.")', ""),
    (r'FileGetFileName("C:\a\.bashrc")', ""),
    (r'FileGetFileName("C:\a\b\")', ""),
    (r'FileAddPaths("C:\a\", "b.txt")', r"C:\a\b.txt"),
    (r'FileAddPaths("C:\a", "D:\b.txt")', r"C:\a\D:\b.txt"),
    (r'FileAddPaths("C:\a", Null())', r"C:\a"),
    (r'FileAddPaths(Null(), "b.txt")', "b.txt"),
])
def test_designer_windows_path_expressions(expression, expected):
    assert eval_expr(expression, {}) == expected


def test_designer_promotes_integer_literals_past_int64():
    int64_max = parse_expression("9223372036854775807").value
    above_int64 = parse_expression("9223372036854775808").value
    assert type(int64_max) is int
    assert type(above_int64) is float


@pytest.mark.parametrize("expression", ["1e309", "-1e309"])
def test_designer_exponent_overflow_lowers_as_a_python_number(expression):
    from ast import literal_eval

    lowered = try_lower_vectorized(parse_expression(expression), "df")
    assert literal_eval(lowered.code) == float(expression)


def test_expression_rejects_unsupported_functions_explicitly():
    with pytest.raises(UnsupportedExpressionError, match="Unsupported expression function"):
        eval_expr("UnsupportedDemoFunction()", {})
