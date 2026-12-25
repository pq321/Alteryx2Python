from __future__ import annotations

from datetime import date
import re
import warnings
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import resolve_required_fields, snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.field_contracts import coerce_field, source_field_type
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


def _check_cartesian(frames, keys, inner, mode):
    """Check fan-out before materializing the product. One-to-many is unrestricted."""
    mode = mode.casefold()
    if mode not in {"allow", "warn", "error"}:
        raise ValueError(f"Unsupported JoinMultiple CartesianMode: {mode!r}")
    if mode == "allow" or sum(frame.duplicated(keys).any() for frame in frames) < 2:
        return
    counts = []
    repeated = {}
    for frame in frames:
        sizes = {}
        for row in frame[keys].itertuples(index=False, name=None):
            key = tuple(None if pd.isna(value) else value for value in row)
            sizes[key] = sizes.get(key, 0) + 1
            if sizes[key] == 2:
                repeated[key] = repeated.get(key, 0) + 1
        counts.append(sizes)
    excessive = []
    for key, dimensions in repeated.items():
        if dimensions < 2:
            continue
        size = 1
        for sizes in counts:
            size *= sizes.get(key, 0 if inner else 1)
        if size > 16:
            excessive.append(size)
    if excessive:
        message = (f"JoinMultiple: {len(excessive)} multidimensional groups exceed 16 records "
                   f"(largest {max(excessive)} records)")
        if mode == "warn":
            warnings.warn(message, RuntimeWarning, stacklevel=2)
        else:
            raise ValueError(message)


def _has_date_key(series):
    return (pd.api.types.is_datetime64_any_dtype(series.dtype)
            or source_field_type(series) in {"Date", "DateTime"}
            or series.dtype == object and any(isinstance(v, date) and not pd.isna(v) for v in series))


def _date_join_key(value):
    """Align typed dates with ISO text without parsing identifiers or discarding times."""
    if pd.isna(value):
        return None
    if isinstance(value, str):
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[ T][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?)?", value):
            return value
    elif not isinstance(value, date):
        return value
    try:
        return pd.Timestamp(value).isoformat(sep=" ")
    except ValueError:
        return value  # Invalid text must never match a null key.


def _join_by_fields(frames, keys_by_connection, output_join_only, *, sorted_grouping=False, cartesian_mode="Error"):
    prepared = []
    columns = []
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
        columns.append([frame[field] for field in fields])
        prepared.append(prefixed)

    # Decide per key across all inputs before checking fan-out or merging any pair.
    # Assign an explicit Series so pandas cannot re-infer datetime vs str on insertion.
    for key, streams in zip(keys, zip(*columns)):
        temporal = any(_has_date_key(series) for series in streams)
        for frame, series in zip(prepared, streams):
            values = (_date_join_key(v) for v in series) if temporal else series.array
            frame[key] = pd.Series(values, dtype=object)

    _check_cartesian(prepared, keys, output_join_only, cartesian_mode)
    result = prepared[0]
    for frame in prepared[1:]:
        result = result.merge(frame, how="inner" if output_join_only else "outer", on=keys)
    if sorted_grouping:
        # Order groups before projection, even if the join keys are deselected.
        # Stable sorting leaves the traversal within each group unchanged.
        result = sort_binary_frame(result, keys, [True] * key_count)
    return result.drop(columns=keys)


def active_join_fields(columns, select_fields):
    """Resolve projection metadata against the current inputs, independently of join keys."""
    active, stale = {}, []
    for field in resolve_select_fields(columns, select_fields):
        source = field["source"]
        if source == "*Unknown" or source in columns:
            active[source] = field
        elif field.get("selected", True):
            stale.append(field)
    return active, stale


def _apply_select(joined: pd.DataFrame, select_fields: list[dict[str, Any]], saved_columns=(), *,
                  order_changed=False, semantics="strict") -> pd.DataFrame:
    fields, stale = active_join_fields(joined.columns, select_fields)
    if stale:
        labels = [f["source"] + (" -> " + f["rename"] if f.get("rename") and f["rename"] != f["source"] else "")
                  for f in stale]
        warnings.warn("Skipping stale Join Multiple fields absent from current inputs: " + ", ".join(labels),
                      RuntimeWarning, stacklevel=2)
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
    # Resolve collisions only after exclusions, wildcard expansion and business renames.
    groups = {}
    names = {}
    automatic = set()
    for source in selected:
        field = fields.get(source, {})
        target = field.get("rename") or source
        if source.startswith("Input_#") and target.casefold() == source.casefold():
            bare = source.split("_", 2)[-1]
            # An explicit qualified name can be a saved collision with a formerly
            # live bare field. Keep literal renames when no such collision was saved.
            if not field.get("explicit_rename") or bare.casefold() in saved:
                target = bare
                automatic.add(source)
        names[source] = target
        groups.setdefault(target.casefold(), []).append(source)
        if dtype := field.get("dtype"):
            output[source] = coerce_field(output[source], dtype, field.get("size"), semantics=semantics)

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
    if len({name.casefold() for name in output}) != len(selected):
        raise ValueError("Duplicate JoinMultiple output name after applying input prefixes")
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
                                 sorted_grouping=config.get("sorted_grouping", False),
                                 cartesian_mode=config.get("cartesian_mode", "Error"))
    output = _apply_select(joined, [field for field in config.get("select_fields", []) if isinstance(field, dict)],
                           _expected_output_columns(config.get("expected_output_schema")),
                           order_changed=config.get("order_changed", False),
                           semantics=(context.runtime_config or {}).get("semantics", "strict"))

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
