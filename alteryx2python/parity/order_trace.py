"""Compare Designer captures with the isolated audit. Never export row values."""
from collections import Counter, defaultdict
from hashlib import sha256

import pandas as pd

from ..comparison.schema_diff import resolve_required_fields
from ..runtime.executor import _incoming_edges_by_target, _topological_order
from ..runtime.scheduling import container_guards, detour_exclusions, disabled_union_inputs
from ..tools.unique import unique_groups
from ..yxdb_amp import read_amp_yxdb_if_present
from ..yxdb_file import read_yxdb_frame
from .runner import file_hash
from .snapshot import cell_comparison_key, encode_value


def _sites(workflow):
    nodes = {n.node_id: n for n in workflow.nodes}
    inactive, skipped = detour_exclusions(workflow.nodes, workflow.edges)
    ignored = disabled_union_inputs(workflow.nodes, workflow.edges)
    incoming = _incoming_edges_by_target([
        e for e in workflow.edges if e.edge_id not in ignored and e.source_node_id not in skipped
        and (e.source_node_id, e.source_anchor) not in inactive
    ])
    upstream = {}
    for key in _topological_order(workflow.nodes, workflow.edges):
        node = nodes[key]
        if key in skipped or None in container_guards(node, nodes, workflow.edges):
            continue
        parents = [(e.source_node_id, e.source_anchor) for e in incoming[key] if e.source_node_id in upstream]
        joins = set().union(*(upstream[parent] for parent, _ in parents))
        if node.tool_type == "JoinMultiple":
            joins.add(key)
        upstream[key] = joins
        if node.tool_type == "Unique" and node.normalized_config.get("unique_fields") and len(parents) == 1:
            yield node, parents[0], {j: [(e.source_node_id, e.source_anchor) for e in incoming[j]
                                        if e.source_node_id in upstream] for j in sorted(joins)}


def probe_targets(workflow):
    ports = set()
    for node, source, joins in _sites(workflow):
        ports.update([source, (node.node_id, "Unique")])
        for join, inputs in joins.items():
            ports.add((join, "Output"))
            ports.update(inputs)
    if not ports:
        raise ValueError("No active Unique with a configured key and input to trace")
    return tuple(sorted(f"{node}:{anchor}" for node, anchor in ports))


def _row_keys(frame, columns):
    if not columns:
        yield from (() for _ in range(len(frame)))
        return
    for row in frame[columns].itertuples(index=False, name=None):
        yield tuple(None if pd.isna(value) else cell_comparison_key(encode_value(value)) for value in row)


def _visible_join_keys(config, frame):
    """Only use keys with known provenance. An outer join can hide unmatched keys."""
    aliases = frame.attrs.get("join_multiple_sources", {})
    for join in config.get("joins", []):
        prefix = f"Input_{join['connection']}_"
        names = [aliases.get((prefix + name).casefold()) for name in join.get("fields", [])]
        if names and all(name in frame for name in names):
            return names
    return []


def _compare_rows(native, python, join_config=None):
    if not native.columns.is_unique or not python.columns.is_unique or set(native) != set(python):
        return {"status": "columns_differ"}
    # Keep only fixed-size fingerprints for wide joins. Preserve duplicate counts.
    def fingerprints(frame):
        for row in _row_keys(frame, list(native)):
            yield sha256(repr(row).encode()).digest()

    counts = Counter()
    first = None
    for i, (left, right) in enumerate(zip(fingerprints(native), fingerprints(python)), 1):
        if left != right:
            first = first or i
            counts[left] += 1
            counts[right] -= 1
    if len(native) != len(python):
        first = first or min(len(native), len(python)) + 1
        status = "rows_differ"
    else:
        status = "rows_differ" if any(counts.values()) else "order_only" if first else "match"
    info = {"status": status, "first_different_row": first}
    if status == "order_only" and join_config and not join_config.get("join_by_record_position"):
        keys = _visible_join_keys(join_config, python)
        if keys:
            def groups(frame):
                grouped = defaultdict(list)
                for key, row in zip(_row_keys(frame, keys), fingerprints(frame)):
                    if None not in key:
                        grouped[key].append(row)
                return grouped

            left, right = groups(native), groups(python)
            info.update(visible_join_keys=keys, compared_key_groups=len(left),
                        excluded_null_key_rows=len(native) - sum(map(len, left.values())),
                        key_sequence_differs=list(left) != list(right),
                        within_group_order_differences=sum(left[key] != right[key] for key in left))
    return info


def _candidate_values(frame, keys, name, differing):
    groups = defaultdict(list)
    for row in _row_keys(frame, [*keys, name]):
        if row[:-1] in differing:
            groups[row[:-1]].append(row[-1])
    return groups


