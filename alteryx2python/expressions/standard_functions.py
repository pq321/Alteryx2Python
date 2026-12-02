"""Scalar implementations of standard non-spatial Designer functions."""

import hashlib
import math
import ntpath
import os
import random
import re
import statistics
import uuid
import warnings
from datetime import datetime, timezone
from decimal import Decimal
from numbers import Number

import pandas as pd

from alteryx2python.expressions.numeric import modulo
from alteryx2python.expressions.verified_functions import datetime_trim


def is_number(value):
    return pd.isna(value) or pd.api.types.is_bool(value) or (
        isinstance(value, Number) and not isinstance(value, complex)
    )


def is_integer(value):
    if pd.isna(value):
        return True
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return False
    return is_number(value) and math.isfinite(value) and value == int(value)


def is_string(value):
    return pd.isna(value) or isinstance(value, (str, datetime))


def is_spatial_object(value):
    return pd.isna(value) or hasattr(value, "__geo_interface__")


def get_value(index, *values):
    if pd.isna(index):
        return None
    position = int(index)
    return values[position] if 0 <= position < len(values) else None


def compare_dictionary(left, right):
    number = r"(?:(?<!\S)[+-])?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?"

    def key(value):
        if pd.isna(value):
            return ()
        if not isinstance(value, str):
            raise TypeError("CompareDictionary requires string arguments")
        parts = re.split(f"({number})", value.casefold())
        return tuple(
            (1, Decimal(part)) if index % 2 else (0, part)
            for index, part in enumerate(parts)
        )

    a, b = key(left), key(right)
    return (a > b) - (a < b)


def soundex(value):
    if pd.isna(value) or not value:
        return None
    text = str(value).upper()
    consonants = str.maketrans("BFPVCGJKQSXZDTLMNR", "111122222222334556")
    codes = [text[0]]
    previous = text[0].translate(consonants)
    for char in text[1:]:
        if char in "HW":
            continue
        digit = char.translate(consonants)
        if digit != char and digit != previous:
            codes.append(digit)
            if len(codes) == 4:
                break
        previous = digit
    return "".join(codes).ljust(4, "0")


def soundex_digits(value):
    if pd.isna(value):
        return None
    digits = re.sub(r"[^0-9]", "", str(value))
    return digits[:4] if digits else soundex(value)


def predicate_for_field_type(field_type):
    label = str(field_type).lower()
    if "string" in label or label in {"date", "datetime", "datetime64", "time"}:
        return "ISSTRING"
    if label in {"bool", "boolean", "byte", "int16", "int32", "int64", "float", "double", "fixeddecimal",
                 "integer", "floating", "decimal", "mixed-integer-float"}:
        return "ISNUMBER"
    return None


def series_field_type(series, schema):
    declared = next((field["type"] for field in schema if field["name"] == series.name), None)
    return declared or pd.api.types.infer_dtype(series, skipna=True)


def frame_field_types(frame):
    schema = frame.attrs.get("alteryx_schema", ())
    return {name: series_field_type(series, schema) for name, series in frame.items()}


def type_predicate_series(series, schema, predicate):
    predicate_for_type = predicate_for_field_type(series_field_type(series, schema))
    if predicate_for_type is not None:
        return pd.Series(predicate_for_type == predicate, index=series.index, dtype=bool)
    operation = is_number if predicate == "ISNUMBER" else is_string
    return series.map(operation)


def trim_left(value, chars=None):
    return None if pd.isna(value) else str(value).lstrip(chars)


def trim_right(value, chars=None):
    return None if pd.isna(value) else str(value).rstrip(chars)


def strip_quotes(value):
    if pd.isna(value):
        return None
    text = str(value)
    return text[1:-1] if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"') else text


def replace_char(value, targets, replacement):
    if pd.isna(value):
        return None
    chars = "" if pd.isna(targets) else str(targets)
    first = None if pd.isna(replacement) else str(replacement)[:1] or None
    return str(value).translate(dict.fromkeys(map(ord, chars), first))


def replace_first(value, old, new):
    if pd.isna(value) or pd.isna(old) or old == "":
        return None if pd.isna(value) else str(value)
    return str(value).replace(str(old), "" if pd.isna(new) else str(new), 1)


