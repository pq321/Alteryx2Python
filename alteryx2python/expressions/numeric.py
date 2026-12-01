"""Numeric coercion shared by the expression evaluator and generated Python."""

from datetime import date, datetime
from decimal import Decimal
from numbers import Integral
import operator

import pandas as pd


def as_formula_value(value):
    # Alteryx evaluates FixedDecimal arithmetic as Double before storing the result.
    return float(value) if isinstance(value, Decimal) else value


def as_formula_series(series):
    """Apply FixedDecimal promotion when a column is stored as Python objects."""
    if series.dtype != object:
        return series
    decimal_cells = series.map(lambda value: isinstance(value, Decimal))
    if not decimal_cells.any():
        return series
    result = series.copy()
    result.loc[decimal_cells] = series.loc[decimal_cells].map(as_formula_value)
    return result


def arithmetic_operand(value):
    return float('nan') if value is None else as_formula_value(value)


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
    if isinstance(left, Integral) and isinstance(right, Integral):
        total = int(left) + int(right)
        return total if -(1 << 63) <= total < (1 << 63) else float(total)
    return left + right


def divide(left, right):
    if pd.isna(left) or pd.isna(right) or right == 0:
        return None
    return as_formula_value(left) / as_formula_value(right)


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
    divisor = int(right)
    if not divisor:
        return None
    dividend = int(left)
    remainder = abs(dividend) % abs(divisor)
    return -remainder if dividend < 0 else remainder


def compare_series(left, right, operation):
    return pd.Series(
        (compare_values(a, b, operation) for a, b in zip(left, right)),
        index=left.index, dtype=bool,
    )


def in_list(value, *options):
    return any(compare_values(value, option, "==") for option in options)


def membership_series(series, options):
    return series.map(lambda value: in_list(value, *options)).astype(bool)
