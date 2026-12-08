"""Bind native RuntimeProperties questions/actions before data graph execution."""

from __future__ import annotations

import json
import math
from copy import deepcopy
from datetime import date
from pathlib import Path
from xml.etree import ElementTree as ET

from alteryx2python.app_bindings import (
    LAYOUT, MANUAL_CHOICE_SEPARATOR, ActionWrite, ConditionalWrites, Question, _field_list, _value, analyze_app_interface,
    parse_action_field_list, parse_destination, question_connections, question_manifest,
    resolve_action_destination, select_field_states, xml_root as _root,
)
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.expressions.evaluator import evaluate_expression
from alteryx2python.expressions.lexer import tokenize
from alteryx2python.expressions.numeric import formula_truth
from alteryx2python.tools.unavailable import ToolUnavailableError

FILE_QUESTIONS = {"FileBrowse", "QuestionFileBrowse", "FolderBrowse"}
VALUE_ACTION_TYPES = {"UpdateValue", "UpdateValueReplace", "UpdateValueFormula", "UpdateRawXml"}
SUPPORTED_ACTION_TYPES = VALUE_ACTION_TYPES | {
    "Dynamic", "Error", "UpdateInput", "UpdateOutput", "UpdateSelect", "UpdateFieldList",
    "EditExpression", "UpdateMap", "DeleteTool",
}
INTERFACE = {
    "Action",
    "Condition",
    "Error",
    "ControlParam",
    "CheckBoxGroup",
    "Date",
    "DropDown",
    "FolderBrowse",
    "ListBox",
    "Map",
    "NumericUpDown",
    "QuestionFileBrowse",
    "QuestionTextBox",
    "RadioButtonGroup",
    "Tree",
    "Label",
    "LabelGroup",
    "Link",
    "QuestionTab",
    "Tab",
    "GroupBox",
    "CheckBox",
    "RadioButton",
}


def list_questions(source):
    return question_manifest(_root(source))


def _typed(question, value):
    kind = question.kind
    if question.required and (value is None or value == "" or value == []):
        raise ValueError(f"required question has no answer: {question.name}")
    if kind == "NumericUpDown":
        try:
            number = float(value)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"numeric answer required: {question.name}") from exc
        if not math.isfinite(number):
            raise ValueError("Numeric question answer must be finite")
        if (
            question.minimum
            and number < float(question.minimum)
            or question.maximum
            and number > float(question.maximum)
        ):
            raise ValueError(f"answer outside numeric bounds: {question.name}")
        value = int(number) if number.is_integer() else number
    elif kind in {"BooleanGroup", "CheckBox", "CheckBoxGroup", "RadioButton", "RadioGroup", "RadioButtonGroup"}:
        if isinstance(value, bool):
            pass
        elif str(value).lower() in {"true", "1", "yes"}:
            value = True
        elif str(value).lower() in {"false", "0", "no", ""}:
            value = False
        else:
            raise ValueError(f"boolean answer required: {question.name}")
    elif kind == "ListBox":
        if not isinstance(value, list):
            import csv

            value = str(value) if value else ""
            if value and question.list_format:
                start, separator, end = question.list_format
                if separator and value.startswith(start) and value.endswith(end):
                    value = value.removeprefix(start).removesuffix(end).split(separator)
            if isinstance(value, str):
                value = next(csv.reader([value])) if value else []
    elif kind == "Date" and value:
        date.fromisoformat(str(value))
    elif kind in {"Map", "Tree"} and value:
        raise ToolUnavailableError(
            f"{kind} geometry/tree selection needs a specific value adapter"
        )
    if question.choices and not (question.kind == "DropDown" and value in (None, "")):
        selected = value if isinstance(value, list) else [value]
        if any(str(item) not in question.choices for item in selected):
            raise ValueError(f"invalid choice for {question.name}: {value}")
    return value


def _serialize(value):
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, list):
        import csv, io

        stream = io.StringIO()
        csv.writer(stream, lineterminator="").writerow(value)
        return stream.getvalue()
    return "" if value is None else str(value)


def serialize_question_answer(question: Question, value):
    if question.list_format is not None and isinstance(value, list):
        start, separator, end = question.list_format
        return start + separator.join(map(str, value)) + end if value else ""
    return _serialize(value)


