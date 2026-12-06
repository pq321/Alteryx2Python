"""Observable macro effects and conservative static file access summaries."""
from __future__ import annotations

from dataclasses import dataclass


EFFECT_TOOLS = frozenset({
    "DbFileOutput", "PortfolioComposerRender", "Email", "BlobOutput", "RunCommand",
})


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


def summarize_macro_effects(workflow, embedded=None, *, stack=(), cache=None):
    """Summarize parsed nodes, keeping unknown/unreadable children for normal validation."""
    from alteryx2python.runtime.scheduling import _file_accesses, normalize_static_file_path

    embedded = workflow.metadata.get("embedded_macros", {}) if embedded is None else embedded
    cache = {} if cache is None else cache
    sinks, accesses, nested = set(), set(), []
    for node in workflow.nodes:
        cfg = node.config.get("normalized", node.config)
        if node.tool_type in EFFECT_TOOLS:
            sinks.add(node.tool_type)
        for value, role in _file_accesses(node, cfg):
            if path := normalize_static_file_path(value, cfg.get("base_dir")):
                accesses.add((path, role))
        child = macro_call_effects(node, embedded, stack=stack, cache=cache)
        if child is not None:
            accesses.update(child.file_accesses)
            sinks.update(child.sink_tools)
            if child.has_effects:
                nested.append(node.node_id)
    return MacroEffectSummary(
        has_effects=bool(sinks),
        sink_tools=tuple(sorted(sinks)),
        write_files=tuple(sorted({path for path, role in accesses if role != "read"})),
        read_files=tuple(sorted({path for path, role in accesses if role == "read"})),
        requires_delivery_profile=bool(sinks & {"Email", "PortfolioComposerRender"}),
        has_commands="RunCommand" in sinks,
        nested_effects=tuple(nested),
        file_accesses=tuple(sorted(accesses)),
    )


def macro_call_effects(node, embedded, *, stack=(), cache=None):
    if not node.tool_type.startswith("Macro_"):
        return None
    from xml.etree import ElementTree as ET

    from alteryx2python.generator.macro_sources import resolve_macro_path
    from alteryx2python.parser.xml_parser import XmlWorkflowParser

    cfg = node.config.get("normalized", node.config)
    raw = cfg.get("macro_path")
    path = resolve_macro_path(raw, cfg.get("base_dir", "."), embedded) if raw else None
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
        cache[key] = summarize_macro_effects(child, embedded, stack=(*stack, key), cache=cache)
    return cache[key]


def attach_macro_effects(workflow, embedded):
    """Attach serializable scheduling facts to Phase 1 caller nodes."""
    from dataclasses import asdict

    cache = {}
    for node in workflow.nodes:
        if (summary := macro_call_effects(node, embedded, cache=cache)) is not None:
            node.metadata["macro_effects"] = asdict(summary)
