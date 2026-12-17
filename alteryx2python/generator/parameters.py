"""Prepare existing parameter metadata and rich App bindings from original XML."""
from __future__ import annotations

from dataclasses import replace
from pathlib import PurePath, PureWindowsPath

from alteryx2python.file_capabilities import split_table_reference
from alteryx2python.app_bindings import ActionWrite, analyze_app_interface, xml_root
from alteryx2python.generator.action_bindings import (
    BindingExpression, ConfigurationBinding, ParameterExpression as ParameterExpression, binding_data_expression,
    emit_binding_expression, direct_parameter_binding, lower_action_bindings, question_text_binding,
)
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.runtime.app_config import (
    FILE_QUESTIONS, bind_answers, missing_question_defaults, prepare_workflow,
)


BOOLEAN_QUESTIONS = {"BooleanGroup", "CheckBox", "CheckBoxGroup", "RadioGroup", "RadioButton", "RadioButtonGroup"}


def validate_target_options(optimization_level: int, semantics: str) -> None:
    if optimization_level not in {0, 2}:
        raise ValueError("Target optimization level must be 0 or 2")
    if semantics not in {"strict", "modern"}:
        raise ValueError("Target semantics must be 'strict' or 'modern'")


def bind_target_inputs(prepared, bindings):
    """Explicit input paths take precedence over file actions in both exports."""
    from alteryx2python.input_bindings import apply_input_bindings

    apply_input_bindings(prepared, bindings)
    for key in ("parameter_bindings", "action_bindings"):
        prepared.metadata[key] = [
            item for item in prepared.metadata.get(key, [])
            if item["kind"] != "file" or item["node_id"] not in bindings
        ]


def action_bindings_by_node(workflow):
    by_node = {}
    for binding in workflow.metadata.get("action_bindings", ()):
        if binding["kind"] != "expression":
            by_node.setdefault(binding["node_id"], []).append(binding)
    containers = {node_id for node_id, bindings in by_node.items()
                  if any(binding["kind"] == "disabled" for binding in bindings)}
    return by_node, containers


def _alternate(question, value, *, saved_file=""):
    if question.kind == "NumericUpDown" or question.kind == "ControlParam" and isinstance(value, (int, float)):
        minimum = float(question.minimum) if question.minimum else None
        maximum = float(question.maximum) if question.maximum else None
        if value in (None, ""):
            return minimum if minimum is not None else min(0, maximum) if maximum is not None else 0
        step = 1 if maximum is None or value + 1 <= maximum else -1
        alternate = value + step
        if minimum is not None and alternate < minimum:
            raise UnsupportedLowering(f"Question range is fixed: {question.name}")
        return alternate
    if question.kind in BOOLEAN_QUESTIONS:
        return not value
    if question.kind == "ListBox":
        return [
            field + ("=False" if state.casefold() == "true" else "=True")
            for field, _, state in (entry.rpartition("=") for entry in value)
        ]
    if question.choices:
        return next((item for item in question.choices if item != value), value)
    if question.kind == "Date":
        from datetime import date, timedelta

        if not value:
            return "2000-01-01"
        current = date.fromisoformat(value)
        return (current + timedelta(days=-1 if current == date.max else 1)).isoformat()
    if question.kind in FILE_QUESTIONS:
        raw, delimiter, selector = split_table_reference(value or saved_file or "input.csv")
        filename = "__parameter_probe__" + PureWindowsPath(raw).suffix
        return (str(PurePath(raw).with_name(filename)) if value else filename) + delimiter + selector
    return "__parameter_probe__"


def _check_amp_action_constants(workflow, root, actions):
    from alteryx2python.runtime.executor import workflow_uses_amp

    if not actions or not workflow_uses_amp(workflow.source_xml):
        return
    declared = {
        item.findtext("Name", "").casefold()
        for item in root.findall("Properties/Constants/Constant")
        if item.findtext("Namespace", "").casefold() == "question"
    }
    pending = list(actions)
    while pending:
        write = pending.pop()
        if not isinstance(write, ActionWrite):
            pending.extend((*write.true_writes, *write.false_writes))
        elif (write.mode == "UpdateValueFormula" and write.destination
              and write.destination.attribute == "expression" and write.action_mode == "Expression"):
            missing = {name for alias, name in write.aliases if alias.startswith("#") and name.casefold() not in declared}
            if missing:
                raise UnsupportedLowering(f"AMP Action is missing Question constant declarations: {', '.join(sorted(missing))}")


