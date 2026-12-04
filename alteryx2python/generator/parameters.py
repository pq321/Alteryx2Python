"""Lower supported app actions to explicit Python parameters without interpretation."""
from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass, replace
from pathlib import PurePath, PureWindowsPath
from xml.etree import ElementTree as ET

from alteryx2python.expressions.ast import (
    BinaryExpression, ExpressionNode, FieldReference, FunctionExpression, LiteralExpression,
)
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.tool_parsers.textinput_parser import normalize_cell_text
from alteryx2python.runtime.app_config import (
    FILE_QUESTIONS, _action_destination, _destination, _file_action_tool, _serialize, _wired_questions,
    action_uses_file_exists, missing_question_defaults, prepare_workflow, question_manifest,
)
from alteryx2python.tools.table_files import EXCEL_SUFFIXES


@dataclass(frozen=True)
class ParameterExpression(ExpressionNode):
    name: str


BOOLEAN_QUESTIONS = {'BooleanGroup', 'CheckBoxGroup', 'RadioGroup', 'RadioButtonGroup'}
TEXT_QUESTIONS = {'TextBox', 'QuestionTextBox', 'Date', 'DropDown'} | FILE_QUESTIONS


def _alternate(question, value, *, saved_file=""):
    if question.kind == 'NumericUpDown' or question.kind == 'ControlParam' and isinstance(value, (int, float)):
        minimum = float(question.minimum) if question.minimum else None
        maximum = float(question.maximum) if question.maximum else None
        if value in (None, ""):
            return minimum if minimum is not None else min(0, maximum) if maximum is not None else 0
        step = 1 if maximum is None or value + 1 <= maximum else -1
        alternate = value + step
        if minimum is not None and alternate < minimum:
            raise UnsupportedLowering(f'Question range is fixed: {question.name}')
        return alternate
    if question.kind in BOOLEAN_QUESTIONS:
        return not value
    if question.kind == 'ListBox':
        return [field + ('=False' if state.casefold() == 'true' else '=True')
                for field, _, state in (entry.rpartition('=') for entry in value)]
    if question.choices:
        return next((item for item in question.choices if item != value), value)
    if question.kind == 'Date':
        from datetime import date, timedelta

        if not value:
            return '2000-01-01'
        current = date.fromisoformat(value)
        return (current + timedelta(days=-1 if current == date.max else 1)).isoformat()
    if question.kind in FILE_QUESTIONS:
        raw, delimiter, selector = (value or saved_file or 'input.csv').partition('|||')
        filename = '__parameter_probe__' + PureWindowsPath(raw).suffix
        return (str(PurePath(raw).with_name(filename)) if value else filename) + delimiter + selector
    return '__parameter_probe__'


def _differences(left, right, path=()):
    if isinstance(left, dict) and isinstance(right, dict) and left.keys() == right.keys():
        return [change for key in left for change in _differences(left[key], right[key], (*path,key))]
    if isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
        return [change for index, value in enumerate(left) for change in _differences(value,right[index],(*path,index))]
    return [] if left == right else [(path, left, right)]


def _merge(current, base, changed, name, original_value, alternate_value, *, missing=False):
    if type(base) is not type(changed):
        raise UnsupportedLowering(f'Question changes expression structure: {name}')
    if isinstance(base, LiteralExpression):
        if base.value == changed.value:
            return current
        if (not missing and base.value != original_value) or changed.value != alternate_value:
            raise UnsupportedLowering(f'Question needs a non-literal expression template: {name}')
        return ParameterExpression(name)
    if is_dataclass(base):
        updates = {}
        for field in fields(base):
            a,b,c = getattr(current,field.name),getattr(base,field.name),getattr(changed,field.name)
            if isinstance(b, ExpressionNode):
                updates[field.name] = _merge(a,b,c,name,original_value,alternate_value,missing=missing)
            elif isinstance(b,list):
                if len(b) != len(c):
                    raise UnsupportedLowering(f'Question changes function arity: {name}')
                updates[field.name] = [_merge(x,y,z,name,original_value,alternate_value,missing=missing) for x,y,z in zip(a,b,c)]
            elif b != c:
                raise UnsupportedLowering(f'Question changes an operator or field: {name}')
        return replace(current,**updates)
    raise UnsupportedLowering(f'Unsupported question action: {name}')


