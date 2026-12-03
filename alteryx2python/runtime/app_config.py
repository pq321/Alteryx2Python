"""Bind native RuntimeProperties questions/actions before data graph execution."""

from __future__ import annotations

import json
import math
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from xml.etree import ElementTree as ET

from alteryx2python.expressions.parser import parse_expression
from alteryx2python.expressions.evaluator import evaluate_expression
from alteryx2python.expressions.lexer import tokenize
from alteryx2python.tools.unavailable import ToolUnavailableError

LAYOUT = {"Tab", "Label", "LabelGroup", "Link", "MacroInput", "MacroOutput"}
FILE_QUESTIONS = {"FileBrowse", "QuestionFileBrowse", "FolderBrowse"}
VALUE_ACTION_TYPES = {"UpdateValue", "UpdateValueReplace", "UpdateValueFormula", "UpdateRawXml"}
MANUAL_CHOICE_SEPARATOR = "5419541n5148905f1n0941f5809"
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
}


def _root(source):
    if isinstance(source, ET.Element):
        return source
    if isinstance(source, Path):
        return ET.parse(source).getroot()
    return ET.fromstring(source)


def _value(node, key, default=""):
    element = node.find(key)
    if element is None:
        return node.get(key, default)
    return element.text if element.text is not None else element.get("value", default)


@dataclass(frozen=True)
class Question:
    name: str
    kind: str
    default: object = ""
    required: bool = False
    choices: tuple[str, ...] = ()
    node_id: str = ""
    minimum: str = ""
    maximum: str = ""
    description: str = ""
    list_format: tuple[str, str, str] | None = None


def question_manifest(root):
    runtime = root.find("./Properties/RuntimeProperties/Questions")
    if runtime is None:
        runtime = root.find("Questions")
    if runtime is None:
        return []
    questions = []
    for element in runtime.iter():
        if element.tag in {"Questions", "Type", "Default"}:
            continue
        kind = _value(element, "Type") if element.tag == "Question" else element.tag
        if kind == "ListBox" and _value(element, "Multiple").lower() in {"false", "0"}:
            kind = "DropDown"
        if kind in LAYOUT or kind not in {
            "TextBox",
            "QuestionTextBox",
            "NumericUpDown",
            "BooleanGroup",
            "CheckBoxGroup",
            "RadioGroup",
            "RadioButtonGroup",
            "Date",
            "DropDown",
            "ListBox",
            "FileBrowse",
            "QuestionFileBrowse",
            "FolderBrowse",
            "ControlParam",
            "Map",
            "Tree",
        }:
            continue
        name = _value(element, "Name")
        if not name:
            raise ValueError("Question must have a Name")
        choices = []
        manual = _value(element, "Manual_Values")
        for row in manual.splitlines():
            if row:
                separator = MANUAL_CHOICE_SEPARATOR if MANUAL_CHOICE_SEPARATOR in row else ":"
                choices.append(row.split(separator, 1)[-1])
        choices.extend(x.text for x in element.findall("Option") if x.text is not None)
        questions.append(
            Question(
                name,
                kind,
                _value(element, "Default", _value(element, "DefaultValue")),
                str(_value(element, "Required", "false")).lower() in {"true", "1"},
                tuple(choices),
                _value(element, "ToolId", element.get("ToolID", "")),
                _value(element, "Min", _value(element, "Minimum")),
                _value(element, "Max", _value(element, "Maximum")),
                _value(element, "Description"),
                (
                    _value(element, "Multiple_Start"),
                    _value(element, "Multiple_Separator"),
                    _value(element, "Multiple_End"),
                )
                if kind == "ListBox" and _value(element, "Multiple_Custom").lower() in {"true", "1"}
                else None,
            )
        )
    if len({q.name for q in questions}) != len(questions):
        raise ValueError("Question names must be unique")
    return questions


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
    elif kind in {"BooleanGroup", "CheckBoxGroup", "RadioGroup", "RadioButtonGroup"}:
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


def _field_list(value):
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    import csv
    text = str(value)
    delimiter = ';' if ';' in text and ',' not in text else ','
    return [item.strip() for item in next(csv.reader([text], delimiter=delimiter)) if item.strip()]


