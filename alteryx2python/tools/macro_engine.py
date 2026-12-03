"""Execution of ordinary local, static user macros through the canonical graph."""

from __future__ import annotations

import logging
from typing import Any
from xml.etree import ElementTree as ET

import pandas as pd

from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.unavailable import ToolUnavailableError


def normalize_batch_output_mode(mode):
    return {"allsame": "AllSame", "autobyname": "AutoByName", "autobypos": "AutoByPosition",
            "autobyposition": "AutoByPosition"}.get(mode.strip().casefold(), mode)


def macro_output(
    inputs: dict[str, pd.DataFrame], config: dict[str, Any], context: WorkflowContext
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("MacroOutput requires Input")
    outputs = {"Output": inputs["Input"].copy()}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        source_tool_id=config.get("source_tool_id"),
        tool_type="MacroOutput",
        inputs=inputs,
        outputs=outputs,
        status="success",
        config=config,
    )
    return outputs


def macro_boundary_input(
    inputs: dict[str, pd.DataFrame], config: dict[str, Any], context: WorkflowContext
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("Macro boundary has no bound Input")
    outputs = {"Output": inputs["Input"].copy()}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        source_tool_id=config.get("source_tool_id"),
        tool_type="MacroBoundaryInput",
        inputs=inputs,
        outputs=outputs,
        status="success",
        config=config,
    )
    return outputs


