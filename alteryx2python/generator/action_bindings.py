"""Lower ordered App writes to expressions and serializable configuration bindings."""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, fields, replace
from typing import Any, Mapping
from xml.etree import ElementTree as ET

from alteryx2python.app_bindings import (
    ConditionalWrites, _field_list, parse_action_field_list, parse_text_action_rows, select_field_states,
)
from alteryx2python.expressions.ast import (
    BinaryExpression, ConditionalExpression, ExpressionNode, FieldReference, FunctionExpression,
    LiteralExpression, UnaryExpression, is_predicate,
)
from alteryx2python.expressions.functions import FUNCTION_REGISTRY
from alteryx2python.expressions.numeric import add_nullable, compare_values, divide, modulo, subtract_or_multiply
from alteryx2python.expressions.standard_functions import pow_number
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.tool_parsers.textinput_parser import normalize_cell_text
from alteryx2python.runtime.app_config import action_uses_file_exists, _serialize


_CLOCK_FUNCTIONS = {"datetimenow", "datetimetoday", "datetimestart"}


@dataclass(frozen=True)
class ParameterExpression(ExpressionNode):
    name: str


@dataclass(frozen=True)
class BindingExpression:
    operation: str
    arguments: tuple[BindingExpression, ...] = ()
    value: Any = None

    @property
    def parameters(self) -> frozenset[str]:
        if self.operation == "parameter":
            return frozenset({self.value})
        if self.operation == "function" and self.value in _CLOCK_FUNCTIONS and not self.arguments:
            return frozenset({"__as_of__"})
        return frozenset().union(*(arg.parameters for arg in self.arguments))

    def to_dict(self):
        return {"operation": self.operation, "arguments": [arg.to_dict() for arg in self.arguments], "value": self.value}

    @classmethod
    def from_dict(cls, data):
        return cls(data["operation"], tuple(cls.from_dict(arg) for arg in data["arguments"]), data["value"])


@dataclass(frozen=True)
class ConfigurationBinding:
    node_id: str
    path: tuple[str | int, ...]
    kind: str
    expression: BindingExpression
    native_destination: str

    def to_dict(self):
        return {"node_id": self.node_id, "path": list(self.path), "kind": self.kind,
                "expression": self.expression.to_dict(), "native_destination": self.native_destination}


def _literal(value):
    return BindingExpression("literal", value=value)


def _expr(operation, *arguments, value=None):
    return BindingExpression(operation, arguments, value)


def _serialized(expr):
    if expr.operation == "literal":
        return _literal(_serialize(expr.value))
    if expr.operation == "choose":
        test, yes, no = expr.arguments
        return _choose(test, _serialized(yes), _serialized(no))
    if expr.operation in {"serialize", "concat", "replace", "format_list", "csv_list", "formula_string"}:
        return expr
    return _expr("serialize", expr)


def _truth(expr, *, xml=False):
    if expr.operation == "literal":
        value = expr.value
        if isinstance(value, str):
            return _literal(value.casefold() in ({"true", "1"} if xml else {"true"}))
        return _literal(bool(value))
    if expr.operation in {"not", "bool", "xml_bool", "compare", "and", "or"}:
        return expr
    if expr.operation == "serialize" and expr.arguments[0].operation in {"not", "bool", "xml_bool", "compare", "and", "or"}:
        return expr.arguments[0]
    return _expr("xml_bool" if xml else "bool", expr)


def _choose(test, when_true, when_false):
    if test.operation == "literal":
        return when_true if test.value else when_false
    if when_true == when_false:
        return when_true
    return _expr("choose", test, when_true, when_false)


def _text_join(*parts):
    compact = []
    for part in parts:
        for fragment in part.arguments if part.operation == "concat" else (part,):
            if fragment == _literal(""):
                continue
            if compact and compact[-1].operation == fragment.operation == "literal":
                compact[-1] = _literal(compact[-1].value + fragment.value)
            else:
                compact.append(fragment)
    return _literal("") if not compact else compact[0] if len(compact) == 1 else _expr("concat", *compact)


def _replace_text(previous, token, replacement):
    if not token:
        raise UnsupportedLowering("Action replacement token is empty")
    if previous.operation == "choose":
        test, yes, no = previous.arguments
        return _choose(test, _replace_text(yes, token, replacement), _replace_text(no, token, replacement))
    if previous.operation == "literal":
        parts = str(previous.value).split(token)
        joined = [_literal(parts[0])]
        for part in parts[1:]:
            joined.extend((replacement, _literal(part)))
        return _text_join(*joined)
    return _expr("replace", previous, _literal(token), replacement)


