from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.sort import sort_binary_frame


def _record_tile_numbers(positions, row_count, tile_count):
    if tile_count > row_count:
        if row_count == 1:
            return positions + 1
        return (positions * (tile_count - 1) // (row_count - 1)) + 1
    quotient, remainder = divmod(row_count, tile_count)
    boundaries = np.cumsum([quotient + 1] * remainder + [quotient] * (tile_count - remainder))
    return pd.Series(boundaries.searchsorted(positions, side="right") + 1, index=positions.index, dtype="Int64")


def _tile_sequence(tiles):
    return tiles.groupby(tiles, sort=False).cumcount().add(1).astype("Int64")


def _equal_records_tiles(frame, num_tiles, sort_field, group_field):
    if num_tiles < 1:
        raise ValueError("Equal Records requires a positive tile count")
    ensure_fields_exist(frame, [field for field in (sort_field, group_field) if field])
    if sort_field:
        values = frame[sort_field]
        ascending = pd.api.types.infer_dtype(values, skipna=True) not in {
            "integer", "floating", "mixed-integer-float", "decimal",
        }
        frame = sort_binary_frame(frame, [sort_field], [ascending])

    positions = pd.Series(range(len(frame)), index=frame.index, dtype="Int64")
    if frame.empty:
        return frame.assign(Tile_Num=positions, Tile_SequenceNum=positions)

    if group_field:
        group = frame[group_field]
        # A contiguous run belongs to the tile containing its first record.
        group_starts = group.ne(group.shift()).fillna(True)
        positions = positions.where(group_starts).ffill().astype("Int64")
    tiles = _record_tile_numbers(positions, len(frame), num_tiles)
    if group_field:
        tiles = tiles.where(group.notna())
    return frame.assign(Tile_Num=tiles, Tile_SequenceNum=_tile_sequence(tiles))


def _equal_sum(frame: pd.DataFrame, field: str, num_tiles: int) -> pd.Series:
    if num_tiles < 1:
        raise ValueError("Equal Sum requires a positive tile count")
    values = pd.to_numeric(frame[field], errors="coerce").fillna(0).to_numpy(dtype=float)
    positions = pd.Series(range(len(frame)), index=frame.index, dtype="Int64")
    if frame.empty:
        return positions
    cumulative = values.cumsum()
    total = cumulative[-1]
    if total == 0:
        return _record_tile_numbers(positions, len(frame), num_tiles)
    num_tiles = min(num_tiles, len(frame))
    boundaries = []
    start = 0
    nonnegative = (values >= 0).all()
    for tile in range(1, num_tiles):
        target = (total / num_tiles) * tile
        stop = len(values) - (num_tiles - tile)
        candidates = cumulative[start:stop]
        if nonnegative:
            above = min(candidates.searchsorted(target), len(candidates) - 1)
            below = max(above - 1, 0)
            offset = below if abs(candidates[below] - target) <= abs(candidates[above] - target) else above
        else:
            offset = int(abs(candidates - target).argmin())
        start += offset + 1
        boundaries.append(start)
    return pd.Series(np.searchsorted(boundaries, positions, side="right") + 1, index=frame.index, dtype="Int64")


_SMART_TILE_LABELS = ["Extremely Low", "Low", "Below Average", "Average", "Above Average", "High", "Extremely High"]


def _smart_tile(frame, field, name_mode):
    output = sort_binary_frame(frame, [field], [False])
    numeric = pd.to_numeric(output[field], errors="coerce")
    present = numeric.dropna()
    log_scale = not present.empty and (present > 0).all()
    values = np.log(present) if log_scale else present
    mean = values.mean()
    spread = values.std() if len(values) > 1 else 0
    thresholds = np.array([mean + spread * offset for offset in (-2.5, -1.5, -0.5, 0.5, 1.5, 2.5)])
    tiles = pd.Series(pd.NA, index=output.index, dtype="Int64")
    if len(present):
        tiles.loc[present.index] = thresholds.searchsorted(values, side="left") - 3
    output = output.assign(Tile_Num=tiles, Tile_SequenceNum=_tile_sequence(tiles))
    if name_mode in {"Short", "Verbose"}:
        labels = _SMART_TILE_LABELS
        if name_mode == "Verbose":
            if log_scale:
                thresholds = np.exp(thresholds)
            endpoints = [f"{number:.3g}" for number in thresholds]
            ranges = [f"Below {endpoints[0]}",
                      *(f"{lower} to {upper}" for lower, upper in zip(endpoints, endpoints[1:])),
                      f"Above {endpoints[-1]}"]
            labels = [f"{label} ({bounds})" for label, bounds in zip(labels, ranges)]
        output["SmartTile_Name"] = tiles.map(dict(enumerate(labels, start=-3)))
    return output


def _manual(frame: pd.DataFrame, field: str, cutoffs: list[float]) -> pd.Series:
    values = pd.to_numeric(frame[field], errors="coerce")
    bins = [-float("inf"), *cutoffs, float("inf")]
    return pd.cut(values, bins=bins, labels=False, include_lowest=True).astype("Int64") + 1


def _unique_value(frame, fields, group_fields, dont_sort):
    if not fields:
        raise ValueError("Tile Unique Value requires at least one field")
    keys = list(dict.fromkeys([*group_fields, *fields]))
    ensure_fields_exist(frame, keys)
    order = group_fields if dont_sort else keys
    out = sort_binary_frame(frame, order, [True] * len(order))
    tiles = out.groupby(keys, sort=False, dropna=False, observed=True)
    sequence = tiles.cumcount().add(1)
    if group_fields:
        starts = sequence.eq(1).groupby([out[field] for field in group_fields], sort=False, dropna=False).cumsum()
        number = starts.groupby([out[field] for field in keys], sort=False, dropna=False).transform("first")
    else:
        number = tiles.ngroup().add(1)
    return out.assign(Tile_Num=number.astype("Int32"), Tile_SequenceNum=sequence.astype("Int32"))


def _tile_group(frame: pd.DataFrame, config: dict[str, Any]) -> pd.DataFrame:
    method = str(config.get("method", "EqualRecords"))
    output = frame.copy()
    if method == "EqualRecords":
        sort_field = str(config.get("sort_field") or "")
        group_field = config.get("equal_records_group_field")
        return _equal_records_tiles(output, int(config.get("num_tiles", 1)), sort_field, group_field)
    elif method == "EqualSum":
        field = str(config.get("sum_field", ""))
        ensure_fields_exist(output, [field])
        output["Tile_Num"] = _equal_sum(output, field, int(config.get("num_tiles", 1))).astype("Int64")
    elif method == "Manual":
        field = str(config.get("field", ""))
        ensure_fields_exist(output, [field])
        output["Tile_Num"] = _manual(output, field, [float(value) for value in config.get("cutoffs", [])])
    elif method == "SmartTile":
        field = str(config.get("field", ""))
        ensure_fields_exist(output, [field])
        return _smart_tile(output, field, config.get("name_field", ""))
    else:
        raise NotImplementedError(f"Tile method is not supported: {method}")
    output["Tile_SequenceNum"] = _tile_sequence(output["Tile_Num"])
    return output


def tile_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("Tile tool requires an Input anchor")
    input_frame = inputs["Input"]
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")
    group_fields = [str(field) for field in config.get("group_fields", [])]
    ensure_fields_exist(input_frame, group_fields)

    if config.get("method") == "UniqueValue":
        output = _unique_value(input_frame, config.get("unique_fields", []), group_fields, config.get("dont_sort", False))
    elif group_fields:
        ordered = sort_binary_frame(input_frame, group_fields, [True] * len(group_fields))
        pieces = [
            _tile_group(group.reset_index(drop=True), config)
            for _, group in ordered.groupby(group_fields, sort=False, dropna=False, observed=True)
        ]
        output = pd.concat(pieces, ignore_index=True) if pieces else _tile_group(input_frame, config)
        if config.get("method") == "Manual":
            output["Tile_SequenceNum"] = _tile_sequence(output["Tile_Num"])
    else:
        output = _tile_group(input_frame.reset_index(drop=True), config)

    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="Tile",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={
            "method": config.get("method", "EqualRecords"),
            "group_fields": group_fields,
            "input_schema": snapshot_schema(input_frame),
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class TileTool(BaseTool):
    tool_type = "Tile"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return tile_tool(inputs, config, context)