def _select_action_answers(root, questions, answers, *, native_value_targets):
    """Validate the state pairs sent by a ListBox wired to UpdateSelect."""
    bound = {}
    by_name = {question.name: question for question in questions}
    for action in root.findall("./Properties/RuntimeProperties/Actions//Action"):
        if _value(action, "Type") != "UpdateSelect":
            continue
        aliases = _wired_questions(root, action)
        name = _value(action, "Variable") or (aliases[0][1] if len(aliases) == 1 else "")
        name = dict(aliases).get(name, name)
        question = by_name.get(name)
        native_select = _value(action, "SelectTool") and question is not None and question.kind == "ListBox"
        if not native_value_targets and not native_select:
            continue
        if question is None or question.kind != "ListBox" or question.list_format is not None:
            raise ToolUnavailableError("UpdateSelect requires a multi-select ListBox that sends field state pairs")
        value = answers.get(name, answers.get(question.node_id, question.default))
        entries = _field_list(value)
        select_field_states(entries, question.choices)
        bound[name] = entries
    return bound


def missing_question_defaults(questions, answers):
    return {
        q.name for q in questions
        if q.name not in answers and q.node_id not in answers and not str(q.default or "").strip()
    }


def bind_answers(root, answers=None, *, native_value_targets=False, static=False, analysis=None):
    answers = answers or {}
    analysis = analysis or analyze_app_interface(root)
    questions = analysis.questions
    names = {q.name for q in questions} | {q.node_id for q in questions if q.node_id}
    unknown = set(answers) - names
    if unknown:
        raise ValueError(f"Unknown question answers: {sorted(unknown)}")
    select_answers = _select_action_answers(root, questions, answers, native_value_targets=native_value_targets)
    missing = missing_question_defaults(questions, answers) if static else set()
    values = {}
    for q in questions:
        if q.name in select_answers:
            values[q.name] = select_answers[q.name]
            continue
        provided = q.name in answers or q.node_id in answers
        value = answers.get(q.name, answers.get(q.node_id, q.default))
        if not provided and q.name in analysis.unused_questions:
            # Do not require UI-only defaults that never reach a consumer.
            try:
                values[q.name] = _typed(q, value)
            except (ValueError, ToolUnavailableError):
                if q.kind == "NumericUpDown":
                    bounds = q.minimum or q.maximum
                    values[q.name] = float(bounds) if bounds else 0
                else:
                    values[q.name] = value
        elif q.name in missing and (q.required or q.kind in FILE_QUESTIONS | {"NumericUpDown"}):
            values[q.name] = ""
        else:
            values[q.name] = _typed(q, value)
    return deepcopy(root), values


def _expression(expression, values):
    try:
        return evaluate_expression(parse_expression(expression), values)
    except (NotImplementedError, SyntaxError) as exc:
        raise ToolUnavailableError(
            f"Action expression is not supported: {expression}"
        ) from exc


def action_uses_file_exists(action):
    expression = action.expression if isinstance(action, (ActionWrite, ConditionalWrites)) else _value(action, "Expression")
    if "fileexists" not in expression.casefold():
        return False
    tokens = tokenize(expression.replace("{{INPUT}}", "[__action_input__]"))
    return any(token.casefold() == "fileexists" and following == "(" for token, following in zip(tokens, tokens[1:]))


def action_uses_clock(action):
    expression = action.expression
    clock = {"datetimenow", "datetimetoday", "datetimestart"}
    if not any(name in expression.casefold() for name in clock):
        return False
    tokens = tokenize(expression.replace("{{INPUT}}", "[__action_input__]"))
    return any(token.casefold() in clock and following == "(" for token, following in zip(tokens, tokens[1:]))


def _destination(root, path):
    destination = parse_destination(path)
    return destination.targets(root), destination.attribute


def _action_destination(root, action):
    return resolve_action_destination(root, action).path


def _wired_questions(root, action):
    return list(question_connections(root, _value(action, "ToolId")))


def _wired_question(root, action):
    linked = _wired_questions(root, action)
    return linked[0][1] if len(linked) == 1 else ""


class _BooleanActionAnswer(str):
    """A numbered interface value supports both text substitution and conditions."""

    def __bool__(self):
        return self == "True"


