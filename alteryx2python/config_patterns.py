"""Project saved Alteryx XML onto a small, explicitly public vocabulary."""

from collections import Counter, defaultdict
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import PureWindowsPath
import re

from .audit_contracts import _config_axes, contract_root
from .expressions.errors import UnsupportedExpressionError
from .expressions.functions import FUNCTION_REGISTRY
from .expressions.lexer import KEYWORDS, tokenize
from .parser.xml_parser import (
    TOOL_PARSERS, _element_to_dict, _iter_nodes, _normalize_config_only_tool_type,
    _normalize_macro_tool_type, _normalize_tool_type,
)
from .tools.registry import TOOL_REGISTRY
from .tools.sample import SAMPLE_MODES
from .tools.summarize import SPATIAL_ACTIONS, SUMMARY_ACTIONS

KNOWN_TOOLS = frozenset(TOOL_PARSERS) | frozenset(TOOL_REGISTRY.list_tool_types())
_TYPES = set("Bool Byte Int16 Int32 Int64 FixedDecimal Float Double String WString V_String V_WString "
             "Date Time DateTime Blob SpatialObj".split())
_EXPRESSION_TOKENS = KEYWORDS | set("(),+-*/><!=^%") | {"<=", ">=", "==", "!=", "TRUE", "FALSE"}
_FILE_OPTIONS = {
    "MultiFileType": {"Path", "FileName", "Suffix", "Prefix", "Name", "Sheet"},
    "OutputOption": {"OverwriteFile", "OverwriteSheet", "Create", "Append", "Overwrite", "RemoveFile",
                     "DeleteAndAppend"},
    "Delimeter": {",", "|", ";", r"\t", r"\0"},
}
_IO = {"DbFileOutput", "DbFileInput", "DynamicInput"}
_ENUMS = {
    ("Sample", "Mode"): SAMPLE_MODES,
    ("Summarize", "@action"): SUMMARY_ACTIONS | SPATIAL_ACTIONS,
    ("RecordID", "Position"): {"0", "1"},
    ("TextToColumns", "ErrorHandling"): {"Last", "Warn", "Ignore", "Error"},
    ("TextToColumns", "Delimeters/@value"): {",", ";", "|", ":", r"\s", r"\t", r"\n", r"\r"},
}
_FIELDS = {"field", "fieldname", "sourcefield", "targetfield", "multifilefield", "rename", "newname"}
_DATA = {"Data", "Passwords", "Password", "Script", "Code", "JupyterCode", "Notebook", "PythonCode"}
_ANCHORS = set("Left Right Input Output True False Join J L R T F Action Question Error".split())