def select_field_states(answer, choices=()):
    """Parse the complete set of field states in a multi-select App answer."""
    states = {}
    for entry in _field_list(answer):
        field, separator, state = entry.rpartition("=")
        if not separator or not field or field in states or state.casefold() not in {"true", "false"}:
            raise ValueError(f"Invalid UpdateSelect field state: {entry!r}")
        states[field] = state.casefold() == "true"
    if choices and set(states) != set(choices):
        raise ValueError("UpdateSelect requires a state for every ListBox field")
    return states


def _select_action_answers(root, questions, answers, *, native_value_targets):
    """Validate the state pairs sent by a ListBox wired to UpdateSelect."""
    bound = {}
    by_name = {question.name: question for question in questions}
    for action in root.findall("./Properties/RuntimeProperties/Actions//Action"):
        if _value(action, "Type") != "UpdateSelect":
            continue
        name = _value(action, "Variable") or _wired_question(root, action)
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


def bind_answers(root, answers=None, *, native_value_targets=False, static=False):
    answers = answers or {}
    questions = question_manifest(root)
    names = {q.name for q in questions} | {q.node_id for q in questions if q.node_id}
    unknown = set(answers) - names
    if unknown:
        raise ValueError(f"Unknown question answers: {sorted(unknown)}")
    select_answers = _select_action_answers(root, questions, answers, native_value_targets=native_value_targets)
    missing = missing_question_defaults(questions, answers) if static else set()
    values = {
        q.name: select_answers[q.name] if q.name in select_answers
        else "" if q.name in missing and (q.required or q.kind in FILE_QUESTIONS | {"NumericUpDown"})
        else _typed(q, answers.get(q.name, answers.get(q.node_id, q.default)))
        for q in questions
    }
    return deepcopy(root), values


def _expression(expression, values):
    try:
        return evaluate_expression(parse_expression(expression), values)
    except (NotImplementedError, SyntaxError) as exc:
        raise ToolUnavailableError(
            f"Action expression is not supported: {expression}"
        ) from exc


def action_uses_file_exists(action):
    expression = _value(action, "Expression")
    if "fileexists" not in expression.casefold():
        return False
    tokens = tokenize(expression.replace("{{INPUT}}", "[__action_input__]"))
    return any(token.casefold() == "fileexists" and following == "(" for token, following in zip(tokens, tokens[1:]))


def _destination(root, path):
    if "/" not in path or not path.split("/", 1)[0].isdigit():
        raise ToolUnavailableError(f"Unsupported native Action destination: {path}")
    tool, location = path.split("/", 1)
    attribute = None
    if "/@" in location:
        location, attribute = location.rsplit("/@", 1)
    config = root.find(f".//Node[@ToolID='{tool}']/Properties/Configuration")
    if config is None:
        raise ValueError(f"Action target tool not found: {tool}")
    targets = config.findall(location)
    if not targets:
        raise ValueError(f"Action destination not found: {path}")
    return targets, attribute


def _action_destination(root, action):
    path = _value(action, "Destination")
    tool, separator, location = path.partition("/")
    if not separator or not tool.isdigit() or root.find(f".//Node[@ToolID='{tool}']") is not None:
        return path
    action_id = _value(action, "ToolId")
    wired_targets = {
        target.get("ToolID")
        for connection in root.findall("./Connections/Connection")
        if (origin := connection.find("Origin")) is not None
        and (target := connection.find("Destination")) is not None
        and origin.get("ToolID") == action_id
        and origin.get("Connection") == target.get("Connection") == "Action"
    }
    if len(wired_targets) == 1:
        return f"{wired_targets.pop()}/{location}"
    return path


def _wired_questions(root, action):
    action_id = _value(action, "ToolId")
    if not action_id:
        return []
    names = {question.node_id: question.name for question in question_manifest(root) if question.node_id}
    linked = []
    for connection in root.findall("./Connections/Connection"):
        origin, target = connection.find("Origin"), connection.find("Destination")
        if (origin is not None and target is not None and target.get("ToolID") == action_id
                and target.get("Connection") == origin.get("Connection") == "Question"):
            if name := names.get(origin.get("ToolID")):
                linked.append((connection.get("name", ""), name))
    return linked


def _wired_question(root, action):
    linked = _wired_questions(root, action)
    return linked[0][1] if len(linked) == 1 else ""


