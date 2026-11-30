from __future__ import annotations

import re
import ntpath
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _escape_xml

import pandas as pd

from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.expressions.finance_functions import FINANCE_FUNCTIONS
from alteryx2python.expressions.numeric import in_list
from alteryx2python.expressions.standard_functions import STANDARD_FUNCTIONS
from alteryx2python.expressions.verified_functions import VERIFIED_FUNCTIONS, datetime_unit


def _is_null(value: Any) -> bool:
    return bool(pd.isna(value))


def _is_empty(value: Any) -> bool:
    return value is None or bool(pd.isna(value)) or str(value) == ""


def _replace(value: Any, old: Any, new: Any) -> str:
    return ("" if value is None else str(value)).replace(str(old), str(new))


def _escape_xml_metacharacters(value: Any) -> str:
    return _escape_xml("" if value is None else str(value), {'"': "&quot;", "'": "&apos;"})


def _length(value: Any) -> int:
    return 0 if _is_null(value) else len(str(value))


def _char_from_int(value: Any) -> str | None:
    return None if _is_null(value) else chr(int(value))


def _filter_operand(value, text):
    from numbers import Integral, Real
    from decimal import Decimal

    if isinstance(value, bool):
        return {"true": True, "false": False}.get(text.lower(), text)
    try:
        if isinstance(value, Integral):
            return int(text)
        if isinstance(value, Real):
            return float(text)
        if isinstance(value, Decimal):
            return Decimal(text)
    except (ValueError, ArithmeticError):
        pass
    return text


def _left(value: Any, count: Any) -> str:
    return ("" if value is None else str(value))[: int(count)]


def _right(value: Any, count: Any) -> str:
    text = "" if value is None else str(value)
    return text[-int(count):]


def _regex_replace(value: Any, pattern: str, replacement: str) -> str:
    return re.sub(normalize_regex_pattern(pattern), normalize_regex_replacement(replacement),
                  "" if pd.isna(value) else str(value))


def normalize_regex_replacement(replacement):
    return re.sub(r"(?<!\\)\$(\d+)", lambda match: rf"\g<{match[1]}>", replacement)


def normalize_regex_pattern(pattern: str) -> str:
    pattern = re.sub(r"\\x\{([0-9a-fA-F]{1,6})\}", lambda match: r"\U" + match[1].zfill(8), pattern)
    pattern = pattern.replace("[[:alpha:]]", r"[^\W\d_]")
    return pattern.replace("[[:punct:]]", r"[!-/:-@\[-`{-~]")


def _regex_match(value: Any, pattern: str, case_insensitive: Any = False) -> bool:
    flags = re.IGNORECASE if case_insensitive else 0
    return re.match(normalize_regex_pattern(pattern), "" if _is_null(value) else str(value), flags) is not None


def _starts_with(value: Any, prefix: Any) -> bool:
    return ("" if value is None else str(value)).startswith(str(prefix))


def _contains(value: Any, substring: Any, case_insensitive: Any = True) -> bool:
    if _is_null(value) or _is_null(substring):
        return False
    text, part = str(value), str(substring)
    return part.casefold() in text.casefold() if case_insensitive else part in text