def _bind_formula(node, lookup):
    if isinstance(node, LiteralExpression):
        return _literal(node.value)
    if isinstance(node, FieldReference):
        return lookup(node.name)
    if isinstance(node, ConditionalExpression):
        return _choose(_truth(_bind_formula(node.condition, lookup)),
                       _bind_formula(node.true_value, lookup), _bind_formula(node.false_value, lookup))
    if isinstance(node, UnaryExpression):
        operand = _bind_formula(node.operand, lookup)
        return _expr("not", _truth(operand)) if node.operator == "!" else _expr("negate", operand)
    if isinstance(node, BinaryExpression):
        left, right = _bind_formula(node.left, lookup), _bind_formula(node.right, lookup)
        if node.operator in {"AND", "OR"}:
            return _expr(node.operator.lower(), _truth(left), _truth(right))
        if node.operator in {"=", "==", "!=", ">=", "<=", ">", "<"}:
            return _expr("compare", left, right, value=node.operator)
        if node.operator == "+" and all(
            arg.operation in {"serialize", "concat", "replace", "format_list", "csv_list", "formula_string"}
            or arg.operation == "literal" and isinstance(arg.value, str) for arg in (left, right)
        ):
            return _text_join(left, right)
        return _expr("arithmetic", left, right, value=node.operator)
    if isinstance(node, FunctionExpression):
        name = node.name.casefold()
        args = tuple(_bind_formula(arg, lookup) for arg in node.args)
        if name == "tostring" and args:
            if len(args) == 1 and args[0].operation == "serialize":
                return args[0]
            return _expr("formula_string", *args, value=-1 if is_predicate(node.args[0]) else 1)
        if name == "replace" and len(args) == 3 and args[1].operation == "literal":
            return _replace_text(args[0], args[1].value, args[2])
        return _expr("function", *args, value=name)
    raise UnsupportedLowering(f"Unsupported Action formula node: {type(node).__name__}")


def emit_binding_expression(expression: BindingExpression | dict, parameter_names: Mapping[str, str],
                            *, required_helpers=None) -> str:
    """Render Python and optionally collect the named functions the expression calls."""
    expr = BindingExpression.from_dict(expression) if isinstance(expression, dict) else expression
    op, args, value = expr.operation, expr.arguments, expr.value

    def render(item):
        return emit_binding_expression(item, parameter_names, required_helpers=required_helpers)

    def call(function, *arguments):
        if required_helpers is not None:
            required_helpers[function.__name__] = function
        return f"{function.__name__}({', '.join(arguments)})"

    if op == "literal":
        return repr(value)
    if op == "parameter":
        return parameter_names[value]
    if op in {"bool", "xml_bool"}:
        child, = args
        if child.operation == "serialize" and child.value == "boolean":
            return f"bool({render(child.arguments[0])})"
        if child.operation == "choose":
            test, yes, no = child.arguments
            return f"({render(_truth(yes, xml=op == 'xml_bool'))} if {render(test)} else {render(_truth(no, xml=op == 'xml_bool'))})"
        code = render(child)
        if op == "xml_bool":
            return f"(str({code}).casefold() in ('true', '1'))"
        return f"(lambda value: value.casefold() == 'true' if isinstance(value, str) else bool(value))({code})"
    rendered = [render(arg) for arg in args]
    if op == "serialize":
        return f"(lambda value: '' if value is None else str(value))({rendered[0]})"
    if op == "format_list":
        start, separator, end = value
        return f"(lambda values: {start!r} + {separator!r}.join(map(str, values)) + {end!r} if values else '')({rendered[0]})"
    if op == "csv_list":
        return call(serialize_action_list, rendered[0])
    if op == "concat":
        return "(" + " + ".join(rendered) + ")"
    if op == "replace":
        return f"({rendered[0]}).replace({rendered[1]}, {rendered[2]})"
    if op == "choose":
        return f"({rendered[1]} if {rendered[0]} else {rendered[2]})"
    if op in {"not", "negate"}:
        return f"({'not ' if op == 'not' else '-'}{rendered[0]})"
    if op in {"and", "or"}:
        return f"({rendered[0]} {op} {rendered[1]})"
    if op == "compare":
        return call(compare_values, *rendered, repr(value))
    if op == "arithmetic":
        if value in {"-", "*"}:
            return call(subtract_or_multiply, *rendered, repr(value))
        function = {"+": add_nullable, "/": divide, "%": modulo, "^": pow_number}[value]
        return call(function, *rendered)
    if op == "formula_string":
        return call(FUNCTION_REGISTRY["TOSTRING"], *rendered, f"boolean_sign={value}")
    if op == "cell_text":
        return call(normalize_cell_text, rendered[0])
    if op == "text_rows":
        return call(parse_text_action_rows, rendered[0])
    if op == "field_list":
        tool, tag = value
        return call(build_action_field_list, repr(tool), repr(tag), rendered[0])
    if op == "select_states":
        return call(apply_select_field_states, *rendered, repr(value))
    if op == "field_names":
        names = call(_field_list, rendered[0])
        if value == "UniqueFields":
            return names
        return f"[{{'field': field, 'selected': True}} for field in {names}]"
    if op == "function":
        if value in _CLOCK_FUNCTIONS and not args:
            return call(FUNCTION_REGISTRY[value.upper()], parameter_names.get("__as_of__", "None"))
        if value == "fileexists":
            raise UnsupportedLowering(f"Action formula needs access to runtime context: {value}")
        function = FUNCTION_REGISTRY.get(value.upper())
        if function is not None:
            return call(function, *rendered)
        raise UnsupportedLowering(f"Unsupported Action formula function: {value}")
    if op == "validate":
        return call(validate_action, rendered[0], repr(value))
    raise UnsupportedLowering(f"Unsupported binding expression: {op}")


