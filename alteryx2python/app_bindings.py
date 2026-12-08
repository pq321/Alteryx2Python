"""Native Analytic App question scopes, structural destinations and ordered writes."""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from xml.etree import ElementTree as ET

from alteryx2python.tools.unavailable import ToolUnavailableError

LAYOUT = {"Tab", "QuestionTab", "Label", "LabelGroup", "GroupBox", "Link", "MacroInput", "MacroOutput"}
MANUAL_CHOICE_SEPARATOR = "5419541n5148905f1n0941f5809"


def xml_root(source):
    source = getattr(source, 'source_xml', source)
    if isinstance(source, ET.Element):
        return source
    if isinstance(source, ET.ElementTree):
        return source.getroot()
    if not source:
        return ET.Element("AlteryxDocument")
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
            "CheckBox",
            "RadioButton",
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


@dataclass(frozen=True)
class DecodedMacroCallerArgs:
    answers: dict[str, Any]
    input_field_maps: dict[str, dict[str, str]]
    control_fields: dict[str, Any]
    macro_settings: dict[str, Any]
    unknown_keys: list[str]


def _pairs(value):
    if isinstance(value, dict):
        return dict(value)
    result = {}
    for line in str(value or "").splitlines():
        if not line.strip():
            continue
        key, separator, mapped = line.partition("=")
        if not separator or not key or key in result:
            raise ValueError(f"Invalid or duplicate macro field mapping: {line!r}")
        result[key] = mapped
    return result


def decode_macro_caller_values(raw_values: dict[str, Any], child_workflow_or_xml) -> DecodedMacroCallerArgs:
    """Separate caller settings; retain unknown answers for strict validation."""
    root = xml_root(child_workflow_or_xml)
    questions = {key: q for q in question_manifest(root) for key in (q.name, q.node_id) if key}
    anchors = {}
    for node_id, node in _nodes(root).items():
        if _tool_type(node) != "MacroInput":
            continue
        config = node.find("Properties/Configuration")
        if config is None:
            continue
        name = _value(config, "Name") or _value(config, "Abbrev") or "Input"
        aliases = {name, *(_value(config, key) for key in ("Abbrev", "Anchor", "AnchorName"))}
        for alias in aliases - {""}:
            anchors.setdefault(alias, set()).add((node_id, name))
    decoded = DecodedMacroCallerArgs({}, {}, {}, {}, [])
    for key, value in raw_values.items():
        question = questions.get(key)
        if question is not None and question.kind == "ControlParam":
            decoded.control_fields.setdefault(question.name, value)
        elif question is not None:
            decoded.answers[key] = value
        elif key.startswith("Input.") and key[6:] in anchors:
            matches = anchors[key[6:]]
            if len(matches) != 1:
                raise ValueError(f"Ambiguous Macro Input anchor: {key}")
            _, name = next(iter(matches))
            if name in decoded.input_field_maps:
                raise ValueError(f"Duplicate Macro Input field map: {name}")
            decoded.input_field_maps[name] = _pairs(value)
        elif key == "ControlParams":
            for control, column in _pairs(value).items():
                declaration = questions.get(control)
                if declaration is not None and declaration.kind == "ControlParam":
                    decoded.control_fields[declaration.name] = column
                else:
                    decoded.unknown_keys.append(control)
                    decoded.answers[control] = column
        elif key == "BatchMacroGroupBy":
            decoded.macro_settings[key] = value
        else:
            decoded.unknown_keys.append(key)
            decoded.answers[key] = value
    return decoded


