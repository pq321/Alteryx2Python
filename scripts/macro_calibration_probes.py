"""Attach YXDB probes to a calibration copy of an already executed macro."""

from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree as ET

from alteryx2python.generator.macro_sources import resolve_macro_path
from alteryx2python.workflow_generator import WorkflowBuilder
from macro_calibration import copy_macro_input_assets


def instrument_macro(source: Path, directory: Path, snapshots: dict, call_path: tuple[str, ...]):
    """Return the clone and port receipts. A multi-batch site needs per-batch capture."""
    root = ET.parse(source).getroot()
    directory.mkdir(parents=True, exist_ok=True)
    copy_macro_input_assets(root, source.parent, directory)
    clone = directory / f"{source.stem}_{'_'.join(call_path)}.yxmc"
    connections = root.find("Connections")
    if connections is None:
        connections = ET.SubElement(root, "Connections")
    toolbox = WorkflowBuilder(next_tool_id=max(int(node.get("ToolID")) for node in root.iter("Node")) + 1)
    traces = snapshots.get("nodes", {})
    children = snapshots.get("macro_invocations", {})
    probes = []
    for container in list(root.iter()):
        for node in container.findall("Node"):
            node_id = node.get("ToolID")
            settings = node.find("EngineSettings")
            if settings is not None and (reference := settings.get("Macro")):
                child = resolve_macro_path(reference, source.parent)
                if child is None:
                    raise FileNotFoundError(reference)
                invocations = children.get(node_id, {})
                if len(invocations) == 1:
                    child, child_probes = instrument_macro(
                        child, directory, next(iter(invocations.values())), (*call_path, node_id)
                    )
                    probes.extend(child_probes)
                settings.set("Macro", str(child))
            trace = traces.get(node_id, {})
            if trace.get("status") != "success" or trace.get("tool_type") == "MacroOutput":
                continue
            for anchor, snapshot in trace["outputs"].items():
                if not snapshot["columns"]:
                    continue
                filename = ".".join((*call_path, node_id, str(len(probes)))) + ".yxdb"
                path = directory.parent / filename
                tool = toolbox._node("DbFileOutput", "<File FileFormat='19' />", (12, 12))
                sink = ET.fromstring(toolbox.nodes_xml.pop())
                sink.find("Properties/Configuration/File").text = str(path)
                container.append(sink)
                connection = ET.SubElement(connections, "Connection")
                ET.SubElement(connection, "Origin", ToolID=node_id, Connection=anchor)
                ET.SubElement(connection, "Destination", ToolID=str(tool), Connection="Input")
                probes.append({
                    "file": filename, "call_path": call_path, "node": node_id, "anchor": anchor,
                    "expected": snapshot,
                })
    ET.ElementTree(root).write(clone, encoding="utf-8", xml_declaration=True)
    return clone, probes
