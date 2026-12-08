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


def parse_batch_group_by(value, input_names, incoming, control_anchor):
    """Resolve the native newline-delimited Group By fields against caller inputs."""
    if value is None or value == "":
        return {}
    if not isinstance(value, str):
        raise ValueError("expected newline-delimited anchor=field bindings")

    fields = {}
    for line in value.splitlines():
        if not line.strip():
            continue
        anchor, separator, field = line.partition("=")
        if not separator or not anchor.strip() or not field.strip() or anchor in fields:
            raise ValueError(f"invalid or duplicate Group By binding: {line!r}")
        fields[anchor] = field
    if not fields:
        return {}
    if control_anchor not in fields:
        raise ValueError("a Group By on a data input requires a Group By on the Control input")
    data_names = tuple(input_names)
    if control_anchor in data_names or len(set(data_names)) != len(data_names):
        raise ValueError("macro input names must be unambiguous")
    for anchor in fields:
        if anchor != control_anchor and anchor not in data_names:
            raise ValueError(f"unknown Group By input anchor: {anchor!r}")
        if incoming.count(anchor) != 1:
            raise ValueError(f"expected one caller connection to Group By input {anchor!r}")
    return fields


def grouped_batch_rows(control, control_fields, data, control_group_field, data_group_fields):
    """Yield control values and data slices in ascending Group By key order."""
    if list(control.columns).count(control_group_field) != 1:
        raise ValueError(f"BatchMacroGroupBy requires one Control field named {control_group_field!r}")
    partitions = []
    for frame, field in zip(data, data_group_fields):
        if field is None:
            partitions.append(None)
            continue
        if list(frame.columns).count(field) != 1:
            raise ValueError(f"BatchMacroGroupBy requires one data field named {field!r}")
        groups = frame.groupby(frame[field], sort=False, dropna=False, observed=True)
        partitions.append({None if pd.isna(key) else key: indexes for key, indexes in groups.indices.items()})
    keys = control[control_group_field].reset_index(drop=True)
    order = keys.sort_values(kind="stable", na_position="first").index
    ordered = control.iloc[order]
    for key, *values in ordered[[control_group_field, *control_fields]].itertuples(index=False, name=None):
        key = None if pd.isna(key) else key
        inputs = tuple(
            frame if groups is None else frame.iloc[groups.get(key, [])].copy()
            for frame, groups in zip(data, partitions)
        )
        yield tuple(values), inputs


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
    from alteryx2python.app_bindings import apply_macro_input_field_map, decode_macro_caller_values
    from alteryx2python.generator.macro_effects import summarize_macro_effects
    from alteryx2python.parser.xml_parser import XmlWorkflowParser
    from alteryx2python.runtime.executor import run_workflow_graph
    from alteryx2python.generator.macro_sources import resolve_macro_path

    raw_path = str(config.get("macro_path", ""))
    if not raw_path:
        raise ToolUnavailableError(
            "Macro path was not preserved in the parsed workflow"
        )
    embedded = (context.runtime_config or {}).get("_embedded_macros", {})
    bindings = (context.runtime_config or {}).get("_embedded_macro_bindings", {})
    path = resolve_macro_path(raw_path, config.get("base_dir", "."), embedded, bindings=bindings)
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
    parser = XmlWorkflowParser()
    child_workflow = parser.parse_xml(embedded[str(path)], path) if str(path) in embedded else parser.parse(path)
    child_workflow.metadata["embedded_macro_bindings"] = bindings
    decoded = decode_macro_caller_values(values, child_workflow)
    values = decoded.answers
    output_names = {names.get(node.node_id) or "Output" for node in child_workflow.nodes
                    if node.tool_type == "MacroOutput"}
    if not output_names:
        if config.get("connected_output_anchors"):
            raise ValueError(f"Macro {path.name} has no MacroOutput anchor; connected outputs: "
                             f"{config['connected_output_anchors']}")
        if iterative is not None:
            raise ValueError(f"Iterative macro {path.name} requires a MacroOutput feedback boundary")
        effects = summarize_macro_effects(child_workflow, embedded, bindings=bindings, stack=(*stack, str(path)))
        if not (effects.has_effects or effects.has_disabled_python):
            raise ValueError(f"Macro {path.name} has neither a MacroOutput boundary nor side effects or validation")
    runs = []

    def once(bound_inputs, answers, *, schema_probe=False):
        macro = prepare_workflow(child_workflow, answers)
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
                field_map = decoded.input_field_maps.get(name)
                if field_map:
                    fields = node.config.get("normalized", node.config).get("fields", ())
                    bound = apply_macro_input_field_map(bound, field_map, fields)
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
        child_runtime.pop("constants", None)
        root_bindings = child_runtime.setdefault("_root_input_node_paths", child_runtime.pop("input_node_paths", {}))
        call_path = (*child_runtime.get("macro_call_path", ()), str(config.get("node_id", "unknown")))
        child_runtime["macro_call_path"] = call_path
        child_runtime["input_node_paths"] = {
            node.node_id: root_bindings[binding]
            for node in active_nodes if node.tool_type == "DbFileInput"
            if (binding := f"macro_{'__'.join(call_path)}__input_{node.node_id}") in root_bindings
        }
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
        return mapped

    if batch is not None and iterative is not None:
        raise ToolUnavailableError("Combined batch/iterative macro mode is unsupported")
    if batch is not None:
        controls = [q for q in question_manifest(root) if q.kind == "ControlParam"]
        if not controls:
            raise ToolUnavailableError("Batch macro requires at least one ControlParam")
        default_control_anchor = controls[0].name if len(controls) == 1 and "Control" not in inputs else "Control"
        control_anchor = config.get("control_anchor") or default_control_anchor
        try:
            group_by = parse_batch_group_by(
                decoded.macro_settings.get("BatchMacroGroupBy"),
                (names.get(node.node_id) or "Input" for node in child_workflow.nodes if node.tool_type == "MacroInput"),
                config.get("connected_input_anchors") or list(inputs), control_anchor,
            )
        except ValueError as error:
            raise ToolUnavailableError(
                f"Batch macro {path.name} at node #{config.get('node_id', 'unknown')} has unsupported "
                f"BatchMacroGroupBy bindings: {error}"
            ) from error
        control_frame = inputs.get(control_anchor)
        if control_frame is None:
            raise KeyError(f"Batch macro control input is missing: {control_anchor}")
        control_fields = {}
        for control in controls:
            field = decoded.control_fields.get(control.name)
            if len(controls) == 1:
                field = config.get("control_field", field)
                if field is None and len(control_frame.columns) == 1:
                    field = control_frame.columns[0]
            if len(control_frame) and field not in control_frame:
                raise ValueError(f"Batch macro requires a valid control field for {control.name}")
            control_fields[control.name] = field
        data = {key: value for key, value in inputs.items() if key != control_anchor}
        collected = {}
        if group_by and len(control_frame):
            grouped = grouped_batch_rows(
                control_frame, list(control_fields.values()), tuple(data.values()),
                group_by[control_anchor], tuple(group_by.get(anchor) for anchor in data),
            )
            batches = ((row, dict(zip(data, frames))) for row, frames in grouped)
        else:
            selected = control_frame[list(control_fields.values())] if len(control_frame) else control_frame
            batches = ((row, data) for row in selected.itertuples(index=False, name=None))
        for row, batch_data in batches:
            result = once(batch_data, {**values, **dict(zip(control_fields, row))})
            for name, frame in result.items():
                collected.setdefault(name, []).append(frame)
        mode = normalize_batch_output_mode(batch.findtext("OutputMode", "AllSame"))
        if mode not in {"AllSame", "AutoByName", "AutoByPosition"}:
            raise ToolUnavailableError(f"Unsupported batch output mode: {mode}")
        if not output_names:
            # A zero-row batch still validates caller answers, without probing a sink.
            if len(control_frame) == 0:
                from alteryx2python.runtime.app_config import bind_answers

                bind_answers(root, values, native_value_targets=True, static=True)
            mapped = {}
        elif collected:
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
        input_names = {names.get(node.node_id) or "Input" for node in child_workflow.nodes
                       if node.tool_type == "MacroInput"}
        if input_name not in input_names or output_name not in output_names:
            raise ValueError(f"Invalid iterative feedback contract: {path.name}")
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