def prepare_parameters(workflow, answers, constants=None, *, dynamic_questions=None, bind_for_package=False):
    """Preserve the (workflow, expression ASTs, parameter specs) return contract."""
    from alteryx2python.generator.wireless_questions import bind_formula_questions
    from alteryx2python.runtime.variables import bind_workflow_variables
    from alteryx2python.tools.unavailable import ToolUnavailableError

    root = xml_root(workflow)
    analysis = analyze_app_interface(root)
    if analysis.blockers:
        raise UnsupportedLowering(analysis.blockers[0])
    if analysis.actions:
        workflow = _restore_saved_scalar_slots(workflow)
    _check_amp_action_constants(workflow, root, analysis.actions)
    questions = {q.name: q for q in analysis.questions}
    dynamic_names = set(questions) if dynamic_questions is None else set(questions) & set(dynamic_questions)
    _, actual = bind_answers(root, answers, native_value_targets=True, static=True, analysis=analysis)
    missing = missing_question_defaults(questions.values(), answers or {})
    try:
        bindings, validators = lower_action_bindings(root, analysis, workflow, actual, dynamic_names)
        prepared = prepare_workflow(workflow, answers, native_value_targets=True, static=True, analysis=analysis)
    except ToolUnavailableError as exc:
        raise UnsupportedLowering(str(exc)) from exc
    except ValueError as exc:
        if str(exc).startswith("Invalid UpdateRawXml"):
            raise UnsupportedLowering(str(exc)) from exc
        raise

    bindings.extend(_file_token_bindings(workflow, analysis, bindings, actual, dynamic_names))
    target_ids = {name: set() for name in questions}
    for node_id in analysis.token_references.keys() | analysis.scoped_references.keys():
        for name in set(analysis.token_references.get(node_id, ())) | set(analysis.scoped_references.get(node_id, {}).values()):
            target_ids[name].add(node_id)
    expressions, direct, specs = {}, [], []
    nodes = {node.node_id: node for node in prepared.nodes}
    expression_text = set()
    python_names = {name: f"parameters[{name!r}]" for name in dynamic_names}
    for binding in bindings:
        for name in binding.expression.parameters - {"__as_of__"}:
            target_ids[name].add(binding.node_id)
        if binding.kind == "expression":
            expressions[binding.node_id, binding.path] = binding_data_expression(binding.expression, questions)
            expression_text.update(binding.expression.parameters)
            continue
        emit_binding_expression(binding.expression, python_names)
        projection = direct_parameter_binding(binding)
        node = nodes[binding.node_id]
        if projection is None:
            if binding.kind in {"disabled", "detour"}:
                node.metadata[f"{binding.kind}_binding"] = binding.to_dict()
            continue
        if binding.kind == "file" and "prefix" in projection:
            # The input adapter accepts a full path or a workbook
            # path with an unchanged saved selector, not a path fragment.
            if not projection["prefix"] and projection["suffix"].startswith("|||"):
                projection.pop("prefix")
                projection.pop("suffix")
            elif node.tool_type == "DbFileInput":
                continue
        if binding.kind == "select":
            if not bind_for_package or node.tool_type != "Select":
                continue
            node.metadata["select_parameter"] = (projection["name"], questions[projection["name"]].choices)
        elif binding.kind in {"disabled", "detour"}:
            node.metadata[f"{binding.kind}_parameter"] = projection["name"]
        direct.append(projection)

    for validation in validators:
        emit_binding_expression(validation, python_names)

    for question in questions.values():
        name, kind = question.name, question.kind
        if name not in dynamic_names:
            continue
        # Deferred file-existence policies still belong to the runner.
        if name in analysis.used_questions and not target_ids[name] and name not in analysis.event_references and not any(
            name in validation.parameters for validation in validators
        ) and any(name in step.question_names for step in analysis.actions if _uses_deferred_file(step)):
            continue
        value = actual[name]
        if kind == "ControlParam" and isinstance(value, str):
            try:
                number = float(value)
            except ValueError:
                pass
            else:
                if number == number and abs(number) != float("inf"):
                    value = int(number) if number.is_integer() else number
        used = name in analysis.used_questions
        specs.append({
            "name": name, "kind": kind, "default": value,
            "minimum": float(question.minimum) if question.minimum else None,
            "maximum": float(question.maximum) if question.maximum else None,
            "required": used and (question.required or (name in missing and kind in FILE_QUESTIONS)),
            "choices": list(question.choices), "source_node_id": question.node_id,
            "description": question.description,
            "expression_text": name in expression_text and isinstance(value, str),
            "target_node_ids": sorted(target_ids[name]),
        })

    bind_formula_questions(prepared, expressions, specs, analysis=analysis)
    if bind_for_package:
        prepared = bind_workflow_variables(prepared, constants, preserve_formula_user_literals=True,
                                           preserve_scoped_questions=True, analysis=analysis)
    elif constants:
        # Keep overrides strict even on the single-file path.
        bind_workflow_variables(prepared, constants, preserve_scoped_questions=True, analysis=analysis)
    prepared.metadata["parameter_bindings"] = direct
    prepared.metadata["action_bindings"] = [binding.to_dict() for binding in bindings]
    prepared.metadata["action_validations"] = [validation.to_dict() for validation in validators]
    prepared.metadata["unused_questions"] = list(analysis.unused_questions)
    return prepared, expressions, specs


