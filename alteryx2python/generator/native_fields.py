"""Compile declared field conversions; type dispatch belongs to the compiler."""
from xml.etree import ElementTree as ET

import pandas as pd

from alteryx2python.tools.field_contracts import DEFAULT_SIZES, field_contract, INTEGER_BYTES, STRING_TYPES, _fixed_decimal, coerce_field


def project_batch_schema(frame, fragment, replacements, order_changed):
    for source, target in replacements:
        fragment = fragment.replace(source, target)
    fields = ET.fromstring("<SelectFields>" + fragment + "</SelectFields>")
    attrs = {"field", "selected", "type", "size", "rename", "forced", "description", "input"}
    entries = list(fields)
    if not entries or any(
        row.tag != "SelectField" or "field" not in row.attrib or set(row.attrib) - attrs or len(row)
        or row.get("selected", "True").casefold() not in {"true", "false"}
        for row in entries
    ):
        raise ValueError("Invalid SelectFields batch payload")
    fields = {row.attrib["field"]: row.attrib for row in entries}
    if len(fields) != len(entries):
        raise ValueError("Duplicate field definitions in SelectFields batch payload")
    selected = {name: row for name, row in fields.items() if row.get("selected", "True").casefold() == "true"}
    unknown = "*Unknown" in selected
    selected.pop("*Unknown", None)
    # Schema Actions can emit an empty field placeholder when no fields match.
    selected = {name: row for name, row in selected.items() if name in frame}
    cast_only = order_changed is False and selected and all(
        row.get("forced", "False").casefold() == "true" and not row.get("rename") for row in selected.values()
    )
    if unknown or cast_only:
        order = [name for name in frame if name in selected or (unknown and name not in fields)]
    else:
        order = list(selected)
    values = {}
    type_names = {name.casefold(): name for name in DEFAULT_SIZES}
    inherited = {field["name"]: field for field in frame.attrs.get("alteryx_schema", [])}
    schema = []
    for name in order:
        row = selected.get(name, {})
        alias = row.get("rename") or name
        dtype, size = row.get("type"), row.get("size")
        if dtype and dtype not in {"string", "int64", "bool"}:
            dtype = type_names.get(dtype.casefold(), dtype)
        if alias in values:
            raise ValueError("Duplicate output field name in SelectFields batch payload")
        contract = field_contract(dtype, size) if dtype else inherited.get(name)
        if dtype and not contract:
            raise ValueError(f"Unsupported SelectFields batch type {dtype!r}")
        values[alias] = coerce_field(frame[name], dtype, size) if dtype else frame[name].copy()
        if contract:
            field = {**contract, "name": alias}
            if "description" in row:
                field["description"] = row["description"]
            schema.append(field)
    output = pd.DataFrame(values, index=frame.index)
    output.attrs["alteryx_schema"] = schema
    return output


