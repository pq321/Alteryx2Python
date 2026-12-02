from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from math import floor, isfinite, isinf
from pathlib import Path
from typing import Any
from unicodedata import combining, normalize
from urllib.parse import quote
from xml.sax.saxutils import escape as _escape_xml

import pandas as pd

from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.expressions.finance_functions import FINANCE_FUNCTIONS
from alteryx2python.expressions.numeric import formula_truth, in_list
from alteryx2python.expressions.standard_functions import STANDARD_FUNCTIONS
from alteryx2python.expressions.verified_functions import VERIFIED_FUNCTIONS, datetime_unit, normalize_regex_pattern


def _is_null(value: Any) -> bool:
    return bool(pd.isna(value))


def _is_empty(value: Any) -> bool:
    return value is None or bool(pd.isna(value)) or str(value) == ""


def _replace(value: Any, old: Any, new: Any) -> str:
    text = "" if _is_null(value) else str(value)
    if _is_null(old) or old == "":
        return text
    return text.replace(str(old), "" if _is_null(new) else str(new))


def _escape_xml_metacharacters(value: Any) -> str | None:
    if _is_null(value):
        return None
    return _escape_xml(str(value), {'"': "&quot;", "'": "&apos;"})


def _length(value: Any) -> int:
    return 0 if _is_null(value) else len(str(value))


def _char_from_int(value: Any) -> str | None:
    if _is_null(value) or not isfinite(number := float(value)):
        return None
    point = floor(number + 0.5)
    if not 0 < point <= 0x10FFFF or 0xD800 <= point <= 0xDFFF or (point & 0xFFFF) >= 0xFFFE:
        return None
    return chr(point)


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


def _left(value: Any, count: Any) -> str | None:
    if _is_null(value):
        return None
    text = str(value)
    width = 0 if _is_null(count) else int(count)
    return text if width < 0 else text[:width]


def _right(value: Any, count: Any) -> str | None:
    if _is_null(value):
        return None
    text = str(value)
    width = 0 if _is_null(count) else int(count)
    return text if width < 0 else text[max(0, len(text) - width):]


def _regex_replace(value: Any, pattern: str, replacement: str, case_insensitive: Any = True) -> str | None:
    if _is_null(pattern):
        return None
    flags = re.IGNORECASE if formula_truth(case_insensitive) else 0
    return re.sub(normalize_regex_pattern(pattern),
                  "" if _is_null(replacement) else normalize_regex_replacement(replacement),
                  "" if _is_null(value) else str(value), flags=flags)


def normalize_regex_replacement(replacement):
    return re.sub(r"(?<!\\)\$(\d+)", lambda match: rf"\g<{match[1]}>", replacement)


def _regex_match(value: Any, pattern: str, case_insensitive: Any = True) -> bool:
    if _is_null(value) or _is_null(pattern):
        return False
    flags = re.IGNORECASE if formula_truth(case_insensitive) else 0
    return re.fullmatch(normalize_regex_pattern(pattern), str(value), flags) is not None


def _starts_with(value: Any, prefix: Any, ignore_case: Any = True) -> bool:
    if _is_null(value) or _is_null(prefix):
        return False
    text, prefix = str(value), str(prefix)
    return text.casefold().startswith(prefix.casefold()) if formula_truth(ignore_case) else text.startswith(prefix)


def _contains(value: Any, substring: Any, case_insensitive: Any = True) -> bool:
    if _is_null(value) or _is_null(substring):
        return False
    text, part = str(value), str(substring)
    return part.casefold() in text.casefold() if formula_truth(case_insensitive) else part in text


def _to_string(value: Any, decimals=None, thousands=False, decimal_separator=".", *, boolean_sign=1) -> str:
    if value is None or bool(pd.isna(value)):
        return ""
    if pd.api.types.is_bool(value):
        value = boolean_sign * int(value)
    if isinstance(value, Decimal):
        value = float(value)
    if pd.api.types.is_float(value) and isinf(value):
        return "-1.#INF" if value < 0 else "1.#INF"
    if pd.isna(decimals) or isinstance(value, (str, date)):
        return str(value) if not pd.api.types.is_float(value) else _format_default_double(value)
    precision = int(decimals)
    if precision >= 0:
        if precision > 100:
            raise UnsupportedExpressionError("ToString precision cannot exceed 100 digits")
        grouping = "," if formula_truth(thousands) else ""
        if pd.api.types.is_integer(value):
            rendered = format(value, grouping) + ("." + "0" * precision if precision else "")
        else:
            rendered = format(float(value), f"{grouping}.{precision}f")
        if isinstance(decimal_separator, str) and decimal_separator == ",":
            return rendered.translate(str.maketrans(",.", ".,"))
        return rendered
    return _format_default_double(value) if pd.api.types.is_float(value) else str(value)


