"""Configuration-specific pandas templates shared by every compiled workflow."""
from itertools import groupby
from typing import Any

from alteryx2python.generator.expression_layout import column_list
from alteryx2python.generator.source_linker import UnsupportedLowering


def lower_bound_tabular(compiler, kind, config, frame, roots, bound, outputs=None):
    linker = compiler.linker
    if kind == "Filter" and "simple_operand" in roots:
        from alteryx2python.tools.filter import simple_filter_mask

        mask = linker.function(simple_filter_mask)
        field, operator = config["simple_field"], config["simple_operator"]
        lines = [f"mask = {mask}({frame}, {field!r}, {operator!r}, {bound('simple_operand')})"]
        selections = {"True": "mask", "False": "~mask"}
        return lines + ["return " + ", ".join(
            f"{frame}.loc[{selections[anchor]}].copy()" for anchor in (outputs or ("True", "False"))
        )]
    if kind == "DateTime" and roots & {"format_choice", "custom_format"}:
        from alteryx2python.tools.datetime import convert_datetime_series, datetime_tool_format

        if config.get("language", "English").casefold() != "english":
            raise UnsupportedLowering("DateTime target currently supports the English locale")
        input_field, output_field = config.get("input_field_name"), config.get("output_field_name")
        if not input_field or not output_field:
            raise UnsupportedLowering("DateTime requires input and output fields")
        convert, pattern = map(linker.function, (convert_datetime_series, datetime_tool_format))
        return [
            f"format_name = {bound('format_choice')}",
            "if not format_name or format_name.casefold() == 'custom':",
            f"    format_name = {bound('custom_format')} or format_name",
            f"output = {frame}.copy()",
            f"output[{output_field!r}] = {convert}({frame}[{input_field!r}], {pattern}(format_name), {bool(config.get('is_from'))!r})",
            "return output",
        ]
    if kind == "BlobConvert" and roots & {"field", "mode", "text_code_page"}:
        from alteryx2python.tools.blobconvert import convert_blob_field

        convert = linker.function(convert_blob_field)
        return [f"return {convert}({frame}, {bound('field')}, {bound('mode')}, "
                f"{bool(config.get('to_blob'))!r}, {bound('text_code_page')})"]
    if kind == "Sample" and roots & {"n", "mode"}:
        from alteryx2python.tools.sample import sample_rows

        sample = linker.function(sample_rows)
        return [f"return {sample}({frame}, {bound('mode')}, {bound('n')}, {config.get('group_fields', [])!r})"]
    if kind == "TextInput" and roots & {"fields", "rows"}:
        from alteryx2python.tools.textinput import _infer_types, _normalize_row

        infer, normalize = map(linker.function, (_infer_types, _normalize_row))
        return [
            f"fields = {bound('fields')}",
            "if not fields or any(not field for field in fields) or len(set(fields)) != len(fields):",
            '    raise ValueError("TextInput requires nonempty, unique fields")',
            f"rows = [{normalize}(row, fields) for row in {bound('rows')}]",
            f"return {infer}(pd.DataFrame(rows, columns=fields, dtype=object))",
        ]
    if kind == "Unique" and "unique_fields" in roots:
        return lower_unique(compiler, frame, bound("unique_fields"), outputs)
    return None


def lower_unique(compiler, frame, keys, outputs=None):
    from alteryx2python.tools.unique import unique_groups

    group = compiler.linker.function(unique_groups)
    masks = {"Unique": "~duplicate", "Duplicates": "duplicate"}
    return [
        f"ordered, duplicate = {group}({frame}, {keys})",
        "return " + ", ".join(
            f"ordered.loc[{masks[anchor]}].copy()" for anchor in (outputs or ("Unique", "Duplicates"))
        ),
    ]


def _compact_select_field(field: dict[str, Any]) -> str | dict[str, Any]:
    source = field["source"]
    rename = field.get("rename", source)
    dtype = field.get("dtype")
    selected = bool(field.get("selected", True))
    size = field.get("size")
    if not selected:
        return {"source": source, "selected": False}
    if rename == source and not field.get("explicit_rename") and dtype is None and size is None:
        return source
    compact: dict[str, Any] = {"source": source}
    if rename != source:
        compact["rename"] = rename
    if field.get("explicit_rename"):
        compact["explicit_rename"] = True
    if dtype is not None:
        compact["dtype"] = dtype
    if size is not None:
        compact["size"] = size
    return compact


def _select_assignment(fields):
    """Factor repeated declarations without moving the wildcard or any explicit field."""
    items = [_compact_select_field(field) for field in fields]
    if all(isinstance(field, str) for field in items):
        return column_list("select_fields = ", items)

    def options(field):
        if isinstance(field, dict):
            return {key: value for key, value in field.items() if key != "source"}
        return None

    lines = ["select_fields = ["]
    for settings, group in groupby(items, options):
        block = list(group)
        if len(block) < 4:
            lines.extend(f"    {field!r}," for field in block)
        elif settings is None:
            lines.extend(column_list("    *", block, ","))
        else:
            attributes = ", ".join(f"{key!r}: {value!r}" for key, value in settings.items())
            lines.append("    *({'source': column, " + attributes + "}")
            lines.extend(column_list("      for column in ", [item["source"] for item in block], "),"))
    return [*lines, "]"]


