"""Inventory the configuration facts exposed by an installed Designer."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
import re
import shutil
from xml.etree import ElementTree as ET

from alteryx2python.parser.tool_catalog import CATALOG
from alteryx2python.parser.xml_parser import _normalize_macro_tool_type, _normalize_tool_type
from alteryx2python.runtime.app_config import question_manifest

from .runner import file_hash, write_json
from .schema_formats import collect_file_formats
from .schema_sources import collect_html, collect_legacy_html, collect_managed
from .scope import PALETTE_SCOPE

AMP_SENSITIVE = frozenset({
    "Sort", "Rank", "Unique", "CrossTab", "Tile", "FuzzyMatch", "Join",
    "JoinMultiple", "Union", "AppendFields", "Summarize", "CreateSamples",
    "RandomRecords", "Sample",
})

@dataclass
class ToolConfigSchema:
    tool_type: str
    category: str
    engine_tier: str
    axes: dict[str, dict] = field(default_factory=dict)
    anchors: dict[str, list[dict]] = field(default_factory=dict)
    sources: set[str] = field(default_factory=set)
    engine_bindings: dict[str, dict] = field(default_factory=dict)
    macro_questions: dict[str, list[dict]] = field(default_factory=dict)
    macro_actions: dict[str, list[dict]] = field(default_factory=dict)
    unresolved: list[str] = field(default_factory=list)
    domains: dict[str, dict] = field(default_factory=dict)
    structural_paths: set[str] = field(default_factory=set)
    unresolved_paths: list[str] = field(default_factory=list)
    format_domains: dict[str, dict] = field(default_factory=dict)
    installed_plugins: dict[str, str] = field(default_factory=dict)

    def observe(self, axis: str, value: str, *, legal_values=()) -> None:
        entry = self.axes.setdefault(axis, {"observed": set(), "declared": set()})
        if value:
            entry["observed"].add(value)
        entry["declared"].update(legal_values)

    def define(self, axis, kind, values, **evidence):
        observed = self.axes.get(axis, {}).get("observed", ())
        if kind == "boolean" and {value.casefold() for value in observed} - {"true", "false", "0", "1"}:
            return
        existing = self.domains.get(axis)
        if existing and existing["kind"] != kind:
            raise ValueError(f"Conflicting configuration domain for {self.tool_type} {axis}")
        domain = self.domains.setdefault(axis, {"kind": kind, "confidence": "static_only", "evidence": []})
        if evidence not in domain["evidence"]:
            domain["evidence"].append(evidence)
        self.observe(axis, "", legal_values=values)
        self.sources.add(evidence["path"])

    def to_dict(self) -> dict:
        result = asdict(self)
        format_axes = {axis for entry in self.format_domains.values() for axis in entry["axes"]}
        result["axes"] = {
            path: {
                "observed": sorted(axis["observed"]),
                "declared": sorted(axis["declared"]),
                "confidence": "static_only" if path in self.domains or path in format_axes else "observed_only",
            }
            for path, axis in sorted(self.axes.items())
        }
        result["sources"] = sorted(self.sources)
        result["structural_paths"] = sorted(self.structural_paths)
        result["domains"] = dict(sorted(self.domains.items()))
        if not self.installed_plugins:
            result.pop("installed_plugins")
        return result


_TOKEN = re.compile(r"[A-Za-z0-9_. +\-]{1,64}\Z")
_INSTANCE_TAGS = {"r", "c", "Record", "Row", "Cell", "Data", "Passwords"}
_INSTANCE_ATTRIBUTES = {"name", "field", "rename", "expression", "description"}


def _observe_xml(schema: ToolConfigSchema, element: ET.Element, path: str) -> None:
    # XML examples establish paths and observed values. Values such as field names
    # and expressions are instance data and cannot be treated as finite enums.
    value = (element.text or "").strip()
    schema.observe(path, value if not len(element) and _TOKEN.fullmatch(value) else "")
    if len(element) or element.attrib:
        schema.structural_paths.add(path)
    for name, value in element.attrib.items():
        schema.observe(f"{path}/@{name}", value if name.lower() not in _INSTANCE_ATTRIBUTES and _TOKEN.fullmatch(value) else "")
    for child in element:
        if isinstance(child.tag, str) and child.tag not in _INSTANCE_TAGS:
            _observe_xml(schema, child, f"{path}/{child.tag}")


_QUESTION_TOOLS = {
    "TextBox": "QuestionTextBox", "FileBrowse": "QuestionFileBrowse",
    "BooleanGroup": "CheckBoxGroup", "RadioGroup": "RadioButtonGroup",
}


def _observe_runtime(schemas, tree, ref):
    questions = tree.find("./Properties/RuntimeProperties/Questions")
    if questions is None:
        questions = tree.find("Questions")
    if questions is not None:
        for element in questions.iter("Question"):
            kind = (element.findtext("Type") or "").strip()
            tool = _QUESTION_TOOLS.get(kind, kind)
            if kind == "ListBox" and (element.findtext("Multiple") or "").casefold() == "false":
                tool = "DropDown"
            if schema := schemas.get(tool):
                schema.sources.add(ref)
                _observe_xml(schema, element, "RuntimeProperties/Questions/Question")
    actions = tree.find("./Properties/RuntimeProperties/Actions")
    if actions is None:
        actions = tree.find("Actions")
    if actions is not None and (schema := schemas.get("Action")):
        for action in actions.iter():
            if action.tag == "Action" or action.tag.startswith("Action") and action.tag != "Actions":
                schema.sources.add(ref)
                _observe_xml(schema, action, f"RuntimeProperties/Actions/{action.tag}")


def extract_schemas(
    alteryx_root: Path, *, tool_type: str | None = None, installed: dict | None = None,
) -> dict[str, ToolConfigSchema]:
    root = alteryx_root.resolve()
    bin_dir = root / "bin"
    if not bin_dir.is_dir():
        raise ValueError(f"Designer installation directory is unavailable: {bin_dir}")
    palette = {kind: category for category, kinds in PALETTE_SCOPE.items() for kind in kinds.split()}
    records = installed["tools"] if installed is not None else ()
    categories = {record["tool_type"]: record["category"] for record in records} if installed is not None else palette
    schemas = {
        kind: ToolConfigSchema(
            kind, category,
            "amp_only" if kind == "ControlContainer" else "classic_and_amp" if kind in AMP_SENSITIVE
            else "classic_primary" if kind in palette else "unverified",
        )
        for kind, category in categories.items()
        if tool_type is None or kind == tool_type
    }
    if not schemas:
        raise ValueError(f"Unknown scope tool: {tool_type}" if tool_type else "No configuration schemas found")
    plugins = {entry.plugin_id: entry.tool_type for entry in CATALOG}
    macro_plugins = {}
    for record in records:
        schema = schemas.get(record["tool_type"])
        if schema is None:
            continue
        plugin_id = record["plugin_id"]
        schema.installed_plugins[plugin_id] = record["registration"]
        schema.sources.update(evidence["path"] for evidence in record["sources"])
        if record["registration"] == "macro":
            for evidence in record["sources"]:
                if evidence["path"].lower().endswith(".yxmc"):
                    macro_plugins[evidence["path"].casefold()] = record["tool_type"]
        plugins[plugin_id] = record["tool_type"]
        if record["engine_bindings"]:
            schema.engine_bindings[plugin_id] = {"installed_bindings": record["engine_bindings"]}
    dll_hashes = {}
    for path in sorted((bin_dir / "HtmlPlugins").rglob("*Config.xml")):
        try:
            plugin = ET.parse(path).getroot()
        except ET.ParseError:
            continue
        schema = schemas.get(plugins.get(path.stem.removesuffix("Config"), path.stem.removesuffix("Config").split(".")[-1]))
        if schema is None:
            continue
        schema.sources.add(path.relative_to(root).as_posix())
        # Localized property files contribute sample references and labels only.
        for localization in sorted(path.parent.glob(path.stem + ".*.yxlang")):
            try:
                metadata = ET.parse(localization).getroot().find("./Properties/MetaInfo")
            except ET.ParseError:
                continue
            if metadata is not None:
                schema.sources.add(localization.relative_to(root).as_posix())
        for direction in ("Input", "Output"):
            anchors = plugin.findall(f"./GuiSettings/{direction}Connections/Connection")
            if anchors:
                schema.anchors[direction] = [dict(anchor.attrib) for anchor in anchors]
        gui = plugin.find("GuiSettings")
        if gui is not None:
            collect_legacy_html(root, schema, path, gui)
        engine = plugin.find("EngineSettings")
        if engine is not None:
            schema.engine_bindings.setdefault(path.parent.name, {}).update(engine.attrib)
    for entry in CATALOG:
        schema = schemas.get(entry.tool_type)
        if schema is None or not entry.engine_dll:
            continue
        dll = bin_dir / Path(entry.engine_dll).name
        if not dll.is_file():
            dll = bin_dir / "Plugins" / dll.name
        if dll.is_file():
            if dll not in dll_hashes:
                dll_hashes[dll] = file_hash(dll)
            binding = schema.engine_bindings.setdefault(entry.plugin_id, {})
            binding.update(dll=dll.relative_to(root).as_posix(), sha256=dll_hashes[dll], entry_point=entry.engine_entry)

    samples = root / "Samples"
    if (samples / "en").is_dir():
        samples /= "en"
    for folder in (bin_dir / "RuntimeData" / "Macros", samples):
        for path in sorted(folder.rglob("*")):
            if path.suffix.lower() not in {".yxmd", ".yxmc", ".yxwz"} or not path.is_file():
                continue
            ref = path.relative_to(root).as_posix()
            try:
                tree = ET.parse(path).getroot()
            except ET.ParseError:
                continue
            _observe_runtime(schemas, tree, ref)
            if folder != samples:
                macro = schemas.get(macro_plugins.get(ref.casefold(), _normalize_macro_tool_type(path.name)))
                if macro:
                    macro.sources.add(ref)
                    try:
                        questions = question_manifest(tree)
                    except ValueError:
                        questions = []
                    macro.macro_questions[ref] = [asdict(question) for question in questions]
                    action_tree = tree.find("./Properties/RuntimeProperties/Actions")
                    if action_tree is None:
                        action_tree = tree.find("Actions")
                    if action_tree is not None:
                        macro.macro_actions[ref] = [
                            {"kind": action.tag, "id": action.get("id"),
                             "destination": action.get("destination") or action.findtext("Destination")}
                            for action in action_tree.iter() if action.tag.startswith("Action") and action.tag != "Actions"
                        ]
                    for question in questions:
                        axis = f"Questions/{question.name}"
                        macro.observe(axis, str(question.default))
                        if question.choices:
                            macro.define(axis, "enum", question.choices, source="macro_question", path=ref)
                        elif question.kind in {"BooleanGroup", "CheckBoxGroup"}:
                            macro.define(axis, "boolean", ("False", "True"), source="macro_question", path=ref)
            for node in tree.iter("Node"):
                gui = node.find("GuiSettings")
                engine = node.find("EngineSettings")
                plugin_id = gui.get("Plugin", "") if gui is not None else ""
                macro_path = engine.get("Macro", "") if engine is not None else ""
                kind = plugins.get(plugin_id, _normalize_tool_type(plugin_id)) if plugin_id else _normalize_macro_tool_type(macro_path)
                schema = schemas.get(kind)
                config = node.find("./Properties/Configuration")
                if schema is not None and config is not None:
                    schema.sources.add(ref)
                    _observe_xml(schema, config, "Configuration")
    inspector = shutil.which("ilspycmd")
    if inspector:
        namespaces = {plugin_id.rpartition(".")[0]: kind for plugin_id, kind in plugins.items() if "." in plugin_id}
        # These native wrappers expose a namespace shared with the tool short name.
        namespaces.update({f"AlteryxBasePluginsGui.{kind}": kind for kind in schemas})
        collect_managed(root, schemas, namespaces, inspector)
    collect_html(root, schemas)
    collect_file_formats(root, schemas)
    for schema in schemas.values():
        if not schema.sources:
            schema.unresolved.append("No configuration definitions or samples located")
        format_axes = {axis for entry in schema.format_domains.values() for axis in entry["axes"]}
        schema.unresolved_paths = [
            axis for axis, values in sorted(schema.axes.items())
            if axis not in schema.domains and axis not in format_axes and not values["declared"] and (
                axis not in schema.structural_paths or values["observed"]
            )
        ]
        if schema.unresolved_paths:
            schema.unresolved.append(f"{len(schema.unresolved_paths)} configuration paths lack a proven domain")
        elif not schema.domains or not any(
            path.startswith(("Samples/", "bin/RuntimeData/Macros/")) for path in schema.sources
        ):
            schema.unresolved.append("Designer control inventory has not been confirmed")
        if schema.format_domains:
            schema.unresolved.append("Other formats and tool-specific restrictions still require inspection")
    return schemas


def extract_tool_schema(tool_type: str, alteryx_root: Path) -> ToolConfigSchema:
    return extract_schemas(alteryx_root, tool_type=tool_type)[tool_type]


def sync_schemas(
    alteryx_root: Path, destination: Path, *, tool_type: str | None = None, installed: dict | None = None,
) -> dict:
    schemas = extract_schemas(alteryx_root, tool_type=tool_type, installed=installed)
    destination.mkdir(parents=True, exist_ok=True)
    for kind, schema in schemas.items():
        write_json(destination / f"{kind}.json", schema.to_dict())
    return {"tools": len(schemas), "unresolved_tools": [kind for kind, schema in schemas.items() if schema.unresolved]}
