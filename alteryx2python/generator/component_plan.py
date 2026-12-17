"""Place already scheduled operations in modules without moving their calls."""

from __future__ import annotations

import ast
from collections import Counter

from alteryx2python.ir.canonical import OperatorKind as Kind

MODULES = {
    "connections": "Embedded Python and external requests. Review these before execution.",
    "normalization": "Prepare columns and extract fields from source documents.",
    "relationships": "Combine tables and resolve lookup fields.",
    "reporting": "Build summaries, pivot tables and report layouts.",
    "transforms": "Workflow computations over in-memory tables.",
}
_ROLES = {
    Kind.PATTERN: "normalization",
    Kind.PROJECT: "normalization",
    Kind.JOIN: "relationships",
    Kind.UNION: "relationships",
    Kind.AGGREGATE: "reporting",
    Kind.PIVOT: "reporting",
    Kind.REPORT: "reporting",
}
_SHAREABLE = {
    "Select", "Formula", "Sort", "Join", "JoinMultiple", "Union", "Filter", "Summarize", "Unique",
    "RecordID", "CrossTab", "Transpose", "DataCleansing", "JSONParse", "XMLParse",
    "RegEx", "TextToColumns", "FindReplace", "AppendFields", "DynamicRename",
}
_ROW_TOOLS = {"Select", "Formula", "Filter", "DataCleansing", "RecordID", "AutoField"}
_DOCUMENTS = {"JSONParse", "XMLParse"}


def can_fuse(group, candidate):
    """Choose a readable stage within a single unguarded, one-consumer stream."""
    last = group[-1]
    kinds = {op.tool_type for op in group}
    size = sum(op.statement_count for op in group) + candidate.statement_count
    if not candidate.is_computation or not last.is_computation:
        return False
    if candidate.tool_type == "Sort":
        return kinds == {"Summarize"} or (last.can_inline_linear and kinds <= _ROW_TOOLS and size <= 32)
    if kinds <= _ROW_TOOLS and candidate.tool_type in _ROW_TOOLS:
        return last.can_inline_linear and candidate.can_inline_linear and size <= 36

    # The parser and pivot still execute their own kernels, including checks
    # for missing fields, empty inputs and repeated document elements.
    if candidate.annotated or candidate.runtime_kwargs or any(op.runtime_kwargs for op in group):
        return False
    if len(candidate.output_vars) != 1 or size > 30 or sum(len(op.body_lines) for op in (*group, candidate)) > 65:
        return False
    if last.tool_type == "CrossTab":
        return candidate.tool_type in {"Select", "DynamicRename"} and (
            candidate.tool_type != "Select" or candidate.can_inline_linear
        )
    if group[0].tool_type in _DOCUMENTS and kinds <= (_DOCUMENTS | _ROW_TOOLS):
        return candidate.tool_type == "CrossTab" or (candidate.tool_type in _ROW_TOOLS and candidate.can_inline_linear)
    return False


def _signature(code):
    """Only the body and complete signature of a generated pure function can be shared."""
    fn = ast.parse(code).body[0]
    fn.name = "_"
    if ast.get_docstring(fn) is not None:
        fn.body = fn.body[1:]
    return ast.dump(fn)


def plan_components(emitter, calls):
    """Keep the schedule, guards and logical audit identity distinct from shared definitions."""
    stages = {op.func_name: op for op in calls if not isinstance(op, str)}
    roles = {}
    signatures = {}
    definitions = []
    for name, ids, code in emitter.stage_defs:
        op = stages[name]
        if not op.is_computation:
            definitions.append((name, ids, code))
            continue
        operators = [emitter.operators[node] for node in ids]
        kinds = {item.kind for item in operators}
        role = _ROLES.get(operators[0].kind, "transforms")
        if operators[0].variant in {"JupyterCode", "Download"}:
            role = "connections"
        elif operators[0].kind not in {Kind.PATTERN, Kind.PIVOT} and kinds & {Kind.DERIVE, Kind.FILTER}:
            role = "transforms"
        roles[name] = role
        if not op.runtime_kwargs and all(item.variant in _SHAREABLE for item in operators):
            key = (role, _signature(code))
            first = signatures.setdefault(key, name)
            if first != name:
                emitter.shared_stages[name] = first
                continue
        definitions.append((name, ids, code))

    # Keep small workflows in one file. Never create a separate one-function
    # module just because the workflow includes a single join or sort.
    counts = Counter(role for name, role in roles.items() if name not in emitter.shared_stages)
    for name, role in roles.items():
        separate = role == "connections" or (sum(counts.values()) >= 8 and counts[role] >= 2)
        emitter.stage_modules[name] = role if separate else "transforms"
    emitter.stage_defs = definitions
