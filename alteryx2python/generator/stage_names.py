"""Stable identifiers and business stage names."""

from __future__ import annotations

import keyword
import re
import textwrap
import unicodedata
from typing import Any

from alteryx2python.ir.models import NodeIR


def _ident(value: str, default: str = "step") -> str:
    normalized = unicodedata.normalize("NFKC", str(value)).lower()
    cleaned = re.sub(r"[\W_]+", "_", normalized).strip("_") or default
    if not cleaned.isidentifier() or keyword.iskeyword(cleaned):
        cleaned = f"{default}_{cleaned}"
    return cleaned if cleaned.isidentifier() else default


def _field_name(value: str) -> str:
    value = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", value)
    return _ident(re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value))


def _result_name(function: str) -> str:
    """Keep a stable local for each branch without repeating the stage name."""
    verb, _, detail = function.partition("_")
    prefix = {
        "compute": "",
        "select": "selected",
        "join": "joined",
        "sort": "sorted",
        "filter": "filtered",
        "summarize": "summary",
        "union": "combined",
        "deduplicate": "unique",
        "crosstab": "pivot",
    }.get(verb)
    if prefix is None:
        return f"{function}_df"
    detail = detail.split("_and_")[0].removeprefix("on_").removeprefix("by_")
    return "_".join(word for word in (prefix, detail) if word) or "result"


def _stage_docstring(summary: str) -> list[str]:
    clean = " ".join(summary.splitlines()).strip()
    if not clean:
        return []
    parts = textwrap.wrap(clean + ".", width=98, break_long_words=False, break_on_hyphens=False)
    if len(parts) == 1:
        return [repr(parts[0])]
    return ["(", *(f"    {part + ' '!r}" for part in parts[:-1]), f"    {parts[-1]!r}", ")"]


def _annotation_name(node: NodeIR) -> str:
    ann = node.metadata.get("annotation", {}).get("Name", "")
    if isinstance(ann, dict):
        ann = ann.get("text", "")
    name = str(ann or "").strip()
    if re.fullmatch(r"(?:(?:node|tool|input|output|reference)[\s_-]*)?#?\d+", name, flags=re.I):
        return ""
    numbered = re.fullmatch(r"(.+?)\s*(?:\(\d+\)|#\s*\d+)", name)
    if numbered and re.sub(r"[\W_]", "", numbered[1]).casefold() in {
        "node", "tool", "input", "output", "reference", node.tool_type.casefold()
    }:
        return ""
    return name


def _stage_name(node: NodeIR, cfg: dict[str, Any], *, operator=None) -> str:
    ann = _annotation_name(node)
    if ann:
        return ann
    kind = node.tool_type
    if kind in {"MacroLoopCall", "MacroSubgraphCall"}:
        return "run_" + (node.metadata.get("loop_macro_key") or node.metadata["reusable_macro_key"]) + "_stage"
    if kind == "Select":
        cols = [
            f.get("rename") or f["source"]
            for f in cfg.get("select_fields", [])
            if f.get("selected", True) and f.get("source") != "*Unknown"
        ]
        return "select_" + "_and_".join(map(_field_name, cols[:2])) if cols else "select_columns"
    if kind == "Formula":
        cols = [f["field"] for f in cfg.get("formula_fields", []) if f.get("enabled", True)]
        return "compute_" + "_and_".join(map(_field_name, cols[:2])) if cols else "compute_fields"
    if kind == "Filter":
        if operator is not None:
            from alteryx2python.generator.ir_optimizer import _referenced_fields

            fields = sorted({field for formula in operator.formulas
                             if formula.path == ("expression",) for field in _referenced_fields(formula.expression)})
            if fields:
                return "filter_by_" + "_and_".join(map(_field_name, fields[:2]))
        return "filter_rows"
    if operator is not None:
        if kind in {"JSONParse", "XMLParse"}:
            field = cfg.get("json_field") or cfg.get("xml_field") or "document"
            return f"parse_{kind.removesuffix('Parse').lower()}_{_field_name(field)}"
        if kind == "RecordID":
            return "assign_" + _field_name(cfg.get("field_name") or "RecordID")
        if kind == "Unique" and cfg.get("unique_fields"):
            return "deduplicate_by_" + "_and_".join(map(_field_name, cfg["unique_fields"][:2]))
        if kind == "PortfolioComposerTable":
            return "format_report_table"
        if kind == "JupyterCode":
            return "run_python_step"
    if kind == "Summarize":
        cols = [f["field"] for f in cfg.get("summarize_fields", []) if f.get("action") == "GroupBy"]
        return "summarize_by_" + "_and_".join(cols[:2]) if cols else "summarize_rows"
    if kind == "Sort":
        cols = [f["field"] for f in cfg.get("sort_fields", [])]
        return "sort_by_" + "_and_".join(cols[:2]) if cols else "sort_rows"
    if kind == "Join":
        from alteryx2python.tools.join import join_keys

        left = "_and_".join(map(_field_name, join_keys(cfg, "Left")))
        right = "_and_".join(map(_field_name, join_keys(cfg, "Right")))
        if not left or not right or cfg.get("by_position"):
            return "join_by_position"
        return f"join_on_{left}" if left == right else f"join_{left}_to_{right}"
    if kind == "MultiRowFormula":
        from alteryx2python.tools.multirowformula import _target_field

        return "compute_" + _field_name(_target_field(cfg))
    if kind == "CrossTab":
        return f"crosstab_{_field_name(cfg.get('data_field') or 'values')}_by_{_field_name(cfg.get('header_field') or 'category')}"
    if kind == "DynamicRename":
        return "rename_fields_by_" + _field_name(cfg.get("rename_mode") or "configuration")
    if kind == "Union":
        return "union_streams"
    if kind == "Unique":
        return "deduplicate_rows"
    if kind == "DynamicInput":
        field = cfg.get("read_list_field")
        return f"load_{_field_name(str(field))}_files" if field else "load_dynamic_files"
    if kind == "Directory":
        return "list_directory_files"
    return kind.lower()