def validate_action(predicate, message):
    if predicate:
        raise ValueError(message)


def serialize_action_list(value):
    """Serialize an ordinary list in the native Action answer format."""
    stream = io.StringIO()
    csv.writer(stream, lineterminator="").writerow(value)
    return stream.getvalue()


def build_action_field_list(tool, tag, payload):
    """Validate a native subtree and project it to the tool's configuration list."""
    records = parse_action_field_list(tag, payload)
    if tag in {"Fields", "UniqueFields"}:
        return [record.get("name", record.get("field")) for record in records if record.get("selected", True)]
    if tag == "SortInfo":
        return [{"field": record["field"], "order": record.get("order", "Ascending")} for record in records]
    if tag == "SelectFields":
        result = []
        for record in records:
            source = record["field"]
            rename = source
            if tool == "Join":
                prefix = record.get("input", "")
                if prefix and source.startswith(prefix):
                    rename = source.removeprefix(prefix)
                elif source.startswith(("Left_", "Right_")):
                    rename = source.split("_", 1)[1]
            entry = {"source": source, "rename": record.get("rename", rename), "selected": record.get("selected", True)}
            if tool == "Join":
                entry["input"] = record.get("input", "")
            if tool == "Select":
                entry["forced"] = record.get("forced", False)
            if tool == "Select" or tool == "Join" and "type" in record:
                entry.update(dtype=record.get("type"), size=record.get("size"))
            result.append(entry)
        return result
    if tag == "SummarizeFields":
        result = []
        for record in records:
            entry = {"field": record["field"], "action": record["action"], "rename": record.get("rename", record["field"])}
            for source, dest in (("Concat_Start", "concat_start"), ("Separator", "separator"), ("Concat_End", "concat_end")):
                value = record.get(source, "")
                entry[dest] = "" if value == "{}" else value.replace("\\r", "\r").replace("\\n", "\n").replace("\\t", "\t").replace("\\s", " ")
            for native, key in (("Percentile", "percentile"), ("IgnoreNulls", "ignore_nulls")):
                if key in record or native in record:
                    entry[key] = record.get(key, record.get(native))
            result.append(entry)
        return result
    raise ValueError(f"UpdateRawXml has unsupported generated subtree: {tag}")


def apply_select_field_states(fields, answer, tool="Select"):
    """Apply native UpdateSelect field states without changing existing metadata."""
    states = select_field_states(answer)
    result = []
    for field in fields:
        record = dict(field)
        name = record["source"]
        if not name.startswith("*"):
            record["selected"] = states.pop(name, False)
        result.append(record)
    for name, flag in states.items():
        if not name.startswith("*"):
            rename = name.removeprefix("Left_").removeprefix("Right_") if tool == "Join" else name
            record = {"source": name, "rename": rename, "selected": flag}
            if tool == "Select":
                record.update(dtype=None, forced=False, size=None)
            elif tool == "Join":
                record["input"] = ""
            result.append(record)
    return result


