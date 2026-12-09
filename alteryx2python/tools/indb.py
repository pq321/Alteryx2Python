"""Local, deterministic implementations of the In-DB tool family.

These adapters deliberately execute against pandas (and sqlite for the two
database boundary tools).  They accept the normalized configuration emitted by
the XML parser as well as the small XML-shaped dictionaries used by Alteryx
sample workflows; no network/database-driver calls are made implicitly.
"""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable
import pandas as pd

from alteryx2python.tools.base_tool import BaseTool
from alteryx2python.tools.filter import filter_tool
from alteryx2python.tools.formula import formula_tool
from alteryx2python.tools.join import join_tool
from alteryx2python.tools.sample import sample_tool
from alteryx2python.tools.select import select_tool
from alteryx2python.tools.sort import sort_binary_frame
from alteryx2python.tools.summarize import summarize_tool
from alteryx2python.tools.transpose import transpose_tool
from alteryx2python.tools.union import union_tool


def _frame(inputs: dict[str, pd.DataFrame], anchor: str = "Input") -> pd.DataFrame:
    if anchor not in inputs:
        raise KeyError(f"In-DB tool requires a {anchor} input anchor")
    if not isinstance(inputs[anchor], pd.DataFrame):
        raise TypeError(f"{anchor} anchor must contain a pandas DataFrame")
    return inputs[anchor]


