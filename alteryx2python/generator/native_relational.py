"""Resolve keys, selections and stream ordering before emitting relational code."""
from pprint import pformat

from alteryx2python.generator.native_fields import coerce
from alteryx2python.generator.source_linker import UnsupportedLowering


def project_join_columns(joined, names, *, saved_order):
    """Use only present columns, preserving duplicate aliases and field declarations."""
    sources = [name for name in (names if saved_order else joined) if name in names and name in joined]
    output = joined[sources].copy()
    output.columns = [names[source] for source in sources]
    schema = {field["name"]: field for field in joined.attrs.get("alteryx_schema", [])}
    if schema:
        output.attrs["alteryx_schema"] = [
            {**schema[source], "name": names[source]} for source in sources if source in schema
        ]
    return output.reset_index(drop=True)


def _fixed_join_projection(fields, explicit):
    """A right-side implicit rename can depend on collisions with future left columns."""
    names = {}
    for field in fields:
        source = field["source"]
        if source == "*Unknown" or source in names:
            return None
        if not field.get("selected", True):
            names[source] = None
        elif (field.get("dtype") or not field.get("rename")
              or (explicit is not None and source.startswith("Right_") and source not in explicit)):
            return None
        else:
            names[source] = field["rename"]
    return {key: value for key, value in names.items() if value is not None}


def resolve_join_output_names(left_columns, right_columns, fields, explicit_renames):
    selections = {entry["source"]: entry for entry in fields}
    keep_unknown = selections.get("*Unknown", {}).get("selected", False)
    left_names = set()
    for name in left_columns:
        source = f"Left_{name}"
        field = selections.get(source)
        if field is None and keep_unknown:
            left_names.add(name.casefold())
        elif field is not None and field.get("selected", True):
            left_names.add(field.get("rename", name).casefold())

    result = []
    unknown_right = []
    for name in right_columns:
        source = f"Right_{name}"
        if source not in explicit_renames:
            rename = source if name.casefold() in left_names else name
            if source in selections:
                selections[source] = {**selections[source], "rename": rename}
            elif keep_unknown:
                unknown_right.append({"source": source, "rename": rename, "selected": True})
    for source, field in selections.items():
        result.append(field)
        if source == "*Unknown":
            result.extend(unknown_right)
    return result


def lower_union_by_name(compiler, config):
    from alteryx2python.tools.union import _byname_output_columns, byname_union_options, check_byname_fields

    try:
        output_mode, error_mode = byname_union_options(config)
    except ValueError as error:
        raise UnsupportedLowering(str(error)) from error
    lines = []
    if error_mode != 'ignore':
        check_fields = compiler.linker.function(check_byname_fields)
        lines.append(f'{check_fields}(frames, {error_mode!r})')
    if output_mode == 'subset':
        select_columns = compiler.linker.function(_byname_output_columns)
        lines.append(f'columns = {select_columns}(frames, {output_mode!r})')
    else:
        lines.append('columns = list(dict.fromkeys(column for frame in frames for column in frame.columns))')
    return lines


def lower_appendfields_limit(config, source, imports):
    from alteryx2python.tools.appendfields import CARTESIAN_LIMIT_MESSAGE, CARTESIAN_SOURCE_LIMIT, cartesian_mode

    try:
        mode = cartesian_mode(config)
    except ValueError as error:
        raise UnsupportedLowering(str(error)) from error
    if mode == 'allow':
        return []
    if mode == 'warn':
        imports.add('import warnings')
        emit = f'warnings.warn({CARTESIAN_LIMIT_MESSAGE!r}, RuntimeWarning, stacklevel=2)'
    elif config.get('_cancel_on_error', True):
        emit = f'raise ValueError({CARTESIAN_LIMIT_MESSAGE!r})'
    else:
        emit = f'workflow_errors.append(ValueError({CARTESIAN_LIMIT_MESSAGE!r}))'
    return [f'if len({source}) > {CARTESIAN_SOURCE_LIMIT}:', f'    {emit}']