def _action_values(root, action, values, *, wiring=None, questions=None):
    """Expose native Action aliases using their serialized Question answers."""
    action_values = dict(values)
    for question in (question_manifest(root) if questions is None else questions):
        value = action_values.get(question.name)
        if question.kind == "ListBox" and isinstance(value, list):
            action_values[question.name] = serialize_question_answer(question, value)
    aliases = {}
    for alias, name in (_wired_questions(root, action) if wiring is None else wiring):
        if not alias or name not in values:
            continue
        if alias in aliases:
            raise ValueError(f"Duplicate Action question connection: {alias}")
        value = action_values[name]
        if alias.startswith("#"):
            value = _BooleanActionAnswer(_serialize(value)) if isinstance(value, bool) else _serialize(value)
        aliases[alias] = value
    namespaced = {"Question." + name: value for name, value in action_values.items()}
    return {**namespaced, **action_values, **aliases}


def _action_answer(root, action, values, *, wiring=None):
    wiring = _wired_questions(root, action) if wiring is None else wiring
    variable = _value(action, "Variable") or (wiring[0][1] if len(wiring) == 1 else "")
    if variable in values:
        return values[variable]
    matches = [name for alias, name in wiring if alias == variable and name in values]
    if len(matches) == 1:
        return values[matches[0]]
    raise ToolUnavailableError(f"Action variable has no bound question: {variable!r}")


def _file_action_tool(root, action, mode):
    return resolve_action_destination(root, action).target_id


def _apply_update_select(root, write, answer, *, native_value_targets):
    action = write.source
    select_tool = _value(action, "SelectTool")
    targets, attribute = write.destination.targets(root), write.destination.attribute
    if attribute or len(targets) != 1 or targets[0].tag != "SelectFields":
        raise ToolUnavailableError("UpdateSelect requires a SelectFields destination")
    fields = targets[0]
    states = {}
    for entry in _field_list(answer):
        name, separator, state = entry.rpartition("=")
        if (select_tool or native_value_targets) and separator and state.casefold() in {"true", "false"}:
            states[name] = state.casefold() == "true"
        else:
            states[entry] = True
    for field in fields.findall("SelectField"):
        name = field.get("field", "")
        if not name.startswith("*"):
            field.set("selected", _serialize(states.pop(name, False)))
    if select_tool or native_value_targets:
        for name, selected in states.items():
            if name and not name.startswith("*"):
                ET.SubElement(fields, "SelectField", field=name, selected=_serialize(selected))


def _apply_dynamic_action(root, write, values, action_values):
    action_id = write.action_id
    path = write.destination.path
    targets = write.destination.targets(root)
    if len(targets) != 1:
        raise ToolUnavailableError(f"Dynamic Action #{action_id} must target one configuration value: {path}")
    target, = targets
    attribute = write.destination.attribute
    if len(target) and not attribute:
        raise ToolUnavailableError(f"Dynamic Action #{action_id} requires a scalar destination: {path}")
    previous = target.get(attribute, "") if attribute else target.text or ""
    action_values = {**action_values, "Destination": previous}

    expression = write.expression.strip()
    if "{{INPUT}}" in expression:
        name = write.aliases[0][1] if len(write.aliases) == 1 else ""
        if name not in values:
            raise ToolUnavailableError(f"Dynamic Action #{action_id} requires one bound Question connection")
        incoming = values[name]
        value = incoming if expression == "{{INPUT}}" else _expression(
            expression.replace("{{INPUT}}", "[__action_input__]"), {**action_values, "__action_input__": incoming}
        )
    else:
        value = _expression(expression, action_values)
    replacement = _serialize(value)
    if write.operation == "replace_substring":
        token = write.replace_text
        if not token:
            raise ValueError("Action replacement token is empty")
        replacement = previous.replace(token, replacement)
    if target.tag in {"Disabled", "DetourRight"} and attribute == "value":
        if replacement.lower() not in {"true", "false", "1", "0"}:
            raise ValueError(f"Dynamic Action #{action_id} requires a boolean result")
        replacement = _serialize(replacement.lower() in {"true", "1"})
    if write.destination.element_path == ("SortInfo", "Field") and attribute == "order" and replacement not in {"Ascending", "Descending"}:
        raise ValueError(f"Dynamic Action #{action_id} requires Ascending or Descending")
    if attribute:
        target.set(attribute, replacement)
    else:
        target.text = replacement