def _format_default_double(value: float) -> str:
    rounded = Decimal(format(value, ".15g"))
    if abs(value) < 1e15 and (abs(value) >= 0.1 or rounded.as_tuple().exponent >= -14):
        return format(rounded, "f")
    mantissa, exponent = format(value, ".14e").split("e")
    return f"{mantissa.rstrip('0')}e{exponent}"


def _to_number(value: Any, ignore_errors=False, keep_nulls=False, decimal_separator=".") -> int | float | None:
    keep_nulls = formula_truth(keep_nulls)
    if _is_null(value):
        return None if keep_nulls else 0.0
    if pd.api.types.is_bool(value) or pd.api.types.is_integer(value):
        return int(value)
    if pd.api.types.is_float(value) or isinstance(value, Decimal):
        return float(value) if isfinite(value) else None
    text = str(value).strip()
    if not text:
        return None if keep_nulls else 0.0
    separator = "," if isinstance(decimal_separator, str) and decimal_separator == "," else "."
    whole, radix, fraction = text.partition(separator)
    grouping = "," if separator == "." else "."
    text = whole.translate(str.maketrans("", "", grouping + " '’\u00a0\u202f")) + ("." + fraction if radix else "")
    match = re.match(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text)
    if match:
        token = match[0]
        digits = token.lstrip("+-").lstrip("0")
        if len(digits) <= 19 and (not digits or digits.isdecimal()):
            integer = int(digits or "0") * (-1 if token.startswith("-") else 1)
            if -(1 << 63) <= integer < (1 << 63):
                return integer
        number = float(token)
        return number if isfinite(number) else None
    if not formula_truth(ignore_errors):
        import warnings

        warnings.warn("ToNumber could not convert a value", RuntimeWarning, stacklevel=2)
    return None if keep_nulls else 0.0


def to_string_series(values: pd.Series, *, boolean_sign=1) -> pd.Series:
    kind = pd.api.types.infer_dtype(values, skipna=True)
    if kind == "decimal":
        return values.map(lambda value: "" if pd.isna(value) else _to_string(float(value))).astype("string")
    if kind in {"boolean", "mixed", "mixed-integer", "mixed-integer-float", "floating"}:
        return values.map(lambda value: _to_string(value, boolean_sign=boolean_sign)).astype("string")
    return values.astype("string").fillna("")


def _pad_left(value: Any, width: Any, fill: Any = " ") -> str | None:
    if _is_null(value):
        return None
    fill_text = "" if _is_null(fill) else str(fill)
    if not fill_text:
        raise UnsupportedExpressionError("PadLeft fill argument must contain a character")
    target_width = 0 if _is_null(width) else int(width)
    return str(value).rjust(target_width, fill_text[0])


def _titlecase(value: Any) -> str | None:
    if _is_null(value):
        return None
    return re.sub(r"\S+", lambda word: word[0].capitalize(), str(value))


def _url_encode(value):
    return None if _is_null(value) else quote(str(value), safe="")


def _decompose_unicode_for_match(value):
    text = "" if _is_null(value) else normalize("NFD", str(value))
    return "".join(character for character in text if not combining(character))


def _uppercase(value: Any) -> str | None:
    if _is_null(value):
        return None
    return str(value).upper()


def _lowercase(value: Any) -> str | None:
    if _is_null(value):
        return None
    return str(value).lower()


def _datetime_add(value: Any, amount: Any, unit: Any) -> str | None:
    if pd.isna(value) or pd.isna(unit):
        return None
    if not isinstance(unit, str):
        raise UnsupportedExpressionError("DateTimeAdd requires a string unit for this implementation")
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return None
    units = {"years", "months", "days", "hours", "minutes", "seconds",
             "milliseconds", "microseconds", "nanoseconds"}
    normalized_unit = datetime_unit(unit) + "s"
    if normalized_unit not in units:
        return None
    steps = 0 if pd.isna(amount) else int(amount)
    try:
        result = parsed + pd.DateOffset(**{normalized_unit: steps})
    except (OverflowError, pd.errors.OutOfBoundsDatetime):
        return None
    precision = normalized_unit if normalized_unit in {"milliseconds", "microseconds"} else "auto"
    return result.isoformat(sep=" ", timespec=precision)


def _datetime_diff(end_value: Any, start_value: Any, unit: Any) -> float | None:
    if any(pd.isna(item) for item in (end_value, start_value, unit)):
        return None
    if not isinstance(unit, str):
        raise UnsupportedExpressionError("DateTimeDiff requires a string unit for this implementation")
    end = pd.to_datetime(end_value, errors="coerce")
    start = pd.to_datetime(start_value, errors="coerce")
    if pd.isna(end) or pd.isna(start):
        return None
    normalized_unit = datetime_unit(unit)
    if normalized_unit in {"month", "year"}:
        early, late = sorted((start, end))
        months = (late.year - early.year) * 12 + late.month - early.month
        if late.day < early.day:
            months -= 1
        periods = months // 12 if normalized_unit == "year" else months
        return float(periods) if end >= start else -float(periods)
    nanoseconds_per_unit = {
        "day": 86400 * 10**9, "hour": 3600 * 10**9, "minute": 60 * 10**9, "second": 10**9,
        "millisecond": 10**6, "microsecond": 10**3, "nanosecond": 1,
    }
    if normalized_unit in nanoseconds_per_unit:
        nanoseconds = (end - start).value
        whole = abs(nanoseconds) // nanoseconds_per_unit[normalized_unit]
        return float(whole) if nanoseconds >= 0 else -float(whole)
    return None


