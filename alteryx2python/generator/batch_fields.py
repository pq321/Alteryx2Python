"""Lower a field-selection Action guarded by a bypass Detour."""

from __future__ import annotations

from alteryx2python.expressions.ast import (
    BinaryExpression,
    ConditionalExpression,
    FieldReference,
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
    prepared = prepare_workflow(workflow, {**answers, control: '<Field name="__field_probe__" />'})
    node = next(item for item in prepared.nodes if item.node_id == formula)
    cfg = node.config.get("normalized", node.config)
    if (cfg.get("fields") != ["__field_probe__"] or cfg.get("copy_output") or cfg.get("change_field_type")
            or cfg.get("field_type", "").casefold() != "all"):
        return None
    cfg.pop("fields")
    node.metadata["batch_field_selector"] = (control, route_action)
    return prepared, {}, [{"name": control, "kind": "ControlParam", "default": "", "required": False}]
