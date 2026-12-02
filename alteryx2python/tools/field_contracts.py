"""Declared field widths for Select and Formula, shared by both compilers."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from datetime import date, datetime, time as clock_time
import math
import re
from struct import pack, unpack
import warnings

import pandas as pd


INTEGER_BYTES = {'Byte': 1, 'Int16': 2, 'Int32': 4, 'Int64': 8}
STRING_TYPES = {'String', 'V_String', 'WString', 'V_WString', 'string'}
TEMPORAL_TYPES = {'Date', 'Time', 'DateTime'}
OPAQUE_TYPES = {'Blob', 'SpatialObj'}
DEFAULT_SIZES = {'String': 254, 'WString': 254, 'V_String': 65535, 'V_WString': 65535,
                 'FixedDecimal': '19.6', 'Float': 4, 'Double': 8, 'Bool': 1,
                 'Date': 10, 'Time': 8, 'DateTime': 19, **INTEGER_BYTES}
GENERATED_SIZES = {
    **DEFAULT_SIZES,
    'String': 8192,
    'WString': 8192,
    'V_String': 65536,
    'V_WString': 65536,
}


def select_type_and_force(label: str) -> tuple[str, bool]:
    dtype, _, suffix = label.partition(':')
    return (dtype.strip(), True) if suffix.strip().lower() in {'force', 'forced'} else (label, False)


def field_contract(dtype, size=None):
    if not dtype:
        return None
    size = DEFAULT_SIZES.get(dtype) if size in (None, '') else size
    if dtype in INTEGER_BYTES or dtype in {'Float', 'Double', 'Bool'}:
        expected = DEFAULT_SIZES[dtype]
        if int(size) != expected:
            raise ValueError(f'{dtype} has fixed storage size {expected} bytes, not {size}')
        size = expected
    elif dtype in STRING_TYPES:
        size = int(size or 65535)
        if size <= 0 or (dtype in {'String', 'WString'} and size > 8192):
            raise ValueError(f'Invalid {dtype} width: {size}')
    elif dtype == 'FixedDecimal':
        parts = str(size).split('.')
        precision, scale = int(parts[0]), int(parts[1]) if len(parts) == 2 else 0
        if len(parts) > 2 or not 1 <= precision <= 50 or not 0 <= scale < precision:
            raise ValueError(f'Invalid FixedDecimal size: {size}')
        size = f'{precision}.{scale}'
    return {'type': dtype, 'size': size}


def integer_bounds(dtype):
    if dtype == 'Byte':
        return 0, 255
    limit = 2 ** (INTEGER_BYTES[dtype] * 8 - 1)
    return -limit, limit - 1


def source_field_type(series):
    for field in series.attrs.get('alteryx_schema', []):
        if field['name'] == series.name:
            return field['type']
    return 'Float' if str(series.dtype).lower() == 'float32' else None


def _decimal_input(value):
    if pd.api.types.is_bool(value):
        return Decimal(int(value))
    if isinstance(value, str) and not re.fullmatch(
        r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?', value.strip()
    ):
        raise InvalidOperation
    return Decimal(str(value))


def _fixed_decimal(value, width, scale):
    if pd.isna(value):
        return None
    try:
        if pd.api.types.is_bool(value) or isinstance(value, str) and not re.fullmatch(
            r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)', value
        ):
            raise InvalidOperation
        with localcontext() as context:
            context.prec = 60
            binary_float = pd.api.types.is_float(value)
            number = Decimal.from_float(float(value)) if binary_float else _decimal_input(value)
            rounding = ROUND_HALF_EVEN if binary_float else ROUND_HALF_UP
            number = number.quantize(Decimal(1).scaleb(-scale), rounding=rounding)
        if not number.is_finite() or len(format(number, 'f')) > width:
            raise InvalidOperation
        return number
    except (InvalidOperation, ValueError):
        warnings.warn('FixedDecimal conversion overflow/invalid input; converted to null', RuntimeWarning, stacklevel=2)
        return None


def coerce_bool(value):
    if pd.isna(value):
        return pd.NA
    if pd.api.types.is_number(value) or pd.api.types.is_bool(value):
        return bool(value)
    return str(value)[:1].lower() in {'t', '1', '2', '3', '4', '5', '6', '7', '8', '9'}


def _parse_clock(text):
    try:
        return clock_time.fromisoformat(text).isoformat(timespec='seconds')
    except ValueError:
        return None


def coerce_temporal(value, dtype):
    if pd.isna(value):
        return None
    text = str(value)
    if dtype == 'Time' and re.match(r'^[0-9]{2}:[0-9]{2}:[0-9]{2}', text):
        return _parse_clock(text[:8])
    if not re.match(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}', text):
        return None
    try:
        day = date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None
    if dtype == 'Date':
        return day
    clock = (_parse_clock(text[11:19])
             if re.match(r'^ [0-9]{2}:[0-9]{2}:[0-9]{2}', text[10:]) else None)
    return clock if dtype == 'Time' else f'{day} {clock or "00:00:00"}'


def _float_text(value, source_type):
    # RecordLib's Classic copier uses 7/15 significant digits and expands a
    # small exponent when the fixed representation fits its digit budget.
    precision = 7 if source_type == 'Float' or type(value).__name__ == 'float32' else 15
    if math.isnan(value):
        bits = unpack('>Q', pack('>d', value))[0]
        if bits == 0xfff8000000000000:
            return '-1.#IND'
        sign = '-' if bits >> 63 else ''
        tag = 'QNAN' if bits & (1 << 51) else 'SNAN'
        return f'{sign}1.#{tag}'
    if math.isinf(value):
        return '-1.#INF' if value < 0 else '1.#INF'
    text = format(value, f'.{precision}g')
    mantissa, separator, exponent = text.partition('e')
    if not separator:
        return text
    digits_after_point = len(mantissa.partition('.')[2])
    if int(exponent) < 0 and digits_after_point - int(exponent) < precision:
        return format(Decimal(text), 'f')
    return text if '.' in mantissa else f'{mantissa}.e{exponent}'


def field_text(value, source_type=None):
    if pd.isna(value):
        return None
    if isinstance(value, str):
        return coerce_temporal(value, source_type) if source_type in TEMPORAL_TYPES else value
    if pd.api.types.is_float(value):
        return _float_text(value, source_type)
    if isinstance(value, Decimal):
        return format(value, 'f')
    if isinstance(value, datetime):
        if source_type == 'Date':
            return value.date().isoformat()
        return value.isoformat(sep=' ')
    if isinstance(value, (date, clock_time)):
        return value.isoformat()
    return str(value)


def coerce_text(series, dtype, size, *, modern=False):
    source_type = source_field_type(series)
    if isinstance(series.dtype, pd.StringDtype) and source_type not in TEMPORAL_TYPES:
        result = series.astype('string')
    else:
        # A boxed native Float/Double can carry an explicit NaN beside None.
        # In pandas floating arrays NaN is also the missing-value sentinel.
        explicit_nan = series.dtype == object and source_type in {'Float', 'Double'}
        values = [_float_text(value, source_type) if explicit_nan and pd.api.types.is_float(value)
                  else field_text(value, source_type) for value in series]
        result = pd.Series(values,
                           index=series.index, name=series.name, dtype='string')
    if not modern and dtype in {'String', 'V_String'}:
        result = result.str.encode('latin-1', errors='replace').str.decode('latin-1').astype('string')
    if result.str.len().gt(size).fillna(False).any():
        message = (f'{dtype} values exceeded legacy Alteryx width {size}; preserved without truncation (modern semantics)'
                   if modern else f'{dtype} values truncated to {size} characters')
        warnings.warn(message, RuntimeWarning, stacklevel=2)
    return result if modern else result.str.slice(0, size)


def coerce_integer(series, dtype, *, modern=False):
    minimum, maximum = integer_bounds(dtype)
    values = []
    exceeded = False
    wide = False
    invalid = False
    used_sentinel = False
    int64_min, int64_max = integer_bounds('Int64')
    for value in series:
        if pd.isna(value):
            values.append(pd.NA)
            continue
        try:
            binary = pd.api.types.is_float(value)
            if binary:
                number = Decimal.from_float(float(value))
                rounded = number.to_integral_value(rounding=ROUND_DOWN if modern else ROUND_HALF_UP)
            elif not modern and isinstance(value, (str, date, clock_time)):
                prefix = re.match(r'\s*[+-]?[0-9]+', str(value))
                if prefix is None:
                    raise InvalidOperation
                rounded = Decimal(prefix[0])
            else:
                rounded = _decimal_input(value).to_integral_value(rounding=ROUND_DOWN)
            if dtype == 'Int64' and not modern and binary and not minimum <= rounded <= maximum:
                # The Classic double-to-Int64 copier returns its machine sentinel.
                values.append(minimum)
                used_sentinel = True
                continue
            outside = not minimum <= rounded <= maximum
            if outside and not modern:
                raise OverflowError
            integer = int(rounded)
            values.append(integer)
            exceeded |= outside
            wide |= not int64_min <= integer <= int64_max
        except (ValueError, InvalidOperation, OverflowError):
            invalid = True
            values.append(pd.NA)
    storage = 'UInt8' if dtype == 'Byte' else dtype
    if modern:
        storage = 'object' if wide else 'Int64'
    if invalid:
        warnings.warn(f'{dtype} conversion overflow/invalid input; converted to null', RuntimeWarning, stacklevel=2)
    if used_sentinel:
        warnings.warn('Int64 conversion overflow/non-finite float; returned the Classic Int64 minimum',
                      RuntimeWarning, stacklevel=2)
    if exceeded:
        warnings.warn(f'{dtype} values exceeded legacy Alteryx bounds [{minimum}, {maximum}]; '
                      f'preserved as {storage} (modern semantics)', RuntimeWarning, stacklevel=2)
    return pd.Series(values, index=series.index, name=series.name, dtype=storage)


class _FloatingFieldCast:
    """Bind storage, range, and number parsing for a floating-point field."""

    def __init__(self, dtype, modern):
        self.dtype = dtype
        self.modern = modern
        self.storage = 'float32' if dtype == 'Float' else 'float64'
        self.limit = 3.4028235677973366e38 if dtype == 'Float' else math.inf
        pattern = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')
        self.parse_number = pattern.fullmatch if modern else pattern.match

    def __call__(self, series):
        for field in series.attrs.get('alteryx_schema', []):
            if field['name'] == series.name and field['type'] in OPAQUE_TYPES:
                raise ValueError(f"Unsupported declared field conversion: {field['type']} to {self.dtype}")
        values = []
        invalid = False
        for value in series:
            if pd.isna(value):
                values.append(math.nan)
                continue
            try:
                if isinstance(value, str) or not self.modern and isinstance(value, (date, clock_time)):
                    prefix = self.parse_number(str(value).strip())
                    if prefix is None:
                        raise ValueError
                    value = prefix[0]
                number = float(value)
                if abs(number) >= self.limit:
                    number = math.copysign(math.inf, number)
                values.append(number)
            except (ValueError, TypeError, OverflowError):
                invalid = True
                values.append(math.nan)
        if invalid:
            warnings.warn(f'{self.dtype} conversion overflow/invalid input; converted to null',
                          RuntimeWarning, stacklevel=2)
        return pd.Series(values, index=series.index, name=series.name, dtype=self.storage)


def coerce_field(series, dtype, size=None, *, semantics='strict'):
    contract = field_contract(dtype, size)
    if contract is None:
        return series.copy()
    size = contract['size']
    source_type = source_field_type(series)
    if dtype in OPAQUE_TYPES or source_type in OPAQUE_TYPES:
        if dtype == source_type:
            return series.copy()
        raise ValueError(f'Unsupported declared field conversion: {source_type or "scalar"} to {dtype}')
    modern = semantics == 'modern'
    if dtype in STRING_TYPES:
        return coerce_text(series, dtype, size, modern=modern)
    if dtype in INTEGER_BYTES:
        return coerce_integer(series, dtype, modern=modern)
    if dtype == 'FixedDecimal':
        width, scale = map(int, str(size).split('.'))
        return pd.Series([_fixed_decimal(value, width, scale) for value in series], index=series.index, name=series.name, dtype=object)
    if dtype in {'Bool', 'bool'}:
        return series.map(coerce_bool).astype('boolean')
    if dtype in {'Float', 'Double', 'float64'}:
        return _FloatingFieldCast(dtype, modern)(series)
    if dtype == 'int64':
        return series.astype('Int64')
    if dtype in TEMPORAL_TYPES:
        return series.map(lambda value: coerce_temporal(value, dtype)).astype('string')
    raise ValueError(f'Unsupported declared field type: {dtype}')


def set_field_contract(frame, name, dtype, size=None):
    frame[name] = coerce_field(frame[name], dtype, size)
    contract = field_contract(dtype, size)
    if contract:
        schemas = {item['name']: dict(item) for item in frame.attrs.get('alteryx_schema', [])}
        schemas[name] = {'name': name, **contract}
        frame.attrs['alteryx_schema'] = list(schemas.values())