def _datetime_format(value, pattern):
    if pd.isna(value) or pd.isna(pattern) or not pattern:
        return None
    value = str(value)
    date_part = r"\d{4}-\d{2}-\d{2}"
    time_part = r"\d{2}:\d{2}:\d{2}(?:\.[0-9]+)?"
    if not re.fullmatch(rf"(?:{date_part}(?:[ T]{time_part})?|{time_part})", value):
        return None
    try:
        moment = datetime.fromisoformat(value if "-" in value else f"1900-01-01 {value}")
    except ValueError:
        return None
    if moment.year < 1400:
        return None
    fraction = value.partition(".")[2]
    hour12 = moment.hour % 12 or 12
    clock = f"{hour12}:{moment.minute:02d}:{moment.second:02d} {'PM' if moment.hour >= 12 else 'AM'}"
    date = f"{moment.month}/{moment.day}/{moment.year}"
    custom = {
        "%e": f"{moment.day:2d}", "%k": f"{moment.hour:2d}", "%l": f"{hour12:2d}",
        "%P": "pm" if moment.hour >= 12 else "am", "%u": str(moment.isoweekday()),
        "%h": moment.strftime("%b"), "%T": moment.strftime("%H:%M:%S"),
        "%D": moment.strftime("%m/%d/%y"), "%C": str(moment.year // 100),
        "%x": date, "%X": clock, "%c": f"{date} {clock}",
        "%n": "\n", "%t": "\t", "%%": "%",
    }
    if re.search(r"%[zZ]", pattern):
        local = moment.astimezone()
        offset = int(local.utcoffset().total_seconds() / 60)
        sign = "-" if offset < 0 else "+"
        hours, minutes = divmod(abs(offset), 60)
        custom.update({"%z": f"{sign}{hours}{minutes:02d}", "%Z": local.tzname()})

    def render(match):
        token = match[0]
        directive = token.removeprefix("%")
        if directive and directive in "123456789":
            return fraction.ljust(int(directive), "0")[:int(directive)]
        strip_padding = directive.startswith("-")
        key = "%" + directive.removeprefix("-")
        if key in custom:
            rendered = custom[key]
        elif key in {"%a", "%A", "%b", "%B", "%d", "%H", "%I", "%j", "%m", "%M",
                     "%p", "%S", "%U", "%w", "%W", "%y", "%Y"}:
            rendered = moment.strftime(key)
        else:
            raise ValueError(token)
        return (rendered.lstrip(" 0") or "0") if strip_padding else rendered

    try:
        return re.sub(r"%(?:-?[a-zA-Z]|[1-9%]|.)?", render, pattern)
    except ValueError:
        return None


def _datetime_now(as_of=None):
    moment = datetime.fromisoformat(as_of) if isinstance(as_of, str) else as_of or datetime.now()
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _datetime_today(as_of=None):
    return _datetime_now(as_of)[:10]


def _file_directory(path):
    text = "" if pd.isna(path) else str(path)
    separator = max(text.rfind("\\"), text.rfind("/"))
    return text[:separator + 1]


def _file_exists(path):
    return not pd.isna(path) and bool(str(path)) and Path(str(path)).exists()


def _file_extension(path):
    text = "" if pd.isna(path) else str(path)
    basename = text[len(_file_directory(text)):]
    _, dot, suffix = basename.rpartition(".")
    return dot + suffix if suffix and dot else ""


def _file_name(path):
    text = "" if pd.isna(path) else str(path)
    basename = text[len(_file_directory(text)):]
    stem, dot, _ = basename.rpartition(".")
    return stem if dot else basename


def _file_join(directory, name):
    directory = "" if pd.isna(directory) else str(directory)
    name = "" if pd.isna(name) else str(name)
    separator = "\\" if directory and name and not directory.endswith(("\\", "/")) else ""
    return directory + separator + name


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


def _pad_right(value: Any, width: Any, fill: Any = " ") -> str | None:
    if _is_null(value):
        return None
    fill_text = "" if _is_null(fill) else str(fill)
    if not fill_text:
        raise UnsupportedExpressionError("PadRight fill argument must contain a character")
    target_width = 0 if _is_null(width) else int(width)
    return str(value).ljust(target_width, fill_text[0])


FUNCTION_REGISTRY = {
    "URLENCODE": _url_encode,
    "URLENCODEUTF8": _url_encode,
    "DECOMPOSEUNICODEFORMATCH": _decompose_unicode_for_match,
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