class _BooleanActionAnswer(str):
    """A numbered interface value supports both text substitution and conditions."""

    def __bool__(self):
        return self == "True"


def _action_values(root, action, values):
    """Expose native Action aliases using their serialized Question answers."""
    action_values = dict(values)
    for question in question_manifest(root):
        value = action_values.get(question.name)
        if question.kind == "ListBox" and isinstance(value, list):
            action_values[question.name] = serialize_question_answer(question, value)
    aliases = {}
    for alias, name in _wired_questions(root, action):
        if not alias or name not in values:
            continue
        if alias in aliases:
            raise ValueError(f"Duplicate Action question connection: {alias}")
        value = action_values[name]
        if alias.startswith("#"):
            value = _BooleanActionAnswer(_serialize(value)) if isinstance(value, bool) else _serialize(value)
        aliases[alias] = value
    return {**action_values, **aliases}


def _action_answer(root, action, values):
    variable = _value(action, "Variable") or _wired_question(root, action)
    if variable in values:
        return values[variable]
    matches = [name for alias, name in _wired_questions(root, action) if alias == variable and name in values]
    if len(matches) == 1:
        return values[matches[0]]
    raise ToolUnavailableError(f"Action variable has no bound question: {variable!r}")


def _file_action_tool(root, action, mode):
    tool = _value(action, "InputTool" if mode == "UpdateInput" else "OutputTool")
    if tool == "-1":
        action_id = _value(action, "ToolId")
        targets = [
            destination.get("ToolID")
            for connection in root.findall("./Connections/Connection")
            if (origin := connection.find("Origin")) is not None
            and (destination := connection.find("Destination")) is not None
            and origin.get("ToolID") == action_id
            and origin.get("Connection") == destination.get("Connection") == "Action"
        ]
        if len(targets) == 1:
            return targets[0]
    return tool


def _apply_update_select(root, action, answer):
    select_tool = _value(action, "SelectTool")
    path = _value(action, "Destination") or f"{select_tool}/SelectFields"
    targets, attribute = _destination(root, path)
    if attribute or len(targets) != 1 or targets[0].tag != "SelectFields":
        raise ToolUnavailableError("UpdateSelect requires a SelectFields destination")
    fields = targets[0]
    states = {}
    for entry in _field_list(answer):
        name, separator, state = entry.rpartition("=")
        if select_tool and separator and state.casefold() in {"true", "false"}:
            states[name] = state.casefold() == "true"
        else:
            states[entry] = True
    for field in fields.findall("SelectField"):
        name = field.get("field", "")
        if not name.startswith("*"):
            field.set("selected", _serialize(states.pop(name, False)))
    if select_tool:
        for name, selected in states.items():
            if name and not name.startswith("*"):
                ET.SubElement(fields, "SelectField", field=name, selected=_serialize(selected))