def pattern_id(value):
    """Only call on projected data. Raw configuration digests stay on the local machine."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return sha256(encoded).hexdigest()[:24]


@lru_cache(maxsize=None)
def axes(tool):
    # Never look up files by arbitrary plugin names. Observed example values
    # in the schemas may include literal paths, names and expressions.
    if tool not in KNOWN_TOOLS:
        return {}
    return _config_axes(contract_root(), tool)


def _tool(element):
    gui = element.find("GuiSettings")
    plugin = gui.get("Plugin", "") if gui is not None else ""
    engine = element.find("./Properties/EngineSettings")
    if engine is None:
        engine = element.find("EngineSettings")
    macro = engine.get("Macro", "") if engine is not None else ""
    tool = _normalize_macro_tool_type(macro) or _normalize_tool_type(plugin)
    config = element.find("Properties/Configuration")
    if tool == "UNKNOWN" and config is not None:
        tool = _normalize_config_only_tool_type(_element_to_dict(config)) or tool
    if tool not in KNOWN_TOOLS:
        tool = "CustomMacro" if macro else "UnknownTool"
    return tool, macro or plugin


def _flag(element):
    if element is None:
        return "absent"
    return {"1": True, "0": False, "true": True, "false": False}.get(
        element.get("value", element.text or "").lower().strip(), "other")


def _expression(value, fields):
    try:
        tokens = tokenize(value)
    except UnsupportedExpressionError:
        return ["unparsed"]
    shape = []
    for i, token in enumerate(tokens):
        upper = token.upper()
        if token.startswith("["):
            item = _field(fields, token[1:-1])
        elif token.startswith(("'", '"')):
            item = "string"
        elif token.startswith("#"):
            item = "date"
        elif token[0].isdigit() or token[0] == ".":
            item = "number"
        elif upper in _EXPRESSION_TOKENS:
            item = upper
        elif i + 1 < len(tokens) and tokens[i + 1] == "(":
            item = upper if upper in FUNCTION_REGISTRY or upper in {"IIF", "IFNULL"} else "function"
        else:
            item = "identifier"
        shape.append(item)
    return shape


def _field(fields, value):
    return fields.setdefault(value.casefold(), f"field_{len(fields) + 1}")


def _value(tool, path, value, fields, axis):
    if not value:
        return "empty"
    key = path.rsplit("/", 1)[-1].lstrip("@")
    if key.lower() == "expression" and tool in KNOWN_TOOLS:
        return _expression(value, fields)
    if key.lower() in _FIELDS or path.endswith("Field/@name"):
        return _field(fields, value)
    if key.lower() in {"type", "fieldtype"} and value in _TYPES:
        return value
    if (key.lower() in {"size", "scale", "precision", "fieldsize"}
            and re.fullmatch(r"\d{1,10}(\.\d{1,2})?", value, re.ASCII)):
        return value
    if tool == "TextToColumns" and path in {"Configuration/NumFields/@value", "Configuration/Flags/@value"}:
        return value if re.fullmatch("[0-9]{1,6}", value) else "other"
    if tool in _IO:
        if key == "File":
            suffix = PureWindowsPath(value.partition("|||")[0]).suffix.lower()
            return suffix if suffix in {".csv", ".xlsx", ".xls", ".xlsb", ".yxdb", ".txt", ".parquet", ".json"} else "other"
        if key in {"FileFormat", "CodePage"} and re.fullmatch("[0-9]{1,5}", value):
            return value
        if value in _FILE_OPTIONS.get(key, ()):
            return value
    if value.casefold() in {"true", "false"}:
        return value.casefold() == "true"
    declared = {str(v).casefold(): str(v) for v in axis.get("declared", ())}
    option = "@action" if path.endswith("/@action") else path.removeprefix("Configuration/")
    declared.update({v.casefold(): v for v in _ENUMS.get((tool, option), ())})
    if value in {"0", "1"} and ("true" in declared or path.split("/")[-2] in {"MultiFile", "KeepField", "Disable"}):
        return value == "1"
    if value.casefold() in declared:
        return declared[value.casefold()]
    return "other" if declared else "set"


def _configuration(tool, config):
    settings, unknown, fields = [], {}, {}
    schema = axes(tool)

    def record(path, value):
        axis = schema.get(path)
        label = path
        if axis is None and path != "Configuration":
            label = unknown.setdefault(path, f"unknown_{len(unknown) + 1}")
            if not (tool == "TextInput" and path in {"Configuration/Fields/Field/@size",
                                                    "Configuration/Fields/Field/@type"}):
                state = {"true": True, "false": False, "": "empty"}.get(value.casefold(), "set")
                settings.append([label, state])
                return
        settings.append([label, _value(tool, path, value, fields, axis or {})])

    def walk(element, path):
        if element.tag in _DATA:
            record(path, "present" if len(element) or element.text else "")
            return
        if (element.text and element.text.strip()) or (not len(element) and not element.attrib):
            record(path, (element.text or "").strip())
        elif len(element) and not element.attrib:
            record(path, "present")
        for key, value in sorted(element.attrib.items()):
            record(f"{path}/@{key}", value)
        for child in element:
            walk(child, f"{path}/{child.tag}")

    if config is not None:
        walk(config, "Configuration")
    return settings, unknown


def extract_patterns(root):
    """Read saved nodes directly, even if a node parser or the compiler rejects the graph."""
    nodes = [(node, parent) for top in root.findall("Nodes/Node") for node, parent in _iter_nodes(top)]
    kinds = {node.get("ToolID"): _tool(node) for node, _ in nodes}
    upstream, downstream = defaultdict(list), defaultdict(list)
    for edge in root.findall("Connections/Connection"):
        src, dst = edge.find("Origin"), edge.find("Destination")
        if src is None or dst is None:
            continue
        a, b = src.get("ToolID"), dst.get("ToolID")
        for links, key, neighbor, port in ((upstream, b, a, src), (downstream, a, b, dst)):
            anchor = port.get("Connection")
            links[key].append([kinds.get(neighbor, ("UnknownTool",))[0], anchor if anchor in _ANCHORS else "other"])

    amp = any(_flag(root.find(key)) is True for key in ("Properties/RunWithE2", "Properties/RuntimeProperties/EnableEngine2"))
    cancel = _flag(root.find("Properties/CancelOnError"))
    writers = Counter()
    destinations = {}
    containers = {}
    output_count = 0
    for node, parent in nodes:
        key = node.get("ToolID")
        if kinds[key][0] == "DbFileOutput":
            output_count += 1
            dest = node.findtext("Properties/Configuration/File", "").partition("|||")[0]
            if dest:
                destinations[key] = str(PureWindowsPath(dest)).casefold()
                writers[destinations[key]] += 1
        containers[key] = (parent, _flag(node.find("Properties/Configuration/Disabled")))
    for node, parent in nodes:
        key = node.get("ToolID")
        tool, plugin = kinds[key]
        settings, unknown = _configuration(tool, node.find("Properties/Configuration"))
        pattern = {"tool": tool, "engine": "amp" if amp else "classic", "settings": settings}
        topology = {"tool": tool, "upstream": sorted(upstream[key]), "downstream": sorted(downstream[key]),
                    "containers": []}
        while parent in containers and len(topology["containers"]) < len(nodes):
            outer, disabled = containers[parent]
            topology["containers"].append([kinds[parent][0], disabled])
            parent = outer
        if tool == "DbFileOutput":
            topology.update(cancel_on_error=cancel, multiple_outputs=output_count > 1,
                            shared_destination=writers[destinations.get(key)] > 1)
        yield {"id": key, "plugin": plugin, "unknown_paths": unknown, "pattern": pattern, "topology": topology}
