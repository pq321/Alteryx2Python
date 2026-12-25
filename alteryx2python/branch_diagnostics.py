"""Read-only field checks over the active graph. Never feed inferred frames to execution."""
from collections import Counter, defaultdict

import pandas as pd

from .comparison.schema_diff import resolve_field_names, resolve_required_fields
from .expressions.ast import BinaryExpression, FieldReference
from .expressions.errors import ExpressionError
from .expressions.parser import parse_expression
from .generator.scalar import referenced_fields
from .runtime.context import WorkflowContext
from .runtime.executor import _edge_connection_name, _incoming_edges_by_target, _next_input_anchor_name, _topological_order
from .runtime.scheduling import container_guards, detour_exclusions, disabled_union_inputs
from .tools.empty_schema import skipped_frame
from .tools.field_contracts import STRING_TYPES, field_contract
from .tools.join import join_keys, join_tool
from .tools.joinmultiple import _apply_select, _join_by_position, _join_fields, _ordered_inputs, active_join_fields
from .tools.select import _expected_output_columns, active_select_fields, project_select
from .tools.summarize import summarize_fields
from .tools.union import union_tool


def audit_input_groups(inputs, config, context):
    """Record multiplicity per input without retaining business key values."""
    if config.get("join_by_record_position"):
        return
    for index, (anchor, frame) in enumerate(_ordered_inputs(inputs), 1):
        port = config.get("input_connection_names", {}).get(anchor, f"#{index}")
        names = _join_fields(config, port)
        if not names:
            continue
        try:
            keys = resolve_required_fields(frame, names)
            values = frame[keys]
            repeated = values.duplicated(keep=False)
            if repeated.any():
                context.record_diagnostic({
                    "kind": "branch_risk", "code": "repeated_join_keys", "node_id": config["node_id"],
                    "port": port, "keys": keys, "groups": len(values[repeated].drop_duplicates()),
                    "candidate_rows": int(repeated.sum()),
                })
        except KeyError:
            continue  # Report every missing or ambiguous key in the schema pass.
        except Exception as error:
            context.record_diagnostic({"kind": "audit_gap", "code": "join_group_check_deferred", "port": port,
                                       "node_id": config["node_id"], "message": type(error).__name__})


def audit_failed_fields(kind, frame, config, context):
    """Test independent assignments on a private frame after a real tool failure."""
    from .tools.formula import formula_tool

    if kind not in {"Select", "Formula"} or frame is None:
        return
    formula = kind == "Formula"
    entries = config.get("formula_fields" if formula else "select_fields", [])
    unavailable = set()
    if not isinstance(entries, list):
        return
    for index, field in enumerate(entries):
        if not isinstance(field, dict) or not field.get("enabled", True) or not field.get("selected", True):
            continue
        name = field.get("field" if formula else "source")
        if not isinstance(name, str) or not name or name == "*Unknown":
            continue
        try:
            if formula:
                reads = referenced_fields(parse_expression(field["expression"]))
                if any(n.casefold() in unavailable for n in reads):
                    unavailable.add(name.casefold())
                    continue
                frame = formula_tool({"Input": frame}, {"formula_fields": [field]},
                                     WorkflowContext(context.runtime_config))["Output"]
                unavailable.discard(name.casefold())
            elif field.get("dtype"):
                project_select(frame, [field], semantics=context.runtime_config.get("semantics", "strict"))
        except Exception as error:
            unavailable.add(name.casefold())
            context.record_diagnostic({"kind": "field_error", "code": "assignment_error",
                                       "node_id": config["node_id"], "field": name, "index": index + 1,
                                       "type": type(error).__name__})


