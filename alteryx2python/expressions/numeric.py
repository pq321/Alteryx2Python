"""Numeric coercion shared by the expression evaluator and generated Python."""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from itertools import repeat
from math import isfinite
from numbers import Integral
import operator

import pandas as pd


_BOOLEAN_TEXT = {"true": True, "false": False, "-1": True, "0": False, "1": True}


def as_formula_value(value):
    # Alteryx evaluates FixedDecimal arithmetic as Double before storing the result.
    return float(value) if isinstance(value, Decimal) else value


def arithmetic_operand(value):
    if pd.isna(value):
        return float('nan')
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return float('nan')
        try:
            number = Decimal(text)
        except InvalidOperation as exc:
            raise TypeError(f"Cannot use {value!r} as a numeric expression operand") from exc
        if number.is_finite() and number.as_tuple().exponent == 0 and -(1 << 63) <= number < (1 << 63):
            return int(number)
        return float(number)
    return as_formula_value(value)


def formula_truth(value):
    if isinstance(value, str):
        return value.casefold() == "true"
    return (pd.api.types.is_bool(value) or pd.api.types.is_number(value)) and pd.notna(value) and bool(value)


def add_nullable(left, right):
    left, right = as_formula_value(left), as_formula_value(right)
    if pd.isna(left) and isinstance(right, str):
        return right
    if pd.isna(right) and isinstance(left, str):
        return left
    if pd.isna(left) or pd.isna(right):
        return None
    if isinstance(left, str) != isinstance(right, str):
        if isinstance(left, date) or isinstance(right, date):
            return str(left) + str(right)
        left, right = arithmetic_operand(left), arithmetic_operand(right)
        if pd.isna(left) or pd.isna(right):
            return None
    if isinstance(left, Integral) and isinstance(right, Integral):
        total = int(left) + int(right)
        return total if -(1 << 63) <= total < (1 << 63) else float(total)
    return left + right


def divide(left, right):
    if pd.isna(left) or pd.isna(right):
        return None
    left, right = arithmetic_operand(left), arithmetic_operand(right)
    if pd.isna(left) or pd.isna(right) or right == 0:
        return None
    return left / right


def subtract_or_multiply(left, right, operation):
    if pd.isna(left) or pd.isna(right):
        return None
    left, right = arithmetic_operand(left), arithmetic_operand(right)
    return left - right if operation == "-" else left * right


def compare_values(left, right, operation):
    left = None if pd.isna(left) else as_formula_value(left)
    right = None if pd.isna(right) else as_formula_value(right)
    if isinstance(left, str) and isinstance(right, str):
        left, right = left.casefold(), right.casefold()
    elif isinstance(left, date) or isinstance(right, date):
        try:
            left = datetime.fromisoformat(str(left))
            right = datetime.fromisoformat(str(right))
        except ValueError:
            return operation == "!="
    elif isinstance(left, str) and pd.api.types.is_bool(right):
        left = _BOOLEAN_TEXT.get(left.strip().casefold())
    elif isinstance(right, str) and pd.api.types.is_bool(left):
        right = _BOOLEAN_TEXT.get(right.strip().casefold())
    elif isinstance(left, str) and pd.api.types.is_number(right):
        left = arithmetic_operand(left)
    elif isinstance(right, str) and pd.api.types.is_number(left):
        right = arithmetic_operand(right)
    if operation in {"=", "=="}:
        return left == right
    if operation == "!=":
        return left != right
    if left is None or right is None:
        return False
    return {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}[operation](left, right)


def modulo(left, right):
    if pd.isna(left) or pd.isna(right):
        return None
    left, right = arithmetic_operand(left), arithmetic_operand(right)
    if not isfinite(left) or not isfinite(right):
        return None
    divisor = int(right)
    if not divisor:
        return None
    dividend = int(left)
    remainder = abs(dividend) % abs(divisor)
    return -remainder if dividend < 0 else remainder


def apply_binary_series(left, right, function, *args, dtype=object):
    """Apply scalar expression semantics, broadcasting scalar operands."""
    left_series = isinstance(left, pd.Series)
    right_series = isinstance(right, pd.Series)
    index = left.index if left_series else right.index
    left_values = left if left_series else repeat(left)
    right_values = right if right_series else repeat(right)
    return pd.Series(
        (function(a, b, *args) for a, b in zip(left_values, right_values)),
        index=index, dtype=dtype,
    )


def in_list(value, *options):
    return any(compare_values(value, option, "==") for option in options)


def membership_series(series, options):
    return series.map(lambda value: in_list(value, *options)).astype(bool)
