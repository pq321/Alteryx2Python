"""Measure discovered configuration against the installed tool inventory."""

import json
from collections import Counter
from pathlib import Path

from alteryx2python.parser.xml_parser import TOOL_PARSERS
from alteryx2python.tools.registry import TOOL_REGISTRY

from .runner import write_json


def summarize_installed_contracts(inventory, directory: Path, *, tool_types):
    schemas = {}
    for kind in tool_types:
        schema_path = directory / f"{kind}.json"
        schemas[kind] = json.loads(schema_path.read_text(encoding="utf-8"))

    registered = set(TOOL_REGISTRY.list_tool_types())
    rows = []
    for tool in inventory["tools"]:
        kind = tool["tool_type"]
        schema = schemas.get(kind)
        runtime = TOOL_REGISTRY.get(kind) if kind in registered else None
        axes = schema.get("axes", {}) if schema else {}
        rows.append({
            **tool,
            "schema_file": f"{kind}.json" if schema else None,
            "schema_sources": schema.get("sources", []) if schema else [],
            "declared_domains": sorted(schema.get("domains", {})) if schema else [],
            "observed_configuration_paths": sorted(key for key, value in axes.items() if value["observed"]),
            "unresolved_paths": schema.get("unresolved_paths", []) if schema else [],
            "unresolved": schema.get("unresolved", []) if schema else ["No schema extracted"],
            "parser_registered": kind in TOOL_PARSERS,
            "runtime_profile": runtime.execution_profile if runtime else None,
        })

    summary = {
        "installed_records": len(rows),
        "installed_tool_types": len({row["tool_type"] for row in rows}),
        "extracted_tool_types": len(schemas),
        "registration": dict(sorted(Counter(row.get("registration", "unclassified") for row in rows).items())),
        "categories": dict(sorted(Counter(row.get("category", "") for row in rows).items())),
        "tool_types_with_declared_domains": sum(bool(schema.get("domains")) for schema in schemas.values()),
        "tool_types_with_unresolved_schema": sum(bool(schema.get("unresolved")) for schema in schemas.values()),
        "unresolved_configuration_paths": sum(len(schema.get("unresolved_paths", ())) for schema in schemas.values()),
    }
    output = directory.parent / "installed-contracts.json"
    write_json(output, {
        "installation": {key: value for key, value in inventory.items() if key != "tools"},
        "summary": summary,
        "tools": rows,
    })
    return {**summary, "installed_contracts_report": str(output.resolve())}