def retention_risks(ordered, keys):
    """Count groups where keeping the first row makes a non-key value order-sensitive."""
    duplicates = ordered.loc[ordered.duplicated(keys, keep=False)]
    if duplicates.empty:
        return
    groups = duplicates.groupby(keys, dropna=False, observed=True, sort=False)
    for name in duplicates.columns:
        if name in keys:
            continue
        try:
            count = int((groups[name].nunique(dropna=False) > 1).sum())
        except (TypeError, ValueError):
            yield {"code": "retention_check_deferred", "field": name}
            continue
        if count:
            yield {"code": "order_sensitive_unique", "field": name, "groups": count,
                   "keys": keys, "candidate_rows": len(ordered)}


def _check_fields(frame, names, emit, port="Input", *, ignore_case=False):
    if frame is None:
        return
    for name in dict.fromkeys(names):
        if not name:
            continue
        try:
            actual = resolve_field_names(frame.columns, [name])[name] if ignore_case and name not in frame else name
        except KeyError:
            emit("ambiguous_field", port=port, field=name)
            continue
        if actual not in frame.columns:
            emit("missing_field", port=port, field=name)


def _check_expression(frame, expression, emit, target):
    if not expression:
        return
    try:
        parsed = parse_expression(expression)
        names = referenced_fields(parsed)
    except (ExpressionError, ValueError, SyntaxError, NotImplementedError) as error:
        emit("expression_check_deferred", port=target, message=type(error).__name__)
        return
    _check_fields(frame, (n for n in names if not n.startswith(("%", "Question.", "Engine.", "User."))),
                  emit, target, ignore_case=True)
    declarations = {f["name"].casefold(): f["type"] for f in frame.attrs.get("alteryx_schema", [])}
    if isinstance(parsed, BinaryExpression) and parsed.operator in {"-", "*", "/"}:
        for operand in (parsed.left, parsed.right):
            if isinstance(operand, FieldReference) and declarations.get(operand.name.casefold()) in STRING_TYPES:
                emit("text_in_arithmetic", port=target, field=operand.name)


def _multiple(inputs, cfg, saved, emit):
    streams = [(cfg["input_connection_names"].get(port, f"#{i}"), frame)
               for i, (port, frame) in enumerate(_ordered_inputs(inputs), 1)]
    if not cfg.get("join_by_record_position"):
        counts = {}
        for port, frame in streams:
            keys = _join_fields(cfg, port)
            counts[port] = len(keys)
            if not keys:
                emit("missing_join_keys", port=port)
            _check_fields(frame, keys, emit, port, ignore_case=True)
        if len(set(counts.values())) > 1:
            emit("join_key_count_mismatch", counts=counts)
    fields = cfg.get("select_fields", [])
    available = [(port, frame) for port, frame in streams if frame is not None]
    if not available:
        return None
    joined = _join_by_position(available)
    active, stale = active_join_fields(joined.columns, fields)
    for field in stale:
        source = field["source"]
        if any(source.casefold().startswith(f"input_{port}_".casefold()) for port, frame in streams if frame is None):
            continue
        emit("stale_selection", field=source, rename=field["rename"], evidence="warning")
    fields = list(active.values())
    for field in fields:
        if field.get("selected", True) and field.get("dtype"):
            try:
                field_contract(field["dtype"], field.get("size"))
            except (ValueError, TypeError) as error:
                emit("invalid_declaration", field=field["source"], message=str(error))
    aliases = Counter(f["rename"].casefold() for f in fields if f.get("selected", True)
                      and f.get("rename") and f["rename"] != f["source"])
    for alias, count in aliases.items():
        if count > 1:
            emit("duplicate_output", field=alias, count=count)
    if len(streams) < 2 or any(frame is None for _, frame in streams):
        return None
    # Empty frames need no valid keys to compute the actual enabled projection.
    return _apply_select(joined, fields, saved, order_changed=cfg.get("order_changed", False))


