"""Static configurations for parsing and reshaping become explicit Python."""
from pprint import pformat

from alteryx2python.generator.source_linker import UnsupportedLowering


def column_selection(frame, selections, *, keys=(), result="fields"):
    """Emit only exceptions to the unknown-column rule, in source column order."""
    keep = bool(selections.get("*Unknown", False))
    exceptions = [name for name, selected in selections.items() if bool(selected) != keep and name not in keys]
    if keep:
        exceptions = list(dict.fromkeys([*keys, *exceptions]))
    if not exceptions:
        return [f"{result} = list({frame}.columns)" if keep else f"{result} = []"]
    names = "excluded" if keep else "included"
    membership = "not in" if keep else "in"
    return [f"{names} = {pformat(tuple(exceptions), width=86)}",
            f"{result} = [name for name in {frame} if name {membership} {names}]"]


def lower_reshape(compiler, kind, config, frame):
    if kind == 'Transpose':
        from alteryx2python.comparison.schema_diff import ensure_fields_exist
        from alteryx2python.tools.transpose import transpose_frame

        keys = config.get('key_fields', [])
        configured = config.get('data_fields', [])
        fields = [field['field'] for field in configured if field.get('selected') and field['field'] != '*Unknown']
        required = keys if str(config.get('error_warn', '')).lower() in {'warn', 'ignore'} else [*keys, *fields]
        validate = compiler.linker.function(ensure_fields_exist)
        lines = [f'{validate}({frame}, {pformat(required, width=75)})'] if required else []
        function = compiler.linker.function(transpose_frame)
        selections = {field["field"]: field.get("selected", False) for field in configured}
        lines += column_selection(frame, selections, keys=keys, result="data_fields")
        lines.append(f'return {function}({frame}, {keys!r}, data_fields)')
        return lines
    if kind == 'AutoField':
        from alteryx2python.tools.autofield import _auto_convert
        function = compiler.linker.function(_auto_convert)
        fields = [str(field) for field in config.get('fields', [])]
        explicit = [field for field in fields if field != '*Unknown']
        lines = [
            f'output = {frame}.copy()',
            "schema = {item['name']: dict(item) for item in output.attrs.get('alteryx_schema', [])}",
            f'fields = [field for field in {explicit!r} if field in output.columns]',
        ]
        if '*Unknown' in fields:
            lines += ['fields.extend(column for column in output.columns if column not in fields)']
        return lines + [
            'for field in fields or list(output.columns):',
            '    values = output[field]',
            '    if not values.astype("string").str.fullmatch(r"[+-]?0[0-9]+").any():',
            f'        converted = {function}(values)',
            '        output[field] = converted',
            "        if contract := converted.attrs.get('autofield_contract'):",
            "            schema[field] = {**schema.get(field, {}), 'name': field, **contract}",
            "            schema[field].pop('scale', None)",
            'if schema:',
            "    output.attrs['alteryx_schema'] = [schema[field] for field in output if field in schema]",
            'return output',
        ]
    if kind == 'DateTime':
        from alteryx2python.tools.datetime import convert_datetime_series, datetime_tool_format

        input_field = config.get('input_field_name')
        output_field = config.get('output_field_name')
        if not input_field or not output_field:
            raise UnsupportedLowering('DateTime requires input and output fields')
        if config.get('language', 'English').casefold() != 'english':
            raise UnsupportedLowering('DateTime target currently supports the English locale')
        try:
            pattern = datetime_tool_format(config.get('format', ''))
        except ValueError as error:
            raise UnsupportedLowering(str(error)) from error
        convert = compiler.linker.function(convert_datetime_series)
        is_from = bool(config.get('is_from'))
        return [f'output = {frame}.copy()',
                f'output[{output_field!r}] = {convert}(output[{input_field!r}], {pattern!r}, {is_from!r})',
                'return output']
    if kind == 'RegEx':
        from alteryx2python.expressions.functions import normalize_regex_pattern
        from alteryx2python.generator.native_fields import declaration
        from alteryx2python.tools.field_contracts import coerce_field
        from alteryx2python.tools.regex import (
            regex_match_series, regex_replace_series,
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
            match = compiler.linker.function(regex_match_series)
            lines += [f'output[{match_field!r}] = {match}(output[{field!r}], pattern)']
        elif method == 'Replace':
            replace = compiler.linker.function(regex_replace_series)
            template = config.get('replace_expression', '')
            copy_unmatched = bool(config.get('copy_unmatched', True))
            lines += [f'output[{field!r}] = {replace}(output[{field!r}], pattern, {template!r}, {copy_unmatched!r})']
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
        from alteryx2python.tools.crosstab import _legacy_pivot, crosstab_methods, pivot_crosstab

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
        pivot = compiler.linker.function(_legacy_pivot)
        return [f'return {pivot}({frame}, {groups!r}, {header!r}, {data!r}, {method!r}, {config.get("separator", ",")!r})']
    return None