def lower_relational(compiler, kind, config, arguments, *, join_anchors=None, explicit_renames=None, join_selection=None):
    if kind == 'FindReplace':
        from alteryx2python.tools.findreplace import findreplace_frames, findreplace_modes

        try:
            find_mode, replace_mode = findreplace_modes(config)
        except ValueError as error:
            raise UnsupportedLowering(str(error)) from error
        if not {"Targets", "Source"} <= arguments.keys():
            raise UnsupportedLowering("FindReplace requires both connected inputs")
        options = (
            config.get("field_find", ""), config.get("field_search", ""), find_mode, replace_mode,
            config.get("replace_found_field", ""), config.get("append_fields", []),
            config.get("no_case", False), config.get("match_whole_word", False),
            config.get("replace_multiple_found", True),
        )
        apply = compiler.linker.function(findreplace_frames)
        return [f"return {apply}({arguments['Targets']}, {arguments['Source']}, *{options!r})"]
    if kind == 'JoinMultiple':
        from alteryx2python.tools.joinmultiple import (
            _apply_select, _connection_name, _join_by_fields, _join_by_position, _join_fields, _ordered_inputs,
        )
        from alteryx2python.tools.union import _expected_output_columns

        if len(arguments) < 2:
            raise UnsupportedLowering('JoinMultiple needs at least two inputs')
        names = config.get('input_connection_names', {})
        streams = [(names.get(anchor, _connection_name(index)), frame)
                   for index, (anchor, frame) in enumerate(_ordered_inputs(arguments), start=1)]
        lines = ['streams = [' + ', '.join(f'({name!r}, {frame})' for name, frame in streams) + ']']
        if config.get('join_by_record_position'):
            join = compiler.linker.function(_join_by_position)
            lines.append(f'joined = {join}(streams, {config.get("output_join_only", False)!r})')
        else:
            keys = {name: _join_fields(config, name) for name, _ in streams}
            join = compiler.linker.function(_join_by_fields)
            grouping = ', sorted_grouping=True' if config.get("sorted_grouping") else ''
            mode = config.get("cartesian_mode", "Error")
            lines.append(f'joined = {join}(streams, {keys!r}, {config.get("output_join_only", True)!r}{grouping}, '
                         f'cartesian_mode={mode!r})')
        select = compiler.linker.function(_apply_select)
        saved_columns = _expected_output_columns(config.get('expected_output_schema'))
        return lines + [f'return {select}(joined, {config.get("select_fields", [])!r}, '
                        f'{saved_columns!r}, '
                        f'order_changed={config.get("order_changed", False)!r}, '
                        f'semantics={compiler.semantics!r}).reset_index(drop=True)']
    if kind == 'Union':
        from alteryx2python.tools.union import (
            _align_manual, _ordered_input_anchors, _expected_output_columns, connection_order, rename_union_fields, stack_union_rows,
        )
        ordered = _ordered_input_anchors(arguments, config)
        if not ordered:
            raise UnsupportedLowering('Union needs input data')
        anchors = connection_order(arguments)
        frames = '[' + ', '.join(arguments[name] for name in anchors) + ']'
        lines = [f'frames = {frames}']
        mode = str(config.get('mode', 'ByName')).lower()
        if mode == 'byname':
            lines += lower_union_by_name(compiler, config)
        elif mode == 'bypos':
            expected = _expected_output_columns(config.get('expected_output_schema'))
            rename = compiler.linker.function(rename_union_fields)
            lines += [f'columns = {expected!r}' if expected else 'columns = list(frames[0].columns)',
                      f'frames = [{rename}(frame, columns[:len(frame.columns)]) for frame in frames]']
        elif mode in {"manual", "manualdelayed"}:
            manual = compiler.linker.function(_align_manual)
            options = {key: config.get(key, {}) for key in ("manual_inputs", "input_connection_names")}
            lines.append(f"columns, frames = {manual}({ordered!r}, dict(zip({anchors!r}, frames)), {options!r})")
        else:
            raise UnsupportedLowering(f'Unsupported Union mode: {mode}')
        if mode in {"byname", "bypos"} and ordered != anchors:
            indices = {name: index for index, name in enumerate(anchors)}
            lines.append(f"frames = [frames[i] for i in {[indices[name] for name in ordered]!r}]")
        stack = compiler.linker.function(stack_union_rows)
        return lines + [f'return {stack}(frames, columns)']
    if kind == 'Join':
        from alteryx2python.tools.join import join_frames, join_keys, join_records
        left, right = arguments['Left'], arguments['Right']
        by_position = config.get('join_by_record_pos', False)
        amp = bool(compiler.amp_engine)
        left_keys = [] if by_position else join_keys(config, 'Left')
        right_keys = [] if by_position else join_keys(config, 'Right')
        if not by_position and (not left_keys or len(left_keys) != len(right_keys)):
            raise UnsupportedLowering('Join requires equally many Left and Right fields')
        fields = config.get("select_fields", [])
        result = {"Join": "joined_out", "Left": "left_out", "Right": "right_out"}
        returns = 'return ' + ', '.join(result[anchor] for anchor in (join_anchors or result))
        if join_selection is None and (names := _fixed_join_projection(fields, explicit_renames)) is not None:
            join = compiler.linker.function(join_records)
            lines = [f'joined_out, left_out, right_out = {join}({left}, {right}, {left_keys!r}, {right_keys!r}, {by_position!r}, amp={amp!r})']
            if fields:
                project = compiler.linker.function(project_join_columns)
                lines += [f'columns = {pformat(names, width=82, sort_dicts=False)}',
                          f'joined_out = {project}(joined_out, columns, saved_order={config.get("order_changed", True)!r})']
            else:
                lines.append('joined_out = joined_out.reset_index(drop=True)')
            return [*lines, returns]
        compact_fields = [
            {k: v for k, v in field.items() if k != "input"}
            for field in fields
        ]
        lines = []
        if join_selection is not None:
            fields_expr = join_selection
        elif len(compact_fields) > 1:
            lines.append("join_fields = [")
            lines.extend(f"    {field!r}," for field in compact_fields)
            lines.append("]")
            fields_expr = "join_fields"
        else:
            fields_expr = repr(compact_fields)
        if join_selection is not None and config.get("output_connection"):
            resolve = compiler.linker.function(resolve_join_output_names)
            lines.extend([
                f"selections = {fields_expr}",
                "if selections:",
                "    explicit = [field['source'] for field in selections "
                "if field.get('rename') != field['source'].split('_', 1)[-1]]",
                f"    selections = {resolve}({left}.columns, {right}.columns, selections, explicit)",
            ])
        elif join_selection is None and fields and explicit_renames is not None:
            resolve = compiler.linker.function(resolve_join_output_names)
            lines.append(f'selections = {resolve}({left}.columns, {right}.columns, {fields_expr}, {explicit_renames!r})')
        else:
            lines.append(f'selections = {fields_expr}')
        function = compiler.linker.function(join_frames)
        lines.append(f'joined_out, left_out, right_out = {function}({left}, {right}, {left_keys!r}, {right_keys!r}, '
                     f'selections, {config.get("order_changed", True)!r}, {by_position!r}, amp={amp!r})')
        return lines + [returns]
    if kind == 'AppendFields':
        from alteryx2python.tools.appendfields import append_rows

        targets, source = arguments['Targets'], arguments['Source']
        lines = lower_appendfields_limit(config, source, compiler.linker.imports)
        fields = config.get('select_fields', [])
        selection = [{key: field[key] for key in ('source', 'selected', 'rename') if key in field} for field in fields]
        append = compiler.linker.function(append_rows)
        lines.append(f'output, names = {append}({targets}, {source}, {selection!r}, {bool(config.get("order_changed"))!r})')
        for field in fields:
            reference, dtype = field['source'], field.get('dtype')
            if dtype and field.get('selected', True) and reference != '*Unknown':
                conversion = coerce(compiler, 'output[name]', dtype, field.get('size'))
                lines += [f'if {reference!r} in names:', f'    name = names[{reference!r}]',
                          f'    output[name] = {conversion}']
        return lines + ['return output']
    return None