def simple_projection(compiler, frame, fields, *, preserve_order):
    """Emit native pandas for a fixed column list with optional renames."""
    from alteryx2python.tools.formula import convert_formula_field
    from alteryx2python.comparison.schema_diff import resolve_field_names
    from alteryx2python.tools.select import SUPPORTED_TYPE_MAP, inherit_projection

    selected = [field for field in fields if field["selected"]]
    if not selected or any(f["source"] == "*Unknown" or f["source"].casefold().startswith("input_#")
                           or (f["dtype"] and f["dtype"] not in SUPPORTED_TYPE_MAP)
                           for f in selected):
        return None
    sources = [f["source"] for f in selected]
    if (len({name.casefold() for name in sources}) != len(sources)
            or len({f["rename"].casefold() for f in selected}) != len(selected)):
        return None
    rename = {f["source"]: f["rename"] for f in selected if f["source"] != f["rename"] or f.get("explicit_rename")}
    resolve = compiler.linker.function(resolve_field_names)
    lines = column_list(f"_sources = {resolve}({frame}.columns, ", sources, ")")
    lines.append("_columns = list(_sources.values())")
    ordered = f"sorted(_columns, key={frame}.columns.get_loc)" if preserve_order and len(sources) > 1 else "_columns"
    lines.append(f"selected = {frame}.loc[:, {ordered}].copy()")
    # Keep adjacent casts in saved order, including their failure order.
    for (dtype, size), group in groupby(selected, lambda field: (field["dtype"], field["size"])):
        if not dtype:
            continue
        names = [field["source"] for field in group]
        cast = compiler.linker.function(convert_formula_field)
        options = f"{dtype!r}, {size!r}, semantics={compiler.semantics!r}"
        if len(names) < 3:
            lines.extend(f"{cast}(selected, _sources[{name!r}], {options})" for name in names)
        elif names == sources:
            lines.append("for _column in _columns:")
            lines.append(f"    {cast}(selected, _column, {options})")
        else:
            lines.extend(column_list("for _column in ", names, ":"))
            lines.append(f"    {cast}(selected, _sources[_column], {options})")
    if rename:
        lines.extend([f"rename = {{_sources[k]: v for k, v in {rename!r}.items()}}",
                      "selected.rename(columns=rename, inplace=True)"])
    inherit = compiler.linker.function(inherit_projection)
    names = ", rename" if rename else ""
    lines.append(f"return {inherit}(selected{names})")
    return lines


def lower_select(compiler, frame, config, fields, *, dynamic=False):
    """Share the runtime schema rules across standalone and package exports."""
    from alteryx2python.tools.select import _expected_output_columns, project_select

    order = config.get("order_changed")
    saved = _expected_output_columns(config.get("expected_output_schema"))
    outputs = [f["rename"] for f in fields if f["source"] != "*Unknown" and f["selected"]]
    # Even when order is unchanged, a partial saved schema can identify obsolete selections.
    if order is False and not dynamic and set(outputs).issubset(saved):
        saved = []
    if not dynamic and (not saved or saved == outputs):
        projection = simple_projection(compiler, frame, fields, preserve_order=order is False)
        if projection:
            return projection

    lines = [] if dynamic else _select_assignment(fields)
    argument = "fields" if dynamic else "select_fields"
    expected = repr(saved)
    if len(expected) > 40:
        lines.extend(column_list("saved_columns = ", saved))
        expected = "saved_columns"
    kernel = compiler.linker.function(project_select)
    lines.append(
        f"return {kernel}({frame}, {argument}, order_changed={order!r}, "
        f"saved_columns={expected}, semantics={compiler.semantics!r})"
    )
    return lines