def _slot(node, dest, positions):
    """Project a native slot to the parser's existing normalized configuration path."""
    tool = node.tool_type
    path = dest.element_path
    attr = dest.attribute
    first, last = path[0], path[-1]
    if tool == "Formula" and path == ("FormulaFields", "FormulaField") and attr == "expression":
        return ("formula_fields", positions[-1], "expression"), "expression"
    if tool == "Filter" and path in {("Simple", "Operands", "Operand"), ("Operands", "Operand")} and not attr:
        config = node.config.get("normalized", node.config)
        if tuple(config.get("simple_operand_path", ())) != path:
            raise UnsupportedLowering(f"Action does not target the active Simple Filter operand: {dest.path}")
        return ("simple_operand",), "simple_operand"
    if tool == "TextInput" and path == ("Fields", "Field") and attr == "name":
        return ("fields", positions[-1]), "option"
    if tool == "TextInput" and path == ("Data",) and dest.write_to == "subtree":
        return ("rows",), "text_rows"
    if tool == "TextInput" and path == ("Data", "r", "c") and not attr:
        return ("rows", positions[1], positions[2]), "cell"
    if tool in {"ToolContainer", "ControlContainer"} and path == ("Disabled",) and attr == "value":
        return ("disabled",), "disabled"
    if tool == "Detour" and path == ("DetourRight",) and attr == "value":
        return ("detour_right",), "detour"
    if dest.write_to == "subtree" and (
        tool == "Select" and path == ("SelectFields",)
        or tool in {"Join", "JoinMultiple"} and path == ("SelectConfiguration", "Configuration", "SelectFields")
    ):
        return ("select_fields",), "select"
    if tool == "Select" and path == ("SelectFields", "SelectField") and attr == "type":
        return ("select_fields", positions[-1], "dtype"), "option"
    if tool == "Unique" and path == ("UniqueFields",) and dest.write_to == "subtree":
        return ("unique_fields",), "field_list"
    if first == "SummarizeFields" and tool == "Summarize" and path == (first,):
        return ("summarize_fields",), "field_list"
    if first == "SortInfo" and tool == "Sort":
        if path == (first,):
            return (("sort_locale",), "option") if attr == "locale" else (("sort_fields",), "field_list")
        if path == ("SortInfo", "Field") and attr in {"field", "order"}:
            return ("sort_fields", positions[-1], attr), "option"
    if first == "Fields" and tool == "MultiFieldFormula" and path == (first,):
        return ("fields",), "field_list"
    if tool in {"DbFileInput", "DbFileOutput", "DynamicInput"}:
        prefix = ("input_configuration",) if tool == "DynamicInput" else ()
        file_path = path[2:] if prefix and path[:2] == ("InputConfiguration", "Configuration") else path
        if file_path == ("File",):
            if attr == "FileFormat":
                return (*prefix, "file_attributes", attr), "file_format"
            if attr:
                return (*prefix, "file_attributes", attr), "option"
            return (*prefix, "file"), "dynamic_template" if prefix else "file"
        if file_path and file_path[0] == "FormatSpecificOptions" and len(file_path) > 1:
            return (*prefix, "format_specific_options", *file_path[1:], *(("attributes", attr) if attr else ())), "option"
    if tool == "Directory" and first in {"Directory", "FileSpec", "IncludeSubDirs"} and len(path) == 1:
        return ({"Directory": "directory", "FileSpec": "file_spec", "IncludeSubDirs": "include_subdirs"}[first],), "option"
    if tool == "LockInInput" and path == ("Query",) and not attr:
        config = node.config.get("normalized", node.config)
        return (("query",) if "query" in config else ("Query",)), "scalar"
    if tool == "RunCommand" and first in {"ProgramName", "Arguments", "WorkingDir"} and len(path) == 1 and not attr:
        return ({"ProgramName": "program_name", "Arguments": "arguments", "WorkingDir": "working_dir"}[first],), "command"
    if tool == "BlobConvert" and len(path) == 1 and not attr:
        config = node.config.get("normalized", node.config)
        prefix = "to_" if config.get("to_blob") else "from_"
        if first.startswith(prefix):
            key = {"Field": "field", "Mode": "mode", "textCodePage": "text_code_page"}.get(first.removeprefix(prefix))
            if key:
                return (key,), "option"
    if tool == "Sample" and path == ("Value",) and not attr:
        config = node.config.get("normalized", node.config)
        active = {"First": "NNumber", "NPercent": "NPercent"}.get(config.get("mode"))
        if active and dest.index[-1] == ("name", active):
            return ("n",), "option"
    if tool == "BlobInput" and attr == "value" and len(path) == 1:
        key = {"ModifyFilename_StopOnError": "stop_on_error", "SplitBlobs": "split_blobs"}.get(first)
        if key:
            return (key,), "native_bool"
    if not attr and (key := _SCALAR_SLOTS.get(tool, {}).get(path)):
        return (key,), "file" if key in {"output_file", "file_name"} else "option"
    from alteryx2python.generator.wireless_questions import expression_slots

    for key, _ in expression_slots(node):
        if len(key) == 1 and key[0].replace("_", "").casefold() == last.replace("_", "").casefold():
            return key, "expression"
    raise UnsupportedLowering(f"Action changes unsupported configuration {tool}/{dest.path.partition('/')[2]}")