def execute_static_macro(
    inputs: dict[str, pd.DataFrame], config: dict[str, Any], context: WorkflowContext
) -> dict[str, pd.DataFrame]:
    from alteryx2python.parser.xml_parser import XmlWorkflowParser
    from alteryx2python.runtime.executor import run_workflow_graph
    from alteryx2python.generator.macro_sources import resolve_macro_path

    raw_path = str(config.get("macro_path", ""))
    if not raw_path:
        raise ToolUnavailableError(
            "Macro path was not preserved in the parsed workflow"
        )
    embedded = (context.runtime_config or {}).get("_embedded_macros", {})
    path = resolve_macro_path(raw_path, config.get("base_dir", "."), embedded)
    if path is None:
        raise ToolUnavailableError(f"Local macro file is unavailable: {raw_path}")
    stack = list((context.runtime_config or {}).get("macro_stack", []))
    if str(path) in stack:
        raise ToolUnavailableError(
            "Recursive/iterative macros require an iteration adapter"
        )
    root = (
        ET.fromstring(embedded[str(path)])
        if str(path) in embedded
        else ET.parse(path).getroot()
    )
    from alteryx2python.runtime.app_config import prepare_workflow, question_manifest
    from alteryx2python.parser.tool_parsers.common import as_list

    # Macro callers serialize question answers as <Value name="...">...</Value>.
    values = config.get("macro_answers", {})
    values = dict(values)
    for item in as_list(config.get("Value", [])):
        if isinstance(item, dict):
            attrs = item.get("attributes", item.get("@attributes", {}))
            name = attrs.get("name", item.get("@name"))
            if name:
                values[name] = item.get("text", item.get("#text", ""))
    runtime_props = root.find("./Properties/RuntimeProperties")
    batch = runtime_props.find("BatchMacro") if runtime_props is not None else None
    iterative = (
        runtime_props.find("IterativeMacro") if runtime_props is not None else None
    )
    names = {}
    for element in root.iter("Node"):
        cfg = element.find("Properties/Configuration")
        names[element.get("ToolID")] = (
            cfg.findtext("Name", "") if cfg is not None else ""
        )
    runs = []

    def once(bound_inputs, answers, *, schema_probe=False):
        macro = prepare_workflow(
            XmlWorkflowParser().parse_xml(embedded[str(path)], path)
            if str(path) in embedded
            else XmlWorkflowParser().parse(path),
            answers,
        )
        initial, outputs, active_nodes = {}, {}, []
        boundaries = [node for node in macro.nodes if node.tool_type == "MacroInput"]
        for node in macro.nodes:
            entry = node.metadata.get("catalog", {})
            if (entry.get("gui_only") and node.tool_type not in {'ToolContainer','ControlContainer'}) or node.tool_type in {
                "TextBox",
                "HtmlBox",
            }:
                continue
            if node.tool_type == "MacroInput":
                name = names.get(node.node_id) or "Input"
                bound = bound_inputs.get(name)
                if bound is None and len(boundaries) == 1 and len(bound_inputs) == 1:
                    bound = next(iter(bound_inputs.values()))
                if bound is None:
                    raise KeyError(f"Macro input is missing: {name}")
                node.tool_type = "MacroBoundaryInput"
                initial[node.node_id] = {"Input": bound}
            if node.tool_type == "MacroOutput":
                outputs[node.node_id] = names.get(node.node_id) or "Output"
            active_nodes.append(node)
        active_ids = {node.node_id for node in active_nodes}
        macro.nodes = active_nodes
        macro.edges = [
            edge
            for edge in macro.edges
            if edge.source_node_id in active_ids and edge.target_node_id in active_ids
        ]
        child_runtime = dict(context.runtime_config or {})
        child_runtime.pop('constants', None)
        if schema_probe:
            child_runtime.update(_workflow_audit=True)
            child_runtime.pop("capture_output_dir", None)
            child_runtime.pop("delivery_profile", None)
        if child_runtime.get('_workflow_audit'):
            child_runtime['_audit_messages_exposed'] = config.get('_audit_messages_exposed', False)
        child_runtime["macro_stack"] = [*stack, str(path)]
        child = (
            WorkflowContext(runtime_config=child_runtime) if schema_probe
            else context.macro_context(child_runtime, str(config.get("node_id", "unknown")), len(runs) + 1)
        )
        try:
            result = run_workflow_graph(
                macro, child, initial_inputs=initial, target_node_ids=set(outputs) if schema_probe else None
            )
        finally:
            if not schema_probe:
                context.warnings.extend(child.warnings)
                context.errors.extend(child.errors)
            if not schema_probe and child_runtime.get('_workflow_audit'):
                call = str(config.get('node_id', 'unknown'))
                context.diagnostics.extend({**entry, 'macro_call_path': [call, *entry.get('macro_call_path', ())]}
                                           for entry in child.diagnostics if entry.get('kind') == 'audit_gap')
                context.diagnostics.extend({'kind': 'audit_gap', 'code': 'macro_node_incomplete', 'macro_call_path': [call],
                                            'node_id': trace.node_id, 'tool_type': trace.tool_type,
                                            'status': trace.status, 'message': trace.config.get('error_message', trace.config.get('reason'))}
                                           for trace in child.traces if trace.status in {'failed', 'blocked'})
        if not schema_probe:
            runs.append(result.execution_order)
        if child_runtime.get('_workflow_audit') and any(node_id not in result.node_results for node_id in outputs):
            raise ToolUnavailableError(f'Macro output depends on an incomplete branch: {path.name}')
        mapped = {
            name: result.node_results[node_id].outputs["Output"]
            for node_id, name in outputs.items()
        }
        if not mapped:
            raise ValueError("Macro has no MacroOutput boundary")
        return mapped

    if batch is not None and iterative is not None:
        raise ToolUnavailableError("Combined batch/iterative macro mode is unsupported")
    if batch is not None:
        controls = [q for q in question_manifest(root) if q.kind == "ControlParam"]
        if not controls:
            raise ToolUnavailableError("Batch macro requires at least one ControlParam")
        if values.pop("BatchMacroGroupBy", ""):
            raise ToolUnavailableError("Batch macro group-by bindings are unsupported")
        default_control_anchor = controls[0].name if len(controls) == 1 and "Control" not in inputs else "Control"
        control_anchor = config.get("control_anchor", default_control_anchor)
        control_frame = inputs.get(control_anchor)
        if control_frame is None:
            raise KeyError(f"Batch macro control input is missing: {control_anchor}")
        bindings = {}
        for line in str(values.pop("ControlParams", "")).splitlines():
            name, marker, field_name = line.partition("=")
            if line.strip() and (not marker or not name or not field_name or name in bindings):
                raise ValueError("Malformed ControlParams field mapping")
            if marker:
                bindings[name] = field_name
        control_fields = {}
        for control in controls:
            field = bindings.get(control.name, values.pop(control.name, None))
            if len(controls) == 1:
                field = config.get("control_field", field)
                if field is None and len(control_frame.columns) == 1:
                    field = control_frame.columns[0]
            if len(control_frame) and field not in control_frame:
                raise ValueError(f"Batch macro requires a valid control field for {control.name}")
            control_fields[control.name] = field
        data = {key: value for key, value in inputs.items() if key != control_anchor}
        collected = {}
        selected = control_frame[list(control_fields.values())] if len(control_frame) else control_frame
        for row in selected.itertuples(index=False, name=None):
            result = once(data, {**values, **dict(zip(control_fields, row))})
            for name, frame in result.items():
                collected.setdefault(name, []).append(frame)
        mode = normalize_batch_output_mode(batch.findtext("OutputMode", "AllSame"))
        if mode not in {"AllSame", "AutoByName", "AutoByPosition"}:
            raise ToolUnavailableError(f"Unsupported batch output mode: {mode}")
        if collected:
            mapped = {name: concat_batch_frames(frames, mode) for name, frames in collected.items()}
        else:
            schemas = {}
            for element in root.iter("Node"):
                gui = element.find("GuiSettings")
                if gui is None or "MacroOutput" not in gui.get("Plugin", ""):
                    continue
                fields = element.findall("Properties/MetaInfo/RecordInfo/Field")
                name = element.findtext("Properties/Configuration/Name") or "Output"
                schemas[name] = [dict(field.attrib) for field in fields if field.get("name")]
            if not schemas:
                raise ToolUnavailableError(
                    "Empty batch has no declared output boundaries"
                )
            mapped = empty_batch_outputs(
                {name: [field["name"] for field in fields] for name, fields in schemas.items()},
                lambda: once({name: frame.iloc[:0].copy() for name, frame in data.items()}, values, schema_probe=True),
            )
            for name, fields in schemas.items():
                if fields:
                    mapped[name].attrs["alteryx_schema"] = fields
    elif iterative is not None:
        input_name, output_name = (
            iterative.findtext("Input"),
            iterative.findtext("Output"),
        )
        limit_node = iterative.find("IterationLimit")
        limit = int(limit_node.get("value", "100")) if limit_node is not None else 100
        budget = int((context.runtime_config or {}).get("macro_max_iterations", 1000))
        if limit < 1 or limit > budget:
            raise ToolUnavailableError(
                "Macro iteration limit exceeds configured local budget"
            )
        data, collected = dict(inputs), {}
        for index in range(limit):
            result = once(data, values)
            if output_name not in result:
                raise ValueError("Iterative macro loop output does not exist")
            for name, frame in result.items():
                if name != output_name:
                    collected.setdefault(name, []).append(frame)
            if result[output_name].empty:
                break
            data[input_name] = result[output_name]
        else:
            if iterative.findtext("LimitBehavior", "Error") != "Ignore":
                raise ValueError("Iterative macro iteration limit reached")
        mapped = {
            name: pd.concat(frames, ignore_index=True, sort=False)
            for name, frames in collected.items()
        }
    else:
        mapped = once(inputs, values)
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        source_tool_id=config.get("source_tool_id"),
        tool_type=str(config.get("macro_tool_type", f"Macro_{path.stem}")),
        inputs=inputs,
        outputs=mapped,
        status="success",
        config={
            "macro_path": str(path),
            "child_execution_orders": runs,
        },
    )
    return mapped


