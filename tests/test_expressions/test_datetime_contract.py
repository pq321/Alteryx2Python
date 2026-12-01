import math

import pytest

from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.expressions.evaluator import evaluate_expression
from alteryx2python.expressions.parser import parse_expression


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ('DateTimeAdd("2024-03-15", NULL(), "days")', "2024-03-15 00:00:00"),
        ('DateTimeAdd("2024-03-15", 2, "weeks")', None),
        ('DateTimeAdd("2024-03-15", 1, "quarters")', None),
        ('DateTimeAdd("2024-03-15 10:20:30", 1500, "milliseconds")', "2024-03-15 10:20:31.500"),
        ('DateTimeAdd("2024-03-15 10:20:30", 1500, "microseconds")', "2024-03-15 10:20:30.001500"),
        ('DateTimeDiff("2024-03-15", "2024-03-01", "weeks")', None),
        ('DateTimeDiff("2024-03-15", "2024-03-01", "mi")', None),
        ('DateTimeDiff("2023-01-01 00:00:00", "2023-01-01 00:00:01", "milliseconds")', -1000),
        ('DateTimeParse("2023-01-02", "%Y-%m-%d")', "2023-01-02"),
        ('DateTimeParse("  2023-01-02  ", "%Y-%m-%d")', "2023-01-02"),
        ('DateTimeParse("2023-01-02", "%Y-%m-%d%t")', "2023-01-02"),
        ('DateTimeParse("2023-01-02 10:20", "%Y-%m-%d")', "2023-01-02"),
        ('DateTimeParse("2023-01", "%Y-%m-%d")', "2023-01-01"),
        ('DateTimeParse("01/02/2023", "%Y-%m-%d")', "2001-02-20"),
        ('DateTimeParse("2023-01-02 %", "%Y-%m-%d %%")', None),
        ('DateTimeParse("10:20:30", "%T")', "10:20:30"),
        ('DateTimeParse("10:20:30", "%X")', None),
        ('DateTimeParse("Sunday", "%A")', None),
        ('DateTimeFormat("2024-03-15", "%Y-%m-%d %H:%M:%S")', "2024-03-15 00:00:00"),
        ('DateTimeFormat("10:20:30", "%H:%M:%S")', "10:20:30"),
        ('DateTimeFormat("2024-03-15 22:20:30", "%l:%M %P")', "10:20 pm"),
        ('DateTimeFormat("2024-03-15 10:20:30", "%c")', "3/15/2024 10:20:30 AM"),
        ('DateTimeFormat("2024-03-15 10:20:30", "%3f")', "000f"),
        ('DateTimeFormat("2024-03-15 10:20:30", "%01H")', None),
        ('DateTimeFormat("2024-03-15 10:20:30", "%Y-%")', None),
        ('DateTimeFormat("2024-03-15 10:20:30", NULL())', None),
        ('DateTimeFormat("2024-03-15 10:20:30 UTC", "%Z")', None),
        ('DateTimeTrim("2024-03-15 10:20:30.123456", "millisecond")', None),
    ],
)
def test_native_formula_datetime_rules(expression, expected):
    assert evaluate_expression(parse_expression(expression), {}) == expected


@pytest.mark.parametrize("unit", ["months", "years", "days"])
def test_datetime_diff_preserves_negative_zero(unit):
    expression = f'DateTimeDiff("2023-01-01 12:00:00", "2023-01-02 06:00:00", "{unit}")'
    result = evaluate_expression(parse_expression(expression), {})
    assert result == 0.0
    assert math.copysign(1.0, result) == -1.0


@pytest.mark.parametrize(
    "expression",
    [
        'DateTimeAdd("2024-03-15", 1, 3)',
        'DateTimeDiff("2024-03-15", "2024-03-01", 3)',
    ],
)
def test_numeric_datetime_precision_remains_explicitly_unsupported(expression):
    with pytest.raises(UnsupportedExpressionError, match="requires a string unit"):
        evaluate_expression(parse_expression(expression), {})