def _restore_saved_scalar_slots(workflow):
    """Older Phase 1 IR exposes the raw settings for newer scalar slots."""
    from alteryx2python.parser.tool_parsers.datetime_parser import parse_datetime_config
    from alteryx2python.parser.tool_parsers.filter_parser import parse_filter_config
    from alteryx2python.runtime.executor import workflow_uses_amp

    nodes = []
    for node in workflow.nodes:
        raw = node.config.get("raw")
        config = node.config.get("normalized")
        if raw is not None and config is not None:
            if node.tool_type == "DateTime" and "format_choice" not in config:
                parsed = parse_datetime_config(raw).normalized_config
                fields = ("format_choice", "custom_format")
            elif (node.tool_type == "Filter" and config.get("mode", "").strip() == "Simple"
                  and "simple_operand_path" not in config):
                amp = workflow_uses_amp(workflow.source_xml)
                parsed = parse_filter_config(raw, amp=amp).normalized_config
                fields = ("simple_operand_path", "simple_field", "simple_operator")
            else:
                parsed, fields = {}, ()
            restored = {key: parsed[key] for key in fields if key in parsed}
            if restored:
                node = replace(node, config={**node.config, "normalized": {**config, **restored}})
        nodes.append(node)
    return replace(workflow, nodes=nodes)


def _file_token_bindings(workflow, analysis, action_bindings, answers, dynamic_names):
    original_slots = {
        "DbFileInput": (("file",), "File", "file"),
        "DbFileOutput": (("file",), "File", "file"),
        "DynamicInput": (("input_configuration", "file"), "InputConfiguration/Configuration/File", "dynamic_template"),
        "Directory": (("directory",), "Directory", "option"),
    }
    written = {(binding.node_id, binding.path) for binding in action_bindings}
    for node in workflow.nodes:
        used = analysis.token_references.get(node.node_id, ())
        if not used or node.tool_type not in original_slots:
            continue
        path, raw_path, kind = original_slots[node.tool_type]
        if (node.node_id, path) in written:
            continue
        value = node.normalized_config
        for key in path:
            value = value.get(key, "") if isinstance(value, dict) else ""
        if not isinstance(value, str):
            continue
        variables = {name: BindingExpression("parameter", value=name) if name in dynamic_names
                     else BindingExpression("literal", value=answers[name]) for name in used}
        expression = question_text_binding(value, variables)
        if expression.parameters:
            yield ConfigurationBinding(node.node_id, path, kind, expression, f"{node.node_id}/{raw_path}")


def _uses_deferred_file(step):
    from alteryx2python.runtime.app_config import action_uses_file_exists

    return action_uses_file_exists(step)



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