def apply_macro_input_field_map(frame, field_map, declared_fields):
    """Project mapped fields in declaration order, then append unmapped caller columns."""
    if not field_map:
        return frame.copy()
    declared = [item if isinstance(item, str) else item["name"] for item in declared_fields]
    if not frame.columns.is_unique or len(set(declared)) != len(declared):
        raise ValueError("Macro Input field mappings require unique field names")
    if unknown := field_map.keys() - set(declared):
        raise ValueError(f"Unknown declared Macro Input fields: {sorted(unknown)}")
    destinations = {}
    for name in declared:
        source = field_map.get(name, name)
        if source in frame.columns:
            destinations[name] = source
        elif name in field_map and source:
            raise ValueError(f"Macro Input caller field not found: {source!r}")
    used = set(destinations.values())
    extras = [name for name in frame.columns if name not in used]
    if set(extras) & destinations.keys():
        raise ValueError("Macro Input field mapping would create duplicate output names")
    result = frame.loc[:, [*destinations.values(), *extras]].copy()
    result.columns = [*destinations, *extras]
    if "alteryx_schema" in frame.attrs:
        schema = {entry["name"]: entry for entry in frame.attrs["alteryx_schema"]}
        source_columns = [*destinations.values(), *extras]
        result.attrs["alteryx_schema"] = [
            {**schema[source], "name": name}
            for name, source in zip(result.columns, source_columns) if source in schema
        ]
    return result


@dataclass(frozen=True)
class InterfaceConnection:
    source_id: str
    source_anchor: str
    target_id: str
    target_anchor: str
    alias: str
    wireless: bool


def _connections(root):
    return tuple(
        InterfaceConnection(origin.get("ToolID", ""), origin.get("Connection", ""),
                            target.get("ToolID", ""), target.get("Connection", ""), item.get("name", ""),
                            item.get("Wireless", "True").casefold() in {"true", "1"})
        for item in root.findall("./Connections/Connection")
        if (origin := item.find("Origin")) is not None and (target := item.find("Destination")) is not None
    )


def _nodes(root):
    return {node.get("ToolID"): node for node in root.findall("./Nodes//Node")}


def _tool_type(node):
    gui = node.find("GuiSettings")
    return gui.get("Plugin", "").rsplit(".", 1)[-1] if gui is not None else ""


@dataclass(frozen=True)
class ActionDestination:
    target_id: str
    element_path: tuple[str, ...]
    index: tuple[int | tuple[str, str] | None, ...]  # Native one-based index or (attr, value) predicate.
    write_to: Literal["attribute", "text", "subtree"]
    attribute: str | None = None

    @property
    def path(self):
        parts = []
        for tag, selector in zip(self.element_path, self.index):
            if selector is None:
                parts.append(tag)
            elif isinstance(selector, tuple):
                attr, value = selector
                quote = '"' if "'" in value and '"' not in value else "'"
                parts.append(f"{tag}[@{attr}={quote}{value}{quote}]")
            else:
                parts.append(f"{tag}[{selector}]")
        if self.attribute:
            parts.append("@" + self.attribute)
        return "/".join((self.target_id, *parts))

    def targets(self, root, *, nodes=None):
        return [element for element, _ in self.indexed_targets(root, nodes=nodes)]

    def indexed_targets(self, root, *, nodes=None):
        node = (_nodes(root) if nodes is None else nodes).get(self.target_id)
        config = node.find("Properties/Configuration") if node is not None else None
        if config is None:
            raise ValueError(f"Action target tool not found: {self.target_id}")
        targets = [(config, ())]
        for tag, selector in zip(self.element_path, self.index):
            matches = []
            for parent, positions in targets:
                children = list(enumerate(parent.findall(tag)))
                if isinstance(selector, tuple):
                    attr, value = selector
                    children = [(index, child) for index, child in children if child.get(attr) == value]
                elif selector is not None:
                    children = children[selector - 1:selector]
                matches.extend((child, (*positions, index)) for index, child in children)
            targets = matches
        if not targets:
            raise ValueError(f"Action destination not found: {self.path}")
        return targets


_SEGMENT = re.compile(r"([\w.-]+)(?:\[(?:([1-9][0-9]*)|@([\w.-]+)=(?:'([^']*)'|\"([^\"]*)\"))\])?")