def _is_formula_value_template(root, action, questions):
    """Recognize native expression text composed from literals and scalar aliases."""
    if action.findtext("Mode") != "Expression" or not action.findtext("Destination", "").endswith("/@expression"):
        return False
    bindings = dict(_wired_questions(root, action))
    by_name = {question.name: question for question in questions}

    def supported(expr):
        if isinstance(expr, LiteralExpression):
            return isinstance(expr.value, str)
        if isinstance(expr, BinaryExpression) and expr.operator == "+":
            return supported(expr.left) and supported(expr.right)
        if isinstance(expr, FunctionExpression) and expr.name.casefold() == "tostring" and len(expr.args) == 1:
            expr = expr.args[0]
        if not isinstance(expr, FieldReference):
            return False
        question = by_name.get(bindings.get(expr.name))
        return question is not None and question.kind in {"NumericUpDown", "DropDown"}

    return supported(parse_expression(action.findtext("Expression", "")))


def _detour_condition(root, group, questions):
    """Support a checkbox directly setting a Detour direction in two branches."""
    wires = dict(_wired_questions(root, group))
    if group.findtext("Expression", "").strip() != "[#1]" or not any(
        q.name == wires.get("#1") and q.kind in BOOLEAN_QUESTIONS for q in questions
    ):
        return ()
    pair = tuple(group.findall("True/Action") + group.findall("False/Action"))
    if len(pair) != 2 or any(len(group.findall(f"{name}/Action")) != 1 for name in ("True", "False")):
        return ()
    paths = [_action_destination(root, action) for action in pair]
    if paths[0] != paths[1] or not paths[0].endswith("/DetourRight/@value"):
        return ()
    for action, expected in zip(pair, ("True", "False")):
        if (action.findtext("Type") != "UpdateValueFormula" or action.findtext("Mode") != "Expression"
                or action.findtext("Expression", "").strip() not in {f'"{expected}"', f"'{expected}'"}
                or str(action.find("Replace").get("value", "") if action.find("Replace") is not None else "").lower() == "true"):
            return ()
    return pair


