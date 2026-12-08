"""Ordering constraints for barriers, control containers, and shared files."""
from __future__ import annotations

from collections import deque
from graphlib import CycleError, TopologicalSorter
from itertools import combinations, pairwise
import ntpath
import re

from alteryx2python.file_capabilities import split_table_reference
from alteryx2python.tools.crew_macros import BARRIER_TYPES, ordered_anchors


class SchedulingConflictError(ValueError):
    """A saved DAG cannot satisfy all of its execution-order constraints."""

    code = "inferred_scheduling_conflict"

    def __init__(self, cycle, reasons):
        self.cycle = tuple(cycle)
        self.constraints = tuple(
            (before, after, tuple(sorted(reasons[before, after])))
            for before, after in pairwise(cycle)
        )
        details = "; ".join(
            f"{before} -> {after} ({', '.join(descriptions)})"
            for before, after, descriptions in self.constraints
        )
        super().__init__(f"Inferred scheduling constraints create a cycle in the saved DAG: {details}")


def _dependency_cycle(pairs):
    graph = TopologicalSorter()
    for before, after in sorted(pairs):
        graph.add(after, before)
    try:
        graph.prepare()
    except CycleError as error:
        return error.args[1]
    return ()


def _shortest_inferred_cycle(pairs, inferred, cycle):
    """Find the shortest cycle that includes an inferred edge of this saved DAG."""
    successors = {}
    for before, after in sorted(pairs):
        successors.setdefault(before, []).append(after)
    for before, after in sorted(inferred):
        pending = deque([(after,)])
        visited = {after}
        while pending:
            path = pending.popleft()
            if len(path) + 1 >= len(cycle):
                break
            if path[-1] == before:
                cycle = (before, *path)
                break
            for target in successors.get(path[-1], ()):
                if target not in visited:
                    visited.add(target)
                    pending.append((*path, target))
    return cycle


def normalize_static_file_path(value, base_dir=None):
    """Identify a physical file independently of its Alteryx sheet or range selector."""
    raw_path = split_table_reference(value)[0]
    if not raw_path.strip() or any(mark in raw_path for mark in "*?") or re.search(r"%[^%]+%", raw_path):
        return None
    return ntpath.normcase(ntpath.normpath(ntpath.join(str(base_dir or ""), raw_path)))


def _file_accesses(node, cfg):
    if node.tool_type == "DbFileInput":
        return [(cfg.get("file"), "read")]
    if node.tool_type == "BlobInput" and str(cfg.get("modify_method") or "").strip().casefold() in {"", "none"}:
        return [(cfg.get("file_name"), "read")]
    if node.tool_type == "RunCommand":
        return [(cfg.get("input_file"), "overwrite_file"), (cfg.get("output_file"), "overwrite_file")]
    if node.tool_type == "Email":
        if set(cfg.get("unsupported_options", ())) & {"Attachment:dynamic-field", "Attachment:options"}:
            return []
        return [(path, "read") for path in cfg.get("attachments", ())]
    if node.tool_type == "PortfolioComposerRender" and not cfg.get("batch_mode"):
        return [(cfg.get("output_file"), "overwrite_file")]
    if node.tool_type == "BlobOutput" and str(cfg.get("modify_method") or "").strip().casefold() in {"", "none"}:
        return [(cfg.get("file_name"), "overwrite_file")]
    if node.tool_type != "DbFileOutput" or (cfg.get("multi_file") and cfg.get("multi_file_type", "").casefold() != "filename"):
        return []

    from alteryx2python.tools.dbfileoutput import _file_attribute, _format_option, excel_output_mode
    from alteryx2python.tools.table_files import table_format

    file = cfg.get("file")
    suffix = ntpath.splitext(split_table_reference(file, _file_attribute(cfg, "FileFormat"))[0])[1]
    if table_format(_file_attribute(cfg, "FileFormat"), suffix) == "excel":
        try:
            overwrite = excel_output_mode(cfg) == "replace_file"
        except NotImplementedError:
            return []
    else:
        overwrite = _format_option(cfg, "OutputOption", cfg.get("output_option") or "").strip().casefold() != "appendexisting"
    return [(file, "overwrite_file" if overwrite else "modify_or_append")]