def parse_destination(path, *, subtree=False):
    tool_id, separator, rest = path.partition("/")
    parts = re.split(r"/(?![^\[]*\])", rest)
    attribute = parts.pop()[1:] if parts[-1].startswith("@") else None
    segments = [_SEGMENT.fullmatch(part) for part in parts]
    if (not separator or not re.fullmatch(r"-1|[1-9][0-9]*", tool_id) or not segments
            or any(match is None or match[1] in {".", ".."} for match in segments)
            or attribute is not None and not re.fullmatch(r"[\w.-]+", attribute)):
        raise ToolUnavailableError(f"Unsupported native Action destination: {path}")

    def _selector(match):
        if match[2]:
            return int(match[2])
        if match[3]:
            return (match[3], match[4] if match[4] is not None else match[5])
        return None

    return ActionDestination(
        tool_id, tuple(match[1] for match in segments),
        tuple(_selector(match) for match in segments),
        "attribute" if attribute else "subtree" if subtree else "text", attribute,
    )


_FILE_TARGETS = {"UpdateInput": ("InputTool", "File"), "UpdateOutput": ("OutputTool", "File"),
                 "UpdateSelect": ("SelectTool", "SelectFields")}


def resolve_action_destination(source, action, *, connections=None, nodes=None):
    """Resolve a destination against the original configuration graph."""
    root = xml_root(source)
    mode = _value(action, "Type")
    key, default_path = _FILE_TARGETS.get(mode, ("", ""))
    declared = _value(action, key) if key else ""
    path = _value(action, "Destination") or f"{declared or '-1'}/{default_path}"
    dest = parse_destination(path, subtree=mode in {"UpdateSelect", "UpdateRawXml", "UpdateFieldList"})
    links = _connections(root) if connections is None else connections
    nodes = _nodes(root) if nodes is None else nodes
    action_id = _value(action, "ToolId")
    wired = {edge.target_id for edge in links if action_id and edge.source_id == action_id
             and edge.source_anchor == edge.target_anchor == "Action"}
    explicit = {tool for tool in (dest.target_id, declared) if tool and tool != "-1"}
    if len(explicit) > 1:
        raise ValueError(f"Conflicting Action destination for #{action_id}: {path}")

    def checked(tool_id, *, require_attribute=False):
        candidate = replace(dest, target_id=tool_id)
        if dest.element_path[-1] == "SelectFields" and tool_id in nodes:
            tool = _tool_type(nodes[tool_id])
            if tool and tool not in {"Select", "AlteryxSelect", "Join", "JoinMultiple"}:
                raise ValueError(f"Action destination not found on {tool}: {candidate.path}")
            if tool in {"Join", "JoinMultiple"} and dest.element_path == ("SelectFields",):
                config = nodes[tool_id].find("Properties/Configuration")
                if config is not None and config.find("SelectFields") is None:
                    candidate = replace(candidate, element_path=("SelectConfiguration", "Configuration", "SelectFields"),
                                        index=(None, None, dest.index[0]))
        targets = candidate.targets(root, nodes=nodes)
        if require_attribute and candidate.attribute and any(candidate.attribute not in target.attrib for target in targets):
            raise ValueError(f"Action destination not found: {candidate.path}")
        return candidate

    if explicit:
        tool_id = next(iter(explicit))
        if not wired or wired == {tool_id}:
            return checked(tool_id)
        if len(wired) == 1 and not declared:
            wire_id, = wired
            # Designer 2025.1 uses the single wire for equivalent Formula slots.
            # Installed macros can also retain obsolete IDs after an editor rewrite.
            if tool_id not in nodes:
                return checked(wire_id)
            if wire_id in nodes and _tool_type(nodes[tool_id]) == _tool_type(nodes[wire_id]):
                try:
                    checked(tool_id, require_attribute=True)
                    return checked(wire_id, require_attribute=True)
                except ValueError as exc:
                    raise ValueError(f"Conflicting Action destination for #{action_id}: {path}, "
                                     f"wired to {wire_id}; {exc}") from exc
        raise ValueError(f"Conflicting Action destination for #{action_id}: {path}, wired to {sorted(wired)}")
    compatible = []
    for tool_id in sorted(wired):
        try:
            compatible.append(checked(tool_id))
        except ValueError:
            continue
    if len(compatible) != 1:
        reason = "ambiguous" if compatible else "not found"
        raise ValueError(f"Action destination {path} for #{action_id} is {reason}; outgoing Action targets: {sorted(wired)}")
    return compatible[0]


