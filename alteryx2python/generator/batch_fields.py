"""Lower a field-selection Action guarded by a bypass Detour."""

from __future__ import annotations

from alteryx2python.expressions.ast import (
    BinaryExpression,
    ConditionalExpression,
    FieldReference,
    FunctionExpression,
    LiteralExpression,
)
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.runtime.app_config import INTERFACE, _value, _wired_questions, prepare_workflow


def prepare_field_batch(workflow, root, answers, controls):
    """Isolate the selector when its inactive arm is a literal passthrough."""
    if len(controls) != 1:
        return None
    control = controls[0]
    body = [node for node in workflow.nodes if node.tool_type not in INTERFACE]
    by_type = {node.tool_type: node.node_id for node in body}
    if len(body) != 5 or set(by_type) != {"MacroInput", "MultiFieldFormula", "Detour", "DetourEnd", "MacroOutput"}:
        return None
    source = by_type["MacroInput"]
    formula = by_type["MultiFieldFormula"]
    detour = by_type["Detour"]
    end = by_type["DetourEnd"]
    output = by_type["MacroOutput"]
    edges = {(edge.source_node_id, edge.source_anchor, edge.target_node_id, edge.target_anchor)
             for edge in workflow.edges if edge.source_node_id in by_type.values() and edge.target_node_id in by_type.values()}
    if edges != {
        (source, "Output", detour, "Input"), (detour, "Left", formula, "Input"),
        (formula, "Output", end, "Left"), (detour, "Right", end, "Right"),
        (end, "Output", output, "Input"),
    }:
        return None

    actions = root.find("Properties/RuntimeProperties/Actions")
    if actions is None or any(node.tag == "Condition" for node in actions.iter()):
        return None
    field_action = route_action = None
    for action in actions.iter("Action"):
        path = _value(action, "Destination")
        wiring = dict(_wired_questions(root, action))
        if control not in wiring.values() and _value(action, "Variable") != control:
            if path != f"{formula}/Expression" or _value(action, "Type") != "UpdateValue":
                return None
            continue
        expression = parse_expression(_value(action, "Expression"))
        if path == f"{formula}/Fields" and _value(action, "Type") == "UpdateRawXml":
            if (_value(action, "OuterXml", "false").lower() == "true" or field_action is not None
                    or not isinstance(expression, FieldReference) or wiring.get(expression.name) != control):
                return None
            field_action = action
        elif path == f"{detour}/DetourRight/@value" and _value(action, "Type") == "UpdateValueFormula":
            if (route_action is not None or not isinstance(expression, ConditionalExpression)
                    or expression.true_value != LiteralExpression("True")
                    or expression.false_value != LiteralExpression("False")
                    or not isinstance(test := expression.condition, BinaryExpression)
                    or test.operator not in {"=", "=="}
                    or not isinstance(test.left, FieldReference) or wiring.get(test.left.name) != control
                    or not isinstance(test.right, LiteralExpression) or not isinstance(test.right.value, str)):
                return None
            route_action = test.right.value
        else:
            return None
    if field_action is None or route_action is None:
        return None

    # The arbitrary control payload is used only as a list of field names.
    prepared = prepare_workflow(workflow, {**answers, control: '<Field name="__field_probe__" />'}, static=True)
    node = next(item for item in prepared.nodes if item.node_id == formula)
    cfg = node.config.get("normalized", node.config)
    if (cfg.get("fields") != ["__field_probe__"] or cfg.get("copy_output") or cfg.get("change_field_type")
            or cfg.get("field_type", "").casefold() != "all"):
        return None
    cfg.pop("fields")
    node.metadata["batch_field_selector"] = (control, route_action)
    return prepared, {}, [{"name": control, "kind": "ControlParam", "default": "", "required": False}]