def _project(node, inputs, connections, emit):
    kind = node.tool_type
    cfg = {**node.normalized_config, "input_connection_names": connections,
           "expected_output_schema": node.expected_output_schema}
    frame = inputs.get("Input")
    saved = _expected_output_columns(node.expected_output_schema)
    if kind in {"Select", "Formula"}:
        for field in cfg.get("formula_fields" if kind == "Formula" else "select_fields", []):
            if field.get("enabled", True) and field.get("selected", True):
                try:
                    field_contract(field.get("dtype") or field.get("type"), field.get("size"))
                except (ValueError, TypeError) as error:
                    emit("invalid_declaration", field=field.get("source") or field.get("field"), message=str(error))
    if kind == "TextInput":
        frame = skipped_frame(kind, cfg, None)
    elif kind == "JoinMultiple":
        frame = _multiple(inputs, cfg, saved, emit)
    elif kind == "Join":
        if not cfg.get("join_by_record_pos"):
            for port in ("Left", "Right"):
                _check_fields(inputs.get(port), join_keys(cfg, port), emit, port)
        if all(inputs.get(port) is not None for port in ("Left", "Right")):
            return join_tool(inputs, {**cfg, "join_by_record_pos": True}, WorkflowContext())
        return {}
    elif kind == "Union":
        if not inputs or any(value is None for value in inputs.values()):
            return {}
        if cfg.get("mode", "ByName").lower() == "byname" and cfg.get("by_name_error_mode", "Warning").lower() != "ignore":
            columns = dict.fromkeys(name for value in inputs.values() for name in value)
            for port, value in inputs.items():
                missing = [name for name in columns if name not in value]
                if missing:
                    emit("union_alignment", port=port, fields=missing)
            cfg["by_name_error_mode"] = "ignore"
        return union_tool(inputs, cfg, WorkflowContext())
    elif frame is None:
        return {}
    elif kind == "Select":
        fields = cfg.get("select_fields", [])
        try:
            active, stale = active_select_fields(frame, fields, saved)
        except KeyError:
            # A single ambiguous lookup must not hide the other requested fields.
            _check_fields(frame, (f["source"] for f in fields if f.get("selected", True)
                                  and f["source"] != "*Unknown"), emit, ignore_case=True)
            return {}
        for name in stale:
            emit("stale_selection", field=name)
        names = [f["source"] for f in active if f.get("selected", True) and f["source"] != "*Unknown"]
        _check_fields(frame, names, emit)
        targets = Counter(f["rename"] for f in active if f.get("selected", True) and f["source"] != "*Unknown")
        for target, count in targets.items():
            if count > 1:
                emit("duplicate_output", field=target)
        if any(name not in frame for name in names):
            if saved:
                return {}
            frame = frame.reindex(columns=list(dict.fromkeys([*frame.columns, *names])))
        frame = project_select(frame, active, cfg.get("order_changed"), saved)
    elif kind == "Formula":
        for f in cfg.get("formula_fields", []):
            if f.get("enabled", True):
                _check_expression(frame, f.get("expression"), emit, f["field"])
                try:
                    frame = skipped_frame(kind, {"formula_fields": [f]}, frame)
                except (TypeError, ValueError):
                    frame = skipped_frame(kind, {"formula_fields": [{"field": f["field"]}]}, frame)
    elif kind == "Filter":
        _check_expression(frame, cfg.get("expression"), emit, "Filter")
        _check_fields(frame, [cfg.get("simple_field")], emit)
    elif kind == "Unique":
        _check_fields(frame, cfg.get("unique_fields", []), emit, ignore_case=True)
    elif kind == "Sort":
        _check_fields(frame, [f["field"] for f in cfg.get("sort_fields", [])], emit)
    elif kind == "Summarize":
        fields = cfg.get("summarize_fields", [])
        _check_fields(frame, (f["field"] for f in fields if f["action"] != "Count"), emit)
        fields = sorted(fields, key=lambda f: f["action"] != "GroupBy")
        frame = pd.DataFrame(columns=[f["rename"] for f in summarize_fields(fields)])
    elif kind not in {"Sample", "BlockUntilDone", "Detour", "Browse", "Message"}:
        return {}
    return {"*": frame} if frame is not None else {}