def _retention(candidates, retained, audit_input, audit_output, fields):
    keys = resolve_required_fields(candidates, fields)
    ordered, duplicates = unique_groups(candidates, keys)
    columns = [name for name in candidates if name not in keys]
    frames = [retained, ordered.loc[~duplicates], audit_output]
    if any(not f.columns.is_unique or set(f) != set(candidates) for f in [*frames, audit_input]):
        return {"unavailable": "columns_differ"}
    by_key = [dict(zip(_row_keys(f, keys), _row_keys(f, columns))) for f in frames]
    if any(len(index) != len(frame) for index, frame in zip(by_key, frames)):
        return {"unavailable": "duplicate_retained_keys"}
    designer, first, audit = by_key
    common = designer.keys() & first.keys() & audit.keys()
    mismatches, nonfirst, order = {}, {}, {}
    for i, name in enumerate(columns):
        if count := sum(designer[k][i] != first[k][i] for k in common):
            nonfirst[name] = count
        differing = {k for k in common if designer[k][i] != audit[k][i]}
        if not differing:
            continue
        mismatches[name] = len(differing)
        left = _candidate_values(candidates, keys, name, differing)
        right = _candidate_values(audit_input, keys, name, differing)
        # A global row permutation alone cannot explain a change of winner.
        # Check the actual alternatives and the first value within each key.
        order[name] = sum(1 for k in differing if k in left and k in right
                          and designer[k][i] == left[k][0] and audit[k][i] == right[k][0]
                          and Counter(left[k]) == Counter(right[k]))
    return {"keys": keys, "common_groups": len(common),
            "unmatched_groups": len(designer.keys() | first.keys() | audit.keys()) - len(common),
            "different_retained_groups_by_field": mismatches,
            "same_candidates_different_first_by_field": order,
            "designer_vs_first_captured_by_field": nonfirst}


def compare_order(workflow, directory, probes, hashes, results):
    """Read only receipt-bound files. A missing probe must not hide other sites."""
    paths = {(p["node_id"], p["anchor"]): directory / p["file"] for p in probes}
    nodes = {n.node_id: n for n in workflow.nodes}
    checkpoints, unique = {}, []

    def check(port, capture=None):
        label = ":".join(port)
        if label in checkpoints and capture is None:
            return label
        item = checkpoints[label] = {"tool": nodes[port[0]].tool_type}
        try:
            path = paths[port]
            if path.name not in hashes or not path.is_file() or file_hash(path) != hashes[path.name]:
                item.update(status="unavailable", reason="unverified_capture")
            elif port[0] not in results or port[1] not in results[port[0]].outputs:
                item.update(status="unavailable", reason="missing_audit_output")
            else:
                native = read_yxdb_frame(path, amp_reader=read_amp_yxdb_if_present)
                replay = results[port[0]].outputs[port[1]]
                config = nodes[port[0]].normalized_config if item["tool"] == "JoinMultiple" else None
                item.update(designer_rows=len(native), audit_rows=len(replay), **_compare_rows(native, replay, config))
                if capture is not None:
                    capture[port] = native, replay
        except Exception as error:
            item.update(status="unavailable", reason=type(error).__name__)
        return label

    for node, source, joins in _sites(workflow):
        output = (node.node_id, "Unique")
        capture = {}
        item = {"node_id": node.node_id, "input": check(source, capture), "output": check(output, capture)}
        if source not in capture or output not in capture:
            item["unavailable"] = "missing_checkpoint"
        else:
            try:
                item.update(_retention(capture[source][0], capture[output][0], capture[source][1], capture[output][1],
                                       node.normalized_config["unique_fields"]))
            except Exception as error:
                item["unavailable"] = type(error).__name__
        capture.clear()
        item["joins"] = []
        for key, inputs in joins.items():
            ports = [check(port) for port in inputs]
            label = check((key, "Output"))
            inputs_match = len(ports) >= 2 and all(checkpoints[p]["status"] == "match" for p in ports)
            config = nodes[key].normalized_config
            checkpoints[label].update(inputs_match=inputs_match, by_position=config.get("join_by_record_position", False),
                                      sorted_grouping=config.get("sorted_grouping", False))
            item["joins"].append({"inputs": ports, "output": label})
        unique.append(item)
    return {"checkpoints": checkpoints, "unique": unique}


def trace_lines(trace):
    if reason := trace.get("unavailable"):
        return [f"Order trace unavailable ({reason})"]
    lines = []
    for label, item in trace["checkpoints"].items():
        if item["status"] != "match" or "inputs_match" in item:
            row = item.get("first_different_row")
            detail = f" from row {row}" if row else ""
            if "inputs_match" in item:
                mode = "by position" if item["by_position"] else f"SortedGrouping={item['sorted_grouping']}"
                detail += f" ({mode}, all captured inputs match={item['inputs_match']})"
            if "key_sequence_differs" in item:
                detail += (f". Visible key order differs={item['key_sequence_differs']}, "
                           f"within-group order differs in {item['within_group_order_differences']} of "
                           f"{item['compared_key_groups']} groups, {item['excluded_null_key_rows']} null-key rows excluded")
            lines.append(f"Tool {label} {item['tool']} {item['status']}{detail}")
    for site in trace["unique"]:
        name = f"Unique {site['node_id']}"
        if reason := site.get("unavailable"):
            lines.append(f"{name} retention unavailable ({reason})")
            continue
        lines.append(f"{name} compared {site['common_groups']} groups, {site['unmatched_groups']} unmatched. "
                     f"Retained value differences by field: {site['different_retained_groups_by_field'] or 'none'}. "
                     f"Of these, same candidates and different first picks: "
                     f"{site['same_candidates_different_first_by_field'] or 'none'}. "
                     f"Designer vs first captured candidate: {site['designer_vs_first_captured_by_field'] or 'none'}.")
    return lines
