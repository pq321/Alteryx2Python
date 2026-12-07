"""Observable macro effects and conservative static file access summaries."""
from __future__ import annotations

from dataclasses import dataclass
from xml.etree import ElementTree as ET


EFFECT_TOOLS = frozenset({
    "DbFileOutput", "PortfolioComposerRender", "Email", "BlobOutput", "RunCommand",
})
VALIDATION_TOOLS = frozenset({"Message"})


def has_interface_validation(workflow):
    if workflow.metadata.get("action_validations"):
        return True
    if not workflow.source_xml:
        return False
    root = ET.fromstring(workflow.source_xml)
    return any((action.findtext("Type") or "").strip() == "Error"
               for action in root.findall("Properties/RuntimeProperties/Actions//Action"))


@dataclass(frozen=True)
class MacroEffectSummary:
    has_effects: bool = False
    sink_tools: tuple[str, ...] = ()
    write_files: tuple[str, ...] = ()
    read_files: tuple[str, ...] = ()
    requires_delivery_profile: bool = False
    has_commands: bool = False
    nested_effects: tuple[str, ...] = ()
    # Preserve write modes for the scheduler (e.g. replace workbook before append).
    file_accesses: tuple[tuple[str, str], ...] = ()
    validation_tools: tuple[str, ...] = ()


def summarize_macro_effects(workflow, embedded=None, *, bindings=None, stack=(), cache=None):
    """Summarize parsed nodes, keeping unknown/unreadable children for normal validation."""
    from alteryx2python.runtime.scheduling import _file_accesses, normalize_static_file_path

    embedded = workflow.metadata.get("embedded_macros", {}) if embedded is None else embedded
    bindings = workflow.metadata.get("embedded_macro_bindings", {}) if bindings is None else bindings
    cache = {} if cache is None else cache
    sinks, accesses, nested = set(), set(), []
    validations = {"ActionError"} if has_interface_validation(workflow) else set()
    for node in workflow.nodes:
        cfg = node.config.get("normalized", node.config)
        if node.tool_type in EFFECT_TOOLS:
            sinks.add(node.tool_type)
        if node.tool_type in VALIDATION_TOOLS:
            validations.add(node.tool_type)
        for value, role in _file_accesses(node, cfg):
            if path := normalize_static_file_path(value, cfg.get("base_dir")):
                accesses.add((path, role))
        child = macro_call_effects(node, embedded, bindings=bindings, stack=stack, cache=cache)
        if child is not None:
            accesses.update(child.file_accesses)
            sinks.update(child.sink_tools)
            validations.update(child.validation_tools)
            if child.has_effects:
                nested.append(node.node_id)
    return MacroEffectSummary(
        has_effects=bool(sinks or validations),
        sink_tools=tuple(sorted(sinks)),
        write_files=tuple(sorted({path for path, role in accesses if role != "read"})),
        read_files=tuple(sorted({path for path, role in accesses if role == "read"})),
        requires_delivery_profile=bool(sinks & {"Email", "PortfolioComposerRender"}),
        has_commands="RunCommand" in sinks,
        nested_effects=tuple(nested),
        file_accesses=tuple(sorted(accesses)),
        validation_tools=tuple(sorted(validations)),
    )


def macro_call_effects(node, embedded, *, bindings=None, stack=(), cache=None):
    if not node.tool_type.startswith("Macro_"):
        return None
    from alteryx2python.generator.macro_sources import resolve_macro_path
    from alteryx2python.parser.xml_parser import XmlWorkflowParser

    cfg = node.config.get("normalized", node.config)
    raw = cfg.get("macro_path")
    path = resolve_macro_path(raw, cfg.get("base_dir", "."), embedded, bindings=bindings) if raw else None
    if path is None or str(path) in stack:
        return None
    key = str(path)
    cache = {} if cache is None else cache
    if key not in cache:
        parser = XmlWorkflowParser()
        try:
            child = parser.parse_xml(embedded[key], path) if key in embedded else parser.parse(path)
        except (OSError, ET.ParseError, ValueError):
            return None
        cache[key] = summarize_macro_effects(child, embedded, bindings=bindings, stack=(*stack, key), cache=cache)
    return cache[key]


def attach_macro_effects(workflow, embedded, *, bindings=None):
    """Attach serializable scheduling facts to Phase 1 caller nodes."""
    from dataclasses import asdict

    cache = {}
    for node in workflow.nodes:
        if (summary := macro_call_effects(node, embedded, bindings=bindings, cache=cache)) is not None:
            node.metadata["macro_effects"] = asdict(summary)