def _saved_frame(node, port):
    schema = node.expected_output_schema or {}
    entry = schema.get(port, schema if schema.get("connection", port) in (port, "") else {})
    if isinstance(entry, dict) and entry.get("fields"):
        fields = [f for f in entry["fields"] if isinstance(f, dict) and f.get("name")]
        if fields:
            frame = pd.DataFrame(columns=[f["name"] for f in fields])
            frame.attrs["alteryx_schema"] = [f for f in fields if f.get("type")]
            return frame
    return None


def analyze(workflow, context=None, probe_schemas=None):
    traces = {trace.node_id: trace for trace in context.traces} if context else {}
    by_id = {n.node_id: n for n in workflow.nodes}
    inactive, skipped = detour_exclusions(workflow.nodes, workflow.edges)
    ignored = disabled_union_inputs(workflow.nodes, workflow.edges)
    edges = [e for e in workflow.edges if e.edge_id not in ignored and (e.source_node_id, e.source_anchor) not in inactive
             and e.source_node_id not in skipped]
    incoming = _incoming_edges_by_target(edges)
    ports = defaultdict(set)
    for edge in edges:
        ports[edge.source_node_id].add(edge.source_anchor)
    findings, blocked, deferred, recovered = [], [], [], []
    frames, roots, upstream_joins = {}, {}, {}
    observations = defaultdict(list)
    for item in context.diagnostics if context else ():
        if item.get("kind") in {"branch_risk", "field_error"}:
            observations[item["node_id"]].append(item)
    for key in _topological_order(workflow.nodes, workflow.edges):
        node = by_id[key]
        trace = traces.get(key)
        if (key in skipped or None in container_guards(node, by_id, edges)
                or node.metadata.get("saved_metadata_placeholder") or trace and trace.status == "skipped"):
            continue
        inputs, connections = {}, {}
        joins = set()
        for edge in incoming[key]:
            port = _next_input_anchor_name(inputs, edge.target_anchor)
            inputs[port] = frames.get((edge.source_node_id, edge.source_anchor))
            if name := _edge_connection_name(edge):
                connections[port] = name
            joins.update(upstream_joins.get(edge.source_node_id, ()))
        upstream_joins[key] = joins | {key} if node.tool_type == "JoinMultiple" else joins
        site = {"node_id": key, "tool_type": node.tool_type}
        if trace and trace.status == "failed":
            roots[key] = {key}
            findings.append({**site, "evidence": "runtime", "code": "execution_error",
                             "message": trace.config.get("error_message", ""), "type": trace.config.get("error_type")})
        if trace and trace.status == "blocked":
            parents = trace.config.get("blocked_by", [])
            roots[key] = {root for p in parents for root in roots.get(p, {p})} or {key}
            blocked.append({**site, "reason": trace.config.get("reason"), "blocked_by": parents,
                            "root_nodes": sorted(roots[key])})
        for item in observations[key]:
            findings.append({**site, "evidence": "runtime" if item["kind"] == "field_error" else "risk",
                             **({"upstream_join_multiple": sorted(joins)} if node.tool_type == "Unique" else {}),
                             **{k: v for k, v in item.items() if k not in {"kind", "node_id"}}})
        if (node.tool_type == "Unique" and joins and (not trace or trace.status == "blocked")
                and node.normalized_config.get("unique_fields")):
            findings.append({**site, "evidence": "risk", "code": "check_retention_order",
                             "upstream_join_multiple": sorted(joins), "keys": node.normalized_config["unique_fields"]})

        def emit(code, **details):
            findings.append({**site, "code": code, "evidence": "potential", **details})

        try:
            projected = _project(node, inputs, connections, emit)
        except Exception as error:
            projected = {}
            emit("schema_check_deferred", message=type(error).__name__)
        for port in sorted(ports[key]):
            frame = projected.get(port, projected.get("*"))
            if trace and port in trace.outputs:
                actual = trace.outputs[port]
                if frame is None or list(frame.columns) != actual.columns:
                    frame = pd.DataFrame(columns=actual.columns)
            elif frame is None or key in roots:
                saved = (probe_schemas or {}).get((key, port))
                basis = "designer_probe" if saved is not None else "saved_schema"
                if saved is None:
                    saved = _saved_frame(node, port)
                if saved is not None:
                    frame = saved
                if frame is not None and key in roots:
                    recovered.append({**site, "anchor": port, "basis": basis if saved is not None else "inferred"})
            if frame is None:
                deferred.append({**site, "anchor": port})
            frames[key, port] = frame
    return {"findings": findings, "blocked": blocked, "unresolved_schemas": deferred, "recovered_schemas": recovered,
            "node_counts": dict(Counter(tr.status for tr in traces.values())),
            "by_code": dict(Counter(f["code"] for f in findings)),
            "by_evidence": dict(Counter(f["evidence"] for f in findings))}


