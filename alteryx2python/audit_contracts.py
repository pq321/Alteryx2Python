"""Read versioned Designer contracts for Python target preflight."""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import sysconfig

from alteryx2python.expressions.lexer import tokenize
from alteryx2python.file_capabilities import resolve_file_capability


_DOCUMENTS = (
    "base_tools", "config_resolution_order", "core_tools_batch2",
    "expression_semantics", "file_formats", "target_audit",
)
_FILE_TOOLS = {"DbFileInput", "DbFileOutput", "DynamicInput"}
_OPTION_PATH = "Configuration/FormatSpecificOptions/"
_FILE_PATH = "Configuration/File"
_INSTANCE_PATHS = {"Configuration/Data", "Configuration/Passwords"}
_EMPTY_MIP_OPTIONS = {"MipSensitivity", "MipTenantId"}
_RUN_COMMAND_PATHS = (
    "Output", "WriteSource", "Command", "ProgramName", "Arguments", "WorkingDir",
    "RunMinimized", "RunSilent", "Input", "ReadResults",
    "InputConfiguration/Configuration/File/@FileFormat",
    "InputConfiguration/Configuration/File/@OutputFileName",
    "InputConfiguration/Configuration/File/@RecordLimit",
    "InputConfiguration/Configuration/File/@SearchSubDirs",
    "OutputConfiguration/Configuration/File/@FileFormat",
    "OutputConfiguration/Configuration/File/@MaxRecords",
    "OutputConfiguration/Configuration/MultiFile/@value",
)


def contract_root() -> Path:
    root = Path(__file__).resolve().parents[1]
    docs = root / "docs"
    installed = Path(sysconfig.get_path("data")) / "share" / "alteryx2python"
    for location in (docs, root / "share" / "alteryx2python", installed):
        if (location / "contracts" / "target_audit.json").is_file():
            return location
    raise FileNotFoundError("The versioned Alteryx contract files are unavailable")


def _read_json(path: Path) -> dict:
    with path.open(encoding="utf-8") as source:
        value = json.load(source)
    if not isinstance(value, dict):
        raise ValueError(f"Contract file must contain a JSON object: {path}")
    return value


@lru_cache(maxsize=1)
def _documents(root: Path) -> dict:
    documents = {name: _read_json(root / "contracts" / f"{name}.json") for name in _DOCUMENTS}
    for name in ("target_audit", "config_resolution_order", "core_tools_batch2"):
        if documents[name]["schema_version"] != 1:
            raise ValueError(f"Unsupported contract schema version in {name}.json")
    return documents


@lru_cache(maxsize=512)
def _tool_schema(root: Path, tool: str) -> dict:
    if not tool.isascii() or not tool.replace("_", "").isalnum():
        return {}
    directory = root / "coverage" / "schemas"
    path = directory / f"{tool}.json"
    if not path.is_file():
        return {}
    schema = _read_json(path)
    if schema.get("tool_type") != tool:
        raise ValueError(f"Tool contract does not describe {tool}: {path}")
    return schema


def _configuration(node: dict, path="Configuration"):
    yield path, node.get("text") or ""
    for key, value in (node.get("attributes") or {}).items():
        yield f"{path}/@{key}", value
    if path in _INSTANCE_PATHS:
        return
    for tag, value in node.items():
        if tag in {"text", "attributes"} or (path == "Configuration" and tag in {"container_id", "annotation"}):
            continue
        for item in value if isinstance(value, list) else (value,):
            if isinstance(item, dict):
                yield from _configuration(item, f"{path}/{tag}")


def _base_axis(entry: dict) -> dict:
    values = entry.get("values")
    if isinstance(values, dict) and all(isinstance(items, list) for items in values.values()):
        values = sorted({item for items in values.values() for item in items})
    if isinstance(values, dict):
        values = list(values)
    return {"declared": values if entry["type"] in {"enum", "bool"} and isinstance(values, list) else [],
            "confidence": entry["confidence"], "default": entry.get("default")}


def _allowed(value: str, allowed: list, observed=()) -> bool:
    if value in observed:
        return True
    options = {str(choice).casefold() for choice in allowed}
    token = value.casefold()
    if options == {"false", "true"}:
        options.update({"0", "1"})
    return token in options