def lower_tabular(compiler, kind, config, frame):
    if kind == 'DataCleansing':
        from alteryx2python.tools.datacleansing import _clean_series

        clean = compiler.linker.function(_clean_series)
        selected = config.get('selected_fields')
        options = {key: config[key] for key in (
            'replace_string_nulls', 'replace_numeric_nulls', 'remove_tabs_line_breaks_duplicate_whitespace',
            'remove_all_whitespace', 'remove_letters', 'remove_numbers', 'remove_punctuation',
            'remove_leading_trailing_whitespace', 'modify_case', 'case_mode',
        ) if key in config}
        lines = [f'out = {frame}.copy()']
        if config.get('remove_null_rows'):
            lines.append('out = out.dropna(axis="index", how="all")')
        if config.get('remove_null_columns'):
            lines.append('out = out.dropna(axis="columns", how="all")')
        lines += [
            'fields = list(out)' if selected is None else f'fields = [field for field in {selected!r} if field in out]',
            'schema = out.attrs.get("alteryx_schema", [])',
            'field_types = {field["name"]: field.get("type") for field in schema}',
            'clean_options = {',
            *(f'    {key!r}: {value!r},' for key, value in options.items()),
            '}',
            'for field in fields:',
            f'    out[field] = {clean}(out[field], clean_options, classic=True, field_type=field_types.get(field))',
            'if schema:',
            '    out.attrs["alteryx_schema"] = [field for field in schema if field["name"] in out]',
            'return out',
        ]
        return lines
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
        from alteryx2python.tools.select import _normalize_select_fields

        return lower_select(compiler, frame, config, _normalize_select_fields(config))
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
        return lower_unique(compiler, frame, repr(config.get("unique_fields", [])))
    if kind == 'RecordID':
        from alteryx2python.tools.recordid import TYPE_MAP, recordid_frame
        field, start, position = config.get('field_name', 'RecordID'), int(config.get('start_value', 1)), int(config.get('position', 0))
        dtype, groups = config.get('field_type', 'Int32'), config.get('group_fields', [])
        if dtype not in {*TYPE_MAP, "String"} or position not in (0, 1):
            raise UnsupportedLowering('Unsupported RecordID type/position')
        width = int(config.get("field_size", 6)) if dtype == "String" else 6
        if width < 1:
            raise UnsupportedLowering('RecordID string size must be positive')
        assign = compiler.linker.function(recordid_frame)
        return [f'return {assign}({frame}, {field!r}, {start!r}, {dtype!r}, {position!r}, {groups!r}, {width!r}, '
                'strict_integer_range=True)']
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
            from alteryx2python.tools.runningtotal import runningtotal_frame

            total = compiler.linker.function(runningtotal_frame)
            return [f'return {total}({frame}, {groups!r}, {config.get("running_total_fields", [])!r}, '
                    f'{config.get("output_prefix", "RunningTotal_")!r})']
        else:
            from alteryx2python.tools.rank import rank_frame

            fields = config.get('sort_fields', [])
            if not fields:
                raise UnsupportedLowering('Rank requires sort fields')
            by = [field['field'] for field in fields]
            ascending = [field.get('order', 'Ascending').lower() != 'descending' for field in fields]
            rank = compiler.linker.function(rank_frame)
            return [f'return {rank}({frame}, {by!r}, {ascending!r}, {groups!r}, '
                    f'{config.get("ranking_modes", ["Ordinal"])!r}, {config.get("native_output", False)!r})']
    if kind == 'Summarize':
        from alteryx2python.tools.summarize import SUMMARY_ACTIONS, summarize_frame

        fields = config.get('summarize_fields', [])
        sort_groups = config.get('sort_groups', True)
        if not fields:
            raise UnsupportedLowering('Summarize requires fields')
        if config.get('_ordered_count_fallback'):
            name = fields[0].get('rename') or fields[0]['field']
            return [f'return pd.DataFrame({{{name!r}: [len({frame})]}}, dtype=object)']
        for field in fields:
            if field['action'] not in SUMMARY_ACTIONS:
                raise UnsupportedLowering(f'Unsupported Summarize action: {field["action"]}')
        summarize = compiler.linker.function(summarize_frame)
        group_fields = [field for field in fields if field['action'] == 'GroupBy']
        measures = [field for field in fields if field['action'] != 'GroupBy']
        groups = [field['field'] for field in group_fields]
        columns = [field.get('rename') or field['field'] for field in [*group_fields, *measures]]
        ordinary_keys = groups and columns[:len(groups)] == groups and len(set(columns)) == len(columns)
        reserved = {'self', 'func', 'engine', 'engine_kwargs'}
        if (ordinary_keys and measures and reserved.isdisjoint(columns[len(groups):])
                and all(field['action'] in {'Sum', 'Count'} for field in measures)):
            keys = config.get('_shared_group_keys') or repr(groups)
            aggregations = {
                field.get('rename') or field['field']: (
                    groups[0] if field['action'] == 'Count' else field['field'],
                    {'Sum': 'sum', 'Count': 'size'}[field['action']],
                )
                for field in measures
            }
            sums = [field['field'] for field in measures if field['action'] == 'Sum']
            compatible = (
                f'all(str({frame}[key].dtype) in ("str", "string", "int64") for key in group_keys)'
                f' and {frame}[group_keys].notna().all().all()'
            )
            if sums:
                compatible += f' and all(str({frame}[column].dtype) in ("int64", "Int64") for column in {sums!r})'
            return [
                f'group_keys = {keys}',
                f'aggregations = {aggregations!r}',
                f'if {compatible}:',
                f'    grouped = {frame}.groupby(group_keys, sort={sort_groups}, dropna=False)',
                '    summary = grouped.agg(**aggregations).reset_index()',
                '    return pd.DataFrame(summary.to_dict("records"), columns=[*group_keys, *aggregations])',
                f'return {summarize}({frame}, {fields!r}, {sort_groups!r})',
            ]
        return [f'return {summarize}({frame}, {fields!r}, {sort_groups!r})']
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
