from __future__ import annotations

from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.union import _expected_output_columns


def _ordered_inputs(inputs: dict[str, pd.DataFrame]) -> list[tuple[str, pd.DataFrame]]:
    return sorted(inputs.items(), key=lambda item: (item[0] != "Input", item[0]))


def _connection_name(index: int) -> str:
    return f"#{index}"


def _join_fields(config: dict[str, Any], connection: str) -> list[str]:
    for join in config.get("joins", []):
        if isinstance(join, dict) and str(join.get("connection")) == connection:
            return [str(field) for field in join.get("fields", [])]
    return []


def _prefix_frame(frame: pd.DataFrame, connection: str) -> pd.DataFrame:
    return frame.rename(columns={column: f"Input_{connection}_{column}" for column in frame.columns})


def _join_by_position(frames: list[tuple[str, pd.DataFrame]]) -> pd.DataFrame:
    pieces = []
    for connection, frame in frames:
        pieces.append(_prefix_frame(frame.reset_index(drop=True), connection))
    return pd.concat(pieces, axis=1)


def _join_by_fields(frames, keys_by_connection, output_join_only):
    prepared = []
    for connection, frame in frames:
        fields = keys_by_connection[connection]
        if not fields:
            raise ValueError(f"JoinMultiple config requires join fields for {connection}")
        ensure_fields_exist(frame, fields)
        prefixed = _prefix_frame(frame.reset_index(drop=True), connection)
        if not output_join_only:
            prefixed = prefixed.astype(object)
        left_keys = [f"Input_{connection}_{field}" for field in fields]
        prepared.append((connection, prefixed, left_keys))

    result = prepared[0][1]
    result_keys = prepared[0][2]
    if not output_join_only:
        first_keys = result_keys
        result_keys = [f"__join_key_{index}" for index in range(len(first_keys))]
        result = result.assign(**{temp: result[key] for temp, key in zip(result_keys, first_keys)})
    for connection, frame, keys in prepared[1:]:
        result = result.merge(frame, how="inner" if output_join_only else "outer", left_on=result_keys, right_on=keys)
        if not output_join_only:
            for temp, key in zip(result_keys, keys):
                result[temp] = result[temp].where(result[temp].notna(), result[key])
    if not output_join_only:
        result = result.drop(columns=result_keys)
    return result


def _apply_select(joined: pd.DataFrame, select_fields: list[dict[str, Any]], saved_columns=(), *, native_names=False) -> pd.DataFrame:
    if not select_fields and not native_names:
        return joined
    fields = {str(field["source"]): field for field in select_fields}
    keep_unknown = fields.get("*Unknown", {}).get("selected", True)
    selected = [name for name in joined if fields.get(name, {}).get("selected", keep_unknown)]
    output = joined.loc[:, selected].copy()
    renames = {}
    assigned = set()
    for source in selected:
        field = fields.get(source, {})
        rename = str(field.get("rename", source))
        if rename == source and source.startswith("Input_#"):
            original = source.split("_", 2)[-1]
            if original.casefold() not in assigned and source not in saved_columns and (native_names or original in saved_columns):
                rename = original
        assigned.add(rename.casefold())
        if rename != source:
            renames[source] = rename
    return output.rename(columns=renames)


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
        joined = _join_by_position(connections)
    else:
        keys_by_connection = {name: _join_fields(config, name) for name, _ in connections}
        joined = _join_by_fields(connections, keys_by_connection, config.get("output_join_only", True))
    output = _apply_select(joined, [field for field in config.get("select_fields", []) if isinstance(field, dict)],
                           _expected_output_columns(config.get("expected_output_schema")), native_names="output_join_only" in config)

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