def _apply_dynamic_action(root, action, values):
    import re

    action_id = _value(action, "ToolId")
    mapping = _value(action, "Mapping")
    path = _value(action, "Destination")
    destinations = {
        "Update Cell": (r"Data/r\[\d+\]/c\[\d+\]", "TextInput"),
        "Update Detour Direction": (r"DetourRight/@value", "Detour"),
        "Update Detour Direction from Question": (r"DetourRight/@value", "Detour"),
        "Enable/Disable Container": (r"Disabled/@value", "ToolContainer"),
        "Enable/Disable Container from Question": (r"Disabled/@value", "ToolContainer"),
        "Enable/Disable Control Container": (r"Disabled/@value", "ControlContainer"),
        "Enable/Disable Control Container from Question": (r"Disabled/@value", "ControlContainer"),
        "Update Sort Order": (r"SortInfo/Field(?:\[\d+\])?/@order", "Sort"),
        "Update Directory with Folder Browse": (r"Directory", "Directory"),
    }
    if mapping not in destinations or _value(action, "Mode") != "Expression":
        raise ToolUnavailableError(f"Unsupported Dynamic Action #{action_id}: {mapping!r} ({_value(action, 'Mode')!r})")
    target_id, _, location = path.partition("/")
    pattern, tool = destinations[mapping]
    gui = root.find(f".//Node[@ToolID='{target_id}']/GuiSettings") if target_id.isdigit() else None
    if gui is None or gui.get("Plugin", "").split(".")[-1] != tool or not re.fullmatch(pattern, location):
        raise ToolUnavailableError(f"Dynamic Action #{action_id} {mapping!r} has unsupported destination: {path}")

    expression = _value(action, "Expression").strip()
    if "{{INPUT}}" in expression:
        name = _wired_question(root, action)
        if name not in values:
            raise ToolUnavailableError(f"Dynamic Action #{action_id} requires one bound Question connection")
        incoming = values[name]
        value = incoming if expression == "{{INPUT}}" else _expression(
            expression.replace("{{INPUT}}", "[__action_input__]"), {**values, "__action_input__": incoming}
        )
    else:
        value = _expression(expression, values)
    replacement = _serialize(value)
    if location in {"Disabled/@value", "DetourRight/@value"}:
        if replacement.lower() not in {"true", "false", "1", "0"}:
            raise ValueError(f"Dynamic Action #{action_id} requires a boolean result")
        replacement = _serialize(replacement.lower() in {"true", "1"})
    if mapping == "Update Sort Order" and replacement not in {"Ascending", "Descending"}:
        raise ValueError(f"Dynamic Action #{action_id} requires Ascending or Descending")
    targets, attribute = _destination(root, path)
    if len(targets) != 1:
        raise ToolUnavailableError(f"Dynamic Action #{action_id} must target one configuration value: {path}")
    if attribute:
        targets[0].set(attribute, replacement)
    else:
        targets[0].text = replacement


