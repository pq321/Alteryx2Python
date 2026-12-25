from __future__ import annotations

from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import resolve_required_fields, snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.field_contracts import coerce_field
from alteryx2python.tools.join import normalize_join_key
from alteryx2python.tools.select import resolve_select_fields
from alteryx2python.tools.sort import sort_binary_frame
from alteryx2python.tools.union import _expected_output_columns


def _ordered_inputs(inputs: dict[str, pd.DataFrame]) -> list[tuple[str, pd.DataFrame]]:
    def order(item):
        name = item[0]
        suffix = name.removeprefix("Input_")
        return name != "Input", int(suffix) if suffix.isdecimal() else 0, name

    return sorted(inputs.items(), key=order)


def _connection_name(index: int) -> str:
    return f"#{index}"


def _join_fields(config: dict[str, Any], connection: str) -> list[str]:
    for join in config.get("joins", []):
        if isinstance(join, dict) and str(join.get("connection")) == connection:
            return [str(field) for field in join.get("fields", [])]
    return []


def _prefix_frame(frame: pd.DataFrame, connection: str) -> pd.DataFrame:
    return frame.rename(columns={column: f"Input_{connection}_{column}" for column in frame.columns})


def _join_by_position(frames: list[tuple[str, pd.DataFrame]], output_join_only=False) -> pd.DataFrame:
    pieces = []
    for connection, frame in frames:
        pieces.append(_prefix_frame(frame.reset_index(drop=True), connection))
    return pd.concat(pieces, axis=1, join="inner" if output_join_only else "outer")


def _join_by_fields(frames, keys_by_connection, output_join_only, *, sorted_grouping=False):
    prepared = []
    unmatchable = []
    key_count = len(keys_by_connection[frames[0][0]])
    keys = [f"__join_key_{index}" for index in range(key_count)]
    for connection, frame in frames:
        fields = keys_by_connection[connection]
        if not fields or len(fields) != key_count:
            raise ValueError(f"JoinMultiple requires the same number of join fields for {connection}")
        fields = resolve_required_fields(frame, fields)
        prefixed = _prefix_frame(frame.reset_index(drop=True), connection)
        if not output_join_only:
            prefixed = prefixed.astype(object)
        missing = frame[fields].isna().any(axis=1).to_numpy()
        for key, field in zip(keys, fields):
            prefixed[key] = pd.Series(
                (normalize_join_key(value) for value in frame[field]), index=prefixed.index, dtype=object
            )
        if not output_join_only and missing.any():
            unmatchable.append(prefixed.loc[missing])
        prepared.append(prefixed.loc[~missing])

    result = prepared[0]
    for frame in prepared[1:]:
        result = result.merge(frame, how="inner" if output_join_only else "outer", on=keys)
    if unmatchable:
        result = pd.concat([result, *unmatchable], ignore_index=True)
    if sorted_grouping:
        # Order groups before projection, even if the join keys are deselected.
        # Stable sorting leaves the traversal within each group unchanged.
        result = sort_binary_frame(result, keys, [True] * key_count)
    return result.drop(columns=keys)


def _apply_select(joined: pd.DataFrame, select_fields: list[dict[str, Any]], saved_columns=(), *,
                  order_changed=False) -> pd.DataFrame:
    fields = {field["source"]: field for field in resolve_select_fields(joined.columns, select_fields)}
    saved = {name.casefold() for name in saved_columns}
    keep_unknown = fields.get("*Unknown", {}).get("selected", True)
    ordered = [
        source for field in fields
        for source in ([name for name in joined if name not in fields] if field == "*Unknown" else [field])
        if source in joined
    ] if order_changed and fields else list(joined)
    selected = [
        name for name in ordered
        if (fields[name].get("selected", True) if name in fields else keep_unknown)
    ]
    output = joined.loc[:, selected].copy()
    # Designer can persist its automatic collision name as rename="Input_#N_field".
    # Resolve collisions only after exclusions, wildcard expansion and business renames.
    groups = {}
    names = {}
    automatic = set()
    for source in selected:
        field = fields.get(source, {})
        target = field.get("rename") or source
        if source.startswith("Input_#") and (target == source or field.get("explicit_rename")):
            target = source.split("_", 2)[-1]
            automatic.add(source)
        names[source] = target
        groups.setdefault(target.casefold(), []).append(source)
        if dtype := field.get("dtype"):
            output[source] = coerce_field(output[source], dtype, field.get("size"))

    aliases = {}
    for sources in groups.values():
        if len(sources) == 1:
            source = sources[0]
            if source in automatic:
                aliases[source.casefold()] = names[source]
            continue
        # A real rename owns its target. Otherwise prefer the unqualified
        # column from the saved projection, then the first selected input.
        explicit = [s for s in sources if s not in automatic]
        if len(explicit) > 1:
            raise ValueError(f"Duplicate JoinMultiple output name: {names[explicit[0]]}")
        preferred = [s for s in sources if s.casefold() not in saved and not fields.get(s, {}).get("explicit_rename")]
        bare = (explicit or preferred or sources)[0]
        for source in sources:
            if source != bare:
                names[source] = source
    output.columns = [names[source] for source in selected]
    output.attrs["join_multiple_sources"] = aliases
    return output


def joinmultiple_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if len(inputs) < 2:
        raise KeyError("JoinMultiple requires at least two input anchors")
    frames = _ordered_inputs(inputs)
    for _, frame in frames:
        if not isinstance(frame, pd.DataFrame):
            raise TypeError("JoinMultiple inputs must be pandas DataFrames")

    names = config.get("input_connection_names", {})
    connections = [(names.get(anchor, _connection_name(index)), frame)
                   for index, (anchor, frame) in enumerate(frames, start=1)]
    if bool(config.get("join_by_record_position", False)):
        joined = _join_by_position(connections, config.get("output_join_only", False))
    else:
        keys_by_connection = {name: _join_fields(config, name) for name, _ in connections}
        joined = _join_by_fields(connections, keys_by_connection, config.get("output_join_only", True),
                                 sorted_grouping=config.get("sorted_grouping", False))
    output = _apply_select(joined, [field for field in config.get("select_fields", []) if isinstance(field, dict)],
                           _expected_output_columns(config.get("expected_output_schema")),
                           order_changed=config.get("order_changed", False))

    outputs = {"Output": output.reset_index(drop=True)}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="JoinMultiple",
        source_tool_id=config.get("source_tool_id"),
        inputs=dict(frames),
        outputs=outputs,
        status="success",
        config={
            "join_by_record_position": bool(config.get("join_by_record_position", False)),
            "input_schema": {anchor: snapshot_schema(frame) for anchor, frame in frames},
            "output_schema": snapshot_schema(outputs["Output"]),
        },
    )
    return outputs


class JoinMultipleTool(BaseTool):
    tool_type = "JoinMultiple"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return joinmultiple_tool(inputs, config, context)