def prepare_schema_batch(workflow, root, answers, controls):
    """Bind record-valued field lists and guarded unary field transformations."""
    actions = root.find("Properties/RuntimeProperties/Actions")
    if actions is None or any(node.tag == "Condition" for node in actions.iter()):
        return None
    nodes = {node.node_id: node for node in workflow.nodes}
    selections = {}
    fields = {}
    routes = {}
    for action in actions.iter("Action"):
        node_id, sep, target = _value(action, "Destination").partition("/")
        if not sep or node_id not in nodes:
            return None
        kind = nodes[node_id].tool_type
        mode = _value(action, "Type")
        wiring = dict(_wired_questions(root, action))
        used = set(wiring.values()) & set(controls)
        if not used and _value(action, "Variable") not in controls:
            if (kind, target, mode) != ("MultiFieldFormula", "Expression", "UpdateValue"):
                return None
            continue
        if len(used) != 1 or node_id in selections | fields | routes:
            return None
        control, = used
        if mode not in {"UpdateRawXml", "UpdateValueFormula"}:
            return None
        expression = parse_expression(_value(action, "Expression"))
        if mode == "UpdateRawXml" and _value(action, "OuterXml", "false").casefold() != "true":
            replacements = []
            while isinstance(expression, FunctionExpression) and expression.name.casefold() == "replace":
                if len(expression.args) != 3:
                    return None
                operand, old, new = expression.args
                if not all(isinstance(item, LiteralExpression) and isinstance(item.value, str) for item in (old, new)):
                    return None
                replacements.insert(0, (old.value, new.value))
                expression = operand
            if not isinstance(expression, FieldReference) or wiring.get(expression.name) != control:
                return None
            if (kind, target) == ("Select", "SelectFields"):
                selections[node_id] = (control, replacements)
            elif (kind, target) == ("MultiFieldFormula", "Fields") and not replacements:
                fields[node_id] = control
            else:
                return None
        elif (kind, target, mode) == ("Detour", "DetourRight/@value", "UpdateValueFormula"):
            if not isinstance(expression, ConditionalExpression):
                return None
            test = expression.condition
            if (expression.true_value != LiteralExpression("True") or expression.false_value != LiteralExpression("False")
                    or not isinstance(test, BinaryExpression) or test.operator not in {"=", "=="}
                    or not isinstance(test.left, FieldReference) or wiring.get(test.left.name) != control
                    or not isinstance(test.right, LiteralExpression) or not isinstance(test.right.value, str)):
                return None
            routes[node_id] = (control, test.right.value)
        else:
            return None

    if not selections:
        return None
    transform_nodes = set(selections) | set(fields)
    data_nodes = transform_nodes | set(routes) | {
        node_id for node_id, node in nodes.items() if node.tool_type in {"DetourEnd", "MacroInput", "MacroOutput"}
    }
    incoming = {node_id: [] for node_id in data_nodes}
    outgoing = {node_id: [] for node_id in data_nodes}
    for edge in workflow.edges:
        source = nodes[edge.source_node_id]
        target = nodes[edge.target_node_id]
        if source.tool_type in INTERFACE or target.tool_type in INTERFACE:
            continue
        if source.node_id not in data_nodes or target.node_id not in data_nodes:
            return None
        outgoing[source.node_id].append(edge)
        incoming[target.node_id].append(edge)

    bypasses = {}
    for route, (control, sentinel) in routes.items():
        exits = {edge.source_anchor: edge for edge in outgoing[route]}
        if len(outgoing[route]) != 2 or exits.keys() != {"Left", "Right"} or len(incoming[route]) != 1:
            return None
        left = exits["Left"]
        right = exits["Right"]
        end = right.target_node_id
        if right.target_anchor != "Right" or nodes[end].tool_type != "DetourEnd" or len(incoming[end]) != 2:
            return None
        while left.target_node_id != end:
            node_id = left.target_node_id
            if (node_id not in transform_nodes or node_id in bypasses or left.target_anchor != "Input"
                    or len(incoming[node_id]) != 1 or len(outgoing[node_id]) != 1):
                return None
            bypasses[node_id] = (control, sentinel)
            left = outgoing[node_id][0]
            if left.source_anchor != "Output":
                return None
        if left.target_anchor != "Left":
            return None
    if any(node_id not in bypasses or bypasses[node_id][0] != control for node_id, control in fields.items()):
        return None
    if set(controls) != set(fields.values()) | {control for control, _ in selections.values()}:
        return None
    if set(fields.values()) & {control for control, _ in selections.values()}:
        return None

    payloads = {control: '<Field name="__field_probe__" />' for control in fields.values()}
    payloads.update({
        control: '<SelectField field="__select_probe__" selected="True" />'
        for control, _ in selections.values()
    })
    prepared = prepare_workflow(workflow, {**answers, **payloads}, native_value_targets=True, static=True)
    for node in prepared.nodes:
        node_id = node.node_id
        cfg = node.config.get("normalized", node.config)
        if node_id in selections:
            if [entry["source"] for entry in cfg.get("select_fields", [])] != ["__select_probe__"]:
                return None
            node.metadata["batch_select_fields"] = selections[node_id]
        if node_id in fields:
            if (cfg.get("fields") != ["__field_probe__"] or cfg.get("copy_output") or cfg.get("change_field_type")
                    or cfg.get("field_type", "").casefold() != "all"):
                return None
            cfg.pop("fields")
            node.metadata["batch_field_selector"] = bypasses[node_id]
        if node_id in bypasses:
            node.metadata["batch_bypass"] = bypasses[node_id]
    return prepared, {}, [{"name": c, "kind": "ControlParam", "default": "", "required": False} for c in controls]
