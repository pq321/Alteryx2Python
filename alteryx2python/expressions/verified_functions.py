"""Designer expression functions shared by the runtime and standalone compiler."""

from calendar import monthrange
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from hashlib import md5
from math import copysign, isfinite
from numbers import Real
import re

import pandas as pd

from alteryx2python.expressions.numeric import formula_truth


def between(value, lower, upper):
    if any(pd.isna(item) for item in (value, lower, upper)):
        return None
    if all(isinstance(item, str) for item in (value, lower, upper)):
        return lower.casefold() <= value.casefold() <= upper.casefold()
    if all(isinstance(item, (Real, Decimal)) for item in (value, lower, upper)):
        return lower <= value <= upper
    raise TypeError("Between requires comparable numbers or strings")


def coalesce(first, *rest):
    return next((value for value in (first, *rest) if not pd.isna(value)), None)


def compare_epsilon(left, right, epsilon):
    if pd.isna(epsilon):
        raise ValueError("CompareEpsilon requires a non-null tolerance")
    if pd.isna(left) or pd.isna(right):
        return bool(pd.isna(left) and pd.isna(right))
    return abs(float(left) - float(right)) < max(2.0 ** -52, float(epsilon))


def is_lower_case(value):
    return False if pd.isna(value) else value.islower()


def is_upper_case(value):
    return False if pd.isna(value) else value.isupper()


def get_word(value, index):
    if pd.isna(value) or pd.isna(index):
        return None
    words = re.findall(r'[^ \t\r\n]+', str(value))
    position = max(0, int(index))
    return words[position] if position < len(words) else None


def substring(value, start, *lengths):
    if pd.isna(value):
        return None
    if len(lengths) > 1:
        raise TypeError("Substring requires two or three arguments")
    start = 0 if pd.isna(start) else int(start)
    end = None
    if lengths:
        length = 0 if pd.isna(lengths[0]) else int(lengths[0])
        end = max(0, start + length)
    return str(value)[max(0, start):end]


def find_string(value, target):
    if pd.isna(value) or pd.isna(target):
        return -1
    return str(value).find(str(target))


def ends_with(value, target, ignore_case=True):
    if pd.isna(value) or pd.isna(target):
        return False
    text, suffix = str(value), str(target)
    return text.casefold().endswith(suffix.casefold()) if formula_truth(ignore_case) else text.endswith(suffix)


def normalize_regex_pattern(pattern: str) -> str:
    pattern = re.sub(r"\\x\{([0-9a-fA-F]{1,6})\}", lambda match: r"\U" + match[1].zfill(8), pattern)
    pattern = pattern.replace("[[:alpha:]]", r"[^\W\d_]")
    pattern = pattern.replace("[[:punct:]]", r"[!-/:-@\[-`{-~]")
    # Protect escaped metacharacters and character classes from group rewrites.
    return re.sub(
        r"\\.|\[\^?\]?(?:\\.|[^\]\\])*\]|\(\?<([A-Za-z_][A-Za-z_0-9]*)>",
        lambda match: f"(?P<{match[1]}>" if match[1] else match[0],
        pattern,
    )


def regex_count_matches(value, pattern, ignore_case=True):
    if pd.isna(value):
        return 0
    if pd.isna(pattern):
        return None
    flags = re.IGNORECASE if formula_truth(ignore_case) else 0
    return sum(1 for _ in re.finditer(normalize_regex_pattern(str(pattern)), str(value), flags))


def md5_ascii(value):
    text = "" if pd.isna(value) else str(value)
    return md5(text.encode('latin-1', errors='replace')).hexdigest()


def _round_multiple(value, multiple, direction, offset=Decimal(0)):
    if pd.isna(value) or pd.isna(multiple):
        return None
    number, step = Decimal(str(value)), Decimal(str(multiple))
    if not number.is_finite() or not step.is_finite() or step <= 0:
        return None
    return float(((number / step) + offset).to_integral_value(rounding=direction) * step)


def ceil(value, multiple=1):
    return _round_multiple(value, multiple, ROUND_CEILING)