_SCALAR_SLOTS = {
    "DateTime": {("Format",): "format_choice", ("CustomFormat",): "custom_format"},
    "Email": {("Subject",): "subject"},
    "PortfolioComposerRender": {("OutputFile",): "output_file"},
    "BlobInput": {("FileName",): "file_name", ("ModifyMethod",): "modify_method",
                  ("ModifyFilename_Field",): "modify_filename_field", ("BlobChunkSize",): "blob_chunk_size"},
    "BlobOutput": {("FileName",): "file_name", ("ModifyMethod",): "modify_method",
                   ("ModifyFilename_Field",): "modify_filename_field", ("BlobField",): "blob_field"},
    "Sample": {("Mode",): "mode", ("N",): "n"},
}


def lower_action_bindings(root, analysis, workflow, answers, dynamic_names):
    """Compose ordered writes into configuration descriptors without answer probes."""
    nodes = {node.node_id: node for node in workflow.nodes}
    questions = {q.name: q for q in analysis.questions}
    initial, native_targets, validation = {}, {}, []

    def answer(name):
        if name not in answers:
            raise UnsupportedLowering(f"Action variable has no bound question: {name!r}")
        return _expr("parameter", value=name) if name in dynamic_names else _literal(answers[name])

    def formula(text, aliases, previous=None, *, data_scope=False):
        wire = dict(aliases)
        if len(wire) != len(aliases):
            raise UnsupportedLowering("Duplicate Action question connection")

        def lookup(alias):
            if alias == "Destination" and previous is not None:
                return previous
            if alias == "__action_input__" and len(aliases) == 1:
                return answer(aliases[0][1])
            name = wire.get(alias, alias)
            if name not in questions:
                name = name.removeprefix("Question.")
            value = answer(name)
            q = questions[name]
            if data_scope:
                return value
            if q.kind == "ListBox":
                value = _expr("format_list", value, value=q.list_format) if q.list_format is not None else _expr("csv_list", value)
            if q.kind in {"BooleanGroup", "CheckBoxGroup", "CheckBox", "RadioGroup", "RadioButtonGroup", "RadioButton"}:
                if alias.startswith("#"):
                    return _expr("serialize", value, value="boolean")
            if alias.startswith("#") or q.kind in {"TextBox", "QuestionTextBox", "DropDown", "Date", "FileBrowse", "FolderBrowse"}:
                return _serialized(value)
            return value

        return _bind_formula(parse_expression(text.replace("{{INPUT}}", "[__action_input__]")), lookup)

    def walk(writes, state, guard):
        state = dict(state)
        for write in writes:
            if action_uses_file_exists(write):
                continue
            if isinstance(write, ConditionalWrites):
                condition = _truth(formula(write.expression, write.aliases))
                yes = walk(write.true_writes, state, _expr("and", guard, condition))
                no = walk(write.false_writes, state, _expr("and", guard, _expr("not", condition)))
                state = {key: _choose(condition, yes.get(key, initial[key]), no.get(key, initial[key]))
                         for key in dict.fromkeys((*yes, *no))}
                continue
            if write.blocker:
                raise UnsupportedLowering(write.blocker)
            if write.operation == "validate_error":
                predicate = _expr("and", guard, _truth(formula(write.expression, write.aliases)))
                validation.append(_expr("validate", predicate, value=write.message))
                continue
            dest = write.destination
            targets = dest.indexed_targets(root)
            if write.mode in {"UpdateValue", "UpdateValueReplace", "UpdateValueFormula"}:
                targets = targets[:1]
            if len(targets) != 1:
                raise UnsupportedLowering(f"Action requires one structural destination: {dest.path}")
            (element, positions), = targets
            path, kind = _slot(nodes[dest.target_id], dest, positions)
            if write.mode == "UpdateRawXml" and kind not in {"select", "field_list", "text_rows"}:
                raise UnsupportedLowering(f"UpdateRawXml has unsupported subtree: {dest.path}")
            if kind == "file_format" and (nodes[dest.target_id].tool_type == "DynamicInput"
                                          or write.operation == "replace_substring"):
                raise UnsupportedLowering(f"FileFormat Action requires an exact file-tool scalar: {dest.path}")
            if kind == "simple_operand":
                # Only the one operand used by the supported Simple modes may vary.
                operand_parent = replace(dest, element_path=dest.element_path[:-1], index=dest.index[:-1])
                parent, = operand_parent.targets(root)
                if len(parent.findall("Operand")) != 1:
                    raise UnsupportedLowering(f"Simple Filter Action requires one operand: {dest.path}")
            if kind in {"cell", "text_rows"} and any(
                other_id == dest.target_id and {other_kind, kind} == {"cell", "text_rows"}
                for other_id, _, other_kind in native_targets
            ):
                raise UnsupportedLowering("Text Input whole Data and cell Actions require separate destinations")
            if path[0] == "select_fields" and any(
                other_id == dest.target_id and other_path[0] == "select_fields"
                and (len(path) == 1) != (len(other_path) == 1)
                for other_id, other_path, _ in native_targets
            ):
                raise UnsupportedLowering("Select whole field list and individual field Actions cannot be combined")
            key = dest.target_id, path, kind
            native_targets.setdefault(key, dest.path)
            old = element.get(dest.attribute, "") if dest.attribute else element.text or ""
            if dest.write_to == "subtree":
                old += "".join(ET.tostring(child, encoding="unicode") for child in element)
            initial.setdefault(key, _literal(old))
            previous = state.get(key, initial[key])
            if write.mode in {"UpdateRawXml", "UpdateValueFormula", "Dynamic", "EditExpression"}:
                value = formula(write.expression, write.aliases, previous)
            else:
                variable = write.variable or (write.aliases[0][1] if len(write.aliases) == 1 else "")
                name = dict(write.aliases).get(variable, variable)
                value = answer(name)
                q = questions[name]
                if q.kind == "ListBox" and write.mode not in {"UpdateSelect", "UpdateFieldList"}:
                    value = _expr("format_list", value, value=q.list_format) if q.list_format is not None else _expr("csv_list", value)
            if write.mode == "UpdateSelect":
                value = _expr("select_states", previous, value)
            elif write.mode == "UpdateFieldList":
                value = _expr("field_names", value, value=element.tag)
            else:
                value = _serialized(value)
            if write.operation == "replace_substring":
                value = _replace_text(previous, write.replace_text, value)
            if write.mode == "UpdateRawXml" and value.operation == "literal" and kind != "text_rows":
                parse_action_field_list(element.tag, value.value)
            if write.mode == "Dynamic" and kind in {"disabled", "detour"}:
                value = _serialized(_truth(value, xml=True))
            state[key] = value
        return state

    for dest, predicate in analysis.scoped_scalar_destinations.items():
        path, kind = _slot(nodes[dest.target_id], dest, (0,))
        key = dest.target_id, path, kind
        aliases = tuple(analysis.scoped_references[dest.target_id].items())
        initial[key] = _serialized(_truth(formula(predicate, aliases, data_scope=True)))
        native_targets[key] = dest.path
    result = []
    for (node_id, path, kind), value in walk(analysis.actions, initial, _literal(True)).items():
        if not value.parameters:
            continue
        native = native_targets[node_id, path, kind]
        if kind == "select" and nodes[node_id].tool_type == "JoinMultiple":
            raise UnsupportedLowering(f"Dynamic Join Multiple field projection is unsupported: {native}")
        if kind in {"disabled", "detour", "native_bool"}:
            value = _truth(value, xml=True)
        elif kind == "cell":
            value = _expr("cell_text", value)
        elif kind == "text_rows":
            value = _expr("text_rows", value)
        elif kind in {"select", "field_list"}:
            tag = native.rsplit("/", 1)[-1].split("[", 1)[0]
            value = _lower_field_list(value, nodes[node_id].tool_type, tag)
        if kind == "native_bool":
            kind = "option"
        result.append(ConfigurationBinding(node_id, path, kind, value, native))
    return result, validation