def apply_actions(root, values, *, native_value_targets=False, static=False, missing=(), analysis=None):
    out = deepcopy(root)
    analysis = analysis or analyze_app_interface(root)
    conflict = next((message for message in analysis.blockers if message.startswith(("Wireless Question", "Unsupported Action group"))), None)
    if conflict:
        raise ToolUnavailableError(conflict)

    from alteryx2python.file_capabilities import split_table_reference, table_format

    bool_targets = []
    saved_file_values = {target: target.text or "" for target in out.iter("File")}

    def apply(write):
        action, mode = write.source, write.mode
        if static and (action_uses_file_exists(write) or action_uses_clock(write)
                       or write.question_names.intersection(missing)):
            return
        if write.blocker and mode != "DeleteTool":
            if write.destination_error:
                raise ValueError(write.blocker)
            raise ToolUnavailableError(write.blocker)
        action_values = _action_values(root, action, values, wiring=write.aliases, questions=analysis.questions)
        if mode == "Dynamic":
            _apply_dynamic_action(out, write, values, action_values)
            return
        if mode == "Error":
            if formula_truth(_expression(write.expression, action_values)):
                raise ValueError(write.message)
            return
        if mode in {"UpdateInput", "UpdateOutput"}:
            target, = write.destination.targets(out)
            replacement = _serialize(_action_answer(root, action, values, wiring=write.aliases))
            if write.operation == "replace_substring":
                token = write.replace_text
                if not token:
                    raise ValueError("Action replacement token is empty")
                replacement = (target.text or "").replace(token, replacement)
            if not replacement and write.required:
                raise ValueError("File Action requires a path")
            old_extension = Path(split_table_reference(target.text, target.get("FileFormat"))[0]).suffix.lower()
            new_extension = Path(split_table_reference(replacement, target.get("FileFormat"))[0]).suffix.lower()
            if old_extension != new_extension:
                raise ToolUnavailableError(
                    "File Action format changes require explicit format configuration"
                )
            target.text = replacement
            return
        if mode == "UpdateSelect":
            _apply_update_select(out, write, _action_answer(root, action, values, wiring=write.aliases),
                                 native_value_targets=native_value_targets)
            return
        if mode == "UpdateFieldList":
            # Replace the target field-list configuration wholesale.
            variable = write.variable
            if variable not in values:
                raise ToolUnavailableError(
                    f"Action variable has no bound question: {variable!r}"
                )
            entries = _field_list(values[variable])
            targets, attribute = write.destination.targets(out), write.destination.attribute
            if attribute or any(not target.tag.endswith('Fields') for target in targets):
                raise ToolUnavailableError('UpdateFieldList requires an explicit Fields destination')
            for target in targets:
                target[:] = []
                for entry in entries:
                    ET.SubElement(target, 'Field', field=entry, selected='True')
            return
        if mode == "EditExpression":
            # Set the target expression text to the evaluated string.
            value = _expression(write.expression, action_values)
            targets, attribute = write.destination.targets(out), write.destination.attribute
            for target in targets:
                if attribute:
                    target.set(attribute, _serialize(value))
                else:
                    target.text = _serialize(value)
            return
        if mode == "UpdateMap":
            # Map answers are spatial Extent serializations; record the value
            # into the target map configuration element.
            variable = write.variable
            if variable not in values:
                raise ToolUnavailableError(
                    f"Action variable has no bound question: {variable!r}"
                )
            targets, attribute = write.destination.targets(out), write.destination.attribute
            replacement = _serialize(values[variable])
            for target in targets:
                if attribute:
                    target.set(attribute, replacement)
                else:
                    target.text = replacement
            return
        if mode == "DeleteTool":
            variable = write.variable
            delete = str(_serialize(values.get(variable, "False"))).lower() in {"true", "1"}
            if not delete:
                return
            tool = _value(action, "Destination").split("/", 1)[0]
            for parent in out.iter():
                for child in list(parent):
                    if child.tag == "Node" and child.get("ToolID") == tool:
                        parent.remove(child)
            connections = out.find("./Connections")
            if connections is not None:
                for connection in list(connections):
                    origin, destination = connection.find("Origin"), connection.find("Destination")
                    if (origin is not None and origin.get("ToolID") == tool) or (
                        destination is not None and destination.get("ToolID") == tool
                    ):
                        connections.remove(connection)
            return
        if mode == "DynamicAction":
            # Data-driven runtime actions cannot be evaluated statically; the
            # engine resolves them per record batch. Record explicitly.
            raise ToolUnavailableError(
                "DynamicAction is data-driven and has no static Python mapping"
            )
        if mode not in VALUE_ACTION_TYPES:
            raise ToolUnavailableError(f"unsupported Action mode: {mode}")
        targets, attribute = write.destination.targets(out), write.destination.attribute
        if native_value_targets and mode in {"UpdateValue", "UpdateValueReplace", "UpdateValueFormula"}:
            targets = targets[:1]
        for target in targets:
            old = target.get(attribute, "") if attribute else target.text or ""
            if write.destination.write_to == "subtree":
                old += "".join(ET.tostring(child, encoding="unicode") for child in target)
            if mode in {"UpdateValueFormula", "UpdateRawXml"}:
                value = _expression(write.expression, {**action_values, "Destination": old})
            else:
                value = _action_answer(root, action, action_values, wiring=write.aliases)
            replacement = _serialize(value)
            if mode == "UpdateRawXml":
                if target.tag == "Data":
                    from alteryx2python.app_bindings import parse_text_action_rows

                    rows = parse_text_action_rows(replacement)
                    target[:] = []
                    target.text = None
                    for cells in rows:
                        record = ET.SubElement(target, "r")
                        for cell in cells:
                            ET.SubElement(record, "c").text = cell
                    continue
                records = parse_action_field_list(target.tag, replacement)
                if target.tag == "FormulaFields" and (
                    [row["field"] for row in records] != [child.get("field") for child in target]
                ):
                    raise ToolUnavailableError("UpdateRawXml may not change Formula output fields")
                content = ET.fromstring("<content>" + replacement + "</content>")
                target[:] = list(content)
                target.text = content.text
            else:
                if write.operation == "replace_substring":
                    token = write.replace_text
                    if not token:
                        raise ValueError("Action replacement token is empty")
                    replacement = old.replace(token, _serialize(value))
                if target.tag in {"Disabled", "DetourRight"} and attribute == "value":
                    bool_targets.append(target)
                if attribute:
                    target.set(attribute, replacement)
                else:
                    target.text = replacement

    def walk(writes):
        for write in writes:
            if isinstance(write, ActionWrite):
                apply(write)
            elif isinstance(write, ConditionalWrites):
                if static and (action_uses_file_exists(write) or action_uses_clock(write)):
                    continue
                inputs = _action_values(root, write.source, values, wiring=write.aliases, questions=analysis.questions)
                branch = write.true_writes if formula_truth(_expression(write.expression, inputs)) else write.false_writes
                walk(branch)

    walk(analysis.actions)
    for target, saved in saved_file_values.items():
        current = target.text or ""
        if not current or current == saved:
            continue
        file_format = target.get("FileFormat")
        path, marker, _ = split_table_reference(current, file_format)
        if not marker and table_format(file_format, Path(path).suffix) == "excel":
            _, saved_marker, selector = split_table_reference(saved)
            if saved_marker:
                target.text = current + saved_marker + selector
    for target in bool_targets:
        target.set("value", _serialize(target.get("value", "").casefold() in {"true", "1"}))
    for dest, expression in analysis.scoped_scalar_destinations.items():
        target, = dest.targets(out)
        # The Actions may already have overwritten the original predicate.
        if target.get(dest.attribute) != expression:
            continue
        scoped = {alias: values[name] for alias, name in analysis.scoped_references[dest.target_id].items()}
        target.set(dest.attribute, _serialize(formula_truth(_expression(expression, scoped))))
    return out