def prepare_parameters(workflow, answers, constants=None, *, dynamic_questions=None, bind_for_package=False):
    root = ET.fromstring(workflow.source_xml) if workflow.source_xml else None
    questions = question_manifest(root) if root is not None else []
    actions = root.find("Properties/RuntimeProperties/Actions") if root is not None else None
    answers = dict(answers or {})
    if actions is not None and dynamic_questions is not None:
        for question in questions:
            if (question.kind != "ControlParam" or question.name not in dynamic_questions
                    or question.default not in (None, "") or question.name in answers or question.node_id in answers):
                continue
            for action in actions.iter("Action"):
                if (action.findtext("Type") != "UpdateValue"
                        or question.name not in {action.findtext("Variable"), *(name for _, name in _wired_questions(root, action))}):
                    continue
                path = _action_destination(root, action)
                if not path.endswith(("/@expression", "/Expression")):
                    continue
                targets, attr = _destination(root, path)
                if not targets:
                    continue
                expression = targets[0].get(attr, "") if attr else targets[0].text or ""
                token = action.findtext("ReplaceText", "")
                probe = "__control_value__"
                if token and token in expression:
                    # A representative value must stay inside the original AST
                    # literal when a desk code or other text key is substituted.
                    def contains_probe(value):
                        if isinstance(value, LiteralExpression):
                            return isinstance(value.value, str) and probe in value.value
                        if isinstance(value, list):
                            return any(contains_probe(item) for item in value)
                        return is_dataclass(value) and any(contains_probe(getattr(value, field.name)) for field in fields(value))

                    try:
                        parsed = parse_expression(expression.replace(token, probe))
                    except ValueError:
                        parsed = None
                    probe = probe if contains_probe(parsed) else 0
                else:
                    probe = 0
                if question.name not in answers or probe == 0:
                    answers[question.name] = probe
    missing = missing_question_defaults(questions, answers)
    prepared = prepare_workflow(workflow, answers, native_value_targets=True, static=True)
    from alteryx2python.runtime.variables import bind_workflow_variables
    bound = bind_workflow_variables(prepared, constants, preserve_formula_user_literals=bind_for_package)
    has_formula_value_template = False
    deferred_questions = set()
    saved_files = {}
    if actions is not None and questions:
        from alteryx2python.runtime.executor import workflow_uses_amp

        amp = workflow_uses_amp(workflow.source_xml)
        declared_questions = {
            item.findtext("Name", "").casefold()
            for item in root.findall("Properties/Constants/Constant")
            if item.findtext("Namespace", "").casefold() == "question"
        }
        detour_actions = set()
        deferred = set()
        for item in actions.iter():
            if item in deferred:
                continue
            if item.tag in {"Condition", "Action"} and action_uses_file_exists(item):
                deferred.update(item.iter())
                for action in item.iter():
                    if action.tag not in {"Condition", "Action"}:
                        continue
                    deferred_questions.update(name for _, name in _wired_questions(root, action))
                    deferred_questions.add(action.findtext("Variable"))
                    expression = action.findtext("Expression", "")
                    deferred_questions.update(q.name for q in questions if f"[{q.name}]" in expression)
                continue
            if item.tag == "Condition":
                routed = _detour_condition(root, item, questions) if bind_for_package else ()
                if not routed:
                    raise UnsupportedLowering("Conditional Actions require a structural parameter template")
                detour_actions.update(routed)
            if item.tag != "Action" or item in detour_actions:
                continue
            mode = item.findtext("Type")
            if mode in {"UpdateInput", "UpdateOutput", "UpdateValue", "UpdateValueReplace"}:
                names = {item.findtext("Variable"), *(name for _, name in _wired_questions(root, item))}
                if mode in {"UpdateInput", "UpdateOutput"}:
                    tool = _file_action_tool(root, item, mode)
                    target = root.find(f".//Node[@ToolID='{tool}']/Properties/Configuration/File")
                else:
                    targets, _ = _destination(root, _action_destination(root, item)) if names & missing else ([], None)
                    target = next((element for element in targets if element.tag == "File"), None)
                if target is not None and target.text:
                    for name in names & missing:
                        saved_files.setdefault(name, target.text)
            if mode == "UpdateValueFormula" and _is_formula_value_template(root, item, questions):
                missing_questions = {
                    name for alias, name in _wired_questions(root, item)
                    if alias.startswith("#") and name.casefold() not in declared_questions
                }
                if amp and missing_questions:
                    missing = ", ".join(sorted(missing_questions))
                    raise UnsupportedLowering(f"AMP Action is missing Question constant declarations: {missing}")
                has_formula_value_template = True
                continue
            if mode not in {"UpdateValue", "UpdateValueReplace", "UpdateValueFormula", "UpdateInput", "UpdateOutput", "UpdateSelect", "Dynamic"} or (
                mode == "Dynamic" and "{{INPUT}}" in item.findtext("Expression", "")
                and item.findtext("Expression", "").strip() != "{{INPUT}}"
            ):
                raise UnsupportedLowering("Conditional/formula/raw-XML Actions require a structural parameter template")
    expressions, specs, bindings = {}, [], []
    excel_output_paths = {}
    actual = prepared.metadata.get('answers', {})
    for question in questions:
        if dynamic_questions is not None and question.name not in dynamic_questions:
            continue
        if question.kind not in {'NumericUpDown', 'ControlParam', 'ListBox'} | BOOLEAN_QUESTIONS | TEXT_QUESTIONS:
            raise UnsupportedLowering(f'Runtime question type needs a dedicated parameter template: {question.kind}')
        value = actual[question.name]
        if question.kind == "ControlParam" and isinstance(value, str):
            try:
                number = float(value)
            except ValueError:
                pass
            else:
                if number == number and abs(number) != float("inf"):
                    value = int(number) if number.is_integer() else number
        minimum = float(question.minimum) if question.minimum else None
        maximum = float(question.maximum) if question.maximum else None
        absent = question.name in missing
        alternate = _alternate(question, value, saved_file=saved_files.get(question.name, ""))
        probe_answers = {name: answer for name, answer in actual.items() if name not in missing}
        variant = bind_workflow_variables(
            prepare_workflow(workflow, {**probe_answers, question.name: alternate}, native_value_targets=True, static=True), constants,
            preserve_formula_user_literals=bind_for_package,
        )
        before,after = {n.node_id:n for n in bound.nodes},{n.node_id:n for n in variant.nodes}
        if before.keys() != after.keys() or prepared.edges != variant.edges:
            raise UnsupportedLowering(f'Question changes graph topology: {question.name}')
        changed_count = 0
        reference_targets = set()
        expression_text = False
        for node_id,node in before.items():
            config = node.config.get('normalized', node.config)
            if node.tool_type == 'Formula':
                candidates = [item.get('expression', '') for item in config.get('formula_fields', [])]
            elif node.tool_type in {'Filter', 'MultiRowFormula', 'MultiFieldFormula'}:
                candidates = [config.get('expression', '')]
            elif node.tool_type == 'GenerateRows':
                candidates = [config.get(key, '') for key in ('expression_init', 'expression_cond', 'expression_loop')]
            else:
                candidates = []
            if any(f'[Question.{question.name}]' in text or f'[%Question.{question.name}%]' in text for text in candidates):
                changed_count += 1
                reference_targets.add(node_id)
            for path,base,changed in _differences(node.config.get('normalized',node.config),after[node_id].config.get('normalized',after[node_id].config)):
                if node.tool_type == 'Filter' and path == ('expression',) or node.tool_type == 'Formula' and len(path) == 3 and path[0] == 'formula_fields' and path[2] == 'expression':
                    expression_text |= isinstance(value, str)
                    key = (node_id,path)
                    parsed = parse_expression(base)
                    expressions[key] = _merge(expressions.get(key,parsed), parsed, parse_expression(changed), question.name,value,alternate,missing=absent)
                elif node.tool_type == 'Detour' and path == ('detour_right',) and question.kind in BOOLEAN_QUESTIONS:
                    if base is not value or changed is not alternate:
                        raise UnsupportedLowering('Detour actions must bind the complete DetourRight value')
                    node.metadata['detour_parameter'] = question.name
                    bindings.append({'node_id': node_id, 'path': list(path), 'name': question.name, 'kind': 'detour'})
                elif (node.tool_type == 'Select' and len(path) == 3 and path[0] == 'select_fields'
                      and path[2] == 'selected' and question.kind == 'ListBox' and bind_for_package):
                    node.metadata['select_parameter'] = (question.name, question.choices)
                    binding = {'node_id': node_id, 'path': ['select_fields'], 'name': question.name, 'kind': 'select'}
                    if binding not in bindings:
                        bindings.append(binding)
                elif node.tool_type in {'ToolContainer', 'ControlContainer'} and path == ('disabled',) and question.kind in BOOLEAN_QUESTIONS:
                    if base is not value or changed is not alternate:
                        raise UnsupportedLowering('Container actions must bind the complete Disabled value')
                    bindings.append({'node_id': node_id, 'path': list(path), 'name': question.name, 'kind': 'disabled'})
                elif node.tool_type in {'DbFileInput', 'DbFileOutput'} and path == ('file',):
                    base_path, marker, selector = str(base).partition('|||')
                    changed_path, changed_marker, changed_selector = str(changed).partition('|||')
                    excel_output = (
                        node.tool_type == 'DbFileOutput' and PureWindowsPath(base_path).suffix.lower() in EXCEL_SUFFIXES
                    )
                    workbook_only = (
                        (node.tool_type == 'DbFileInput' or excel_output) and marker == changed_marker == '|||'
                        and selector == changed_selector and (absent or base_path == str(value))
                        and changed_path == str(alternate)
                    )
                    binding = {'node_id': node_id, 'path': list(path), 'name': question.name, 'kind': 'file'}
                    if not workbook_only and ((not absent and str(base) != str(value)) or str(changed) != str(alternate)):
                        if (not bind_for_package or node.tool_type != 'DbFileOutput' or question.kind != 'Date' or not value
                                or str(base).count(str(value)) != 1):
                            raise UnsupportedLowering('File parameters must replace the complete configured path')
                        before_date, after_date = str(base).split(str(value))
                        if before_date + str(alternate) + after_date != changed:
                            raise UnsupportedLowering('Date output Action requires a single date placeholder')
                        binding.update(prefix=before_date, suffix=after_date)
                    bindings.append(binding)
                    if excel_output:
                        # Keep the saved worksheet and range as the writer's defaults.
                        original = root.findtext(f".//Node[@ToolID='{node_id}']/Properties/Configuration/File", "")
                        if saved_selector := original.partition('|||')[2]:
                            excel_output_paths[node_id] = f'{base_path}|||{saved_selector}'
                elif node.tool_type == 'DynamicInput' and path == ('input_configuration', 'file'):
                    if (not absent and base != value) or changed != alternate:
                        raise UnsupportedLowering(f'DynamicInput #{node_id} needs a complete template path binding')
                    bindings.append({'node_id': node_id, 'path': list(path), 'name': question.name, 'kind': 'dynamic_template'})
                elif node.tool_type == 'RunCommand' and path in {('program_name',), ('arguments',), ('working_dir',)}:
                    if question.kind not in TEXT_QUESTIONS or (not absent and base != value) or changed != alternate:
                        raise UnsupportedLowering('Run Command parameters must replace a complete command setting')
                    bindings.append({'node_id': node_id, 'path': list(path), 'name': question.name, 'kind': 'command'})
                elif node.tool_type == 'TextInput' and len(path) == 3 and path[0] == 'rows' and isinstance(path[1], int) and isinstance(path[2], int):
                    if ((not absent and base != normalize_cell_text(_serialize(value)))
                            or changed != normalize_cell_text(_serialize(alternate))):
                        raise UnsupportedLowering(
                            'TextInput parameters must replace a complete cell '
                            f'(question {question.name!r}, node {node_id}, row {path[1] + 1}, column {path[2] + 1})'
                        )
                    bindings.append({'node_id': node_id, 'path': list(path), 'name': question.name, 'kind': 'cell'})
                else:
                    raise UnsupportedLowering(f'Question {question.name} changes unsupported configuration {node.tool_type}/{path}')
                changed_count += 1
        from alteryx2python.workflow_events import workflow_events
        if f'%Question.{question.name}%' in str(workflow_events(workflow.source_xml)):
            changed_count += 1
        if not changed_count and question.name in deferred_questions:
            continue
        if not changed_count and question.kind != "ControlParam" and not (
            has_formula_value_template and any(
                name == question.name
                for item in actions.iter("Action")
                for _, name in _wired_questions(root, item)
            )
        ):
            raise UnsupportedLowering(f'Question has no recognized editable action: {question.name}')
        specs.append({'name':question.name, 'kind':question.kind, 'default':value,'minimum':minimum,'maximum':maximum,
                      'required':question.required or (absent and question.kind in FILE_QUESTIONS), 'choices':list(question.choices), 'source_node_id':question.node_id,
                      'expression_text':expression_text,
                      'target_node_ids':sorted(reference_targets | {node_id for node_id, node in before.items() if node.config != after[node_id].config})})
    seen = set()
    for binding in bindings:
        key = (binding['node_id'], tuple(binding['path']))
        if key in seen:
            raise UnsupportedLowering('Multiple questions overwrite the same configuration cell')
        seen.add(key)
    if bind_for_package:
        prepared = bound
    for node in prepared.nodes:
        if path := excel_output_paths.get(node.node_id):
            node.config.get('normalized', node.config)['file'] = path
    prepared.metadata['parameter_bindings'] = bindings
    for binding in bindings:
        if binding['kind'] == 'disabled':
            node = next(node for node in prepared.nodes if node.node_id == binding['node_id'])
            node.metadata['disabled_parameter'] = binding['name']
    return prepared, expressions, specs