def _to_string(value: Any, decimals=None, thousands=False, decimal_separator=".") -> str:
    if value is None or bool(pd.isna(value)):
        return ""
    if decimals is not None:
        grouping = "," if thousands else ""
        rendered = format(float(value), f"{grouping}.{max(0, int(decimals))}f")
        if decimal_separator == ",":
            return rendered.translate(str.maketrans(",.", ".,"))
        return rendered
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _to_number(value: Any, ignore_errors=False, keep_nulls=None, decimal_separator=".") -> float | None:
    if _is_null(value):
        return None if keep_nulls is None or keep_nulls else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None if keep_nulls else 0.0
    separator = "." if decimal_separator != "," else ","
    text = text.replace("," if separator == "." else ".", "").replace(separator, ".")
    match = re.match(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", text)
    if match:
        return float(match[0])
    if not ignore_errors:
        import warnings

        warnings.warn("ToNumber could not convert a value", RuntimeWarning, stacklevel=2)
    return None if keep_nulls else 0.0


def to_string_series(values: pd.Series) -> pd.Series:
    text = values.astype("string").fillna("")
    if pd.api.types.is_float_dtype(values):
        text = text.str.replace(r"^(-?[0-9]+)\.0$", r"\1", regex=True)
        large_integers = values.abs().ge(1e16) & values.mod(1).eq(0)
        text.loc[large_integers] = values.loc[large_integers].map(_to_string)
    elif pd.api.types.infer_dtype(values, skipna=True) in {"mixed", "mixed-integer", "mixed-integer-float", "floating"}:
        text = values.map(_to_string).astype("string")
    return text


def _pad_left(value: Any, width: Any, fill: Any = " ") -> str:
    fill_text = str(fill)
    if len(fill_text) != 1:
        raise UnsupportedExpressionError("PadLeft fill argument must be one character")
    return str(value).rjust(int(width), fill_text)


def _titlecase(value: Any) -> str | None:
    if value is None:
        return None
    return str(value).title()


def _uppercase(value: Any) -> str | None:
    if value is None:
        return None
    return str(value).upper()


def _lowercase(value: Any) -> str | None:
    if value is None:
        return None
    return str(value).lower()


def _datetime_add(value: Any, amount: Any, unit: Any) -> str | None:
    if any(pd.isna(item) for item in (value, amount, unit)):
        return None
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return None
    units = {"years", "months", "weeks", "days", "hours", "minutes", "seconds",
             "milliseconds", "microseconds", "nanoseconds"}
    normalized_unit = datetime_unit(unit) + "s"
    if normalized_unit not in units:
        raise UnsupportedExpressionError(f"Unsupported DateTimeAdd unit: {unit}")
    result = parsed + pd.DateOffset(**{normalized_unit: int(amount)})
    return result.isoformat(sep=" ")


def _datetime_diff(end_value: Any, start_value: Any, unit: Any) -> int | None:
    if end_value is None or start_value is None or bool(pd.isna(end_value)) or bool(pd.isna(start_value)):
        return None
    end = pd.to_datetime(end_value)
    start = pd.to_datetime(start_value)
    normalized_unit = datetime_unit(unit)
    if normalized_unit in {"month", "year"}:
        early, late = sorted((start, end))
        months = (late.year - early.year) * 12 + late.month - early.month
        if late.day < early.day:
            months -= 1
        periods = months // 12 if normalized_unit == "year" else months
        return periods if end >= start else -periods
    seconds_per_unit = {"week": 604800, "day": 86400, "hour": 3600, "minute": 60, "second": 1}
    if normalized_unit in seconds_per_unit:
        nanoseconds = (end - start).value
        whole = abs(nanoseconds) // (seconds_per_unit[normalized_unit] * 10**9)
        return whole if nanoseconds >= 0 else -whole
    fractional = {"millisecond": 10**6, "microsecond": 1000, "nanosecond": 1}
    if normalized_unit in fractional:
        nanoseconds = (end - start).value
        whole = abs(nanoseconds) // fractional[normalized_unit]
        return whole if nanoseconds >= 0 else -whole
    raise UnsupportedExpressionError(f"Unsupported DateTimeDiff unit: {unit}")


def _datetime_format(value, pattern):
    return None if pd.isna(value) else pd.Timestamp(value).strftime(str(pattern))


def _datetime_now(as_of=None):
    moment = datetime.fromisoformat(as_of) if isinstance(as_of, str) else as_of or datetime.now()
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _datetime_today(as_of=None):
    return _datetime_now(as_of)[:10]


def _file_directory(path):
    return None if pd.isna(path) else ntpath.dirname(str(path))


def _file_exists(path):
    return not pd.isna(path) and bool(str(path)) and Path(str(path)).exists()


def _file_extension(path):
    return None if pd.isna(path) else ntpath.splitext(str(path))[1]


def _file_name(path):
    return None if pd.isna(path) else ntpath.splitext(ntpath.basename(str(path)))[0]


def _file_join(directory, name):
    return None if pd.isna(directory) or pd.isna(name) else ntpath.join(str(directory), str(name))


def _average(*values: Any) -> float | None:
    numeric_values = [float(value) for value in values if value is not None and not bool(pd.isna(value))]
    if not numeric_values:
        return None
    return sum(numeric_values) / len(numeric_values)


def _trim(value: Any, chars: Any = None) -> str | None:
    if _is_null(value):
        return None
    text = str(value)
    if chars is None:
        return text.strip()
    return text.strip(str(chars))


def _null() -> None:
    return None


def _absolute(value):
    return None if pd.isna(value) else abs(float(value))


def _pad_right(value, width, fill=" "):
    fill = str(fill)
    if len(fill) != 1:
        raise UnsupportedExpressionError("PadRight fill argument must be one character")
    return str(value).ljust(int(width), fill)


FUNCTION_REGISTRY = {
    "ABS": _absolute,
    "PADRIGHT": _pad_right,
    **VERIFIED_FUNCTIONS,
    **STANDARD_FUNCTIONS,
    **FINANCE_FUNCTIONS,
    "CONTAINS": _contains,
    "DATETIMEADD": _datetime_add,
    "DATETIMEDIFF": _datetime_diff,
    "DATETIMEFORMAT": _datetime_format,
    "DATETIMENOW": _datetime_now,
    "DATETIMESTART": _datetime_now,
    "DATETIMETODAY": _datetime_today,
    "FILEGETDIR": _file_directory,
    "FILEEXISTS": _file_exists,
    "FILEGETEXT": _file_extension,
    "FILEGETFILENAME": _file_name,
    "FILEADDPATHS": _file_join,
    "AVERAGE": _average,
    "ISEMPTY": _is_empty,
    "ISNULL": _is_null,
    "LEFT": _left,
    "LOWERCASE": _lowercase,
    "PADLEFT": _pad_left,
    "REPLACE": _replace,
    "ESCAPEXMLMETACHARACTERS": _escape_xml_metacharacters,
    "LENGTH": _length,
    "CHARFROMINT": _char_from_int,
    "IN": in_list,
    "FILTEROPERAND": _filter_operand,
    "REGEX_MATCH": _regex_match,
    "REGEX_REPLACE": _regex_replace,
    "RIGHT": _right,
    "STARTSWITH": _starts_with,
    "TITLECASE": _titlecase,
    "TRIM": _trim,
    "TOSTRING": _to_string,
    "TONUMBER": _to_number,
    "NULL": _null,
    "UPPERCASE": _uppercase,
}


def call_function(name: str, args: list[Any]) -> Any:
    function = FUNCTION_REGISTRY.get(name.upper())
    if function is None:
        raise UnsupportedExpressionError(f"Unsupported expression function: {name}")
    return function(*args)
