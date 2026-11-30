"""Scalar implementations of standard non-spatial Designer functions."""

import hashlib
import math
import ntpath
import os
import random
import re
import uuid
from datetime import datetime, timezone
from numbers import Number

import pandas as pd

from alteryx2python.expressions.numeric import modulo
from alteryx2python.expressions.verified_functions import datetime_trim


def is_number(value):
    return isinstance(value, Number) and not isinstance(value, (bool, complex)) and not pd.isna(value)


def is_integer(value):
    return is_number(value) and math.isfinite(value) and value == int(value)


def is_string(value):
    return isinstance(value, str)


def predicate_for_field_type(field_type):
    label = str(field_type).lower()
    if "string" in label:
        return "ISSTRING"
    if label in {"byte", "int16", "int32", "int64", "float", "double", "fixeddecimal",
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
    return None if pd.isna(value) else str(value).translate({ord(char): str(replacement) for char in str(targets)})


def replace_first(value, old, new):
    return None if pd.isna(value) else str(value).replace(str(old), str(new), 1)


def reverse_string(value):
    return None if pd.isna(value) else str(value)[::-1]


def count_words(value):
    return 0 if pd.isna(value) else len(re.findall(r"[^ \t\r\n]+", str(value)))


def char_to_int(value):
    return ord(str(value)[0]) if not pd.isna(value) and str(value) else None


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
    return None if pd.isna(value) else int(str(value), 2)


def int_to_bin(value):
    return None if pd.isna(value) else format(int(value), "b")


def hex_to_number(value):
    return None if pd.isna(value) else int(str(value), 16)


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
    return None if pd.isna(base) or pd.isna(exponent) else math.pow(base, exponent)


def sqrt(value):
    return None if pd.isna(value) or value < 0 else math.sqrt(value)


def exp(value):
    return None if pd.isna(value) else math.exp(value)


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
    return None if pd.isna(maximum) else random.randint(0, int(maximum))


def minimum(*values):
    return min((value for value in values if not pd.isna(value)), default=None)


def maximum(*values):
    return max((value for value in values if not pd.isna(value)), default=None)


def min_index(*values):
    target = minimum(*values)
    return next((index for index, value in enumerate(values) if not pd.isna(value) and value == target), None)


def max_index(*values):
    target = maximum(*values)
    return next((index for index, value in enumerate(values) if not pd.isna(value) and value == target), None)


def bound(value, lower, upper):
    return None if pd.isna(value) or pd.isna(lower) or pd.isna(upper) else max(lower, min(value, upper))


def environment_variable(name):
    return None if pd.isna(name) else os.environ.get(str(name), "")


def file_name_with_ext(path):
    return None if pd.isna(path) else ntpath.basename(str(path))


STANDARD_FUNCTIONS = {
    "ISNUMBER": is_number, "ISINTEGER": is_integer, "ISSTRING": is_string,
    "TRIMLEFT": trim_left, "TRIMRIGHT": trim_right, "STRIPQUOTES": strip_quotes,
    "REPLACECHAR": replace_char, "REPLACEFIRST": replace_first, "REVERSESTRING": reverse_string,
    "COUNTWORDS": count_words, "CHARTOINT": char_to_int,
    "MD5_UTF8": md5_utf8, "MD5_UNICODE": md5_unicode, "UUIDCREATE": uuid_create,
    "TODATE": to_date, "TODATETIME": to_datetime, "BINTOINT": bin_to_int, "INTTOBIN": int_to_bin,
    "HEXTONUMBER": hex_to_number, "NUMBERTOHEX": number_to_hex,
    "DATETIMEYEAR": datetime_year, "DATETIMEMONTH": datetime_month, "DATETIMEDAY": datetime_day,
    "DATETIMEHOUR": datetime_hour, "DATETIMEMINUTES": datetime_minutes, "DATETIMESECONDS": datetime_seconds,
    "DATETIMEFIRSTOFMONTH": datetime_first_of_month, "DATETIMELASTOFMONTH": datetime_last_of_month,
    "DATETIMETOLOCAL": datetime_to_local, "DATETIMETOUTC": datetime_to_utc,
    "MOD": modulo, "POW": pow_number, "SQRT": sqrt, "EXP": exp, "LOG": log, "LOG10": log10,
    "SIGN": sign, "PI": pi, "RAND": rand, "RANDINT": rand_int, "MIN": minimum, "MAX": maximum,
    "MINIDX": min_index, "MAXIDX": max_index, "BOUND": bound,
    "GETENVIRONMENTVARIABLE": environment_variable, "FILEGETFILENAMEWITHEXT": file_name_with_ext,
}