def coerce(compiler, series, dtype, size=None):
    contract = field_contract(dtype, size)
    if not contract:
        return series + '.copy()'
    modern = getattr(compiler, "semantics", "strict") == "modern"
    width = contract['size']
    if dtype in STRING_TYPES:
        compiler.linker.imports.add('import warnings')
        if modern:
            compiler.linker.imports.add('from datetime import date, datetime')
            compiler.linker.definitions['modern_text'] = '''def modern_text(values, width, kind):
    if values.dtype == object:
        values = values.map(lambda v: v.date().isoformat() if isinstance(v, (pd.Timestamp, datetime)) and v.hour == 0 and v.minute == 0 and v.second == 0 and v.microsecond == 0 else (v.isoformat() if isinstance(v, date) and not isinstance(v, datetime) else v))
    values = values.astype('string')
    if width and values.str.len().gt(width).fillna(False).any():
        warnings.warn(f'{kind} values exceeded legacy Alteryx width {width}; preserved without truncation (modern semantics)', RuntimeWarning, stacklevel=2)
    return values'''
            return f'modern_text({series}, {width!r}, {dtype!r})'
        compiler.linker.imports.add('from datetime import date, datetime')
        compiler.linker.definitions['bounded_text'] = '''def bounded_text(values, width, kind, ansi=False):
    if values.dtype == object:
        values = values.map(lambda v: v.date().isoformat() if isinstance(v, (pd.Timestamp, datetime)) and v.hour == 0 and v.minute == 0 and v.second == 0 and v.microsecond == 0 else (v.isoformat() if isinstance(v, date) and not isinstance(v, datetime) else v))
    values = values.astype('string')
    if ansi:
        values = values.map(lambda value: value if pd.isna(value) else value.encode('latin-1', errors='replace').decode('latin-1')).astype('string')
    if values.str.len().gt(width).fillna(False).any():
        warnings.warn(f'{kind} values truncated to {width} characters', RuntimeWarning, stacklevel=2)
    return values.str.slice(0, width)'''
        return f'bounded_text({series}, {width!r}, {dtype!r}' + (', ansi=True)' if dtype in {'String', 'V_String'} else ')')
    if dtype in INTEGER_BYTES:
        compiler.linker.imports.update({'from decimal import Decimal, InvalidOperation', 'import warnings'})
        bits = INTEGER_BYTES[dtype] * 8
        low, high = (0, 255) if dtype == 'Byte' else (-(2 ** (bits - 1)), 2 ** (bits - 1) - 1)
        if modern:
            compiler.linker.definitions['modern_integer'] = '''def modern_integer(values, kind, minimum, maximum):
    converted = []
    exceeded = False
    for value in values:
        if value is None or pd.isna(value):
            converted.append(pd.NA)
            continue
        try:
            number = int(Decimal(str(value)))
            if not minimum <= number <= maximum:
                exceeded = True
            converted.append(number)
        except (ValueError, InvalidOperation, OverflowError):
            warnings.warn(f'{kind} conversion invalid input; converted to null', RuntimeWarning, stacklevel=2)
            converted.append(pd.NA)
    if exceeded:
        warnings.warn(f'{kind} values exceeded legacy Alteryx bounds [{minimum}, {maximum}]; preserved as Int64 (modern semantics)', RuntimeWarning, stacklevel=2)
    return pd.Series(converted, index=values.index, name=values.name, dtype='Int64')'''
            return f'modern_integer({series}, {dtype!r}, {low}, {high})'
        compiler.linker.definitions['nullable_integer'] = '''def nullable_integer(values, dtype, minimum, maximum):
    converted = []
    for value in values:
        if value is None or pd.isna(value):
            converted.append(pd.NA)
            continue
        try:
            number = int(Decimal(str(value)))
            if not minimum <= number <= maximum:
                raise ValueError('integer overflow')
            converted.append(number)
        except (ValueError, InvalidOperation, OverflowError):
            warnings.warn(f'{"Byte" if dtype == "UInt8" else dtype} conversion overflow/invalid input; converted to null', RuntimeWarning, stacklevel=2)
            converted.append(pd.NA)
    return pd.Series(converted, index=values.index, name=values.name, dtype=dtype)'''
        return f'nullable_integer({series}, {"UInt8" if dtype == "Byte" else dtype!r}, {low}, {high})'
    if dtype == 'FixedDecimal':
        function = compiler.linker.function(_fixed_decimal)
        precision, scale = map(int, width.split('.'))
        return f'pd.Series([{function}(value, {precision}, {scale}) for value in {series}], index={series}.index, name={series}.name, dtype=object)'
    mapping = {'Float': 'float32', 'Double': 'float64', 'Bool': 'boolean', 'int64': 'Int64', 'float64': 'float64', 'bool': 'boolean'}
    if dtype in mapping:
        return f'{series}.astype({mapping[dtype]!r})'
    formats = {'Date': '%Y-%m-%d', 'DateTime': '%Y-%m-%d %H:%M:%S', 'Time': '%H:%M:%S'}
    if dtype in formats:
        return f'pd.to_datetime({series}, errors="coerce").dt.strftime({formats[dtype]!r}).astype("string")'
    raise ValueError(f'Unsupported declared field type: {dtype}')


def declaration(compiler, frame, name, dtype, size=None):
    contract = field_contract(dtype, size)
    compiler.linker.definitions['declare_field'] = '''def declare_field(frame, name, declaration):
    fields = {field['name']: dict(field) for field in frame.attrs.get('alteryx_schema', [])}
    fields[name] = {'name': name, **declaration}
    frame.attrs['alteryx_schema'] = list(fields.values())'''
    return f'declare_field({frame}, {name!r}, {contract!r})'


def empty_frame(compiler, kind, config, frame, expected, target):
    lines = [f'{target} = {frame}.iloc[:0].copy()' if frame else f'{target} = pd.DataFrame()']
    if kind == 'TextInput':
        lines = [f'{target} = pd.DataFrame(columns={config["fields"]!r})']
    def fields(declarations, indent=''):
        result = []
        for field in declarations:
            name = field.get('field', field.get('name'))
            result += [indent + f'{target}[{name!r}] = pd.Series(index={target}.index, dtype=object)']
            if field.get('type'):
                result += [indent + f'{target}[{name!r}] = {coerce(compiler, f"{target}[{name!r}]", field["type"], field.get("size"))}',
                           indent + declaration(compiler, target, name, field['type'], field.get('size'))]
        return result
    if kind == 'Formula':
        lines += fields([field for field in config.get('formula_fields', []) if field.get('enabled', True)])
    expected_fields = (expected or {}).get('fields', [])
    if expected_fields:
        lines += [f'if not len({target}.columns):', *fields(expected_fields, '    ')]
    return lines