def _infer_same_file_dependencies(nodes, edges, existing_pairs):
    """Infer ordering from file roles and upstream waits while preserving reachability."""

    excluded = statically_disabled_members(nodes) | detour_exclusions(nodes, edges)[1]
    groups = {}
    for node in nodes:
        if node.node_id in excluded:
            continue
        cfg = node.config.get("normalized", node.config)
        accesses = [(normalize_static_file_path(value, cfg.get("base_dir")), role)
                    for value, role in _file_accesses(node, cfg)]
        effects = node.metadata.get("macro_effects", {})
        accesses.extend(effects.get("file_accesses") or [
            *((path, "read") for path in effects.get("read_files", ())),
            *((path, "modify_or_append") for path in effects.get("write_files", ())),
        ])
        for path, role in accesses:
            if path:
                roles = groups.setdefault(path, {})
                if role != "read" or node.node_id not in roles:
                    roles[node.node_id] = role
    shared = [sorted(roles.items()) for _, roles in sorted(groups.items()) if len(roles) > 1]
    if not shared:
        return set()

    from alteryx2python.tools.delivery import command_delay_seconds

    delays = {}
    for node in nodes:
        if node.node_id in excluded:
            continue
        cfg = node.config.get("normalized", node.config)
        if node.tool_type in {"CReWWaitASecond", "CReW_WaitASecond"}:
            delays[node.node_id] = float(cfg.get("seconds", 1) or 1)
        elif node.tool_type == "RunCommand" and not cfg.get("output_file"):
            seconds = command_delay_seconds(cfg.get("program_name", ""), cfg.get("arguments", ""))
            if seconds is not None:
                delays[node.node_id] = seconds

    predecessors = {}
    successors = {}
    for source, target in existing_pairs:
        successors.setdefault(source, set()).add(target)
        if source not in excluded and target not in excluded:
            predecessors.setdefault(target, set()).add(source)

    def reachable(start, graph):
        pending = list(graph.get(start, ()))
        seen = {start}
        while pending:
            current = pending.pop()
            if current not in seen:
                seen.add(current)
                yield current
                pending.extend(graph.get(current, ()))

    def can_reach(source, target):
        return any(node_id == target for node_id in reachable(source, successors))

    weights = {}
    if delays:
        for node_id in {node_id for group in shared for node_id, _ in group}:
            upstream = sorted(delays[ancestor] for ancestor in reachable(node_id, predecessors) if ancestor in delays)
            weights[node_id] = (bool(upstream), sum(upstream))

    # Apply each priority across all paths before considering the next one.
    write_modes, delay_intent, write_before_read = [], [], []
    for group in shared:
        for (a, role_a), (b, role_b) in combinations(group, 2):
            if {role_a, role_b} == {"overwrite_file", "modify_or_append"}:
                write_modes.append((a, b) if role_a == "overwrite_file" else (b, a))
            weight_a = weights.get(a, (False, 0))
            weight_b = weights.get(b, (False, 0))
            if weight_a != weight_b and (role_a != "read" or role_b != "read"):
                delay_intent.append((a, b) if weight_a < weight_b else (b, a))
            if (role_a == "read") != (role_b == "read"):
                write_before_read.append((b, a) if role_a == "read" else (a, b))

    inferred = set()
    for candidates in (write_modes, delay_intent, write_before_read):
        for before, after in candidates:
            if before != after and not can_reach(before, after) and not can_reach(after, before):
                successors.setdefault(before, set()).add(after)
                inferred.add((before, after))
    return inferred


def container_members(container, by_id, children_by_parent=None):
    if children_by_parent is None:
        children_by_parent = {}
        for node in by_id.values():
            children_by_parent.setdefault(node.config.get("container_id"), set()).add(node.node_id)

    def children(node):
        declared = node.config.get("child_node_ids", ())
        return (set(declared) & by_id.keys()) | children_by_parent.get(node.node_id, set())

    members = children(container)
    pending = list(members)
    while pending:
        nested = children(by_id[pending.pop()]) - members
        members.update(nested)
        pending.extend(nested)
    return members


def scheduling_dependencies(nodes, edges):
    by_id = {node.node_id: node for node in nodes}
    saved = {(edge.source_node_id, edge.target_node_id) for edge in edges}
    inferred = {}

    def require(before, after, reason):
        inferred.setdefault((before, after), set()).add(reason)

    outgoing = {}
    children_by_parent = {}
    for node in nodes:
        children_by_parent.setdefault(node.config.get("container_id"), set()).add(node.node_id)
    for edge in edges:
        outgoing.setdefault(edge.source_node_id, []).append(edge)

    for node in nodes:
        if node.tool_type != 'ControlContainer':
            continue
        children = container_members(node, by_id, children_by_parent)
        triggers = [edge for edge in edges if edge.target_node_id == node.node_id and edge.target_anchor == 'Control']
        for child in children:
            for trigger in triggers:
                require(trigger.source_node_id, child,
                        f"ControlContainer #{node.node_id} waits for {trigger.source_anchor}")
            require(child, node.node_id, f"ControlContainer #{node.node_id} waits for its child")
    dependency_targets = {}
    for source, target in saved | inferred.keys():
        dependency_targets.setdefault(source, []).append(target)

    def descendants(start):
        found, pending = set(), [start]
        while pending:
            current = pending.pop()
            if current in found:
                continue
            found.add(current)
            pending.extend(dependency_targets.get(current, []))
        return found

    for node in nodes:
        parallel = node.metadata.get('ordered_macro_outputs')
        if node.tool_type in BARRIER_TYPES:
            parallel = ordered_anchors({edge.source_anchor for edge in outgoing.get(node.node_id, ())})
        if node.tool_type == 'BlockUntilDone' or parallel:
            anchors = list(parallel) if parallel else ['Output', 'Output2', 'Output3']
            entries = [{edge.target_node_id for edge in outgoing.get(node.node_id, ())
                        if edge.source_anchor == anchor} for anchor in anchors]
            branches = [set().union(*(descendants(entry) for entry in targets)) for targets in entries]
            earlier = set()
            for index, (targets, branch) in enumerate(zip(entries, branches)):
                # A shared downstream node waits for input from a later release.
                # Only the prefix independent of unreleased outputs can finish.
                unreleased = set().union(*branches[index:])
                completed = earlier - unreleased
                frontier = {
                    prior for prior in completed
                    if completed.isdisjoint(dependency_targets.get(prior, ()))
                }
                for after in targets:
                    for before in frontier:
                        source_anchor = next(anchors[i] for i in range(index) if before in branches[i])
                        require(before, after,
                                f"{node.tool_type} #{node.node_id} orders {source_anchor} before {anchors[index]}")
                earlier.update(branch)
    pairs = saved | inferred.keys()
    if pairs != saved and (cycle := _dependency_cycle(pairs)) and not _dependency_cycle(saved):
        cycle = _shortest_inferred_cycle(pairs, inferred, cycle)
        for edge in edges:
            pair = edge.source_node_id, edge.target_node_id
            inferred.setdefault(pair, set()).add(f"saved {edge.source_anchor} -> {edge.target_anchor}")
        raise SchedulingConflictError(cycle, inferred)
    pairs.update(_infer_same_file_dependencies(nodes, edges, pairs))
    return pairs


