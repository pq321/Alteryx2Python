from __future__ import annotations

from typing import Any
import warnings

import pandas as pd

from alteryx2python.comparison.schema_diff import snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.field_contracts import (
    DEFAULT_SIZES, STRING_TYPES, TEMPORAL_TYPES, coerce_field, field_text,
)


def union_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if not inputs:
        raise KeyError("Union tool requires at least one input anchor")
    mode = str(config.get("mode", "ByName"))

    ordered_anchors = _ordered_input_anchors(inputs, config)
    ordered_frames = [inputs[anchor] for anchor in ordered_anchors]
    # OutputOrder controls record blocks. Field layout follows the input connections.
    schema_frames = [inputs[anchor] for anchor in connection_order(inputs)]
    if mode.lower() == "byname":
        output_mode, error_mode = byname_union_options(config)
        check_byname_fields(ordered_frames, error_mode, context.record_warning)
        columns = _byname_output_columns(schema_frames, output_mode)
        frames = ordered_frames
    elif mode.lower() == "bypos":
        columns = _bypos_output_columns(schema_frames, config)
        frames = [rename_union_fields(frame, columns[:len(frame.columns)]) for frame in ordered_frames]
    elif mode.lower() in {"manual", "manualdelayed"}:
        columns, frames = _align_manual(ordered_anchors, inputs, config)
    else:
        raise NotImplementedError(f"Unsupported Union mode: {mode}")
    output = stack_union_rows(frames, columns)
    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="Union",
        source_tool_id=config.get("source_tool_id"),
        inputs=inputs,
        outputs=outputs,
        status="success",
        config={
            "mode": mode,
            "input_schema": {anchor: snapshot_schema(frame) for anchor, frame in inputs.items()},
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


# Minimum Designer text widths when a numeric field promotes to variable text.
_NUMERIC_TEXT_WIDTHS = {
    "Byte": 3, "Int16": 6, "Int32": 10, "Int64": 20,
    "Float": 13, "Double": 23, "FixedDecimal": 19, "Bool": 5,
}
_INFERRED_TYPES = {"string": "string", "integer": "Int64", "floating": "Double",
                   "mixed-integer-float": "Double", "mixed-integer": "mixed-text-numeric",
                   "decimal": "FixedDecimal", "boolean": "Bool", "date": "Date", "time": "Time",
                   "datetime": "DateTime", "datetime64": "DateTime"}


def _byname_output_columns(frames, mode="All"):
    if str(mode).lower() == "subset":
        return [name for name in frames[0].columns if all(name in frame.columns for frame in frames[1:])]
    return list(dict.fromkeys(column for frame in frames for column in frame.columns))


def byname_union_options(config):
    output_mode = str(config.get("by_name_output_mode", "All"))
    error_mode = str(config.get("by_name_error_mode", "Warning"))
    if output_mode.lower() not in {"all", "subset"}:
        raise ValueError(f"Unsupported Union ByName_OutputMode: {output_mode!r}")
    if error_mode.lower() not in {"error", "warning", "ignore"}:
        raise ValueError(f"Unsupported Union ByName_ErrorMode: {error_mode!r}")
    return output_mode.lower(), error_mode.lower()


def check_byname_fields(frames, error_mode, warn=None):
    if error_mode == "ignore":
        return
    expected_fields = set(frames[0].columns)
    if all(set(frame.columns) == expected_fields for frame in frames[1:]):
        return
    message = "Union inputs have different fields"
    if error_mode == "error":
        raise ValueError(message)
    if warn is None:
        warnings.warn(message, RuntimeWarning, stacklevel=2)
    else:
        warn(message)


def rename_union_fields(frame, columns):
    renamed = frame.copy(deep=False)
    renamed.columns = columns
    field_names = dict(zip(frame.columns, columns))
    if "alteryx_schema" in frame.attrs:
        renamed.attrs["alteryx_schema"] = [
            {**field, "name": field_names[field["name"]]} for field in frame.attrs["alteryx_schema"]
            if field["name"] in field_names
        ]
    return renamed


def _union_kind(series, declaration):
    if declaration.get("type"):
        return {"bool": "Bool", "int64": "Int64", "float64": "Double"}.get(
            declaration["type"], declaration["type"]
        )
    if isinstance(series.dtype, pd.StringDtype):
        return "string"
    if str(series.dtype).lower() == "float32":
        return "Float"
    inferred = pd.api.types.infer_dtype(series, skipna=True)
    if inferred == "mixed" and any(isinstance(value, str) for value in series):
        return "mixed-text-numeric"
    return _INFERRED_TYPES.get(inferred, inferred)


def _decimal_size(declaration):
    width, separator, scale = str(declaration.get("size") or "19.6").partition(".")
    return int(width), int(scale if separator else declaration.get("scale") or 0)


def _text_width(series, declaration, kind):
    if kind in STRING_TYPES or kind == "mixed-text-numeric":
        return int(declaration.get("size") or max((len(field_text(value, kind))
                                                   for value in series.dropna()), default=1))
    if kind == "FixedDecimal":
        return _decimal_size(declaration)[0]
    if kind in TEMPORAL_TYPES:
        return int(declaration.get("size") or DEFAULT_SIZES[kind])
    return _NUMERIC_TEXT_WIDTHS[kind]


def _widen_decimal(sizes):
    scale = max(scale for _, scale in sizes)
    whole = max(width - incoming + int(scale > 0 and incoming == 0) for width, incoming in sizes)
    return {"type": "FixedDecimal", "size": f"{min(50, whole + scale)}.{scale}"}


def _widen_union_field(typed):
    kinds = {kind for _, _, declaration, kind in typed}
    text_types = STRING_TYPES | {"mixed-text-numeric"}
    numeric_types = _NUMERIC_TEXT_WIDTHS.keys()
    scalar = text_types | numeric_types | TEMPORAL_TYPES
    if kinds <= scalar and ("mixed-text-numeric" in kinds or len(kinds) > 1 and (
        kinds & text_types or kinds & TEMPORAL_TYPES and not kinds <= {"Date", "DateTime"}
    )):
        wide = bool(kinds & {"WString", "V_WString"})
        width = max(_text_width(series, declaration, kind) for _, series, declaration, kind in typed)
        return {"type": "V_WString" if wide else "V_String", "size": width}
    if kinds == {"Date", "DateTime"}:
        return {"type": "DateTime", "size": max(int(declaration.get("size") or 19)
                                                 for _, _, declaration, kind in typed if kind == "DateTime")}
    if kinds and kinds <= numeric_types and len(kinds) > 1:
        if "FixedDecimal" in kinds and not kinds & {"Float", "Double"}:
            sizes = [_decimal_size(declaration) if kind == "FixedDecimal" else (
                11 if kind == "Int32" else _NUMERIC_TEXT_WIDTHS[kind], 0
            ) for _, _, declaration, kind in typed]
            return _widen_decimal(sizes)
        order = ("Bool", "Byte", "Int16", "Int32", "Int64", "FixedDecimal", "Float", "Double")
        kind = next(name for name in reversed(order) if name in kinds)
        if kind == "Float" and kinds & {"FixedDecimal", "Int64", "Int32"}:
            kind = "Double"
        return {"type": kind, "size": DEFAULT_SIZES[kind]}
    declarations = [declaration for _, _, declaration, _ in typed if declaration]
    if declarations and len(kinds) == 1:
        kind = next(iter(kinds))
        if kind == "FixedDecimal":
            sizes = [_decimal_size(field) for field in declarations]
            if len(set(sizes)) > 1:
                return _widen_decimal(sizes)
        elif kind in STRING_TYPES | TEMPORAL_TYPES:
            return max(declarations, key=lambda field: int(field.get("size") or 0))
        return declarations[0]
    return None


def stack_union_rows(frames, columns):
    """Reconcile field contracts before stacking any records."""
    schemas = [{field["name"]: field for field in frame.attrs.get("alteryx_schema", [])} for frame in frames]
    output_fields = []
    data = {}
    for column in columns:
        typed = []
        for index, (frame, schema) in enumerate(zip(frames, schemas)):
            if column not in frame:
                continue
            series, declaration = frame[column], schema.get(column, {})
            kind = _union_kind(series, declaration)
            if kind != "empty":
                typed.append((index, series, declaration, kind))
        target = _widen_union_field(typed)
        if target:
            output_fields.append({**target, "name": column})
        parts = {}
        mixed = len({entry[3] for entry in typed}) > 1
        for index, series, declaration, kind in typed:
            if target and target["type"] in STRING_TYPES and (kind not in STRING_TYPES or mixed):
                width = target["size"]
                values = [field_text(value, "Double" if kind == "mixed-text-numeric" and
                                     pd.api.types.is_float(value) else kind)[:width]
                          if not pd.isna(value) else None for value in series]
                parts[index] = pd.Series(values, dtype=object)
                continue
            if target and (target["type"] != kind or kind == "FixedDecimal" and
                           _decimal_size(target) != _decimal_size(declaration)):
                series = coerce_field(series, target["type"], target.get("size"))
            boxed = series.astype(object)
            parts[index] = boxed.where(boxed.notna(), None).reset_index(drop=True)
        data[column] = pd.concat(
            [parts[index] if index in parts else pd.Series([None] * len(frame), dtype=object)
             for index, frame in enumerate(frames)], ignore_index=True,
        )
    output = pd.DataFrame(data, index=range(sum(len(frame) for frame in frames)))
    if output_fields:
        output.attrs["alteryx_schema"] = output_fields
    return output


def _align_manual(anchors, inputs, config):
    definitions = config.get("manual_inputs", {})
    connections = config.get("input_connection_names", {})
    labels = {}
    mappings = []
    for index, anchor in enumerate(anchors, 1):
        connection = connections.get(anchor) or f"#{index}"
        if connection not in definitions:
            raise ValueError(f"Union has no saved manual mapping for {connection}")
        small = {}
        frame = inputs[anchor]
        for field in definitions[connection]:
            column, name = field["column"], field["name"]
            if column < 1:
                continue
            if column in small:
                raise ValueError(f"Union input {connection} maps multiple fields to column {column}")
            if name not in frame:
                raise ValueError(f"Union input {connection} has no field {name!r}")
            labels.setdefault(column, name)
            small[column] = name
        mappings.append((frame, small))
    columns = sorted(labels)
    result = []
    for frame, mapping in mappings:
        positions = sorted(mapping)
        fields = frame.loc[:, [mapping[column] for column in positions]].astype(object)
        result.append(rename_union_fields(fields, [labels[column] for column in positions]))
    return [labels[column] for column in columns], result


class UnionTool(BaseTool):
    tool_type = "Union"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return union_tool(inputs, config, context)


def _bypos_output_columns(ordered_frames: list[pd.DataFrame], config: dict[str, Any]) -> list[str]:
    expected_columns = _expected_output_columns(config.get("expected_output_schema"))
    if expected_columns:
        return expected_columns
    return list(ordered_frames[0].columns)


def _expected_output_columns(schema: Any) -> list[str]:
    if not isinstance(schema, dict):
        return []
    if "fields" in schema:
        return _field_names(schema.get("fields"))
    output_schema = schema.get("Output")
    if isinstance(output_schema, dict):
        return _field_names(output_schema.get("fields"))
    return []


def _field_names(fields: Any) -> list[str]:
    if not isinstance(fields, list):
        return []
    return [str(field["name"]) for field in fields if isinstance(field, dict) and "name" in field]


def connection_order(inputs):
    """Sort numbered connections naturally, independently of the requested row order."""
    from alteryx2python.tools.crew_macros import ordered_anchors

    return ordered_anchors(inputs)


def _ordered_input_anchors(inputs: dict[str, pd.DataFrame], config: dict[str, Any]) -> list[str]:
    input_connection_names = config.get("input_connection_names")
    output_order = [str(name) for name in config.get("output_order", []) if name]
    if not isinstance(input_connection_names, dict) or not output_order:
        return connection_order(inputs)

    order_index = {name: index for index, name in enumerate(output_order)}
    return sorted(
        connection_order(inputs),
        key=lambda anchor: order_index.get(str(input_connection_names.get(anchor, "")), len(order_index)),
    )