def reverse_string(value):
    return None if pd.isna(value) else str(value)[::-1]


def count_words(value):
    return 0 if pd.isna(value) else len(re.findall(r"[^ \t\r\n]+", str(value)))


def char_to_int(value):
    if pd.isna(value):
        return None
    text = str(value)
    return ord(text[0]) if text else 0


def md5_utf8(value):
    return None if pd.isna(value) else hashlib.md5(str(value).encode("utf-8")).hexdigest()


def md5_unicode(value):
    return None if pd.isna(value) else hashlib.md5(str(value).encode("utf-16-le")).hexdigest()


def uuid_create():
    return str(uuid.uuid4())


def to_date(value):
    parsed = pd.to_datetime(value, errors="coerce")
    return None if pd.isna(parsed) else parsed.strftime("%Y-%m-%d")


def to_datetime(value):
    parsed = pd.to_datetime(value, errors="coerce")
    return None if pd.isna(parsed) else parsed.strftime("%Y-%m-%d %H:%M:%S")


def bin_to_int(value):
    if pd.isna(value):
        return None
    try:
        return int(str(value), 2)
    except ValueError:
        return 0


def int_to_bin(value):
    return None if pd.isna(value) else format(int(value) % (1 << 64), "b")


def hex_to_number(value):
    if pd.isna(value):
        return None
    digits = str(value).strip()
    return int(digits, 16) if re.fullmatch(r"[0-9A-Fa-f]+", digits) else 0


def int_to_hex(value):
    return None if pd.isna(value) else format(int(value) % (1 << 64), "X")


def number_to_hex(value):
    return None if pd.isna(value) else format(int(value), "X")


def date_part(value, directive):
    parsed = pd.to_datetime(value, errors="coerce")
    return None if pd.isna(parsed) else int(parsed.strftime(directive))


def datetime_year(value):
    return date_part(value, "%Y")


def datetime_month(value):
    return date_part(value, "%m")


def datetime_day(value):
    return date_part(value, "%d")


def datetime_hour(value):
    return date_part(value, "%H")


def datetime_minutes(value):
    return date_part(value, "%M")


def datetime_seconds(value):
    return date_part(value, "%S")


def datetime_first_of_month(value=None):
    return datetime_trim(datetime.now() if value is None else value, "firstofmonth")


def datetime_last_of_month(value=None):
    return datetime_trim(datetime.now() if value is None else value, "lastofmonth")


