"""Numeric coercion shared by the expression evaluator and generated Python."""

from decimal import Decimal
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


def add_nullable(left, right):
    left, right = as_formula_value(left), as_formula_value(right)
    if left is None and isinstance(right, str):
        return right
    if right is None and isinstance(left, str):
        return left
    if left is None or right is None:
        return None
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
    if operation in {"=", "=="}:
        return left == right
    if operation == "!=":
        return left != right
    if left is None or right is None:
        return False
    return {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}[operation](left, right)


def modulo(left, right):
    import math

    if pd.isna(left) or pd.isna(right) or not right:
        return None
    return math.fmod(left, right)


def compare_series(left, right, operation):
    return pd.Series(
        (compare_values(a, b, operation) for a, b in zip(left, right)),
        index=left.index, dtype=bool,
    )


def in_list(value, *options):
    return any(compare_values(value, option, "==") for option in options)


def membership_series(series, options):
    return series.map(lambda value: in_list(value, *options)).astype(bool)