def _lower_field_list(value, tool, tag):
    if value.operation == "choose":
        test, yes, no = value.arguments
        return _choose(test, _lower_field_list(yes, tool, tag), _lower_field_list(no, tool, tag))
    if value.operation == "select_states":
        base, states = value.arguments
        return _expr("select_states", _lower_field_list(base, tool, tag), states, value=tool)
    if value.operation == "field_names":
        return value
    if value.operation == "literal":
        return _literal(build_action_field_list(tool, tag, value.value))
    return _expr("field_list", value, value=(tool, tag))


def bind_expression_references(node, replacements):
    """Replace only parsed field references (never lookalikes inside strings)."""
    return _rewrite_ast(node, lambda item: replacements.get(item.name, item) if isinstance(item, FieldReference) else item)


def _rewrite_ast(node, rewrite):
    children = {}
    for field in fields(node):
        value = getattr(node, field.name)
        if isinstance(value, ExpressionNode):
            children[field.name] = _rewrite_ast(value, rewrite)
        elif isinstance(value, list) and all(isinstance(child, ExpressionNode) for child in value):
            children[field.name] = [_rewrite_ast(child, rewrite) for child in value]
    return rewrite(replace(node, **children) if children else node)


_QUESTION_TEXT = re.compile(r"(?<!\[)%Question\.([^%]+)%", re.I)


def question_text_binding(text, values):
    """Return a text template for declared percent-delimited Question tokens."""
    parts = []
    start = 0
    for match in _QUESTION_TEXT.finditer(text):
        if match[1] not in values:
            continue
        parts.extend((_literal(text[start:match.start()]), _serialized(values[match[1]])))
        start = match.end()
    return _text_join(*parts, _literal(text[start:]))


