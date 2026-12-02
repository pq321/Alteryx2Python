"""Static configurations for parsing and reshaping become explicit Python."""
from pprint import pformat
import re

from alteryx2python.generator.source_linker import UnsupportedLowering


def _datetime_tool_format(format_name):
    from alteryx2python.tools.datetime import FORMAT_MAP

    tokens = {
        "yyyy": "%Y", "yy": "%y", "Month": "%B", "Mon": "%b", "MM": "%m",
        "day": "%A", "dy": "%a", "dd": "%d", "HH": "%H", "hh": "%H",
        "mm": "%M", "ss": "%S",
    }
    if format_name in FORMAT_MAP:
        return FORMAT_MAP[format_name]
    if format_name.startswith("%"):
        return format_name
    pattern = re.sub("|".join(tokens), lambda match: tokens[match[0]], format_name)
    if not re.fullmatch(r"(?:%[a-zA-Z]|[^a-zA-Z%])+", pattern):
        raise UnsupportedLowering(f"Unsupported DateTime format: {format_name}")
    return pattern


def lower_reshape(compiler, kind, config, frame):
    if kind == 'Transpose':
        from alteryx2python.comparison.schema_diff import ensure_fields_exist
        from alteryx2python.tools.transpose import transpose_fields, transpose_frame

        keys = config.get('key_fields', [])
        configured = config.get('data_fields', [])
        fields = [field['field'] for field in configured if field.get('selected') and field['field'] != '*Unknown']
        required = keys if str(config.get('error_warn', '')).lower() in {'warn', 'ignore'} else [*keys, *fields]
        validate = compiler.linker.function(ensure_fields_exist)
        lines = [f'{validate}({frame}, {pformat(required, width=75)})'] if required else []
        select_fields = compiler.linker.function(transpose_fields)
        function = compiler.linker.function(transpose_frame)
        lines += [f'selections = {pformat(configured, width=75, sort_dicts=False)}',
                  f'data_fields = {select_fields}({frame}.columns, {keys!r}, selections)',
                  f'return {function}({frame}, {keys!r}, data_fields)']
        return lines
    if kind == 'AutoField':
        from alteryx2python.tools.autofield import _auto_convert
        function = compiler.linker.function(_auto_convert)
        fields = [str(field) for field in config.get('fields', [])]
        explicit = [field for field in fields if field != '*Unknown']
        lines = [f'output = {frame}.copy()', f'fields = [field for field in {explicit!r} if field in output.columns]']
        if '*Unknown' in fields:
            lines += ['fields.extend(column for column in output.columns if column not in fields)']
        return lines + ['for field in fields or list(output.columns):',
                        '    values = output[field]',
                        '    if not values.astype("string").str.fullmatch(r"[+-]?0[0-9]+").any():',
                        f'        output[field] = {function}(values)', 'return output']
    if kind == 'DateTime':
        from alteryx2python.expressions.functions import _datetime_format
        from alteryx2python.expressions.verified_functions import datetime_parse

        input_field = config.get('input_field_name')
        output_field = config.get('output_field_name')
        if not input_field or not output_field:
            raise UnsupportedLowering('DateTime requires input and output fields')
        if config.get('language', 'English').casefold() != 'english':
            raise UnsupportedLowering('DateTime target currently supports the English locale')
        pattern = _datetime_tool_format(config.get('format', ''))
        convert = compiler.linker.function(_datetime_format if config.get('is_from') else datetime_parse)
        return [f'output = {frame}.copy()',
                f'output[{output_field!r}] = output[{input_field!r}].map(lambda value: {convert}(value, {pattern!r}))',
                'return output']
    if kind == 'RegEx':
        from alteryx2python.expressions.functions import normalize_regex_pattern, normalize_regex_replacement
        from alteryx2python.generator.native_fields import declaration
        from alteryx2python.tools.field_contracts import coerce_field
        from alteryx2python.tools.regex import (
            token_overflow_message, tokenize_columns, tokenize_rows, tokenize_settings,
        )
        compiler.linker.imports.add('import re')
        field, method = config.get('field', ''), config.get('method', 'Match')
        flags = 're.IGNORECASE' if config.get('case_insensitive', True) else '0'
        pattern = normalize_regex_pattern(config.get("regex_expression", ""))
        lines = [f'output = {frame}.copy()', f'pattern = re.compile({pattern!r}, flags={flags})']
        if method == 'Match':
            if config.get('match_error_unmatched'):
                raise UnsupportedLowering('RegEx Match with ErrorUnmatched requires native failure boundaries')
            match_field = config.get('match_field', field + '_Matched')
            lines += [f'matches = [None if pd.isna(value) else pattern.fullmatch(str(value)) is not None',
                      f'           for value in output[{field!r}]]',
                      f'output[{match_field!r}] = pd.array(matches, dtype="boolean")']
        elif method == 'Replace':
            replacement = normalize_regex_replacement(config.get('replace_expression', ''))
            if config.get('copy_unmatched', True):
                result = f'pattern.sub({replacement!r}, str(value))'
            else:
                result = f'"".join(match.expand({replacement!r}) for match in pattern.finditer(str(value)))'
            lines += [f'output[{field!r}] = output[{field!r}].map(',
                      f'    lambda value: None if pd.isna(value) else {result}',
                      ')']
        elif method == 'ParseComplex':
            fields = config.get('parse_complex_field_specs') or [
                {'field': name} for name in config.get('parse_complex_fields', [])
            ]
            lines += [f'matches = [None if pd.isna(value) else pattern.search(str(value))',
                      f'           for value in output[{field!r}]]']
            for index, capture in enumerate(fields, start=1):
                name, dtype, size = capture['field'], capture.get('type'), capture.get('size')
                lines += [f'output[{name!r}] = pd.Series(',
                          f'    [match.group({index}) if match and {index} <= pattern.groups else None for match in matches],',
                          '    index=output.index, dtype=object,',
                          ')']
                if dtype:
                    convert = compiler.linker.function(coerce_field)
                    lines += [f'output[{name!r}] = {convert}(output[{name!r}], {dtype!r}, {size!r})',
                              declaration(compiler, 'output', name, dtype, size)]
        elif method == 'ParseSimple':
            try:
                split, mode, names = tokenize_settings(config)
            except ValueError as error:
                raise UnsupportedLowering(str(error)) from error
            if split:
                tokenize = compiler.linker.function(tokenize_rows)
                return lines[1:] + [f'return {tokenize}({frame}, {field!r}, pattern)']
            if mode == 'Error':
                raise UnsupportedLowering('RegEx Tokenize Error mode requires native streaming failure boundaries')
            tokenize = compiler.linker.function(tokenize_columns)
            lines = lines[1:] + [f'output, overflowing = {tokenize}({frame}, {field!r}, pattern, {names!r})']
            if mode == 'Warn':
                compiler.linker.imports.add('import warnings')
                message = compiler.linker.function(token_overflow_message)
                lines += ['for value in overflowing:', f'    warnings.warn({message}(value), RuntimeWarning, stacklevel=2)']
            elif not mode:
                lines += ['if overflowing:', '    raise NotImplementedError("RegEx Tokenize overflow requires explicit ErrorHandling")']
        else:
            raise UnsupportedLowering(f'Unsupported RegEx method: {method}')
        return lines + ['return output']
    if kind == 'CrossTab':
        from alteryx2python.tools.crosstab import crosstab_methods, pivot_crosstab

        groups, header, data = config.get('group_fields', []), config.get('header_field', ''), config.get('data_field', '')
        method = str(config.get('method', 'First')).lower()
        if not header or not data:
            raise UnsupportedLowering('CrossTab requires header and data fields')
        if methods := config.get('methods'):
            try:
                methods = crosstab_methods(methods)
            except (NotImplementedError, ValueError) as exc:
                raise UnsupportedLowering(str(exc)) from exc
            pivot = compiler.linker.function(pivot_crosstab)
            return [f'return {pivot}({frame}, {groups!r}, {header!r}, {data!r}, {methods!r}, '
                    f'{config.get("separator", ",")!r}, {config.get("field_size")!r})']
        numeric = 'pd.to_numeric(pd.Series(values), errors="coerce")'
        aggregates = {'first': 'values[0]', 'last': 'values[-1]', 'count': 'len(values)',
                      'sum': numeric + '.sum(min_count=1)', 'avg': numeric + '.mean()', 'average': numeric + '.mean()',
                      'min': numeric + '.min()', 'max': numeric + '.max()', 'median': numeric + '.median()',
                      'concat': f'{config.get("separator", ",")!r}.join(str(value) for value in values if value is not None and not pd.isna(value))'}
        aggregates['concatenate'] = aggregates['concat']
        if method not in aggregates:
            raise UnsupportedLowering(f'Unsupported CrossTab method: {method}')
        return [f'{frame}[{groups + [header, data]!r}]',
                f'headers = list(dict.fromkeys({frame}[{header!r}].dropna().astype(str)))', 'grouped_rows = {}', 'cells = {}',
                f'for row in {frame}.to_dict("records"):', f'    key = tuple(row[field] for field in {groups!r})',
                f'    grouped_rows.setdefault(key, {{field: row[field] for field in {groups!r}}})', f'    header = row[{header!r}]',
                '    if not pd.isna(header):', f'        cells.setdefault((key, str(header)), []).append(row[{data!r}])',
                'rows = []', 'for key, row in grouped_rows.items():', '    for header in headers:',
                f'        if header in {groups!r}:', '            continue', '        values = cells.get((key, header))',
                f'        row[header] = {aggregates[method]} if values else None', '    rows.append(row)',
                f'output = pd.DataFrame(rows, columns={groups!r} + headers)', 'return output.astype(object).where(pd.notna(output), None)']
    return None