@lru_cache(maxsize=512)
def _config_axes(root: Path, tool: str) -> dict[str, dict]:
    schema = _tool_schema(root, tool)
    documents = _documents(root)
    axes = {path: {} for path in schema.get("structural_paths", ())}
    axes.update(schema.get("axes", {}))
    base = documents["base_tools"]["tools"].get(tool, {})
    for path, entry in base.get("xml", {}).items():
        normalized = f"Configuration{path if path.startswith('/@') else '/' + path}"
        axis = _base_axis(entry)
        # A static finite enum takes precedence over values merely observed in XML.
        observed = axes.get(normalized, {}).get("observed", [])
        axes[normalized] = {**axis, "observed": observed if not axis["declared"] else []}
    for rule in documents["core_tools_batch2"]["rules"]:
        if rule.get("tool") == tool:
            for path in rule.get("paths", ()):
                axes.setdefault(path, {})
    axes.update(documents["target_audit"]["configuration_domains"].get(tool, {}))
    if tool == "RunCommand":
        # These saved paths are recognized independently of command delivery support.
        for path in _RUN_COMMAND_PATHS:
            axes.setdefault(f"Configuration/{path}", {})
    for path in tuple(axes):
        parts = path.split("/")
        for index in range(1, len(parts)):
            axes.setdefault("/".join(parts[:index]), {})
    return axes


def _configuration_issues(values, axes):
    for path, value in values:
        if (path.startswith(_OPTION_PATH) or "/FormatSpecificOptions/" in path
                or "FlatFileXML" in path.split("/") or path.endswith(("/AllowLegacyXls", "/AllowLegacyXls/@value"))):
            continue
        entry = axes.get(path)
        if entry is None:
            yield {"code": "unverified_configuration_path", "field": path, "confidence": "unresolved"}
        elif value and (declared := entry.get("declared")) and not _allowed(value, declared, entry.get("observed", ())):
            yield {"code": "unsupported_configuration_value", "field": path, "value": value,
                   "declared": declared, "confidence": entry["confidence"]}


def _option_issues(values, direction, family, format_name, engine, documents, option_path):
    declarations = documents["file_formats"]["format_specific_options"].get(format_name, {}).get(
        f"{direction.capitalize()}Options", {}
    )
    implementation = documents["target_audit"]["file_options_implemented"].get(family, {}).get(direction, ())
    lookup = dict(values)
    for path, value in values:
        if not path.startswith(option_path):
            continue
        name = path.removeprefix(option_path)
        if "/" in name or name in {"@FileFormat", "@RecordLimit", "@MaxRecords", "@Table"}:
            continue
        if name in _EMPTY_MIP_OPTIONS:
            value = value or lookup.get(path + "/@value") or ""
            if not value.strip():
                continue
            yield {"code": "unimplemented_format_option", "field": path, "value": value,
                   "confidence": "static_only"}
            continue
        if family == "excel" and direction == "output" and name in {"AppendMap", "PreSQL", "PostSQL", "OutputOption"}:
            continue  # Whole-option and mode semantics are classified by the matrix.
        option = declarations.get(name)
        if option and value and (declared := option["declared"]) and not _allowed(value, declared):
            yield {"code": "unsupported_format_option_value", "field": path, "value": value,
                   "declared": declared, "confidence": option["confidence"]}
        elif option and option.get("engine", engine) != engine and (
            value and value.casefold() != str(option.get("default")).casefold()
        ):
            yield {"code": "unsupported_engine_configuration", "field": path, "value": value,
                   "required_engine": option["engine"], "confidence": option["confidence"]}
        elif name not in implementation and (not option or (
            value and value.casefold() != str(option.get("default")).casefold()
        ) or option["type"] == "AppendMap"):
            yield {"code": "unimplemented_format_option", "field": path, "value": value,
                   "confidence": option["confidence"] if option else "unresolved"}


def _boundary_issues(tool, engine, values, format_name, documents):
    for rule in documents["target_audit"]["rules"]:
        if rule["tool"] != tool or rule.get("engine", engine) != engine or rule.get("format", format_name) != format_name:
            continue
        path = rule.get("path")
        value = values.get(path)
        if (rule.get("missing") and value) or ("values" in rule and value not in rule["values"]):
            continue
        source = documents[rule["source"]]
        references = source.get("accepted_boundaries", source.get("rules", ()))
        evidence = next((entry for entry in references if entry["id"] == rule["id"]), None)
        if evidence is None:
            raise ValueError(f"Unknown target audit contract rule {rule['source']}/{rule['id']}")
        yield {"code": "target_contract_boundary", "rule": rule["id"], "contract": rule["source"], "engine": engine,
               "field": path, "confidence": rule.get("confidence", evidence["confidence"]),
               "message": rule.get("message") or evidence.get("behavior") or evidence["detail"]}


