"""Reproduce only observed neighborhoods whose adjacent tools can pass all synthetic rows."""
from ..config_discovery import _aggregate_json
from ..config_patterns import pattern_id


def neighborhoods(profile):
    path = profile if profile.suffix.lower() == ".zip" else profile.with_name("topology-patterns.json")
    result = {}
    for row in _aggregate_json(path, "topology-patterns.json"):
        if row["tool"] in ("Join", "DbFileOutput"):
            continue
        context = {key: row[key] for key in ("tool", "upstream", "downstream", "containers")}
        if pattern_id(context) != row["id"]:
            raise ValueError("Changed topology profile")
        if row["containers"] != [["ToolContainer", False]] * len(row["containers"]) or len(row["containers"]) > 2:
            continue
        if not all(pair in (["Select", "Output"], ["Formula", "Output"], ["TextInput", "Output"],
                            ["Filter", "True"]) for pair in row["upstream"]):
            continue
        if not all(pair in (["Select", "Input"], ["Formula", "Input"], ["DbFileOutput", "Input"],
                            ["Filter", "Input"]) for pair in row["downstream"]):
            continue
        result[row["id"]] = context
    return result


def choose_context(pattern, available, n_outputs):
    tool = pattern["tool"]
    n_inputs = 0 if tool in ("DbFileInput", "TextInput") else 2 if tool == "Union" else 1
    candidates = [key for key in pattern["contexts"] if key in available
                  and available[key]["tool"] == tool and len(available[key]["upstream"]) == n_inputs
                  and len(available[key]["downstream"]) == n_outputs]
    if not candidates:
        return None
    key = max(candidates, key=lambda k: (pattern["contexts"][k]["workflows"], pattern["contexts"][k]["nodes"], k))
    return available[key]


def add_neighbors(builder, node, context, y):
    def adapter(tool, x, i):
        position = (x, y + i*84)
        if tool == "Select":
            return builder.add_select([], position=position), "Output"
        if tool == "Formula":
            if x < 250 and context["tool"] == "Union":
                # Preserve the field set on asymmetric Formula / Select branches.
                return builder.add_formula([("Seq", "Int32", "4", "[Seq]")], position), "Output"
            name = "BeforeProbe" if x < 250 else "AfterProbe"
            return builder.add_formula([(name, "Int32", "4", "1")], position), "Output"
        if tool == "Filter":
            return builder.add_filter("1 = 1", position), "True"
        raise ValueError("Unsupported synthetic neighbor")

    incoming = iter(enumerate(context["upstream"]))
    outgoing = iter(enumerate(context["downstream"]))
    for index, (src, a, dst, b) in enumerate(list(builder.connections)):
        if dst == node:
            i, (tool, _) = next(incoming)
            if tool != "TextInput":
                before, port = adapter(tool, 150, i)
                builder.connections[index] = (before, port, node, b)
                builder.connect(src, before, source_anchor=a)
        if src == node:
            i, (tool, _) = next(outgoing)
            if tool != "DbFileOutput":
                after, port = adapter(tool, 380, i)
                builder.connections[index] = (node, a, after, "Input")
                builder.connect(after, dst, source_anchor=port, target_anchor=b)


def wrap_containers(root, builder, node, depth):
    from xml.etree import ElementTree as ET

    nodes = root.find("Nodes")
    element = nodes.find(f"Node[@ToolID='{node}']")
    for level in range(depth):
        nodes.remove(element)
        parent = ET.SubElement(nodes, "Node", ToolID=str(builder._tool_id()))
        gui = ET.SubElement(parent, "GuiSettings", Plugin="AlteryxGuiToolkit.ToolContainer.ToolContainer")
        position = element.find("GuiSettings/Position")
        ET.SubElement(gui, "Position", x=str(int(position.get("x"))-24), y=str(int(position.get("y"))-28),
                      width=str(110+48*level), height=str(108+56*level))
        config = ET.SubElement(ET.SubElement(parent, "Properties"), "Configuration")
        ET.SubElement(config, "Caption").text = "Synthetic context"
        ET.SubElement(config, "Disabled", value="False")
        ET.SubElement(config, "Folded", value="False")
        ET.SubElement(parent, "ChildNodes").append(element)
        element = parent