_STRING_QUESTIONS = {"TextBox", "QuestionTextBox", "DropDown", "Date", "FileBrowse", "FolderBrowse"}
_BOOLEAN_QUESTIONS = {"BooleanGroup", "CheckBox", "CheckBoxGroup", "RadioButton", "RadioGroup", "RadioButtonGroup"}
_SCALAR_OPERAND_QUESTIONS = {"NumericUpDown", "ControlParam"} | _BOOLEAN_QUESTIONS


def _cannot_contain_token(part, token_text, questions):
    raw = part.arguments[0] if part.operation in {"serialize", "formula_string"} and len(part.arguments) == 1 else part
    if raw.operation != "parameter" or raw.value not in questions:
        return False
    question = questions[raw.value]
    if question.kind in {"NumericUpDown", "ControlParam"} and re.search(r"[^0-9eE+.-]", token_text):
        return True
    if question.kind in _BOOLEAN_QUESTIONS and token_text not in "True" and token_text not in "False":
        return True
    if question.choices and all(token_text not in str(choice) for choice in question.choices):
        return True
    return False


def _string_part_expr(part, questions):
    raw = part.arguments[0] if part.operation in {"serialize", "formula_string"} and len(part.arguments) == 1 else part
    if raw.operation == "parameter" and raw.value in questions and questions[raw.value].kind in _STRING_QUESTIONS:
        return raw
    if part.operation == "function" and part.value.casefold() == "replace":
        return part
    return None


def _replacement_string_expr(expr, questions):
    if expr.operation == "literal":
        return _literal(_serialize(expr.value))
    raw = expr.arguments[0] if expr.operation in {"serialize", "formula_string"} and len(expr.arguments) == 1 else expr
    if raw.operation == "parameter" and raw.value in questions:
        kind = questions[raw.value].kind
        if kind in _STRING_QUESTIONS:
            return raw
        if kind in _BOOLEAN_QUESTIONS:
            return _choose(raw, _literal("True"), _literal("False"))
    return _serialized(expr)


def _uses_text_operand(ast, questions):
    if isinstance(ast, ParameterExpression):
        return questions[ast.name].kind not in _SCALAR_OPERAND_QUESTIONS
    if isinstance(ast, FunctionExpression) and ast.name.casefold() == "replace":
        return True
    for field in fields(ast):
        value = getattr(ast, field.name)
        if isinstance(value, ExpressionNode) and _uses_text_operand(value, questions):
            return True
        if isinstance(value, list) and any(
            isinstance(item, ExpressionNode) and _uses_text_operand(item, questions) for item in value
        ):
            return True
    return False


def _expression_text_template(expression, questions):
    if expression.operation != "replace":
        return expression
    base, token, replacement = expression.arguments
    base = _expression_text_template(base, questions)
    if token.operation != "literal" or not isinstance(token.value, str) or not token.value or base.operation != "concat":
        return expression
    token_text = token.value
    args = base.arguments
    # Ensure no match of token_text can cross the boundary between adjacent segments.
    for idx, part in enumerate(args):
        if part.operation == "literal":
            continue
        if idx > 0:
            left = args[idx - 1]
            if left.operation != "literal":
                return expression
            if any(left.value.endswith(token_text[:k]) for k in range(1, len(token_text))):
                return expression
        if idx + 1 < len(args):
            right = args[idx + 1]
            if right.operation != "literal":
                return expression
            if any(right.value.startswith(token_text[k:]) for k in range(1, len(token_text))):
                return expression
    replacement_text = _replacement_string_expr(replacement, questions)
    parts = []
    for part in args:
        if part.operation == "literal":
            updated = _replace_text(part, token_text, replacement)
            parts.extend(updated.arguments if updated.operation == "concat" else (updated,))
        elif _cannot_contain_token(part, token_text, questions):
            parts.append(part)
        elif (str_part := _string_part_expr(part, questions)) is not None:
            parts.append(_expr("function", str_part, _literal(token_text), replacement_text, value="Replace"))
        else:
            return expression
    return _text_join(*parts)


