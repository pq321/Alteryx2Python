from __future__ import annotations

import warnings
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, resolve_field_names, snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.field_contracts import DEFAULT_SIZES, OPAQUE_TYPES, TEMPORAL_TYPES, coerce_field, field_contract


SUPPORTED_TYPE_MAP = {
    "Bool": "boolean",
    "Byte": "UInt8",
    "Double": "float64",
    "FixedDecimal": "float64",
    "Float": "float32",
    "Int16": "Int16",
    "Int32": "Int32",
    "Int64": "Int64",
    "String": "string",
    "V_String": "string",
    "V_WString": "string",
    "WString": "string",
    "string": "string",
    "int64": "Int64",
    "float64": "float64",
    "bool": "boolean",
}

_TYPE_NAMES = {name.casefold(): name for name in DEFAULT_SIZES}


def normalize_select_type(dtype):
    if dtype and dtype not in {"string", "int64", "bool"}:
        return _TYPE_NAMES.get(dtype.casefold(), dtype)
    return dtype


def _validate_inputs(inputs: dict[str, pd.DataFrame]) -> pd.DataFrame:
    if "Input" not in inputs:
        raise KeyError("Select tool requires an Input anchor")

    frame = inputs["Input"]
    if not isinstance(frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")

    return frame


def _normalize_select_fields(config: dict[str, Any]) -> list[dict[str, Any]]:
    select_fields = config.get("select_fields")
    if not isinstance(select_fields, list) or not select_fields:
        raise ValueError("Select tool config requires a non-empty select_fields list")

    normalized: list[dict[str, Any]] = []
    for entry in select_fields:
        if not isinstance(entry, dict):
            raise TypeError("Each select_fields entry must be a dictionary")
        if "source" not in entry:
            raise ValueError("Each select_fields entry must define a source field")
        source = entry["source"]
        rename = entry.get("rename", source)
        dtype = entry.get("dtype")
        selected = bool(entry.get("selected", True))
        normalized.append({"source": source, "rename": rename, "dtype": dtype, "selected": selected,
                           "size": entry.get("size"), "forced": entry.get("forced", False),
                           **({"explicit_rename": True} if entry.get("explicit_rename") else {})})
    return normalized


def _validate_unique_output_names(select_fields: list[dict[str, Any]]) -> None:
    output_names = [field["rename"] for field in select_fields]
    if len(output_names) != len(set(output_names)):
        raise ValueError("Duplicate output field names are not supported in this slice")


def _convert_series(series: pd.Series, dtype: str | None, size=None, *, semantics='strict') -> pd.Series:
    if dtype is None:
        return series.copy()
    if dtype not in SUPPORTED_TYPE_MAP and dtype not in TEMPORAL_TYPES | OPAQUE_TYPES:
        raise ValueError(f"Unsupported Select dtype conversion: {dtype}")
    return coerce_field(series, dtype, size, semantics=semantics)


def _projection_order(input_columns, selected_fields, output_columns):
    sources = {field.get("rename", field["source"]): field["source"] for field in selected_fields}
    positions = {name: index for index, name in enumerate(input_columns)}
    return sorted(dict.fromkeys(output_columns), key=lambda name: positions[sources.get(name, name)])


def _keep_join_sources(aliases, output, origins):
    if aliases:
        output.attrs["join_multiple_sources"] = {
            source: name for source, name in aliases.items()
            if name in output.columns and origins.get(name, name) == name
        }


def inherit_projection(selected, rename=None):
    """Carry only declarations belonging to the selected and renamed fields."""
    origins = {new: old for old, new in (rename or {}).items()}
    inherited = {f["name"]: f for f in selected.attrs.get("alteryx_schema", [])}
    aliases = selected.attrs.get("join_multiple_sources")
    selected.attrs = {"alteryx_schema": [
        {**inherited[source], "name": name}
        for name in selected.columns if (source := origins.get(name, name)) in inherited
    ]}
    _keep_join_sources(aliases, selected, origins)
    return selected


def resolve_select_fields(columns, fields):
    names = resolve_field_names(columns, (f["source"] for f in fields if f["source"] != "*Unknown"))
    for field in fields:
        source = field["source"]
        actual = names.get(source, source)
        rename = field.get("rename", source)
        if rename == source and not field.get("explicit_rename"):
            rename = actual
        yield {**field, "source": actual, "rename": rename}


def active_select_fields(frame, fields, saved_columns):
    """A missing field is stale only with independent evidence from the saved output."""
    columns = frame.columns
    aliases = frame.attrs.get("join_multiple_sources", {})
    saved = {name.casefold() for name in saved_columns}
    stale = []
    active = []
    resolved = list(resolve_select_fields(columns, fields))
    sources = {field["source"] for field in resolved}
    for field in resolved:
        source = field["source"]
        # A lone Join Multiple column can still have a qualified reference in
        # a later Select. Never infer its input number just from the suffix.
        actual = aliases.get(source.casefold())
        if actual is not None and source not in columns and actual in columns:
            if actual in sources or not field.get("selected", True):
                continue
            if field["rename"] == source and not field.get("explicit_rename"):
                field["rename"] = actual
            field["source"] = source = actual
        if (field.get("selected", True) and source != "*Unknown" and source not in columns
                and saved and source.casefold() not in saved and field["rename"].casefold() not in saved):
            stale.append(source)
            continue
        active.append(field)
    return active, stale


def project_select(input_frame, select_fields, order_changed=None, saved_columns=(), *, semantics="strict"):
    """Apply the saved Select projection and carry declarations with the output."""
    fields = [{"source": f} if isinstance(f, str) else f for f in select_fields]
    select_fields, stale = active_select_fields(input_frame, fields, saved_columns)
    if stale:
        warnings.warn("Skipping stale Select fields absent from input and saved output: " + ", ".join(stale),
                      RuntimeWarning, stacklevel=2)
    explicit_sources = {field["source"] for field in select_fields if field["source"] != "*Unknown"}
    selected_explicit_fields = [
        field
        for field in select_fields
        if field.get("selected", True) and field["source"] != "*Unknown"
    ]
    ensure_fields_exist(input_frame, [field["source"] for field in selected_explicit_fields])

    preserve_input_order = order_changed is False
    declared = {field["rename"]: field for field in selected_explicit_fields}
    output_columns: dict[str, pd.Series] = {}
    output_names: list[str] = []
    for field in select_fields:
        if not field.get("selected", True):
            continue
        if field["source"] == "*Unknown":
            for column in input_frame.columns:
                if (column not in explicit_sources and column not in output_columns
                        and not (preserve_input_order and column in declared)):
                    output_names.append(column)
                    output_columns[column] = input_frame[column].copy()
            continue
        output_names.append(field["rename"])
        field["dtype"] = normalize_select_type(field.get("dtype"))
        output_columns[field["rename"]] = _convert_series(
            input_frame[field["source"]],
            field["dtype"],
            field.get("size"),
            semantics=semantics,
        )
    output_fields = [{"source": name, "rename": name, "dtype": None} for name in output_names]
    _validate_unique_output_names(output_fields)
    if preserve_input_order:
        output_names = _projection_order(input_frame.columns, selected_explicit_fields, output_names)
    output_frame = pd.DataFrame(output_columns, index=input_frame.index, columns=output_names)
    if not preserve_input_order and saved_columns:
        output_frame = output_frame.reindex(columns=saved_column_order(output_names, saved_columns))
    inherited = {item['name']: item for item in input_frame.attrs.get('alteryx_schema', [])}
    schemas = []
    for column in output_frame.columns:
        field = declared.get(column)
        source = field["source"] if field else column
        contract = field_contract(field['dtype'], field.get('size')) if field else None
        if contract:
            schemas.append({'name': column, **contract})
        elif source in inherited:
            schemas.append({**inherited[source], 'name': column})
    output_frame.attrs['alteryx_schema'] = schemas
    if aliases := input_frame.attrs.get("join_multiple_sources"):
        _keep_join_sources(aliases, output_frame, {name: field["source"] for name, field in declared.items()})
    return output_frame


def select_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    input_frame = _validate_inputs(inputs)
    semantics = (context.runtime_config or {}).get("semantics", "strict")
    select_fields = _normalize_select_fields(config)
    saved_columns = _expected_output_columns(config.get("expected_output_schema"))
    output_frame = project_select(
        input_frame, select_fields, config.get("order_changed"), saved_columns, semantics=semantics,
    )
    outputs = {"Output": output_frame}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="Select",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={
            "node_id": config.get("node_id"),
            "source_tool_id": config.get("source_tool_id"),
            "select_fields": select_fields,
            "input_schema": snapshot_schema(input_frame),
            "output_schema": snapshot_schema(output_frame),
        },
    )
    return outputs


def saved_column_order(columns, expected_columns):
    actual = resolve_field_names(columns, expected_columns)
    present = set(columns)
    ordered = dict.fromkeys(name for name in actual.values() if name in present)
    return [*ordered, *(column for column in columns if column not in ordered)]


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


class SelectTool(BaseTool):
    tool_type = "Select"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return select_tool(inputs, config, context)