def question_connections(source, consumer_id, *, connections=None, questions=None, wireless_only=False,
                         target_anchors=frozenset({"Action", "Condition", "Question", "Q"})):
    root = xml_root(source)
    links = _connections(root) if connections is None else connections
    by_id = {q.node_id: q for q in (question_manifest(root) if questions is None else questions) if q.node_id}
    return tuple(
        (edge.alias, by_id[edge.source_id].name)
        for edge in links
        if consumer_id and edge.target_id == consumer_id and edge.target_anchor in target_anchors
        and (not wireless_only or edge.wireless)
        and edge.source_id in by_id
        and (edge.source_anchor in {"Question", "Q"}
             or by_id[edge.source_id].kind == "ControlParam" and edge.source_anchor in {"Control", "ControlParam"})
    )


EXPRESSION_REFERENCE = re.compile(r'//[^\n]*|/\*.*?\*/|"[^"]*"|\x27[^\x27]*\x27|\[([^\]]+)\]', re.S)


def expression_references(expression):
    """Find bracketed references without requiring the rest of the formula to parse."""
    return frozenset(match[1] for match in EXPRESSION_REFERENCE.finditer(expression) if match[1] is not None)


WriteOperation = Literal["set_scalar", "replace_substring", "eval_formula", "replace_field_list", "validate_error"]
SUPPORTED_WRITES: dict[str, WriteOperation] = {
    "UpdateValue": "set_scalar", "UpdateValueReplace": "replace_substring",
    "UpdateValueFormula": "eval_formula", "Dynamic": "eval_formula", "EditExpression": "eval_formula",
    "UpdateInput": "set_scalar", "UpdateOutput": "set_scalar", "UpdateMap": "set_scalar",
    "UpdateSelect": "replace_field_list", "UpdateFieldList": "replace_field_list",
    "UpdateRawXml": "replace_field_list", "Error": "validate_error",
}


@dataclass(frozen=True)
class ActionWrite:
    action_id: str
    mode: str
    operation: WriteOperation
    destination: ActionDestination | None
    aliases: tuple[tuple[str, str], ...]
    question_names: frozenset[str]
    source: ET.Element = field(repr=False, compare=False)
    blocker: str | None = None
    destination_error: bool = False
    variable: str = ""
    expression: str = ""
    replace_text: str = ""
    action_mode: str = ""
    required: bool = False
    message: str = ""


@dataclass(frozen=True)
class ConditionalWrites:
    condition_id: str
    expression: str
    aliases: tuple[tuple[str, str], ...]
    question_names: frozenset[str]
    true_writes: tuple[ActionWrite | ConditionalWrites, ...]
    false_writes: tuple[ActionWrite | ConditionalWrites, ...]
    source: ET.Element = field(repr=False, compare=False)


@dataclass
class AppInterfaceAnalysis:
    questions: tuple[Question, ...]
    actions: tuple[ActionWrite | ConditionalWrites, ...]
    layout_node_ids: frozenset[str]
    choice_connections: tuple[InterfaceConnection, ...]
    action_connections: tuple[InterfaceConnection, ...]
    data_question_connections: tuple[InterfaceConnection, ...]
    scoped_references: dict[str, dict[str, str]]
    scoped_scalar_destinations: dict[ActionDestination, str]
    token_references: dict[str, frozenset[str]]
    event_references: frozenset[str]
    bound_questions: frozenset[str]
    used_questions: frozenset[str]
    unused_questions: tuple[str, ...]
    blockers: tuple[str, ...]

    @property
    def unsupported_questions(self):
        """Used questions with no supported consumer or referenced data slot."""
        return self.used_questions - self.bound_questions