def configure_workflow(source, answers=None, *, apply=True, native_value_targets=False, static=False, analysis=None):
    root = _root(source)
    analysis = analysis or analyze_app_interface(root)
    bound, values = bind_answers(root, answers, native_value_targets=native_value_targets, static=static, analysis=analysis)
    questions = {question.name: question for question in analysis.questions}
    missing = missing_question_defaults(questions.values(), answers or {}) if static else set()
    configured = apply_actions(
        bound, values, native_value_targets=native_value_targets, static=static, missing=missing, analysis=analysis,
    ) if apply else bound
    for q in configured.findall("./Properties/RuntimeProperties/Questions//Question"):
        name = _value(q, "Name")
        if name in values:
            answer = serialize_question_answer(questions[name], values[name])
            default = q.find("Default")
            if default is None:
                default = ET.SubElement(q, "Default")
            if "value" in default.attrib:
                default.set("value", answer)
            else:
                default.text = answer
    return configured, values


def compile_workflow(source, answers=None, *, native_value_targets=False):
    """Emit a configured data workflow; do not leave Actions to execute twice."""
    from alteryx2python.parser.xml_parser import XmlWorkflowParser

    configured, values = configure_workflow(source, answers, native_value_targets=native_value_targets)
    parsed = XmlWorkflowParser().parse_xml(
        ET.tostring(configured, encoding="unicode"), Path("configured.yxmd")
    )
    removed = {node.node_id for node in parsed.nodes if node.tool_type in INTERFACE}
    for parent in configured.iter():
        for child in list(parent):
            if child.tag == "Node" and child.get("ToolID") in removed:
                parent.remove(child)
    connections = configured.find("Connections")
    if connections is not None:
        for connection in list(connections):
            origin, destination = (
                connection.find("Origin"),
                connection.find("Destination"),
            )
            if (
                origin is not None
                and destination is not None
                and (
                    origin.get("ToolID") in removed
                    or destination.get("ToolID") in removed
                    or destination.get("Connection")
                    in {"Action", "Question", "Q", "Condition"}
                )
            ):
                connections.remove(connection)
    runtime = configured.find("Properties/RuntimeProperties")
    if runtime is not None:
        for element in list(runtime):
            if element.tag in {"Actions", "Questions", "BatchMacro"}:
                runtime.remove(element)
        module_type = runtime.find("ModuleType")
        if module_type is not None and module_type.text != "Macro":
            runtime.remove(module_type)
    return configured, values


