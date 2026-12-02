"""Compile declared field conversions; type dispatch belongs to the compiler."""
from xml.etree import ElementTree as ET

import pandas as pd

from alteryx2python.tools.field_contracts import (
    DEFAULT_SIZES, INTEGER_BYTES, OPAQUE_TYPES, STRING_TYPES, TEMPORAL_TYPES,
    _FloatingFieldCast, coerce_field, field_contract,
)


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
    supported = STRING_TYPES | INTEGER_BYTES.keys() | TEMPORAL_TYPES | OPAQUE_TYPES
    if dtype not in supported and dtype not in {'Float', 'Double', 'Bool', 'FixedDecimal', 'float64', 'int64', 'bool'}:
        raise ValueError(f'Unsupported declared field type: {dtype}')
    semantics = getattr(compiler, 'semantics', 'strict')
    if dtype in {'Float', 'Double', 'float64'}:
        cast_type = compiler.linker.function(_FloatingFieldCast)
        modern = semantics == 'modern'
        name = f'{cast_type}_{dtype.lower()}_{"modern" if modern else "strict"}'
        compiler.linker.definitions[name] = f'{name} = {cast_type}({dtype!r}, {modern!r})'
        return f'{name}({series})'
    function = compiler.linker.function(coerce_field)
    return f'{function}({series}, {dtype!r}, {contract["size"]!r}, semantics={semantics!r})'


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