def container_guards(node, by_id, edges, *, dynamic_containers=()):
    guards = []
    parent = node.config.get('container_id')
    seen = set()
    while parent:
        if parent in seen or parent not in by_id:
            raise ValueError('Invalid container hierarchy')
        seen.add(parent)
        container = by_id[parent]
        config = container.config.get('normalized', container.config)
        if config.get('disabled') and parent not in dynamic_containers:
            guards.append(None)
        if container.tool_type == 'ControlContainer':
            guards.extend((edge.source_node_id, edge.source_anchor) for edge in edges
                          if edge.target_node_id == parent and edge.target_anchor == 'Control')
        parent = container.config.get('container_id')
    return guards


def statically_disabled_members(nodes, *, dynamic_containers=()):
    by_id = {node.node_id: node for node in nodes}
    children_by_parent = {}
    for node in nodes:
        children_by_parent.setdefault(node.config.get("container_id"), set()).add(node.node_id)
    disabled = set()
    for node in nodes:
        if (node.tool_type == "ToolContainer" and node.node_id not in dynamic_containers
                and not (node.metadata.get("disabled_parameter") or node.metadata.get("disabled_binding"))
                and node.config.get("normalized", node.config).get("disabled")):
            disabled.update(container_members(node, by_id, children_by_parent))
    return disabled


def disabled_union_inputs(nodes, edges, *, dynamic_containers=()):
    """Ignore disabled ToolContainer streams when Union has a live input."""
    by_id = {node.node_id: node for node in nodes}
    disabled = statically_disabled_members(nodes, dynamic_containers=dynamic_containers)
    incoming = {}
    for edge in edges:
        if by_id[edge.target_node_id].tool_type == "Union":
            incoming.setdefault(edge.target_node_id, []).append(edge)
    return {
        edge.edge_id
        for connections in incoming.values()
        if any(edge.source_node_id not in disabled for edge in connections)
        for edge in connections
        if edge.source_node_id in disabled
    }


def detour_exclusions(nodes, edges, *, dynamic_detours=()):
    """Find inactive Detour anchors and downstream nodes missing a required stream."""
    inactive = {
        (node.node_id, "Left" if node.config.get("normalized", node.config).get("detour_right") else "Right")
        for node in nodes
        if node.tool_type == "Detour" and node.node_id not in dynamic_detours
    }
    macro_calls = {node.node_id for node in nodes if node.tool_type.startswith("Macro_")
                   or node.tool_type in {"MacroSubgraphCall", "MacroLoopCall"}}
    join_nodes = {node.node_id for node in nodes if node.tool_type == "Join"}
    incoming = {}
    macro_data_inputs = {}
    join_inputs = {}
    for edge in edges:
        source = (edge.source_node_id, edge.source_anchor)
        incoming.setdefault(edge.target_node_id, []).append(source)
        if edge.target_node_id in macro_calls and edge.target_anchor != "Control":
            macro_data_inputs.setdefault(edge.target_node_id, []).append(source)
        if edge.target_node_id in join_nodes and edge.target_anchor in {"Left", "Right"}:
            anchors = join_inputs.setdefault(edge.target_node_id, {})
            anchors.setdefault(edge.target_anchor, []).append(source)
    incoming.update(macro_data_inputs)
    required = {node_id: [sources] for node_id, sources in incoming.items()}
    required.update({node_id: list(anchors.values()) for node_id, anchors in join_inputs.items() if len(anchors) == 2})
    skipped = set()
    while True:
        newly_skipped = {
            node_id for node_id, groups in required.items()
            if node_id not in skipped
            and any(all(source in skipped or (source, anchor) in inactive for source, anchor in group) for group in groups)
        }
        if not newly_skipped:
            return inactive, skipped
        skipped.update(newly_skipped)
