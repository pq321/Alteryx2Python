import pytest

from alteryx2python.expressions.evaluator import evaluate_expression
from alteryx2python.expressions.parser import parse_expression


@pytest.mark.parametrize(("expression", "expected"), [
    ("Sin(0)", 0),
    ("Sin(PI() / 2)", 1),
    ("Sin(Null())", None),
    ("Cos(0)", 1),
    ("Tan(0)", 0),
    ("Atan(1)", 0.785398163397448),
    ("Atan2(0, -1)", 3.14159265358979),
    ("Atan2(0, 0)", 0),
    ("Atan2(Null(), 1)", None),
    ("Sinh(0)", 0),
    ("Cosh(0)", 1),
    ("Tanh(0)", 0),
    ("Exp(1000)", None),
    ("Median(1, 3, 2)", 2),
    ("Median(1, 2, 3, 4)", 2.5),
    ("BinaryAnd(3, 1)", 1),
    ("BinaryOr(1, 2)", 3),
    ("BinaryXOr(3, 1)", 2),
    ("BinaryNot(0)", -1),
    ('CharToInt("")', 0),
    ('CharToInt("AB")', 65),
    ('BinToInt("2")', 0),
    ('BinToInt("-101")', -5),
    ("IntToBin(-5)", "1111111111111111111111111111111111111111111111111111111111111011"),
    ("IntToHex(255)", "FF"),
    ("IntToHex(-255)", "FFFFFFFFFFFFFF01"),
    ("IntToHex(Null())", None),
    ('HexToNumber("ff")', 255),
    ('HexToNumber("0xff")', 0),
    ('HexToNumber("-ff")', 0),
    ('HexToNumber("gg")', 0),
    ('IsInteger("5")', True),
    ("IsInteger(Null())", True),
    ("IsNumber(Null())", True),
    ("IsString(Null())", True),
    ("IsSpatialObj(Null())", True),
    ("IsSpatialObj(1)", False),
    ("GetVal(1, 2)", None),
    ('GetVal(1, "a", "b")', "b"),
    ('CompareDictionary("a", "b")', -1),
    ('CompareDictionary(Null(), "a")', -1),
    ('CompareDictionary("minus -2", "minus -10")', 1),
    ('CompareDictionary("minus-2", "minus-10")', -1),
    ('Soundex("Robert")', "R163"),
    ('Soundex("Rupert")', "R163"),
    ('Soundex_Digits("14L Broadway")', "14"),
    ('Soundex_Digits("Robert")', "R163"),
])
def test_standard_formula_function_observed_in_designer(expression, expected):
    result = evaluate_expression(parse_expression(expression), {})
    if isinstance(expected, float):
        assert result == pytest.approx(expected)
    else:
        assert result == expected


def test_standard_formula_missing_environment_variable_is_null(monkeypatch):
    monkeypatch.delenv("__NO_SUCH_VAR_SEMANTICS_PROBE__", raising=False)
    expression = parse_expression('GetEnvironmentVariable("__NO_SUCH_VAR_SEMANTICS_PROBE__")')
    assert evaluate_expression(expression, {}) is None


def test_standard_formula_type_predicates_use_declared_fields():
    values = {"flag": True, "day": "2024-03-15"}
    field_types = {"flag": "Bool", "day": "Date"}
    for source, expected in [
        ("IsNumber([flag])", True),
        ("IsString([flag])", False),
        ("IsNumber([day])", False),
        ("IsString([day])", True),
    ]:
        assert evaluate_expression(parse_expression(source), values, field_types=field_types) is expected