def summary(report):
    if error := report.get("failure") or report.get("execution_failure"):
        return f"Branch diagnostics incomplete: {error['type']} {error['message']}"
    counts = report.get("by_evidence", {})
    failures = report.get("by_code", {}).get("execution_error", 0)
    assignments = report.get("by_code", {}).get("assignment_error", 0)
    runtime = (f"{failures} failed nodes, {assignments} failed assignments"
               if report["mode"] == "audit" else "data not executed")
    first = next((item for item in report.get("findings", []) if item["code"] == "execution_error"), None)
    reason = ""
    if first:
        message = " ".join(first.get("message", "").split())[:180]
        reason = f". First failure at Tool {first['node_id']} {first['tool_type']}: {message}"
    warnings = f"{counts['warning']} warnings, " if counts.get("warning") else ""
    return (f"Branch diagnostics ({report['mode']}): {runtime}, {warnings}"
            f"{counts.get('potential', 0)} potential issues, {counts.get('risk', 0)} risks, "
            f"{len(report.get('blocked', []))} blocked, {len(report.get('unresolved_schemas', []))} unresolved schemas{reason}")


def markdown(report):
    lines = ["## Branch diagnostics", "", summary(report), "",
             "Runtime findings come from isolated execution. Potential findings use field definitions only. "
             "Order risks identify candidates for investigation. Counts can overlap.", ""]
    if report.get("node_counts"):
        lines.extend(["Node outcomes " + ", ".join(f"{n} {k}" for k, n in report["node_counts"].items()), ""])
    for code, count in report.get("by_code", {}).items():
        lines.extend([f"### {code} ({count})", ""])
        for item in report["findings"]:
            if item["code"] != code:
                continue
            details = ", ".join(f"{name}={value}" for name, value in item.items()
                                if name not in {"node_id", "tool_type", "evidence", "code"})
            lines.append(f"- Tool {item['node_id']} {item['tool_type']} [{item['evidence']}] {details}")
        lines.append("")
    if report.get("blocked"):
        lines.extend(["### Blocked branches", ""])
        for item in report["blocked"]:
            lines.append(f"- Tool {item['node_id']} {item['tool_type']} ({item['reason']}) "
                         f"depends on {item['blocked_by']}, roots {item['root_nodes']}")
    if report.get("recovered_schemas"):
        lines.extend(["", "### Downstream checks using empty frames", ""])
        lines.extend(f"- Tool {item['node_id']} {item['tool_type']} ({item['anchor']}) from {item['basis']}"
                     for item in report["recovered_schemas"])
    if report.get("unresolved_schemas"):
        lines.extend(["", "### Schema requires runtime data", ""])
        lines.extend(f"- Tool {item['node_id']} {item['tool_type']} ({item['anchor']})"
                     for item in report["unresolved_schemas"])
    return lines
