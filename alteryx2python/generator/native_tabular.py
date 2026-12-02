"""Configuration-specific pandas templates shared by every compiled workflow."""
from alteryx2python.generator.native_fields import coerce
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.tools.field_contracts import field_contract


def lower_tabular(compiler, kind, config, frame):
    if kind == 'DataCleansing':
        from alteryx2python.tools.datacleansing import PUNCTUATION_TRANSLATION

        selected = [str(field) for field in config.get('selected_fields', [])]
        lines = [f'out = {frame}.copy()']
        if selected:
            lines.append(f'fields = [field for field in {selected!r} if field in out] or list(out)')
        else:
            lines.append('fields = list(out)')
        if config.get('remove_null_rows') or config.get('remove_null_columns'):
            lines.extend(['values = out[fields]', 'empty = values.isna() | values.eq("").fillna(False)'])
        if config.get('remove_null_rows'):
            lines += ['if fields:', '    keep = ~empty.all(axis=1)', '    out = out.loc[keep].copy()', '    empty = empty.loc[keep]']
        if config.get('remove_null_columns'):
            lines += ['out = out.drop(columns=empty.columns[empty.all()])', 'fields = [field for field in fields if field in out]']
        transformations = []
        if config.get('replace_string_nulls'):
            transformations.append('series = series.fillna("")')
        if config.get('remove_tabs_line_breaks_duplicate_whitespace'):
            transformations.append(r'series = series.str.replace(r"\s+", " ", regex=True)')
        if config.get('remove_all_whitespace'):
            transformations.append(r'series = series.str.replace(r"\s+", "", regex=True)')
        if config.get('remove_letters'):
            transformations.append('series = series.map(lambda value: "".join(c for c in value if not c.isalpha()), na_action="ignore")')
        if config.get('remove_numbers'):
            transformations.append('series = series.str.replace(r"[0-9０-９]", "", regex=True)')
        if config.get('remove_punctuation'):
            from pprint import pformat

            transformations.append(f'series = series.str.translate({pformat(PUNCTUATION_TRANSLATION, width=72)})')
        if config.get('remove_leading_trailing_whitespace'):
            transformations.append(r'series = series.str.strip(" \t\n\r\u00a0")')
        case = config.get('case_mode')
        if config.get('modify_case') and case in {'upper', 'lower', 'title'}:
            transformations.append(f'series = series.str.{case}()')
        if any('.str.' in line or '.map(' in line for line in transformations):
            transformations.append('series = pd.Series(series.to_numpy(), index=series.index)')
        if transformations or config.get('replace_numeric_nulls'):
            lines += ['for field in fields:', '    series = out[field]']
        if transformations:
            lines += [
                '    if isinstance(series.dtype, pd.StringDtype) or pd.api.types.infer_dtype(series, skipna=True) in {"string", "empty"}:',
                '        if not isinstance(series.dtype, pd.StringDtype):',
                '            series = series.astype("string")',
                *['        ' + line.replace('\n', '\n        ') for line in transformations],
                '        out[field] = series',
            ]
        if config.get('replace_numeric_nulls'):
            lines += ['    if pd.api.types.is_numeric_dtype(series):', '        out[field] = series.fillna(0)']
        return lines + ['return out']
    if kind == 'BlobConvert':
        from alteryx2python.tools.blobconvert import convert_blob_field

        field = config.get('field')
        mode = config.get('mode', '').upper()
        to_blob = config.get('to_blob', False)
        supported = {'BASE64', 'HEX', 'TEXT'}
        if not to_blob:
            supported.add('MD5')
        if not field or mode not in supported:
            raise UnsupportedLowering(f'Unsupported BlobConvert field or mode: {field!r}, {mode!r}')
        function = compiler.linker.function(convert_blob_field)
        code_page = config.get('text_code_page', '')
        return [f'return {function}({frame}, {field!r}, {mode!r}, {to_blob!r}, {code_page!r})']
    if kind == 'MultiFieldBinning' and 'binning_method' in config:
        from alteryx2python.tools.local_macros import bin_selected_fields

        function = compiler.linker.function(bin_selected_fields)
        return [f'return {function}({frame}, {config["fields"]!r}, {config["bins"]!r}, {config["binning_method"]!r})']
    if kind == 'Select':
        from alteryx2python.tools.select import _normalize_select_fields, _expected_output_columns
        fields = _normalize_select_fields(config)
        explicit = [field['source'] for field in fields if field['source'] != '*Unknown']
        selected = [field for field in fields if field['selected'] and field['source'] != '*Unknown']
        names = [field['rename'] for field in selected]
        if len(set(names)) != len(names):
            raise UnsupportedLowering('Duplicate selected output names')
        unknown = any(field['source'] == '*Unknown' and field['selected'] for field in fields)
        lines = ['columns = {}', 'names = []'] if unknown else []
        fixed_columns = []
        for field in fields:
            if not field['selected']:
                continue
            source, target = field['source'], field['rename']
            if source == '*Unknown':
                lines += [f'for column in {frame}.columns:', f'    if column not in {explicit!r} and column not in columns:',
                          '        names.append(column)', f'        columns[column] = {frame}[column].copy()']
            else:
                expression = coerce(compiler, f"{frame}[{source!r}]", field["dtype"], field.get('size'))
                if unknown:
                    lines += [f'names.append({target!r})', f'columns[{target!r}] = {expression}']
                else:
                    fixed_columns.append(f'{target!r}: {expression}')
        if unknown:
            lines += ['if len(set(names)) != len(names):', '    raise ValueError("Duplicate output field names")',
                      f'output = pd.DataFrame(columns, index={frame}.index)']
        else:
            lines += [f'output = pd.DataFrame({{{", ".join(fixed_columns)}}}, index={frame}.index)']
        order = _expected_output_columns(config.get('expected_output_schema'))
        if order:
            lines += [f'ordered = [name for name in {order!r} if name in output.columns]',
                      'output = output.reindex(columns=ordered + [name for name in output.columns if name not in ordered])']
        declarations = {field['rename']: field_contract(field['dtype'], field.get('size')) for field in selected if field['dtype']}
        if len(declarations) == len(selected) and not any(field['source'] == '*Unknown' and field['selected'] for field in fields):
            schema = [{'name': field['rename'], **declarations[field['rename']]} for field in selected]
            lines += [f'output.attrs["alteryx_schema"] = {schema!r}']
            if order:
                lines += ['by_name = {field["name"]: field for field in output.attrs["alteryx_schema"]}',
                          'output.attrs["alteryx_schema"] = [by_name[name] for name in output.columns]']
        else:
            renames = {field['rename']: field['source'] for field in selected}
            lines += [f'inherited = {{field["name"]: field for field in {frame}.attrs.get("alteryx_schema", [])}}',
                      'schema = []', 'for name in output.columns:', f'    source = {renames!r}.get(name, name)',
                      f'    declaration = {declarations!r}.get(name, inherited.get(source))',
                      '    if declaration:', '        schema.append({**declaration, "name": name})',
                      'output.attrs["alteryx_schema"] = schema']
        return lines + ['return output']
    if kind == 'Sort':
        from alteryx2python.tools.sort import _is_ascending, sort_binary_frame, sort_frame, sort_locale_name
        fields = config.get('sort_fields', [])
        if not fields:
            raise UnsupportedLowering('Sort requires fields')
        keys = config.get('_shared_group_keys') or repr([field['field'] for field in fields])
        directions = [_is_ascending(field.get('order', 'Ascending')) for field in fields]
        try:
            locale = sort_locale_name(config.get('sort_locale'))
        except ValueError as error:
            raise UnsupportedLowering(str(error)) from error
        if locale:
            sort = compiler.linker.function(sort_frame)
            return [f'return {sort}({frame}, {keys}, {directions!r}, {locale!r})']
        sort = compiler.linker.function(sort_binary_frame)
        return [f'return {sort}({frame}, {keys}, {directions!r})']
    if kind == 'Unique':
        fields = config.get('unique_fields')
        subset = repr(fields) if fields else f'list({frame}.columns)'
        return [f'keys = {subset}', f'ordered = {frame}.sort_values(keys, kind="stable", na_position="first")',
                'duplicate = ordered.duplicated(subset=keys, keep="first")',
                'return ordered.loc[~duplicate].copy(), ordered.loc[duplicate].copy()']
    if kind == 'RecordID':
        from alteryx2python.tools.recordid import TYPE_MAP
        field, start, position = config.get('field_name', 'RecordID'), int(config.get('start_value', 1)), int(config.get('position', 0))
        dtype, groups = config.get('field_type', 'Int32'), config.get('group_fields', [])
        if dtype not in {*TYPE_MAP, "String"} or position not in (0, 1):
            raise UnsupportedLowering('Unsupported RecordID type/position')
        storage = TYPE_MAP.get(dtype, "Int64")
        lines = [f'output = {frame}.copy()']
        if groups:
            lines += [f'output = output.sort_values({groups!r}, kind="stable", na_position="first").reset_index(drop=True)',
                      f'ids = (output.groupby({groups!r}, sort=False, dropna=False).cumcount() + {start}).astype({storage!r})']
        else:
            lines += [f'ids = pd.Series(range({start}, {start} + len(output)), index=output.index, dtype={storage!r})']
        if dtype == "String":
            width = int(config.get("field_size", 6))
            if width < 1:
                raise UnsupportedLowering('RecordID string size must be positive')
            lines += [f'ids = ids.astype("string").str.zfill({width})']
        lines += [f'output[{field!r}] = ids']
        if position == 0:
            lines += [f'output = output[[{field!r}] + [name for name in output.columns if name != {field!r}]]']
        return lines + ['return output']
    if kind == 'Sample':
        from alteryx2python.tools.sample import sample_mode

        try:
            mode = sample_mode(config)
        except ValueError as error:
            raise UnsupportedLowering(str(error)) from error
        n = int(config.get('n', 0))
        if n < 0:
            raise UnsupportedLowering('Sample N must be non-negative')
        lines = []
        if mode == 'Random':
            from alteryx2python.tools.sample import sample_by_chance

            chance = compiler.linker.function(sample_by_chance)
            compiler.linker.imports.add('import numpy as np')
            lines.append('rng = np.random.default_rng(0)')

        def sample(value):
            if mode in {'First', 'Last'}:
                return f'{value}.{"head" if mode == "First" else "tail"}({n}).copy()'
            if mode == 'Skip':
                return f'{value}.iloc[{n}:].copy()'
            if mode == 'Sample':
                return f'{value}.iloc[::{n}].copy()' if n else f'{value}.iloc[:0].copy()'
            if mode == 'NPercent':
                return f'{value}.head((len({value}) * {n} + 50) // 100).copy()'
            if mode == 'Random':
                return f'{chance}({value}, {n}, rng)'
            raise UnsupportedLowering(f'Unsupported Sample mode: {mode}')
        groups = config.get('group_fields', [])
        if not groups:
            return lines + ['return ' + sample(frame)]
        return lines + [
            f'ordered = {frame}.sort_values({groups!r}, kind="stable", na_position="first")',
            f'pieces = [{sample("group")} for _, group in ordered.groupby({groups!r}, sort=False, dropna=False)]',
            f'return pd.concat(pieces, ignore_index=True) if pieces else {frame}.iloc[:0].copy()',
        ]
    if kind in {'RunningTotal', 'Rank'}:
        groups = config.get('group_by_fields' if kind == 'RunningTotal' else 'group_fields', [])
        if kind == 'RunningTotal':
            compiler.linker.imports.add('from itertools import accumulate')
            lines = [f'output = {frame}.copy()']
            if groups:
                lines += [f'output = output.sort_values({groups!r}, kind="stable", na_position="first").reset_index(drop=True)']
            prefix = config.get('output_prefix', 'RunningTotal_')
            for field in config.get('running_total_fields', []):
                numeric = f'pd.to_numeric(output[{field!r}], errors="coerce").fillna(0)'
                if groups:
                    expression = f'{numeric}.groupby([output[field] for field in {groups!r}], sort=False, dropna=False).transform(lambda group: list(accumulate(group)))'
                else:
                    expression = f'list(accumulate({numeric}))'
                lines += [f'output[{prefix + field!r}] = {expression}']
        else:
            from alteryx2python.tools.rank import RANK_METHODS, rank_output_column
            fields, modes = config.get('sort_fields', []), config.get('ranking_modes', ['Ordinal'])
            if not fields:
                raise UnsupportedLowering('Rank requires sort fields')
            by = [field['field'] for field in fields]
            ascending = [field.get('order', 'Ascending').lower() != 'descending' for field in fields]
            lines = [f'output = {frame}.sort_values(by={by!r}, ascending={ascending!r}, kind="mergesort").reset_index(drop=True)']
            for mode in modes:
                column = rank_output_column(mode, modes, config.get('native_output', False))
                grouped = f'.groupby([output[field] for field in {groups!r}], sort=False)' if groups else ''
                lines += [f'output[{column!r}] = pd.to_numeric(output[{by[0]!r}], errors="coerce"){grouped}.rank(method={RANK_METHODS.get(mode, "first")!r}, ascending={ascending[0]!r}).astype("Float64")']
                if mode in {'Ordinal', 'Dense', 'Standard', 'Competition'}:
                    lines += [f'output[{column!r}] = output[{column!r}].astype("Int64")']
        return lines + ['return output']
    if kind == 'Summarize':
        from alteryx2python.tools import summarize
        fields = config.get('summarize_fields', [])
        sort_groups = config.get('sort_groups', True)
        if not fields:
            raise UnsupportedLowering('Summarize requires fields')
        if config.get('_ordered_count_fallback'):
            name = fields[0].get('rename') or fields[0]['field']
            return [f'return pd.DataFrame({{{name!r}: [len({frame})]}}, dtype=object)']
        group_fields = [field for field in fields if field['action'] == 'GroupBy']
        measures = [field for field in fields if field['action'] != 'GroupBy']
        groups = [field['field'] for field in group_fields]
        columns = [field.get('rename') or field['field'] for field in [*group_fields, *measures]]
        ordinary_keys = groups and columns[:len(groups)] == groups and len(set(columns)) == len(columns)
        entries = []
        for field in (measures if ordinary_keys else [*group_fields, *measures]):
            column, action = field['field'], field['action']
            values = f'group[{column!r}]'
            numeric = f'pd.to_numeric({values}, errors="coerce")'
            operations = {'Sum': numeric + '.sum()', 'Avg': numeric + '.mean()', 'Median': numeric + '.median()',
                          'StdDev': numeric + '.std()', 'Variance': numeric + '.var()', 'Count': 'len(group)',
                          'CountNonNull': f'int({values}.count())', 'CountNull': f'int({values}.isna().sum())',
                          'Min': values + '.min()', 'Max': values + '.max()', 'GroupBy': f'group.iloc[0][{column!r}]',
                          'First': f'({values}.iloc[0] if len({values}) else None)', 'Last': f'({values}.iloc[-1] if len({values}) else None)'}
            if action in operations:
                expression = operations[action]
            elif action in {'CountDistinct', 'CountDistinctNonNull'}:
                count_distinct = compiler.linker.function(summarize._count_distinct)
                expression = f'{count_distinct}({values}, {action == "CountDistinct"})'
            elif action in {'Mode', 'Longest', 'Shortest'}:
                expression = f'{compiler.linker.function(getattr(summarize, "_" + action.lower()))}({values})'
            elif action in {'CountBlank', 'CountNonBlank', 'Concat'}:
                blank = compiler.linker.function(summarize._is_blank)
                if action == 'Concat':
                    expression = f'{field.get("concat_start", "")!r} + {field.get("separator", "")!r}.join(str(value) for value in {values} if not {blank}(value)) + {field.get("concat_end", "")!r}'
                else:
                    expression = f'int(({"~" if action == "CountNonBlank" else ""}{values}.map({blank})).sum())'
            else:
                raise UnsupportedLowering(f'Unsupported Summarize action: {action}')
            entries.append(f'{field.get("rename") or column!r}: {expression}')
        row = '{' + ', '.join(entries) + '}'
        if ordinary_keys:
            keys = config.get('_shared_group_keys') or repr(groups)
            lines = [f'group_keys = {keys}', f'grouped = {frame}.groupby(group_keys, sort={sort_groups}, dropna=False)']
            reserved = {'self', 'func', 'engine', 'engine_kwargs'}
            if (measures and reserved.isdisjoint(columns[len(groups):])
                    and all(field['action'] in {'Sum', 'Count'} for field in measures)):
                aggregations = {field.get('rename') or field['field']:
                                (groups[0] if field['action'] == 'Count' else field['field'],
                                 {'Sum': 'sum', 'Count': 'size'}[field['action']])
                                for field in measures}
                sums = [field['field'] for field in measures if field['action'] == 'Sum']
                # Restrict pandas reductions to types that preserve the Phase 1 values and dtypes.
                compatible = (f'all(str({frame}[key].dtype) in ("str", "string", "int64") for key in group_keys)'
                              f' and {frame}[group_keys].notna().all().all()')
                if sums:
                    compatible += f' and all(str({frame}[column].dtype) in ("int64", "Int64") for column in {sums!r})'
                columns = f'[*group_keys, *aggregations]'
                lines += [
                    f'aggregations = {aggregations!r}',
                    f'if {compatible}:',
                    '    summary = grouped.agg(**aggregations).reset_index()',
                    f'    return pd.DataFrame(summary.to_dict("records"), columns={columns})',
                ]
            else:
                columns = f'[*group_keys, *{columns[len(groups):]!r}]'
            unpacked = ', ' + ', '.join(entries) if entries else ''
            return lines + [
                f'rows = [{{**dict(zip(group_keys, group.iloc[0][group_keys])){unpacked}}} for _, group in grouped]',
                f'return pd.DataFrame(rows, columns={columns})',
            ]
        if groups:
            names = list(dict.fromkeys(columns))
            grouped = f'{frame}.groupby({groups!r}, sort={sort_groups}, dropna=False)'
            return [f'return pd.DataFrame([{row} for _, group in {grouped}], columns={names!r})']
        if all(field['action'] == 'Count' for field in fields):
            return [f'if {frame}.empty:', f'    return pd.DataFrame(columns={columns!r})',
                    f'group = {frame}', f'return pd.DataFrame([{row}])']
        return [f'group = {frame}', f'return pd.DataFrame([{row}])']
    if kind == 'TextToColumns':
        from alteryx2python.tools.texttocolumns import _delimiter_pattern, imported_split_options, split_imported_field

        if 'split_to_rows' in config:
            try:
                options = imported_split_options(config)
            except (NotImplementedError, ValueError) as exc:
                raise UnsupportedLowering(str(exc)) from exc
            split_field = compiler.linker.function(split_imported_field)
            args = ', '.join(repr(value) for value in options)
            return [f'return {split_field}({frame}, {args})']
        field, delimiters = config.get('field', ''), str(config.get('delimiters', ''))
        compiler.linker.imports.add('import re')
        split = f're.split({_delimiter_pattern(delimiters)!r}, text)' if delimiters else '[text]'
        if int(config.get('flags', 0)) & 1:
            return ['rows = []', f'for record in {frame}.to_dict("records"):',
                    f'    text = "" if pd.isna(record[{field!r}]) else str(record[{field!r}])',
                    f'    for part in {split}:', f'        rows.append({{**record, {field!r}: part}})', f'return pd.DataFrame(rows, columns={frame}.columns)']
        count = int(config.get('num_fields', 1))
        root = str(config.get('root_name', field))
        names = [root + str(index) for index in range(1, count + 1)]
        lines = [f'output = {frame}.copy()', f'parts_by_column = {{name: [] for name in {names!r}}}',
                 f'for value in {frame}[{field!r}]:', '    text = "" if pd.isna(value) else str(value)', f'    parts = {split}']
        if str(config.get('error_handling', 'Last')).lower() == 'last':
            lines += [f'    if len(parts) > {count}:', f'        parts = parts[:{count - 1}] + [{delimiters[:1]!r}.join(parts[{count - 1}:])]']
        lines += [f'    padded = parts[:{count}] + [""] * max(0, {count} - len(parts))', f'    for name, part in zip({names!r}, padded):',
                  '        parts_by_column[name].append(part)', 'for name, values in parts_by_column.items():', '    output[name] = values', 'return output']
        return lines
    return None
