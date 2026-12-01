"""Platform-neutral operators with bound names and Formula2 expression trees."""
from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from enum import StrEnum
from typing import Any

from alteryx2python.expressions.ast import ExpressionNode
from alteryx2python.expressions.parser import parse_expression
from alteryx2python.ir.models import EdgeIR, WorkflowIR


class OperatorKind(StrEnum):
    SCAN = "Scan"
    WRITE = "Write"
    PROJECT = "Project"
    FILTER = "Filter"
    DERIVE = "Derive"
    JOIN = "Join"
    UNION = "Union"
    AGGREGATE = "Aggregate"
    PIVOT = "Pivot"
    SORT = "Sort"
    WINDOW = "Window"
    PATTERN = "Pattern"
    CONTROL = "ControlBarrier"
    MACRO = "MacroCall"
    REPORT = "ReportSpec"
    EXTENSION = "Extension"


_KINDS = {
    tool: kind
    for kind, tools in {
        OperatorKind.SCAN: "DbFileInput TextInput Directory DynamicInput BlobInput MacroBoundaryInput",
        OperatorKind.WRITE: "DbFileOutput BlobOutput",
        OperatorKind.PROJECT: "Select DynamicSelect DynamicRename AutoField FieldInfo",
        OperatorKind.FILTER: "Filter Unique Sample",
        OperatorKind.DERIVE: "Formula MultiFieldFormula DateTime DateTimeNow GenerateRows RecordID",
        OperatorKind.JOIN: "Join JoinMultiple AppendFields FindReplace",
        OperatorKind.UNION: "Union",
        OperatorKind.AGGREGATE: "Summarize CountRecords",
        OperatorKind.PIVOT: "CrossTab Transpose",
        OperatorKind.SORT: "Sort",
        OperatorKind.WINDOW: "MultiRowFormula RunningTotal Rank Tile",
        OperatorKind.PATTERN: "RegEx TextToColumns XMLParse JSONParse",
        OperatorKind.CONTROL: "ControlContainer ToolContainer Detour DetourEnd BlockUntilDone Message Error RunCommand",
        OperatorKind.MACRO: "MacroInput MacroOutput MacroLoopCall MacroSubgraphCall",
        OperatorKind.REPORT: "PortfolioComposerLayout PortfolioComposerRender PortfolioComposerTable PortfolioComposerText Email",
    }.items()
    for tool in tools.split()
}


@dataclass(frozen=True, slots=True)
class Column:
    name: str
    type: str | None
    size: int | str | None
    scale: int | None
    source: str | None
    description: str | None


@dataclass(frozen=True, slots=True)
class Relation:
    anchor: str
    columns: tuple[Column, ...]


@dataclass(frozen=True, slots=True)
class Formula:
    path: tuple[str | int, ...]
    expression: ExpressionNode


@dataclass(frozen=True, slots=True)
class Operator:
    node_id: str
    kind: OperatorKind
    variant: str
    inputs: tuple[Relation, ...]
    outputs: tuple[Relation, ...]
    formulas: tuple[Formula, ...]

    def expression(self, *path: str | int) -> ExpressionNode:
        return next(formula.expression for formula in self.formulas if formula.path == path)


@dataclass(frozen=True, slots=True)
class CanonicalPlan:
    operators: tuple[Operator, ...]
    edges: tuple[EdgeIR, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"version": 1, "operators": [_encode(node) for node in self.operators],
                "edges": [_encode(edge) for edge in self.edges]}


def _encode(value):
    if is_dataclass(value):
        result = {field.name: _encode(getattr(value, field.name)) for field in fields(value)}
        if isinstance(value, ExpressionNode):
            result["kind"] = type(value).__name__
        return result
    if isinstance(value, (list, tuple)):
        return [_encode(item) for item in value]
    if isinstance(value, dict):
        return {name: _encode(item) for name, item in value.items()}
    return value


def _relations(anchors, schema):
    relations = []
    for anchor in anchors:
        saved = schema.get(anchor.name, schema)
        columns = tuple(
            Column(column["name"], column.get("type"), column.get("size"), column.get("scale"),
                   column.get("source"), column.get("description"))
            for column in saved.get("fields", ()) if column.get("name")
        )
        relations.append(Relation(anchor.name, columns))
    return tuple(relations)


def _expressions(tool, config):
    if tool == "Formula":
        for index, field in enumerate(config.get("formula_fields", [])):
            if field.get("enabled", True):
                yield ("formula_fields", index, "expression"), field["expression"]
    elif tool in {"Filter", "MultiFieldFormula", "MultiRowFormula"} and not config.get("unsupported_operator"):
        yield ("expression",), config["expression"]
    elif tool == "GenerateRows":
        for field in ("expression_init", "expression_cond", "expression_loop"):
            yield (field,), config[field]


def build_canonical_plan(
    workflow: WorkflowIR,
    bound_expressions: dict[tuple[str, tuple[str | int, ...]], ExpressionNode],
) -> CanonicalPlan:
    operators = []
    for node in workflow.nodes:
        variant = node.tool_type
        kind = OperatorKind.MACRO if variant.startswith("Macro_") else _KINDS.get(variant, OperatorKind.EXTENSION)
        config = node.config.get("normalized", node.config)
        formulas = tuple(
            Formula(path, bound_expressions.get((node.node_id, path)) or parse_expression(text))
            for path, text in _expressions(variant, config)
        )
        operators.append(Operator(node.node_id, kind, variant, _relations(node.input_anchors, node.expected_input_schema),
                                  _relations(node.output_anchors, node.expected_output_schema), formulas))
    return CanonicalPlan(tuple(operators), tuple(workflow.edges))