def apply_actions(root, values, *, native_value_targets=False, static=False, missing=()):
    out = deepcopy(root)
    actions = out.find("./Properties/RuntimeProperties/Actions")
    if actions is None:
        return out

    def skip(action):
        if not static:
            return False
        if action_uses_file_exists(action):
            return True
        if not missing:
            return False
        if _value(action, "Variable") in missing or any(name in missing for _, name in _wired_questions(root, action)):
            return True
        # Direct question references need no interface connection. A blank
        # value remains valid in conditions, which can decide how to handle it.
        expression = _value(action, "Expression")
        return action.tag == "Action" and any(f"[{name}]" in expression for name in missing)

    def apply(action):
        if skip(action):
            return
        mode = _value(action, "Type")
        if mode == "Dynamic":
            _apply_dynamic_action(out, action, values)
            return
        if mode == "Error":
            if bool(_expression(_value(action, "Expression"), _action_values(root, action, values))):
                raise ValueError(_value(action, "Description", "App validation failed"))
            return
        if mode in {"UpdateInput", "UpdateOutput"}:
            variable = _value(action, "Variable") or _wired_question(root, action)
            tool = _file_action_tool(root, action, mode)
            if variable not in values or not tool.isdigit() or int(tool) < 1:
                raise ToolUnavailableError(
                    "File Action requires an explicit question variable and target tool ID"
                )
            target = out.find(
                f".//Node[@ToolID='{tool}']/Properties/Configuration/File"
            )
            if target is None:
                raise ValueError("File Action target has no File configuration")
            replacement = _serialize(values[variable])
            if (
                not replacement
                and str(_value(action, "Required", "false")).lower() == "true"
            ):
                raise ValueError("File Action requires a path")
            old_extension = Path((target.text or "").split("|||", 1)[0]).suffix.lower()
            new_extension = Path(replacement.split("|||", 1)[0]).suffix.lower()
            if old_extension != new_extension:
                raise ToolUnavailableError(
                    "File Action format changes require explicit format configuration"
                )
            target.text = replacement
            return
        if mode == "UpdateSelect":
            _apply_update_select(out, action, _action_answer(root, action, values))
            return
        if mode == "UpdateFieldList":
            # Replace the target field-list configuration wholesale.
            variable = _value(action, "Variable")
            if variable not in values:
                raise ToolUnavailableError(
                    f"Action variable has no bound question: {variable!r}"
                )
            entries = _field_list(values[variable])
            targets, attribute = _destination(out, _value(action, "Destination"))
            if attribute or any(not target.tag.endswith('Fields') for target in targets):
                raise ToolUnavailableError('UpdateFieldList requires an explicit Fields destination')
            for target in targets:
                target[:] = []
                for entry in entries:
                    ET.SubElement(target, 'Field', field=entry, selected='True')
            return
        if mode == "EditExpression":
            # Set the target expression text to the evaluated string.
            value = _expression(_value(action, "Expression"), _action_values(root, action, values))
            targets, attribute = _destination(out, _value(action, "Destination"))
            for target in targets:
                if attribute:
                    target.set(attribute, _serialize(value))
                else:
                    target.text = _serialize(value)
            return
        if mode == "UpdateMap":
            # Map answers are spatial Extent serializations; record the value
            # into the target map configuration element.
            variable = _value(action, "Variable")
            if variable not in values:
                raise ToolUnavailableError(
                    f"Action variable has no bound question: {variable!r}"
                )
            targets, attribute = _destination(out, _value(action, "Destination"))
            replacement = _serialize(values[variable])
            for target in targets:
                if attribute:
                    target.set(attribute, replacement)
                else:
                    target.text = replacement
            return
        if mode == "DeleteTool":
            variable = _value(action, "Variable")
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
        targets, attribute = _destination(out, _action_destination(root, action))
        if native_value_targets and mode in {"UpdateValue", "UpdateValueReplace", "UpdateValueFormula"}:
            targets = targets[:1]
        action_values = _action_values(root, action, values)
        for target in targets:
            old = target.get(attribute, "") if attribute else target.text or ""
            if mode in {"UpdateValueFormula", "UpdateRawXml"}:
                value = _expression(_value(action, "Expression"), {**action_values, "Destination": old})
            else:
                value = _action_answer(root, action, action_values)
            replacement = _serialize(value)
            if mode == "UpdateRawXml":
                if (
                    attribute
                    or str(_value(action, "OuterXml", "False")).lower() == "true"
                ):
                    raise ToolUnavailableError(
                        "UpdateRawXml OuterXml requires a specific adapter"
                    )
                content = ET.fromstring("<content>" + replacement + "</content>")
                target[:] = list(content)
                target.text = content.text
            else:
                if (
                    mode == "UpdateValueReplace"
                    or str(_value(action, "Replace", "False")).lower() == "true"
                ):
                    token = _value(action, "ReplaceText")
                    if not token or (not native_value_targets and token not in old):
                        raise ValueError("Action replacement token is empty or absent")
                    replacement = old.replace(token, _serialize(value))
                if attribute:
                    target.set(attribute, replacement)
                else:
                    target.text = replacement

    def walk(group):
        for child in group:
            if child.tag == "Action":
                apply(child)
            elif child.tag == "NoCondition":
                branch = child.find("True")
                if branch is not None:
                    walk(branch)
            elif child.tag == "Condition":
                if static and action_uses_file_exists(child):
                    continue
                condition = bool(_expression(_value(child, "Expression"), _action_values(root, child, values)))
                branch = child.find("True" if condition else "False")
                if branch is not None:
                    walk(branch)
            elif child.tag not in {"Type", "Description", "ToolId"}:
                raise ToolUnavailableError(f"Unsupported Action group: {child.tag}")

    walk(actions)
    return out


def configure_workflow(source, answers=None, *, apply=True, native_value_targets=False, static=False):
    root = _root(source)
    bound, values = bind_answers(root, answers, native_value_targets=native_value_targets, static=static)
    questions = {question.name: question for question in question_manifest(bound)}
    missing = missing_question_defaults(questions.values(), answers or {}) if static else set()
    configured = apply_actions(
        bound, values, native_value_targets=native_value_targets, static=static, missing=missing,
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


def prepare_workflow(workflow, answers=None, *, native_value_targets=False, static=False):
    """Reparse only affected tool configs; keep caller runtime overrides on others."""
    if not workflow.source_xml or workflow.metadata.get("configuration_applied"):
        return workflow
    from alteryx2python.parser.xml_parser import XmlWorkflowParser

    original = _root(workflow.source_xml)
    configured, values = configure_workflow(original, answers, native_value_targets=native_value_targets, static=static)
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
    result.nodes = [n for n in result.nodes if n.tool_type not in INTERFACE]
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
    }
    result.warnings.append(
        "parameter_manifest=" + json.dumps(values, ensure_ascii=False)
    )
    return result