def datetime_to_local(value):
    if pd.isna(value):
        return None
    moment = datetime.fromisoformat(str(value))
    return moment.replace(tzinfo=moment.tzinfo or timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def datetime_to_utc(value):
    if pd.isna(value):
        return None
    return datetime.fromisoformat(str(value)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def pow_number(base, exponent):
    if pd.isna(base) or pd.isna(exponent):
        return None
    try:
        value = math.pow(base, exponent)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def sqrt(value):
    return None if pd.isna(value) or value < 0 else math.sqrt(value)


def asin(value):
    return None if pd.isna(value) or not -1 <= value <= 1 else math.asin(value)


def acos(value):
    return None if pd.isna(value) or not -1 <= value <= 1 else math.acos(value)


def _finite_math_result(operation, *values):
    if any(pd.isna(value) for value in values):
        return None
    try:
        result = operation(*values)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def exp(value):
    return _finite_math_result(math.exp, value)


def sin(value):
    return _finite_math_result(math.sin, value)


def cos(value):
    return _finite_math_result(math.cos, value)


def tan(value):
    return _finite_math_result(math.tan, value)


def atan(value):
    return _finite_math_result(math.atan, value)


def atan2(y, x):
    return _finite_math_result(math.atan2, y, x)


def sinh(value):
    return _finite_math_result(math.sinh, value)


def cosh(value):
    return _finite_math_result(math.cosh, value)


def tanh(value):
    return _finite_math_result(math.tanh, value)


def log(value):
    return None if pd.isna(value) or value <= 0 else math.log(value)


def log10(value):
    return None if pd.isna(value) or value <= 0 else math.log10(value)


def sign(value):
    return None if pd.isna(value) else int(value > 0) - int(value < 0)


def pi():
    return math.pi


def rand():
    return random.random()


def rand_int(maximum):
    value = 0.0 if pd.isna(maximum) else float(maximum)
    limit = 2**31 - 1
    if abs(value) > limit:
        warnings.warn("RandInt bound exceeds the supported range", RuntimeWarning, stacklevel=2)
    bound = int(min(abs(value), limit) + 0.5)
    draw = random.randint(0, bound)
    return float(-draw if value < 0 else draw)


def minimum(*values):
    return min((value for value in values if not pd.isna(value)), default=None)


def maximum(*values):
    return max((value for value in values if not pd.isna(value)), default=None)


def median(*values):
    present = [value for value in values if not pd.isna(value)]
    return statistics.median(present) if present else None


def binary_and(left, right):
    return None if pd.isna(left) or pd.isna(right) else int(left) & int(right)


def binary_or(left, right):
    return None if pd.isna(left) or pd.isna(right) else int(left) | int(right)


def binary_xor(left, right):
    return None if pd.isna(left) or pd.isna(right) else int(left) ^ int(right)


def binary_not(value):
    return None if pd.isna(value) else ~int(value)


def min_index(*values):
    target = minimum(*values)
    return next((index for index, value in enumerate(values) if not pd.isna(value) and value == target), None)


def max_index(*values):
    target = maximum(*values)
    return next((index for index, value in enumerate(values) if not pd.isna(value) and value == target), None)


def bound(value, lower, upper):
    return None if pd.isna(value) or pd.isna(lower) or pd.isna(upper) else max(lower, min(value, upper))


def environment_variable(name):
    return None if pd.isna(name) else os.environ.get(str(name))


def file_name_with_ext(path):
    return None if pd.isna(path) else ntpath.basename(str(path))


STANDARD_FUNCTIONS = {
    "ISNUMBER": is_number, "ISINTEGER": is_integer, "ISSTRING": is_string,
    "ISSPATIALOBJ": is_spatial_object, "GETVAL": get_value,
    "COMPAREDICTIONARY": compare_dictionary, "SOUNDEX": soundex, "SOUNDEX_DIGITS": soundex_digits,
    "TRIMLEFT": trim_left, "TRIMRIGHT": trim_right, "STRIPQUOTES": strip_quotes,
    "REPLACECHAR": replace_char, "REPLACEFIRST": replace_first, "REVERSESTRING": reverse_string,
    "COUNTWORDS": count_words, "CHARTOINT": char_to_int,
    "MD5_UTF8": md5_utf8, "MD5_UNICODE": md5_unicode, "UUIDCREATE": uuid_create,
    "TODATE": to_date, "TODATETIME": to_datetime, "BINTOINT": bin_to_int, "INTTOBIN": int_to_bin,
    "HEXTONUMBER": hex_to_number, "INTTOHEX": int_to_hex, "NUMBERTOHEX": number_to_hex,
    "DATETIMEYEAR": datetime_year, "DATETIMEMONTH": datetime_month, "DATETIMEDAY": datetime_day,
    "DATETIMEHOUR": datetime_hour, "DATETIMEMINUTES": datetime_minutes, "DATETIMESECONDS": datetime_seconds,
    "DATETIMEFIRSTOFMONTH": datetime_first_of_month, "DATETIMELASTOFMONTH": datetime_last_of_month,
    "DATETIMETOLOCAL": datetime_to_local, "DATETIMETOUTC": datetime_to_utc,
    "MOD": modulo, "POW": pow_number, "SQRT": sqrt, "ASIN": asin, "ACOS": acos,
    "EXP": exp, "LOG": log, "LOG10": log10, "SIN": sin, "COS": cos, "TAN": tan,
    "ATAN": atan, "ATAN2": atan2, "SINH": sinh, "COSH": cosh, "TANH": tanh,
    "BINARYAND": binary_and, "BINARYOR": binary_or, "BINARYXOR": binary_xor, "BINARYNOT": binary_not,
    "SIGN": sign, "PI": pi, "RAND": rand, "RANDINT": rand_int, "MIN": minimum, "MAX": maximum, "MEDIAN": median,
    "MINIDX": min_index, "MAXIDX": max_index, "BOUND": bound,
    "GETENVIRONMENTVARIABLE": environment_variable, "FILEGETFILENAMEWITHEXT": file_name_with_ext,
}