def validation_lines(spec, name):
    """Emit ordinary validation code for one packaged question/action binding."""
    kind = spec['kind']
    lines = []
    if kind == 'NumericUpDown':
        lines += [f'{name} = float({name})', f'if not math.isfinite({name}):', f'    raise ValueError("Invalid numeric input: {name}")', f'{name} = int({name}) if {name}.is_integer() else {name}']
        for key, operator in [('minimum', '<'), ('maximum', '>')]:
            if spec[key] is not None:
                lines += [f'if {name} {operator} {spec[key]!r}:', f'    raise ValueError("Input outside {key}: {name}")']
    elif kind in BOOLEAN_QUESTIONS:
        lines += [f'if not isinstance({name}, bool):', f'    if str({name}).lower() not in ("true", "false", "1", "0", "yes", "no", ""):', f'        raise ValueError("Invalid boolean input: {name}")', f'    {name} = str({name}).lower() in ("true", "1", "yes")']
    elif kind == 'ListBox':
        pass  # The package projection validates the complete field-state answer.
    else:
        lines += [f'{name} = "" if {name} is None else str({name})']
        if kind == 'Date':
            lines += [f'if {name}:', f'    date.fromisoformat({name})']
    if spec['required']:
        lines += [f'if {name} is None or {name} == "":', f'    raise ValueError("Required input: {name}")']
    if spec['choices'] and kind != 'ListBox':
        lines += [f'if {name} not in {spec["choices"]!r}:', f'    raise ValueError("Invalid choice: {name}")']
    if spec.get('expression_text'):
        # XML Actions perform raw replacement, so escaping would change semantics.
        lines += [f'if any(char in {name} for char in {chr(39) + chr(34) + chr(92) + chr(10) + chr(13)!r}):',
                  f'    raise ValueError("Expression text input contains unsupported quoting or escapes: {name}")']
    return lines