IMPLEMENTATIONS = {
    "MacroOutput": macro_output,
    "MacroBoundaryInput": macro_boundary_input,
}
ANCHORS = {name: (("Input",), ("Output",)) for name in IMPLEMENTATIONS}
PARSERS = {}


def concat_batch_frames(frames, mode):
    columns = frames[0].columns
    if mode == "AllSame" and any(not frame.columns.equals(columns) for frame in frames):
        raise ValueError("Batch AllSame outputs have different field layouts")
    if mode == "AutoByPosition":
        if any(len(frame.columns) != len(columns) for frame in frames):
            raise ValueError("Batch position outputs have different column counts")
        frames = [frame.set_axis(columns, axis=1) for frame in frames]
    return pd.concat(frames, ignore_index=True, sort=False)


def empty_batch_outputs(output_columns, probe):
    """Use saved columns and probe undeclared outputs once with empty inputs."""
    inferred = {}
    if any(not columns for columns in output_columns.values()):
        try:
            inferred = probe()
        except Exception:
            logging.getLogger(__name__).debug("Batch output schema probe failed", exc_info=True)
    return {
        name: inferred[name].iloc[:0].copy()
        if not columns and name in inferred else pd.DataFrame(columns=columns)
        for name, columns in output_columns.items()
    }