def floor(value, multiple=1):
    return _round_multiple(value, multiple, ROUND_FLOOR)


def round_multiple(value, multiple):
    if pd.isna(multiple):
        return None
    step = Decimal(str(multiple))
    if step.is_finite() and step < 0 and not pd.isna(value):
        rounded = _round_multiple(-Decimal(str(value)), -step, ROUND_FLOOR, Decimal('0.5'))
        return None if rounded is None else -rounded
    return _round_multiple(value, step, ROUND_FLOOR, Decimal('0.5'))


def smart_round(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not isfinite(number):
        return None

    magnitude = abs(number)
    scaled = magnitude / 100.0
    if scaled == 0:
        return copysign(0.0, number)

    # Designer 2025.1 scales the decimal step around 1, then halves it
    # until it is at most twice the scaled magnitude.
    step = 1.0
    if scaled < 1.0:
        while step > scaled:
            step /= 10.0
    else:
        while step < scaled:
            step *= 10.0
    while step > 2.0 * scaled:
        step *= 0.5
    rounded = int(magnitude / step + 0.5) * step
    return copysign(rounded, number) if isfinite(rounded) else None


def _parse_numeric_datetime(text, pattern, has_time):
    tokens = re.split(r"(%[YymdHMS])", pattern)
    if any("%" in literal for literal in tokens[::2]):
        return None
    directives = tokens[1::2]
    unique_fields = set(directives)
    if not directives or len(unique_fields) != len(directives):
        return None
    widths = {"%Y": 4, "%y": 2, "%m": 2, "%d": 2, "%H": 2, "%M": 2, "%S": 2}
    fragments = []
    for index, directive in enumerate(directives):
        literal = tokens[2 * index]
        if index and literal and not any(char.isalnum() for char in literal):
            prefix = r"[^\da-zA-Z]+"
        else:
            prefix = re.escape(literal)
        fragment = prefix + rf"([0-9]{{1,{widths[directive]}}})"
        if not has_time and directive == "%d" and index == len(directives) - 1 and literal:
            fragment = "(?:" + fragment + ")?"
        fragments.append(fragment)
    match = re.match("".join(fragments) + re.escape(tokens[-1]), text)
    if not match:
        return None
    fields = dict(zip(directives, match.groups()))
    year_text = fields.get("%Y") or fields.get("%y") or "1900"
    year = int(year_text)
    if len(year_text) <= 2:
        limit = datetime.now().year + 33
        year += (limit - year) // 100 * 100
    numbers = {key: int(number) for key, number in fields.items() if number is not None}
    try:
        return datetime(year, numbers.get("%m", 1), numbers.get("%d", 1),
                        numbers.get("%H", 0), numbers.get("%M", 0), numbers.get("%S", 0))
    except ValueError:
        return None


def datetime_parse(value, mask):
    if pd.isna(value) or pd.isna(mask):
        return None
    aliases = {'%e': '%d', '%h': '%b', '%k': '%H', '%P': '%p', '%T': '%H:%M:%S',
               '%n': ' ', '%t': ' '}
    pattern = re.sub(r'%%|%[ehkPTnt]', lambda match: aliases.get(match[0], match[0]), str(mask)).strip()
    directives = set(re.findall(r'%%|%[a-zA-Z]', pattern))
    if "%%" in directives:
        return None
    has_date = bool(directives & {'%Y', '%y', '%m', '%d', '%b', '%B', '%j'})
    has_time = bool(directives & {'%H', '%I', '%M', '%S', '%f'})
    if not (has_date or has_time):
        return None
    text = str(value).strip()
    if "%Z" in directives and re.search(r"\b(?:UTC|GMT)\b", text, re.IGNORECASE):
        text = re.sub(r"\b(?:UTC|GMT)\b", "+0000", text, flags=re.IGNORECASE)
        pattern = pattern.replace("%Z", "%z")
    parsed = _parse_numeric_datetime(text, pattern, has_time) if "%y" in directives else None
    if parsed is None:
        try:
            parsed = datetime.strptime(text, pattern)
        except ValueError:
            parsed = _parse_numeric_datetime(text, pattern, has_time)
    if parsed is None or (has_date and parsed.year < 1400):
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    if not has_time:
        return parsed.date().isoformat()
    if not has_date:
        return parsed.timetz().isoformat()
    return parsed.isoformat(sep=' ')


def datetime_unit(unit):
    label = str(unit).strip().lower()
    aliases = {
        "yea": "year", "mon": "month", "wee": "week", "day": "day",
        "hou": "hour", "min": "minute", "sec": "second",
        "mil": "millisecond", "mic": "microsecond", "nan": "nanosecond",
        "mse": "millisecond", "use": "microsecond", "nse": "nanosecond",
    }
    return aliases.get(label[:3], label)


def datetime_trim(value, unit):
    if pd.isna(value) or pd.isna(unit):
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    period = str(unit).strip().lower()
    if period == 'lastofmonth':
        last_day = monthrange(moment.year, moment.month)[1]
        return moment.replace(day=last_day, hour=23, minute=59, second=59, microsecond=0).isoformat(sep=' ')
    if period == 'firstofmonth':
        period = 'month'
    units = ['year', 'month', 'day', 'hour', 'minute', 'second']
    period = datetime_unit(period)
    if period.isdecimal():
        precision = int(period)
        if not 0 <= precision <= 18:
            return None
        _, dot, fraction = str(value).partition(".")
        digits = re.match(r"[0-9]+", fraction)[0] if dot and re.match(r"[0-9]+", fraction) else ""
        base = moment.replace(microsecond=0).isoformat(sep=" ")
        return base + "." + digits.ljust(precision, "0")[:precision] if precision else base
    if period not in units:
        return None
    defaults = {'month': 1, 'day': 1, 'hour': 0, 'minute': 0, 'second': 0, 'microsecond': 0}
    fields = units[units.index(period) + 1:] + ['microsecond']
    return moment.replace(**{name: defaults[name] for name in fields}).isoformat(sep=' ')


def finance_pmt(rate, periods, present, future, pay_at_begin):
    if any(pd.isna(value) for value in (rate, periods, present, future, pay_at_begin)):
        return None
    rate, periods, present, future = map(float, (rate, periods, present, future))
    if periods == 0 or rate <= -1:
        return None
    if rate == 0:
        return -(present + future) / periods
    growth = (1 + rate) ** periods
    return -rate * (present * growth + future) / ((1 + rate * bool(pay_at_begin)) * (growth - 1))


def finance_mirr(finance_rate, reinvest_rate, *values):
    if len(values) < 2 or any(pd.isna(value) for value in (finance_rate, reinvest_rate, *values)):
        return None
    finance_rate, reinvest_rate = float(finance_rate), float(reinvest_rate)
    if finance_rate <= -1 or reinvest_rate <= -1:
        return None
    values = [float(value) for value in values]
    elapsed = len(values) - 1
    costs = -sum(value / (1 + finance_rate) ** index
                 for index, value in enumerate(values) if value < 0)
    proceeds = sum(value * (1 + reinvest_rate) ** (elapsed - index)
                   for index, value in enumerate(values) if value > 0)
    return (proceeds / costs) ** (1 / elapsed) - 1 if costs and proceeds else None


VERIFIED_FUNCTIONS = {
    'BETWEEN': between,
    'CEIL': ceil,
    'COALESCE': coalesce,
    'COMPAREEPSILON': compare_epsilon,
    'DATETIMEPARSE': datetime_parse,
    'DATETIMETRIM': datetime_trim,
    'ENDSWITH': ends_with,
    'FINANCEMIRR': finance_mirr,
    'FINANCEPMT': finance_pmt,
    'FINDSTRING': find_string,
    'FLOOR': floor,
    'GETWORD': get_word,
    'ISLOWERCASE': is_lower_case,
    'ISUPPERCASE': is_upper_case,
    'MD5_ASCII': md5_ascii,
    'REGEX_COUNTMATCHES': regex_count_matches,
    'ROUND': round_multiple,
    'SMARTROUND': smart_round,
    'SUBSTRING': substring,
}
