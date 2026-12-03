"""Ordering constraints for buffered branches and nested control containers."""
from __future__ import annotations

from alteryx2python.tools.crew_macros import BARRIER_TYPES, ordered_anchors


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
    pairs = {(edge.source_node_id, edge.target_node_id) for edge in edges}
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
        triggers = [edge.source_node_id for edge in edges if edge.target_node_id == node.node_id and edge.target_anchor == 'Control']
        pairs.update((trigger, child) for trigger in triggers for child in children)
        pairs.update((child, node.node_id) for child in children)
    dependency_targets = {}
    for source, target in pairs:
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
            branches = []
            for anchor in anchors:
                branch = set()
                for edge in outgoing.get(node.node_id, []):
                    if edge.source_anchor == anchor:
                        branch |= descendants(edge.target_node_id)
                branches.append(branch)
            for index, branch in enumerate(branches):
                others = set().union(*(branches[:index] + branches[index + 1:]))
                exclusive = branch - others
                for next_branch in branches[index + 1:]:
                    later = next_branch - set().union(*branches[:index + 1])
                    pairs.update((before, after) for before in exclusive for after in later if before != after)
    return pairs


def container_guards(node, by_id, edges):
    guards = []
    parent = node.config.get('container_id')
    seen = set()
    while parent:
        if parent in seen or parent not in by_id:
            raise ValueError('Invalid container hierarchy')
        seen.add(parent)
        container = by_id[parent]
        config = container.config.get('normalized', container.config)
        if config.get('disabled'):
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
                and not node.metadata.get("disabled_parameter")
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
    macro_calls = {node.node_id for node in nodes if node.tool_type.startswith("Macro_")}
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