def _config(config: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in config and config[name] not in (None, ""):
            return config[name]
    # Common XML parser shape: {Configuration: {…}}
    nested = config.get("Configuration") or config.get("configuration")
    if isinstance(nested, dict):
        return _config(nested, *names, default=default)
    return default


def sqlite_connection_requirement(config):
    value = _config(config, "connection", "Connection", "connection_string", "database")
    if not value:
        raise ValueError("In-DB input/output requires an explicit sqlite connection/database")
    reference = str(value).strip()
    kind, _, identifier = reference.partition(":")
    provider = str(config.get("connection_provider") or "sqlite").strip().casefold()
    dialect = str(config.get("connection_dialect") or "sqlite").strip().casefold()
    authentication = str(config.get("connection_authentication") or "none").strip().casefold()
    if provider != "sqlite" or dialect != "sqlite" or authentication != "none" or config.get("connection_has_credentials"):
        raise NotImplementedError("In-DB connections require the SQLite provider, SQLite dialect and no authentication")
    if kind.casefold() == "file":
        identifier = identifier.strip()
        if not identifier or any(token in identifier for token in ("=", ";", "?", "\r", "\n")):
            raise ValueError("In-DB File descriptor must contain a plain connection identifier")
        return reference, True
    if reference != ":memory:" and not local_sqlite_path(reference):
        raise ValueError("Only local sqlite databases or mapped In-DB File descriptors are supported")
    return reference, False


def local_sqlite_path(value):
    return (
        isinstance(value, str) and value.lower().endswith((".db", ".sqlite", ".sqlite3"))
        and not value.startswith(("//", "\\\\"))
        and "://" not in value and not any(token in value for token in ("=", ";", "?", "\r", "\n"))
    )


def resolve_sqlite_connection(reference, connections=None):
    """Resolve an opaque saved File descriptor through an operator-supplied map."""
    if connections is None:
        try:
            connections = json.loads(os.environ.get("A2P_INDB_CONNECTIONS", "{}"))
        except ValueError:
            raise ValueError("A2P_INDB_CONNECTIONS must contain a JSON object") from None
    if not isinstance(connections, dict):
        raise ValueError("In-DB connections must be an object keyed by File descriptor")
    if reference not in connections:
        raise LookupError("In-DB File connection requires an approved A2P_INDB_CONNECTIONS mapping")
    entry = connections[reference]
    if not isinstance(entry, dict) or set(entry) - {"provider", "dialect", "authentication", "database"}:
        raise ValueError("In-DB mapping requires only provider, dialect, authentication and database")
    if (entry.get("provider") != "sqlite" or entry.get("dialect", "sqlite") != "sqlite"
            or entry.get("authentication", "none") != "none"):
        raise NotImplementedError("In-DB connection mapping requires the SQLite provider, SQLite dialect and no authentication")
    database = entry.get("database")
    if not local_sqlite_path(database) or not Path(database).is_absolute():
        raise ValueError("In-DB connection mapping requires an absolute local SQLite database path")
    return database


def _db_required(config):
    reference, mapped = sqlite_connection_requirement(config)
    if mapped:
        raise NotImplementedError("Mapped In-DB File descriptors are supported for input only")
    return reference


def sqlite_input_options(config):
    db, mapped = sqlite_connection_requirement(config)
    table = _config(config, "query", "Query", "table", "Table")
    if not table and not config.get("_query_parameter"):
        raise ValueError("LockInInput requires table or query")
    if not mapped and db != ":memory:" and (base_dir := config.get("base_dir")):
        db = str(Path(base_dir) / db)
    return db, str(table or ""), mapped


def read_sqlite_input(database, query, *, parameters=None):
    import re

    if not isinstance(query, str) or not query.strip():
        raise ValueError("LockInInput requires a nonempty SQLite table or query")
    if not re.match(r"\s*(?:select|with)\b", query, re.IGNORECASE):
        safe_table = '"' + query.replace('"', '""') + '"'
        query = f"SELECT * FROM {safe_table}"
    connection = database if database == ":memory:" else Path(database).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(connection, uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        return pd.read_sql_query(query, conn, params=parameters)


def _input(inputs, config, context):
    database, query, mapped = sqlite_input_options(config)
    if mapped:
        connections = (context.runtime_config or {}).get("indb_connections")
        database = resolve_sqlite_connection(database, connections)
    return {"Output": read_sqlite_input(database, query)}


def _output(inputs, config, context):
    frame = _frame(inputs)
    db = _db_required(config)
    table = _config(config, "table", "Table", default="AlteryxOutput")
    with sqlite3.connect(db) as conn:
        frame.to_sql(
            str(table),
            conn,
            if_exists=str(_config(config, "if_exists", default="replace")),
            index=False,
        )
    return {"Output": frame.copy()}


def _sql_filter(inputs, config, context):
    frame = _frame(inputs)
    expression = str(config.get("sql_expression", "")).strip()
    if not expression:
        raise ValueError("LockInFilter requires expression or sql_expression")
    with sqlite3.connect(":memory:") as conn:
        work = frame.reset_index(drop=True).copy()
        key = "__a2p_position"
        while key in work.columns:
            key += "_"
        work[key] = range(len(work))
        work.to_sql("__input", conn, index=False)
        positions = pd.read_sql_query(
            f'SELECT "{key}" FROM __input WHERE {expression}', conn
        )[key].tolist()
    mask = pd.Series(False, index=range(len(frame)))
    mask.iloc[positions] = True
    return {
        "True": frame.iloc[mask.to_numpy()].copy(),
        "False": frame.iloc[(~mask).to_numpy()].copy(),
    }


def _identity(inputs, config, context):
    return {"Output": _frame(inputs).copy()}


def stream_out_options(config):
    """Validate only Stream Out settings; stale sort fields do not enable sorting."""
    from alteryx2python.file_capabilities import option_has_content

    normalized = config if "stream_out_sort" in config else _parse_stream_out(config).normalized_config
    for label, option in normalized.get("stream_out_sql", {}).items():
        if option_has_content(option):
            raise NotImplementedError(f"LockInStreamOut active {label} requires a database execution adapter")
    enabled = str(normalized.get("stream_out_sort") or "").strip().casefold()
    if enabled in {"", "false", "0"}:
        return [], []
    if enabled not in {"true", "1"}:
        raise ValueError("LockInStreamOut has an invalid sort flag")
    keys = normalized.get("stream_out_keys") or []
    if not keys or normalized.get("stream_out_implicit_order"):
        raise NotImplementedError("LockInStreamOut enabled sorting requires explicit ordered fields and directions")
    fields, ascending = [], []
    for name, order in keys:
        direction = str(order or "").casefold()
        if (not isinstance(name, str) or not name.strip() or name == "[None]"
                or name.casefold() in {field.casefold() for field in fields}
                or direction not in {"ascending", "descending"}):
            raise ValueError("LockInStreamOut has an invalid or duplicate sort field or direction")
        fields.append(name)
        ascending.append(direction == "ascending")
    return fields, ascending


def stream_out_frame(frame, fields, ascending):
    return sort_binary_frame(frame, fields, ascending) if fields else frame.copy()


def _record(context, tool_type, inputs, outputs, config):
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type=tool_type,
        source_tool_id=config.get("source_tool_id"),
        inputs=inputs,
        outputs=outputs,
        status="success",
        config=dict(config),
    )


def _macro_input(inputs, config, context):
    return {
        "Output": _frame(inputs, str(_config(config, "anchor", default="Input"))).copy()
    }


def _macro_output(inputs, config, context):
    return {"Output": _frame(inputs).copy()}


_DELEGATES: dict[str, Callable] = {
    "LockInFilter": filter_tool,
    "LockInFormula": formula_tool,
    "LockInJoin": join_tool,
    "LockInSample": sample_tool,
    "LockInSelect": select_tool,
    "LockInSummarize": summarize_tool,
    "LockInUnion": union_tool,
    "LockInTranspose": transpose_tool,
}

_ANCHORS = {
    "LockInBrowse": (("Input",), ("Output",)),
    "LockInInput": ((), ("Output",)),
    "LockInStreamIn": ((), ("Output",)),
    "LockInStreamOut": (("Input",), ("Output",)),
    "LockInDynamicInput": ((), ("Output",)),
    "LockInDynamicOutput": (("Input",), ("Output",)),
    "LockInFilter": (("Input",), ("True", "False")),
    "LockInFormula": (("Input",), ("Output",)),
    "LockInJoin": (("Left", "Right"), ("Join", "Left", "Right")),
    "LockInMacroInput": (("Input",), ("Output",)),
    "LockInMacroOutput": (("Input",), ("Output",)),
    "LockInSample": (("Input",), ("Output",)),
    "LockInSelect": (("Input",), ("Output",)),
    "LockInSummarize": (("Input",), ("Output",)),
    "LockInUnion": (("Input",), ("Output",)),
    "LockInOutput": (("Input",), ("Output",)),
    "LockInTranspose": (("Input",), ("Output",)),
}


class _InDBTool(BaseTool):
    def execute(self, inputs, config, context):
        if self.tool_type in _DELEGATES:
            normalized = _normalize(self.tool_type, config)
            if self.tool_type == "LockInFilter" and normalized.get("sql_expression"):
                result = _sql_filter(inputs, normalized, context)
            else:
                result = _DELEGATES[self.tool_type](inputs, normalized, context)
        elif self.tool_type in {"LockInInput", "LockInDynamicInput"}:
            result = _input(inputs, config, context)
        elif self.tool_type == "LockInStreamOut":
            result = {"Output": stream_out_frame(_frame(inputs), *stream_out_options(config))}
        elif self.tool_type == "LockInStreamIn":
            result = _identity(inputs, config, context)
        elif self.tool_type in {"LockInOutput", "LockInDynamicOutput"}:
            result = _output(inputs, config, context)
        elif self.tool_type == "LockInMacroInput":
            result = _macro_input(inputs, config, context)
        elif self.tool_type == "LockInMacroOutput":
            result = _macro_output(inputs, config, context)
        else:
            result = _identity(inputs, config, context)
        if not context.traces or context.traces[-1].tool_type != self.tool_type:
            _record(context, self.tool_type, inputs, result, config)
        return result


def _normalize(tool_type: str, config: dict[str, Any]) -> dict[str, Any]:
    c = dict(config)
    nested = c.get("Configuration") or c.get("configuration")
    if isinstance(nested, dict):
        c = {**nested, **c}
    return c


def _make(name: str):
    return type(
        name,
        (_InDBTool,),
        {
            "tool_type": name,
            "input_anchors": _ANCHORS[name][0],
            "output_anchors": _ANCHORS[name][1],
        },
    )


IMPLEMENTATIONS = {name: _make(name) for name in _ANCHORS}
ANCHORS = _ANCHORS
PARSERS: dict[str, Any] = {}

# Parser adapters for native In-DB XML.  They intentionally preserve SQL
# expressions as SQL: a local pandas execution profile must opt in explicitly
# rather than accidentally evaluating database SQL as Alteryx formula syntax.
from alteryx2python.parser.tool_parsers.common import (
    ToolParserResult,
    as_list,
    attributes,
    text,
)


def _parse_common(raw: dict[str, Any]) -> ToolParserResult:
    c = raw.get("Configuration", raw)
    if not isinstance(c, dict):
        return ToolParserResult({})
    out: dict[str, Any] = {}
    for key, value in c.items():
        if key in {"Expression", "Query", "Sql", "SQL", "Connection", "Table",
                   "Provider", "Dialect", "Authentication"}:
            out[
                {
                    "Expression": "sql_expression",
                    "Query": "query",
                    "Sql": "sql_expression",
                    "SQL": "sql_expression",
                    "Connection": "connection",
                    "Table": "table",
                    "Provider": "connection_provider",
                    "Dialect": "connection_dialect",
                    "Authentication": "connection_authentication",
                }.get(key, key)
            ] = text(value) or attributes(value).get("value", "")
    connection = c.get("Connection")
    connection_attrs = {name.casefold(): value for name, value in attributes(connection).items()}
    if not out.get("connection") and connection_attrs.get("type", "").casefold() == "file":
        out["connection"] = "File:" + connection_attrs.get("file", connection_attrs.get("name", ""))
    for key in ("provider", "dialect", "authentication"):
        if key in connection_attrs:
            out.setdefault("connection_" + key, connection_attrs[key])
    credential_keys = {"user", "username", "password", "pwd", "token", "credentials"}
    if credential_keys & (connection_attrs.keys() | {name.casefold() for name in c}
                          | ({name.casefold() for name in connection} if isinstance(connection, dict) else set())):
        out["connection_has_credentials"] = True
    sf = c.get("SelectFields")
    if sf is not None:
        fields = []
        for item in as_list(sf.get("Field", sf) if isinstance(sf, dict) else sf):
            a = attributes(item)
            name = a.get("field", a.get("name", text(item)))
            fields.append(
                {
                    "source": name,
                    "rename": a.get("rename", name),
                    "selected": str(a.get("selected", "True")).lower() != "false",
                }
            )
        out["select_fields"] = fields
    ji = c.get("JoinInfo")
    if ji is not None:
        joins = []
        for item in as_list(ji):
            a = attributes(item)
            if a:
                joins.append(
                    {
                        "connection": a.get("connection", a.get("side", "")),
                        "field": a.get("field", a.get("name", "")),
                    }
                )
        out["joins"] = joins
    return ToolParserResult(out)


def _parse_stream_out(raw):
    from alteryx2python.file_capabilities import option_has_content

    config = raw.get("Configuration", raw)
    if not isinstance(config, dict):
        config = {}
    normalized = _parse_common(raw).normalized_config
    info = config.get("SortInfo")
    info = info if isinstance(info, dict) else {}
    flag = config.get("Sort", info.get("Sort"))
    if flag is None:
        flag = next((config[name] for name in ("SortRecords", "SortEnabled", "SortOutput", "SortBeforeStreaming")
                     if name in config), info if "value" in attributes(info) else None)
    nested = flag.get("SortInfo") if isinstance(flag, dict) else None
    sort = (flag if isinstance(flag, dict) and "Field" in flag else
            nested or (info if "Field" in info else None) or config.get("SortFields"))
    keys = []
    if isinstance(sort, dict):
        for item in as_list(sort.get("Field")):
            field = attributes(item)
            keys.append((field.get("field", field.get("name")), field.get("order", field.get("direction"))))
    sql_keys = {"presql": "PreSQL", "postsql": "PostSQL", "prestatement": "PreSQL", "poststatement": "PostSQL",
                "presqlstatement": "PreSQL", "postsqlstatement": "PostSQL"}
    statements = {}
    pending = [config]
    while pending:
        item = pending.pop()
        for key, option in item.items():
            if sql_key := sql_keys.get(key.casefold()):
                if (str(attributes(option).get("enabled", "true")).casefold() not in {"false", "0"}
                        and option_has_content(option)):
                    statements[sql_key] = option
            else:
                pending.extend(child for child in as_list(option) if isinstance(child, dict))
    normalized.update(
        stream_out_sort=attributes(flag).get("value", text(flag)),
        stream_out_keys=keys,
        stream_out_sql=statements,
        stream_out_implicit_order=any(option_has_content(config.get(key))
                                      for key in ("OrderBy", "SortExpression", "SortQuery")),
    )
    return ToolParserResult(normalized)


PARSERS = {name: _parse_common for name in _ANCHORS}
PARSERS["LockInStreamOut"] = _parse_stream_out

# Integration consumes callables.  Keep classes available for callers that
# need introspection, while exposing the required (inputs, config, context)
# shape in IMPLEMENTATIONS.
TOOL_CLASSES = IMPLEMENTATIONS


def _call(cls):
    def execute(inputs, config, context):
        return cls().execute(inputs, config, context)

    execute.__name__ = cls.__name__ + "_execute"
    return execute


IMPLEMENTATIONS = {name: _call(cls) for name, cls in TOOL_CLASSES.items()}