_TOKEN = re.compile(r"%Question\.([^%]+)%|\[Question\.([^\]]+)\]")


def _token_names(texts):
    return {first or second for text in texts for first, second in _TOKEN.findall(text)}


def _xml_values(element):
    for child in element.iter():
        yield child.text or ""
        yield from child.attrib.values()


def _expression_texts(config):
    for child in config.iter():
        if "expression" in child.tag.casefold() or child.tag == "Filter":
            yield child.text or ""
        for name, value in child.attrib.items():
            if "expression" in name.casefold():
                yield value


def analyze_app_interface(workflow) -> AppInterfaceAnalysis:
    """Index original XML before actions or canvas stripping change its meaning."""
    root = xml_root(workflow)
    questions = tuple(question_manifest(root))
    nodes, links = _nodes(root), _connections(root)
    by_id = {q.node_id: q.name for q in questions if q.node_id}
    names = {q.name for q in questions}
    blockers, used, bound, action_ids = [], set(), set(), set()

    def walk(group):
        if group is None:
            return ()
        result = []
        for item in group:
            if item.tag == "NoCondition":
                result.extend(walk(item.find("True")))
                continue
            if item.tag not in {"Action", "Condition"}:
                if item.tag not in {"Type", "ToolId", "Description"}:
                    blockers.append(f"Unsupported Action group: {item.tag}")
                continue
            action_id = _value(item, "ToolId")
            action_ids.add(action_id)
            aliases = question_connections(root, action_id, connections=links, questions=questions)
            variable = _value(item, "Variable")
            expression = _value(item, "Expression")
            refs = expression_references(expression)
            named = refs | {variable}
            normalized = {ref.removeprefix("Question.").strip("%") for ref in named}
            consumers = frozenset({name for _, name in aliases} | ((named | normalized) & names))
            used.update(consumers)
            if item.tag == "Condition":
                bound.update(consumers)
                result.append(ConditionalWrites(action_id, expression, aliases, consumers,
                                                walk(item.find("True")), walk(item.find("False")), item))
                continue
            mode = _value(item, "Type")
            operation = SUPPORTED_WRITES.get(mode, "set_scalar")
            if _value(item, "Replace").casefold() in {"true", "1"} and operation in {"set_scalar", "eval_formula"}:
                operation = "replace_substring"
            destination, blocker, destination_error = None, None, False
            if mode not in SUPPORTED_WRITES:
                blocker = f"Unsupported Action mode: {mode}"
            elif operation != "validate_error":
                try:
                    destination = resolve_action_destination(root, item, connections=links, nodes=nodes)
                except (ValueError, ToolUnavailableError) as exc:
                    blocker = str(exc)
                    destination_error = isinstance(exc, ValueError)
                    if mode == "Dynamic" and blocker.startswith("Action destination not found: "):
                        blocker = f"Dynamic Action #{action_id} has unsupported destination: {_value(item, 'Destination')}"
                        destination_error = False
                if mode == "Dynamic" and _value(item, "Mode") != "Expression":
                    blocker = f"Unsupported Dynamic Action #{action_id}: {_value(item, 'Mode')!r}"
                    destination_error = False
                if mode == "UpdateRawXml" and destination is not None and (
                    destination.attribute
                    or (destination.element_path[-1] not in FIELD_LIST_TAGS | {"FormulaFields"}
                        and not (destination.element_path == ("Data",)
                                 and _tool_type(nodes[destination.target_id]) == "TextInput"))
                    or _value(item, "OuterXml").casefold() == "true"
                ):
                    blocker = f"UpdateRawXml has unsupported subtree: {destination.path}"
                    destination_error = False
            if blocker:
                blockers.append(blocker)
            else:
                bound.update(consumers)
            result.append(ActionWrite(
                action_id, mode, operation, destination, aliases, consumers, item,
                blocker=blocker, destination_error=destination_error, variable=variable, expression=expression,
                replace_text=_value(item, "ReplaceText"), action_mode=_value(item, "Mode"),
                required=_value(item, "Required").casefold() == "true",
                message=_value(item, "Description", "App validation failed"),
            ))
        return tuple(result)

    actions = walk(root.find("./Properties/RuntimeProperties/Actions"))
    layout = frozenset(node_id for node_id, node in nodes.items() if _tool_type(node) in LAYOUT - {"MacroInput", "MacroOutput"})
    scoped, scalar_destinations, tokens = {}, {}, {}
    unused_aliases = set()
    for node_id, node in nodes.items():
        config = node.find("Properties/Configuration")
        if config is None or node_id in action_ids or node_id in by_id or node_id in layout:
            continue
        aliases = question_connections(root, node_id, connections=links, questions=questions,
                                       target_anchors={"Question", "Q"}, wireless_only=True)
        direct_tokens = _token_names(_xml_values(config))
        refs = set().union(*(expression_references(text) for text in _expression_texts(config)))
        tool = _tool_type(node)
        scalar_tag = {"ToolContainer": "Disabled", "ControlContainer": "Disabled", "Detour": "DetourRight"}.get(tool)
        if scalar_tag is not None:
            predicate = _value(config, scalar_tag)
            scalar_refs = expression_references(predicate)
            if scalar_refs & {alias for alias, _ in aliases}:
                refs.update(scalar_refs)
                dest = ActionDestination(node_id, (scalar_tag,), (None,), "attribute", "value")
                scalar_destinations[dest] = predicate
        for alias, name in aliases:
            if alias not in refs and alias not in direct_tokens and alias.removeprefix("Question.") not in direct_tokens:
                if alias and tool in {"Formula", "Filter"}:
                    unused_aliases.add((node_id, alias, name))
                continue
            used.add(name)
            bindings = scoped.setdefault(node_id, {})
            if alias in bindings and bindings[alias] != name:
                blockers.append(f"Wireless Question conflicts on {tool} tool #{node_id}: {alias}")
                continue
            bindings[alias] = name
            bound.add(name)
        direct = direct_tokens & names
        if direct:
            tokens[node_id] = frozenset(direct)
            used.update(direct)
            bound.update(direct)
    event_xml = root.find("Properties/Events")
    events = frozenset(_token_names(_xml_values(event_xml)) & names if event_xml is not None else ())
    used.update(events)
    bound.update(events)
    question_links = tuple(edge for edge in links if edge.source_id in by_id and not (
        edge.wireless and edge.target_anchor in {"Question", "Q"}
        and (edge.target_id, edge.alias, by_id[edge.source_id]) in unused_aliases
    ))
    used.update(by_id[edge.source_id] for edge in question_links if
                edge.target_anchor in {"Action", "Condition", "Question", "Q"} and edge.target_id not in by_id)
    choices = tuple(edge for edge in links if edge.target_id in by_id and edge.source_id not in by_id and edge.source_id in nodes)
    action_connections = tuple(edge for edge in links if edge.target_id in action_ids or edge.source_id in action_ids)
    data_questions = tuple(edge for edge in question_links if edge.target_id in nodes
                           and edge.target_id not in by_id and edge.target_id not in action_ids
                           and edge.target_anchor in {"Question", "Q"})
    return AppInterfaceAnalysis(questions, actions, layout, choices, action_connections, data_questions, scoped, scalar_destinations, tokens, events,
                                frozenset(bound), frozenset(used), tuple(q.name for q in questions if q.name not in used),
                                tuple(dict.fromkeys(blockers)))


