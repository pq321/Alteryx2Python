from __future__ import annotations

from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.field_contracts import coerce_field, field_contract
from alteryx2python.tools.sort import sort_binary_frame


def join_keys(config, connection):
    return [str(join["field"]) for join in config.get("joins", [])
            if isinstance(join, dict) and join.get("connection") == connection and join.get("field")]


def _prefix_frame(frame: pd.DataFrame, prefix: str) -> pd.DataFrame:
    return frame.rename(columns={column: f"{prefix}_{column}" for column in frame.columns})


def normalize_join_key(value):
    """Compare text without changing the original key or coercing numbers."""
    if isinstance(value, str):
        return value.casefold()
    if pd.api.types.is_integer(value):
        return int(value)
    return value


def _selected_output(joined, select_fields, left_columns, right_columns, order_changed):
    fields = {field["source"]: field for field in select_fields}
    include_unknown = fields.get("*Unknown", {}).get("selected", False)
    default_names = {f"Left_{name}": name for name in left_columns}
    default_names.update({
        f"Right_{name}": f"Right_{name}" if name in left_columns else name
        for name in right_columns
    })
    selected = []
    for source in fields if order_changed else joined.columns:
        if source == "*Unknown":
            if include_unknown:
                selected.extend((name, default_names[name]) for name in joined if name not in fields)
        elif source in fields:
            field = fields[source]
            if field.get("selected", True) and source in joined:
                selected.append((source, field.get("rename", default_names[source])))
        elif include_unknown:
            selected.append((source, default_names[source]))
    output = joined[[source for source, _ in selected]].copy()
    schema = {field["name"]: field for field in joined.attrs.get("alteryx_schema", [])}
    projected = []
    for source, name in selected:
        field = fields.get(source, {})
        declaration = schema.get(source)
        if dtype := field.get("dtype"):
            size = field.get("size")
            output[source] = coerce_field(output[source], dtype, size)
            declaration = field_contract(dtype, size)
        if declaration:
            projected.append({**declaration, "name": name})
    output.columns = [name for _, name in selected]
    if projected or schema:
        output.attrs["alteryx_schema"] = projected
    return output


def join_records(left, right, left_keys, right_keys, by_position, *, amp=False):
    """Return matched and unmatched records before column selection."""
    if not by_position and (not left_keys or len(left_keys) != len(right_keys)):
        raise ValueError("Join requires equally many Left and Right fields")
    ensure_fields_exist(left, left_keys)
    ensure_fields_exist(right, right_keys)
    left_indexed = _prefix_frame(left.reset_index(drop=True), "Left")
    right_indexed = _prefix_frame(right.reset_index(drop=True), "Right")
    left_indexed["__left_index"] = range(len(left))
    right_indexed["__right_index"] = range(len(right))
    if by_position:
        merged = left_indexed.merge(right_indexed, left_on="__left_index", right_on="__right_index")
    else:
        keys = [f"__join_key_{index}" for index in range(len(left_keys))]
        for frame, prefix, names in ((left_indexed, "Left", left_keys), (right_indexed, "Right", right_keys)):
            for key, name in zip(keys, names):
                values = frame[f"{prefix}_{name}"]
                frame[key] = pd.Series(
                    (normalize_join_key(value) for value in values), index=frame.index, dtype=object
                )
        merged = left_indexed.dropna(subset=keys).merge(right_indexed.dropna(subset=keys), on=keys)
        # AMP traverses duplicate pairs left-first. Its group order remains engine dependent.
        ties = ["__left_index", "__right_index"] if amp else ["__right_index", "__left_index"]
        order = [*keys, *ties]
        merged = sort_binary_frame(merged, order, [True] * len(order))
    left_matched = set(merged["__left_index"].tolist())
    right_matched = set(merged["__right_index"].tolist())

    left_prefixed = merged[[f"Left_{column}" for column in left.columns]]
    right_prefixed = merged[[f"Right_{column}" for column in right.columns]]
    joined = pd.concat([left_prefixed, right_prefixed], axis=1)
    schema = [
        {**field, "name": f"{prefix}_{field['name']}"}
        for prefix, frame in (("Left", left), ("Right", right))
        for field in frame.attrs.get("alteryx_schema", [])
        if field["name"] in frame.columns
    ]
    if schema:
        joined.attrs["alteryx_schema"] = schema
    def unmatched(original, indexed, matched, index_name):
        remaining = indexed.loc[~indexed[index_name].isin(matched)]
        if not by_position and not amp and len(remaining) > 1:
            remaining = sort_binary_frame(remaining, keys, [True] * len(keys))
        return original.iloc[remaining[index_name].tolist()].reset_index(drop=True)

    return (joined, unmatched(left, left_indexed, left_matched, "__left_index"),
            unmatched(right, right_indexed, right_matched, "__right_index"))


def join_frames(left, right, left_keys, right_keys, fields, order_changed, by_position, *, amp=False):
    joined, left_only, right_only = join_records(left, right, left_keys, right_keys, by_position, amp=amp)
    if fields:
        joined = _selected_output(joined, fields, left.columns, right.columns, order_changed)
    return joined.reset_index(drop=True), left_only, right_only


def join_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Left" not in inputs or "Right" not in inputs:
        raise KeyError("Join tool requires Left and Right anchors")
    left, right = inputs["Left"], inputs["Right"]
    by_position = config.get("join_by_record_pos", False)
    left_keys = [] if by_position else join_keys(config, "Left")
    right_keys = [] if by_position else join_keys(config, "Right")
    fields = [field for field in config.get("select_fields", []) if isinstance(field, dict)]
    if fields and config.get("output_connection"):
        from alteryx2python.generator.native_relational import resolve_join_output_names

        explicit = [field["source"] for field in fields
                    if field.get("rename") != field["source"].split("_", 1)[-1]]
        fields = resolve_join_output_names(left.columns, right.columns, fields, explicit)
    outputs = dict(zip(("Join", "Left", "Right"), join_frames(
        left, right, left_keys, right_keys, fields, config.get("order_changed", True), by_position,
        amp=bool((context.runtime_config or {}).get("_amp_engine"))
    )))
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="Join",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Left": left, "Right": right},
        outputs=outputs,
        status="success",
        config={
            "left_field": left_keys[0] if left_keys else "",
            "right_field": right_keys[0] if right_keys else "",
            "input_schema": {"Left": snapshot_schema(left), "Right": snapshot_schema(right)},
            "output_schema": {anchor: snapshot_schema(frame) for anchor, frame in outputs.items()},
        },
    )
    return outputs


class JoinTool(BaseTool):
    tool_type = "Join"
    input_anchors = ("Left", "Right")
    output_anchors = ("Join", "Left", "Right")

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return join_tool(inputs, config, context)
