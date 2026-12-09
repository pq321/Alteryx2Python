# In-DB tools

`alteryx2python.tools.indb` provides local implementations for the installed
In-DB catalog (`LockIn*`). Transformations use the same pandas semantics as the
canonical tools and preserve the original `LockIn...` tool type in execution
traces. `LockInInput`/`LockInOutput` (and their dynamic variants) require an
explicit local sqlite database (`connection`/`database`) and table or query;
remote connection strings and implicit credentials are rejected.

`LockInStreamOut` passes rows through in incoming order when sorting is absent
or disabled, even if saved sort keys remain. When enabled, it requires explicit
fields and directions and applies a stable local sort. Database-specific
collation and active pre/post SQL are not translated.

For a saved `LockInInput` File descriptor such as `File:example.indbc`, supply
an operator-approved mapping through the `A2P_INDB_CONNECTIONS` environment
variable in Phase 1 or either Python export. Phase 1 callers can also pass
the same object as `WorkflowContext({"indb_connections": mapping})`.

```json
{
  "File:example.indbc": {
    "provider": "sqlite",
    "dialect": "sqlite",
    "authentication": "none",
    "database": "C:/data/approved.sqlite"
  }
}
```

The descriptor matches the saved value exactly. The adapter opens only the
mapped, absolute SQLite path in read-only mode. Scans report the mapping
requirement at the connection node. Generated code stores the descriptor, and
the database path is supplied when the code runs.

The module exports `IMPLEMENTATIONS`, `ANCHORS`, and `PARSERS` for registry
integration. `LockInTranspose` remains available for workflows containing the
removed catalog entry.