def binding_data_expression(expression, questions):
    """Translate a structural expression-text template to the existing data AST."""
    if expression.operation == "choose":
        test, yes, no = expression.arguments
        return ConditionalExpression(_scalar_ast(test), binding_data_expression(yes, questions),
                                     binding_data_expression(no, questions))
    expression = _expression_text_template(expression, questions)
    parts = expression.arguments if expression.operation == "concat" else (expression,)
    literal_text = "".join(str(part.value) for part in parts if part.operation == "literal")
    text, placeholders = [], {}
    for part in parts:
        if part.operation == "literal":
            text.append(str(part.value))
            continue
        raw = part.arguments[0] if part.operation in {"serialize", "formula_string"} and len(part.arguments) == 1 else part
        try:
            ast = _scalar_ast(raw)
        except UnsupportedLowering as exc:
            raise UnsupportedLowering("Action produces dynamic expression text, not a scalar expression template") from exc
        marker = f"__app_action_value_{len(placeholders)}__"
        while marker in literal_text:
            marker += "_"
        placeholders[marker] = ast
        text.append(marker)
    template = "".join(text)
    if not placeholders:
        return parse_expression(template)

    # Outside a string, a placeholder represents one AST operand. Inside a
    # string, it represents one part of the literal, never a new field name.
    markers = re.compile("|".join(map(re.escape, placeholders)))
    lexical = re.compile(r'//[^\n]*|/\*.*?\*/|"[^"]*"|\'[^\']*\'|\[[^\]]*\]', re.S)
    cursor, chunks = 0, []
    for match in lexical.finditer(template):
        chunks.append(markers.sub(lambda item: "[" + item[0] + "]", template[cursor:match.start()]))
        chunks.append(match[0])
        cursor = match.end()
    chunks.append(markers.sub(lambda item: "[" + item[0] + "]", template[cursor:]))

    def lower(node):
        if isinstance(node, FieldReference):
            if node.name in placeholders:
                operand = placeholders[node.name]
                if _uses_text_operand(operand, questions):
                    raise UnsupportedLowering("Text answer changes data expression structure")
                return operand
            if markers.search(node.name):
                raise UnsupportedLowering("Action changes the name of a data expression field")
        if isinstance(node, LiteralExpression) and isinstance(node.value, str) and markers.search(node.value):
            start = 0
            result = LiteralExpression("")
            for match in markers.finditer(node.value):
                if match.start() > start:
                    result = BinaryExpression(result, "+", LiteralExpression(node.value[start:match.start()]))
                operand = placeholders[match[0]]
                if not (
                    isinstance(operand, ParameterExpression) and questions[operand.name].kind in (
                        _STRING_QUESTIONS | {"ControlParam"}
                    )
                    or isinstance(operand, FunctionExpression) and operand.name.casefold() == "replace"
                ):
                    operand = FunctionExpression("ToString", [operand])
                result = operand if result == LiteralExpression("") else BinaryExpression(result, "+", operand)
                start = match.end()
            if start < len(node.value):
                result = BinaryExpression(result, "+", LiteralExpression(node.value[start:]))
            return result
        return node

    return _rewrite_ast(parse_expression("".join(chunks)), lower)


def _scalar_ast(expr):
    op, args = expr.operation, expr.arguments
    if op == "literal":
        return LiteralExpression(expr.value)
    if op == "parameter":
        return ParameterExpression(expr.value)
    if op in {"bool", "xml_bool"}:
        child, = args
        return _scalar_ast(child.arguments[0] if child.operation == "serialize" and child.value == "boolean" else child)
    if op == "choose":
        return ConditionalExpression(*map(_scalar_ast, args))
    if op in {"not", "negate"}:
        return UnaryExpression("!" if op == "not" else "-", _scalar_ast(args[0]))
    if op in {"and", "or", "compare", "arithmetic"}:
        return BinaryExpression(_scalar_ast(args[0]), expr.value or op.upper(), _scalar_ast(args[1]))
    if op == "serialize":
        return FunctionExpression("ToString", [_scalar_ast(args[0])])
    if op == "function":
        return FunctionExpression(expr.value, list(map(_scalar_ast, args)))
    raise UnsupportedLowering(f"Cannot embed {op} in a data expression")


def legacy_parameter_binding(binding):
    """Adapt exact projections to the pre-Wave-2 metadata contract."""
    expr = binding.expression
    if expr.operation == "cell_text":
        expr = expr.arguments[0]
    if expr.operation in {"xml_bool", "select_states"}:
        expr = expr.arguments[-1]
    if expr.operation == "serialize":
        expr = expr.arguments[0]
    prefix = suffix = ""
    if expr.operation == "concat" and binding.kind == "file":
        args = list(expr.arguments)
        if args[0].operation == "literal":
            prefix = args.pop(0).value
        if args and args[-1].operation == "literal":
            suffix = args.pop().value
        if len(args) == 1:
            expr = args[0]
            if expr.operation == "serialize":
                expr = expr.arguments[0]
    if (expr.operation != "parameter"
            or binding.kind not in {"file", "dynamic_template", "command", "cell", "detour", "disabled", "select"}
            or binding.kind == "select" and binding.expression.operation != "select_states"):
        return None
    legacy = {"node_id": binding.node_id, "path": list(binding.path), "name": expr.value, "kind": binding.kind}
    if binding.kind == "file" and (prefix or suffix):
        legacy.update(prefix=prefix, suffix=suffix)
    return legacy
