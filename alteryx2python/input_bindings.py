"""Explicit file bindings for migrated Input Data nodes."""

from pathlib import PurePosixPath, PureWindowsPath


from alteryx2python.file_capabilities import split_table_reference
from alteryx2python.tools.table_files import SUFFIX_FORMATS


STAGEABLE_INPUT_SUFFIXES = SUFFIX_FORMATS.keys() - {".eml", ".data"}


def portable_staging_bindings(workflow):
    """Describe portable defaults for absolute, stageable Input Data paths."""
    from alteryx2python.runtime.scheduling import container_guards, detour_exclusions
    from alteryx2python.runtime.variables import resolve_variable_tokens, workflow_variables

    variables = workflow_variables(workflow)
    nodes = {node.node_id: node for node in workflow.nodes}
    _, skipped = detour_exclusions(workflow.nodes, workflow.edges)
    bindings = {}
    for node in workflow.nodes:
        if node.tool_type != "DbFileInput" or node.node_id in skipped or None in container_guards(node, nodes, ()):
            continue
        config = node.config.get("normalized", node.config)
        try:
            filename = split_table_reference(resolve_variable_tokens(config.get("file", ""), variables),
                                             (config.get("file_attributes") or {}).get("FileFormat"))[0]
        except ValueError:
            continue
        windows = PureWindowsPath(filename)
        path = windows if windows.drive else PurePosixPath(filename)
        if path.is_absolute() and path.suffix.lower() in STAGEABLE_INPUT_SUFFIXES and "://" not in filename:
            bindings[node.node_id] = f"inputs/{node.node_id}/{path.name}"
    return bindings


def parse_input_bindings(values):
    bindings = {}
    for value in values:
        node_id, marker, path = value.partition("=")
        if not marker or not node_id.isdigit() or not path or node_id in bindings:
            raise ValueError("--bind-input requires a distinct NODE_ID=PATH for each input")
        bindings[node_id] = path
    return bindings


def apply_input_bindings(workflow, bindings):
    nodes = {node.node_id: node for node in workflow.nodes}
    for node_id, replacement in bindings.items():
        node = nodes.get(node_id)
        if node is None or node.tool_type != "DbFileInput":
            raise ValueError(f"Input binding target {node_id} is not an Input Data node")
        settings = node.config.get("normalized", node.config)
        file_format = (settings.get("file_attributes") or {}).get("FileFormat")
        old_path, marker, old_selector = split_table_reference(settings.get("file"), file_format)
        new_path, separator, _ = split_table_reference(replacement, file_format)
        suffix = PureWindowsPath(new_path).suffix.lower()
        if not suffix or suffix != PureWindowsPath(old_path).suffix.lower():
            raise ValueError(f"Input binding at node {node_id} changes the configured file format")
        settings["file"] = replacement if separator else new_path + marker + old_selector
        settings["explicit_input_binding"] = True