FIELD_LIST_TAGS = {"SelectFields", "SummarizeFields", "SortInfo", "Fields", "UniqueFields"}


def parse_action_field_list(tag, payload):
    """Validate an inner XML field-list payload and return ordered typed records."""
    schemas = {
        "SelectFields": ("SelectField", ("field",), {"field", "selected", "rename", "type", "size", "scale", "forced", "column", "source", "description", "input"}),
        "SummarizeFields": ("SummarizeField", ("field", "action"), {"field", "action", "rename", "percentile", "ignore_nulls"}),
        "SortInfo": ("Field", ("field",), {"field", "order"}),
        "Fields": ("Field", (), {"name", "field", "selected"}),
        "UniqueFields": ("Field", ("field",), {"field"}),
        "FormulaFields": ("FormulaField", ("field", "expression"), {"field", "expression", "type", "size", "scale", "enabled"}),
    }
    if tag not in schemas:
        raise ValueError(f"UpdateRawXml has unsupported subtree: {tag}")
    child_tag, required, allowed = schemas[tag]
    if "<!" in payload or "<?" in payload:
        raise ValueError(f"Invalid UpdateRawXml {tag} field list: declarations are not allowed")
    try:
        content = ET.fromstring("<content>" + payload + "</content>")
    except ET.ParseError as exc:
        raise ValueError(f"Invalid UpdateRawXml {tag} field list: {exc}") from exc
    records = []
    for entry in content:
        options = {"Concat_Start", "Separator", "Concat_End", "Percentile", "IgnoreNulls"} if tag == "SummarizeFields" else set()
        if (entry.tag != child_tag or not all(entry.get(key) for key in required) or entry.attrib.keys() - allowed
                or (entry.text or "").strip() or (entry.tail or "").strip()
                or any(child.tag not in options or len(child) or child.attrib.keys() - {"value"}
                       or (child.tail or "").strip() for child in entry)
                or len({child.tag for child in entry}) != len(entry)
                or tag == "Fields" and not (entry.get("name") or entry.get("field"))):
            raise ValueError(f"Invalid UpdateRawXml {tag} field list entry: {entry.tag}")
        record = dict(entry.attrib)
        for child in entry:
            record[child.tag] = child.get("value", child.text or "")
        for key in ("selected", "forced", "enabled", "ignore_nulls", "IgnoreNulls"):
            if key in record:
                value = record[key].casefold()
                if value not in {"true", "false", "1", "0", "yes", "no"}:
                    raise ValueError(f"Invalid UpdateRawXml {tag} boolean: {record[key]!r}")
                record[key] = value in {"true", "1", "yes"}
        for key in ("size", "scale", "column", "percentile", "Percentile"):
            if key in record:
                try:
                    record[key] = float(record[key]) if key.casefold() == "percentile" else int(record[key])
                except ValueError as exc:
                    raise ValueError(f"Invalid UpdateRawXml {tag} number: {record[key]!r}") from exc
        if "order" in record and record["order"] not in {"Ascending", "Descending"}:
            raise ValueError(f"Invalid UpdateRawXml {tag} order: {record['order']!r}")
        records.append(record)
    if (content.text or "").strip():
        raise ValueError(f"Invalid UpdateRawXml {tag} field list: unexpected text")
    return records


def parse_text_action_rows(payload):
    """Parse the inner XML of a Text Input Data Action to rows and cells."""
    if "<!" in payload or "<?" in payload:
        raise ValueError("Invalid UpdateRawXml Text Input rows: declarations are not allowed")
    try:
        content = ET.fromstring("<content>" + payload + "</content>")
    except ET.ParseError as exc:
        raise ValueError(f"Invalid UpdateRawXml Text Input rows: {exc}") from exc
    if (content.text or "").strip() or any(
        row.tag != "r" or row.attrib or (row.text or "").strip() or (row.tail or "").strip()
        or any(cell.tag != "c" or cell.attrib or len(cell) or (cell.tail or "").strip() for cell in row)
        for row in content
    ):
        raise ValueError("Invalid UpdateRawXml Text Input rows: expected only rows and cells")
    return [[cell.text if cell.text and cell.text.strip(" \t\r\n") else None for cell in row] for row in content]


def _field_list(value):
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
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