def prepare_workflow(workflow, answers=None, *, native_value_targets=False, static=False, analysis=None):
    """Reparse only affected tool configs; keep caller runtime overrides on others."""
    if not workflow.source_xml or workflow.metadata.get("configuration_applied"):
        return workflow
    from alteryx2python.parser.xml_parser import XmlWorkflowParser

    original = _root(workflow.source_xml)
    analysis = analysis or analyze_app_interface(original)
    configured, values = configure_workflow(
        original, answers, native_value_targets=native_value_targets, static=static, analysis=analysis,
    )
    result = XmlWorkflowParser().parse_xml(
        ET.tostring(configured, encoding="unicode"), Path(workflow.source_file)
    )
    source_nodes = {n.get("ToolID"): n for n in original.iter("Node")}
    changed_nodes = {n.get("ToolID"): n for n in configured.iter("Node")}
    previous = {n.node_id: n for n in workflow.nodes}
    for index, node in enumerate(result.nodes):
        a = source_nodes[node.node_id].find("Properties/Configuration")
        b = changed_nodes[node.node_id].find("Properties/Configuration")
        if (ET.tostring(a) if a is not None else b"") == (
            ET.tostring(b) if b is not None else b""
        ):
            result.nodes[index] = deepcopy(previous[node.node_id])
    interface_ids = analysis.layout_node_ids | {q.node_id for q in analysis.questions}
    result.nodes = [n for n in result.nodes if n.tool_type not in INTERFACE and n.node_id not in interface_ids]
    active = {n.node_id for n in result.nodes}
    result.edges = [
        e
        for e in result.edges
        if e.source_node_id in active
        and e.target_node_id in active
        and e.target_anchor not in {"Action", "Question", "Q", "Condition"}
    ]
    result.source_hash = workflow.source_hash
    result.metadata = {
        **workflow.metadata,
        "configuration_applied": True,
        "answers": values,
        "unused_questions": list(analysis.unused_questions),
        "scoped_question_references": analysis.scoped_references,
    }
    result.warnings.append(
        "parameter_manifest=" + json.dumps(values, ensure_ascii=False)
    )
    return result