def output_configuration_warnings(workflow):
    """Report unresolved saved output keys without printing their values or blocking export."""
    from alteryx2python.runtime.executor import workflow_uses_amp

    engine = "amp" if workflow_uses_amp(workflow.source_xml) else "classic"
    try:
        root = contract_root()
    except FileNotFoundError:
        return ["Output Data configuration check unavailable. Install the versioned contracts."]
    warnings = []
    for node in workflow.nodes:
        if node.tool_type != "DbFileOutput" or node.normalized_config.get("disabled"):
            continue
        fields = sorted({issue["field"] for issue in node_contract_issues(node, engine, root)
                         if issue["code"] in {"unverified_configuration_path", "unimplemented_format_option"}})
        if fields:
            warnings.append(f"Output Data {node.node_id}: unverified settings {', '.join(fields)}")
    return warnings


def node_contract_issues(node, engine: str, root: Path):
    raw = node.config.get("raw")
    if raw is None:
        return
    schema = _tool_schema(root, node.tool_type)
    documents = _documents(root)
    values = list(_configuration(raw))
    if node.tool_type == "Filter":
        mode = str(node.config.get("normalized", node.config).get("mode") or "").strip()
        inactive = ("Configuration/Expression",) if mode == "Simple" else (
            "Configuration/Simple", "Configuration/Operands",
        )
        values = [(path, value) for path, value in values
                  if not any(path == prefix or path.startswith(prefix + "/") for prefix in inactive)]
    lookup = dict(values)
    if schema or node.tool_type in documents["base_tools"]["tools"]:
        yield from _configuration_issues(values, _config_axes(root, node.tool_type))
    format_name = None
    if node.tool_type in _FILE_TOOLS:
        spec = resolve_file_capability(node)
        known_formats = documents["file_formats"]["legacy_registry"]["name_by_code"]
        code, family, format_name = spec.format_id or spec.suffix, spec.format_name, spec.subtype
        prefix = "Configuration/InputConfiguration/" if node.tool_type == "DynamicInput" else ""
        if not spec.supported and code and (
            spec.reason_code not in {"legacy_xls", "xml_output"} or prefix
        ):
            yield {"code": spec.reason_code, "field": f"{prefix}{_FILE_PATH}/@FileFormat", "value": code,
                   "confidence": "static_only" if code in known_formats else "unresolved", "message": spec.reason_detail}
        if family:
            yield from _option_issues(values, spec.direction, family, format_name, engine, documents, prefix + _OPTION_PATH)
        if format_name in {"xls95", "xls97"}:
            format_name = "xls" if not spec.supported and spec.reason_code == "legacy_xls" else None
    yield from _boundary_issues(node.tool_type, engine, lookup, format_name, documents)


@lru_cache(maxsize=1)
def _expression_evidence(root: Path):
    document = _documents(root)["expression_semantics"]
    exceptions = {tuple(tokenize(entry["expression"])): entry for entry in document["verification"]["exceptions"]}
    registry = {
        engine: {entry["name"].upper(): entry for entry in evidence["entries"]}
        for engine, evidence in document["registry"].items()
    }
    return exceptions, registry


def expression_contract_issue(tokens, calls, missing, engine: str, root: Path):
    exceptions, registry = _expression_evidence(root)
    entry = exceptions.get(tuple(tokens))
    if entry and (entry["status"] != "unimplemented" or missing):
        return {"code": "expression_contract_boundary", "case": entry["case"],
                "boundary": entry["status"], "contract": "expression_semantics"}
    native = registry[engine]
    native_only = sorted(missing & native.keys())
    if native_only:
        return {"code": "unregistered_expression_functions", "functions": sorted(missing),
                "native_only_functions": native_only, "contract": "expression_semantics"}
    other_engine = "amp" if engine == "classic" else "classic"
    exclusive = sorted(calls & registry[other_engine].keys() - native.keys())
    if exclusive:
        return {"code": "expression_engine_difference", "functions": exclusive,
                "engine": engine, "contract": "expression_semantics", "confidence": "static_only"}
    return None
