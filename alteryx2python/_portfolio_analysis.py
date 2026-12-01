"""Static observations from one workflow definition."""
from __future__ import annotations

import inspect
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import PureWindowsPath
from xml.etree import ElementTree as ET

from alteryx2python._portfolio_assets import ARCHIVE_TYPES, Asset
from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.expressions.lexer import KEYWORDS, tokenize
from alteryx2python.expressions.parser import SUPPORTED_FUNCTIONS, parse_expression
from alteryx2python.parser.tool_catalog import CATALOG, catalog_entry_for_plugin
from alteryx2python.parser.xml_parser import TOOL_PARSERS, XmlWorkflowParser, _find_root_nodes, _iter_nodes
from alteryx2python.runtime.app_config import INTERFACE
from alteryx2python.support_surfaces import REPORT_LAYOUT_TOOLS, REPORT_RENDER_TOOLS, REPORT_TEXT_TOOLS
from alteryx2python.tools.registry import TOOL_REGISTRY
from alteryx2python.tools.table_files import EXCEL_SUFFIXES, FILE_FORMATS, SUFFIX_FORMATS
from alteryx2python.workflow_audit import _event_checks, _expressions, inventory_local_workflow

EXPRESSION_TOOLS = frozenset({"Formula", "Filter", "MultiRowFormula", "MultiFieldFormula", "GenerateRows"})
TABLE_TOOLS = frozenset({"DbFileInput", "DbFileOutput", "DynamicInput"})
FILE_TAGS = frozenset({"File", "FileName", "Filename", "Path"})
SYSTEM_MACROS = {entry.engine_macro.replace("\\", "/").casefold(): entry.tool_type for entry in CATALOG
                 if entry.engine_macro and entry.engine_macro.lower().endswith(".yxmc")}
SYSTEM_MACROS.update({"imputation.yxmc": "Imputation"})
_REGISTERED_TOOLS = frozenset(TOOL_REGISTRY.list_tool_types())
KNOWN_TOOLS = frozenset(entry.tool_type for entry in CATALOG) | _REGISTERED_TOOLS
# Public names can be emitted even when the expression registry has no implementation.
PUBLIC_FUNCTIONS = SUPPORTED_FUNCTIONS | {
    "CONVERTFROMCODEPAGE", "CONVERTTOCODEPAGE", "CREATELINES", "CREATEPOINT", "CREATEPOLYGON",
    "DATETIMEDIFF", "DATETIMEFORMAT", "DATETIMENOW", "DATETIMEPARSE", "GETENVIRONMENTVARIABLE",
    "GETLEFT", "GETRIGHT", "MOD", "REGEX_COUNTMATCHES", "SOUNDEX", "SOUNDEX_DIGITS",
    "ST_AREA", "ST_BUFFER", "ST_CENTROID", "ST_CONTAINS", "ST_DISTANCE", "ST_INTERSECTS",
}
PUBLIC_OPTIONS = frozenset("""
    AllowShareWrite AllowSharedWrite AppendBOM BlobChunkSize CodePage Delimeter Delimiter
    DisableAutoConfig DisableQuotes EmbedFileName Encoding FieldLen FileName FileNameAppend
    FileNameMode FirstRowData ForceQuotes HeaderRow IgnoreErrors ImportLine LineEndStyle
    LineEnding MaxRecords MultiLine NoProgress OutputOption Password PreAmp ReadSheetNames
    Recursive SearchSubDirs SheetName StartDataRow SuppressBlankFile TableName
    TakeFileTableNameFromField WriteBOM WriteFieldNames WriteHeaders
    PreserveFormat SkipFieldNames SplitBlobs KeepField
""".split())
FORMAT_NAMES = {**FILE_FORMATS, "6": "Excel (legacy)", "8": "Excel (legacy)",
                "25": "Excel", "56": "Excel"}
PUBLIC_SUFFIXES = {suffix[1:]: family for suffix, family in SUFFIX_FORMATS.items()}
_REPORTING = REPORT_TEXT_TOOLS | REPORT_RENDER_TOOLS | REPORT_LAYOUT_TOOLS | {
    "PortfolioComposerTable", "ReportMap", "ReportLegendBuilder", "ReportLegendSplitter",
}
_EFFECTS = {"Email": "email", "RunCommand": "script", "JupyterCode": "script", "Download": "download",
            "APIOutput": "network", "BlobOutput": "file_write"}
_CONNECTORS = (
    ("Snowflake", re.compile(r"\bsnowflake", re.I)),
    ("SharePoint", re.compile(r"\bsharepoint\b|sharepoint\.com", re.I)),
    ("ODBC", re.compile(r"\bodbc(?:32|64)?\b|\bdsn\s*=|\bodbc(?=[:;])", re.I)),
    ("OCI", re.compile(r"\b(?:oci|oracle)(?=[:;._ /]|\b)", re.I)),
    ("DCM", re.compile(r"\bdcm(?:connection|data)?(?:id)?\b|\bdcm(?=://)", re.I)),
    ("OLE DB", re.compile(r"\boledb\b|\bole db\b", re.I)),
    ("SQL Server", re.compile(r"\bsql\s*server\b|\bsqlserver(?=[:;])", re.I)),
    ("Databricks", re.compile(r"\bdatabricks\b", re.I)),
    ("Salesforce", re.compile(r"\bsalesforce\b", re.I)),
)
_CONNECTION_TAGS = frozenset({
    "connection", "connectionstring", "connectionname", "connectionid", "dcmconnection",
    "dcmconnectionid", "dcmdataid", "dcmid", "dsnid", "dsn", "datasource", "datasourceid",
    "database", "databasename", "connectiontype", "provider", "usedcm", "dcm",
})


@dataclass(frozen=True, order=True)
class Gap:
    category: str
    item: str


# The curve treats each item as completely implemented. Other gaps stay in the denominator.
UNLOCK_CATEGORIES = frozenset({"tool", "format", "function", "macro"})


@dataclass
class Observation:
    asset: Asset
    name: str = ""
    fingerprint: str = ""
    error: str = ""
    error_type: str = ""
    engine: str = ""
    features: set[str] = field(default_factory=set)
    node_count: int = 0
    tools: Counter = field(default_factory=Counter)
    formats: Counter = field(default_factory=Counter)
    options: Counter = field(default_factory=Counter)
    functions: Counter = field(default_factory=Counter)
    syntax: Counter = field(default_factory=Counter)
    connections: Counter = field(default_factory=Counter)
    effects: Counter = field(default_factory=Counter)
    io: list[dict] = field(default_factory=list)
    expressions: list[dict] = field(default_factory=list)
    macro_calls: list[dict] = field(default_factory=list)
    audit: list[dict] = field(default_factory=list)
    blockers: dict[Gap, bool] = field(default_factory=dict)
    macro_links: set[Asset] = field(default_factory=set)
    duplicate_of: Asset | None = None

    def block(self, category, item, *, complex=False):
        gap = Gap(category, item)
        self.blockers[gap] = self.blockers.get(gap, False) or complex


def scan_error(asset: Asset, error: Exception) -> Observation:
    result = Observation(asset, error=str(error) or type(error).__name__, error_type=type(error).__name__)
    result.block("scan_error", "archive" if asset.kind in ARCHIVE_TYPES else "workflow_xml", complex=True)
    return result


def _value(element, default=""):
    return element.get("value", element.text or default).strip() if element is not None else default


@lru_cache(maxsize=None)
def support_for(kind: str) -> tuple[bool, bool, bool]:
    parser = kind in TOOL_PARSERS
    metadata = TOOL_REGISTRY.get(kind) if kind in _REGISTERED_TOOLS else None
    audit = kind in INTERFACE or (metadata is not None and metadata.execution_profile != "unavailable")
    # The native package compiler has explicit stages for interface and delivery,
    # and rejects these modules in its fallback template path.
    if kind in INTERFACE or kind in {"TextBox", "HtmlBox", "ToolContainer", "BrowseV2", "Email",
                                     "PortfolioComposerTable", "PortfolioComposerText",
                                     "PortfolioComposerLayout", "PortfolioComposerRender"}:
        native = True
    else:
        native = audit and not inspect.unwrap(metadata.function).__module__.endswith(
            (".baseline", ".unavailable", ".reporting"))
    return parser, audit, native


def system_macro(reference: str):
    name = reference.replace("\\", "/").casefold()
    if "/runtimedata/macros/" in name:
        name = name.rsplit("/runtimedata/macros/", 1)[1]
    return SYSTEM_MACROS.get(name)


def _connection_families(config, kind, plugin):
    found = set()
    connector = plugin.startswith("AlteryxConnectorGui.")
    sources = [plugin] if connector else []
    for element in config.iter():
        tag = element.tag.casefold()
        if element.tag in FILE_TAGS or tag in _CONNECTION_TAGS:
            value = _value(element)
            if tag in _CONNECTION_TAGS and (value.casefold() not in {"", "false", "0", "none"}
                                           or len(element) or "id" in element.attrib):
                connector = True
                sources.append(tag + " " + value)
            elif element.tag in FILE_TAGS:
                sources.append(value.partition("|||")[0])
        for key, value in element.attrib.items():
            if key.casefold() in _CONNECTION_TAGS and value.strip().lower() not in {"", "false", "0", "none"}:
                connector = True
                sources.append(key + " " + value)
    for value in sources:
        if not value:
            continue
        # Do not interpret an ordinary local filename as a connector identifier.
        if re.match(r"^[A-Za-z]:[\\/]|^\\\\|^\.\.?[\\/]", value):
            continue
        found.update(name for name, pattern in _CONNECTORS if pattern.search(value))
        if re.match(r"(?i)^(?:aka|alias|oci|odbc|odbc32|odbc64|dcm|oledb|s3|https?)[:;]", value):
            connector = True
    if not found and (connector or kind.endswith("_InDB")):
        found.add("Other external connection")
    return found


def _format_supported(kind, family, suffix, selector):
    if kind == "DynamicInput":
        # DynamicInput uses the runtime DbFileInput reader for its base template.
        return family in FILE_FORMATS.values()
    if kind == "DbFileOutput":
        return (family in {"csv", "json", "parquet"}
                or family == "excel" and suffix in EXCEL_SUFFIXES)
    return bool(family) and not (family == "yxdb" and selector)


def _scan_io(result, kind, config, node_id, connections):
    option_keys = {
        child.tag for options in config.iter("FormatSpecificOptions") for child in options
    }
    option_keys.update(key for options in config.iter("FormatSpecificOptions") for key in options.attrib)
    result.options.update((kind, key) for key in option_keys)
    file_entries = []
    for element in config.iter():
        raw_format = element.get("FileFormat", "").strip()
        if element.tag == "FileFormat":
            raw_format = _value(element)
        if element.tag in FILE_TAGS or raw_format:
            file_value = _value(element) if element.tag in FILE_TAGS else ""
            file_entries.append((file_value, raw_format))
    unnamed_codes = {code for name, code in file_entries if code and not name}
    if len(unnamed_codes) == 1:
        code = next(iter(unnamed_codes))
        if any(name for name, _ in file_entries):
            file_entries = [(name, explicit or code) for name, explicit in file_entries if name]
    if not file_entries and kind in TABLE_TOOLS and not connections:
        result.block("configuration", f"{kind} missing file", complex=True)

    for value, code in file_entries:
        path, _, selector = value.partition("|||")
        suffix = PureWindowsPath(path).suffix.lower()
        family = FILE_FORMATS.get(code) if code else SUFFIX_FORMATS.get(suffix)
        format_key = code or (suffix[1:] if suffix else "unspecified")
        name = FORMAT_NAMES.get(code) if code else PUBLIC_SUFFIXES.get(format_key)
        if kind.startswith("Blob") and not code:
            format_key, name = "blob", "Binary blob"
        wildcard = not connections and any(character in path for character in "*?")
        if kind in TABLE_TOOLS and not connections and not _format_supported(kind, family, suffix, selector):
            result.block("format", format_key)
        if kind == "DbFileInput" and not connections and PureWindowsPath(path).drive:
            result.block("environment", "absolute_input_binding")
        result.formats[kind, format_key, bool(code)] += 1
        result.io.append({"node_id": node_id, "tool_type": kind, "file_format": code or None,
                          "format_name": name or "Unknown", "path": value, "wildcard": wildcard,
                          "option_keys": sorted(option_keys), "connections": sorted(connections)})


def _scan_expressions(result, node, cfg):
    for field_name, expression in _expressions(node, cfg):
        if not isinstance(expression, str) or not expression.strip():
            continue
        calls = []
        issue = None
        try:
            tokens = tokenize(expression)
        except UnsupportedExpressionError as error:
            issue = ("lexical_error", str(error))
        else:
            calls = [token.upper() for token, following in zip(tokens, tokens[1:])
                     if following == "(" and token.isidentifier() and token.upper() not in KEYWORDS]
            try:
                parse_expression(expression, allow_unknown_functions=True)
            except (UnsupportedExpressionError, ValueError, RecursionError) as error:
                issue = ("syntax_error", str(error))
        result.functions.update(calls)
        for function in set(calls) - SUPPORTED_FUNCTIONS:
            result.block("function", function)
        if "FILEEXISTS" in calls:
            result.effects["file_lookup"] += 1
            result.block("environment", "file_lookup_binding")
        if issue:
            result.syntax[issue[0]] += 1
            result.block("expression_syntax", issue[0], complex=True)
        result.expressions.append({"node_id": node.node_id, "field": field_name, "expression": expression,
                                   "functions": calls, "syntax_issue": list(issue) if issue else None})


def _scan_features(result, workflow, root):
    properties = root.find("./Properties")
    if properties is None:
        result.engine = "Classic"
        return
    runtime = properties.find("RuntimeProperties")
    settings = (properties, runtime) if runtime is not None else (properties,)
    amp = any(_value(section.find(tag), section.get(tag, "")).lower() in {"true", "1", "amp", "e2"}
              for section in settings for tag in ("RunWithE2", "RunWithAmp", "EnableAMP", "EngineType"))
    result.engine = "AMP" if amp else "Classic"
    for feature in ("Questions", "Actions", "Events"):
        if any(section.find(feature) is not None for section in settings):
            result.features.add(feature)
    if _value(runtime.find("ModuleType") if runtime is not None else None).casefold() in {"wizard", "analyticapp"}:
        result.features.add("AnalyticApp")
    configured_events = root.findall("./Properties/Events/Event")
    for event in _event_checks(workflow.source_xml):
        configured = configured_events[int(event["event_id"])]
        timings = ("When", "EventWhen", "RunWhen")
        raw_timing = next((value for tag in timings
                           if (value := _value(configured.find(tag), configured.get(tag, "")))), "")
        effect = "workflow_event"
        if (event.get("when") and event["when"] != "before") or raw_timing.lower().startswith("after"):
            effect = "after_run_event"
        result.effects[effect] += 1
        result.block("side_effect", effect, complex=True)


def _scan_tool(result, node, xml_node):
    cfg = node.config.get("normalized", node.config)
    kind = node.tool_type
    plugin_element = xml_node.find("GuiSettings")
    plugin = plugin_element.get("Plugin", "") if plugin_element is not None else ""
    reference = cfg.get("macro_path") or (plugin if plugin.lower().endswith(".yxmc") else "")
    legacy_alias = kind in _REGISTERED_TOOLS and plugin in {
        kind, f"AlteryxBasePluginsGui.{kind}.{kind}",
    }
    public = bool(catalog_entry_for_plugin(plugin) or system_macro(reference)
                  or legacy_alias)
    support = support_for(kind) if (public or reference or not plugin) else (False, False, False)
    if reference:
        result.macro_calls.append({"node_id": node.node_id, "reference": reference, "tool_type": kind})
    elif not support[1] or not support[2] or (plugin and not public):
        result.block("tool", kind if public else plugin or kind, complex=not public)

    result.tools[kind, plugin, public, *support] += 1
    if kind == "ControlContainer":
        result.features.add("ControlContainer")
    effect = _EFFECTS.get(kind)
    if (kind.startswith("PortfolioComposer") or kind in _REPORTING - {"HtmlBox"}):
        effect = "reporting"
    if effect:
        result.effects[effect] += 1
        if effect != "file_write":
            result.block("side_effect", effect, complex=True)

    config = xml_node.find("./Properties/Configuration")
    if config is not None:
        connections = _connection_families(config, kind, plugin)
        result.connections.update(connections)
        for connection in connections:
            result.block("environment", connection)
        if kind in TABLE_TOOLS or kind.startswith("Blob"):
            _scan_io(result, kind, config, node.node_id, connections)
    if kind in EXPRESSION_TOOLS:
        if "unsupported_operator" in cfg:
            result.syntax["unsupported_filter_operator"] += 1
            result.block("expression_syntax", "unsupported_filter_operator", complex=True)
        # A Simple Filter can contain a predicate synthesized by the Python parser.
        if kind != "Filter" or xml_node.find("./Properties/Configuration/Expression") is not None:
            _scan_expressions(result, node, cfg)


def scan_xml(asset: Asset, data: bytes) -> Observation:
    root = ET.fromstring(data)
    if root.tag != "AlteryxDocument":
        raise ValueError("Expected AlteryxDocument XML")
    xml_nodes = [node for parent in _find_root_nodes(root) for node, _ in _iter_nodes(parent)]
    ids = [node.get("ToolID") for node in xml_nodes]
    if not all(ids) or len(set(ids)) != len(ids):
        raise ValueError("Workflow has missing or duplicate ToolID values")
    path = asset.path.parent / asset.member if asset.member else asset.path
    workflow = XmlWorkflowParser().parse_xml(data, path)
    result = Observation(asset, name=workflow.workflow_name, fingerprint=workflow.source_hash,
                         node_count=len(workflow.nodes))
    _scan_features(result, workflow, root)
    if asset.kind == ".yxwz":
        result.features.add("AnalyticApp")
    for node, xml_node in zip(workflow.nodes, xml_nodes, strict=True):
        _scan_tool(result, node, xml_node)
    result.audit = inventory_local_workflow(workflow)
    for issue in result.audit:
        code = issue["code"]
        if not issue["active"] or issue.get("impact") == "diagnostic":
            continue
        if code == "unregistered_expression_functions":
            for function in issue["functions"]:
                result.block("function", function)
        elif code == "expression_needs_review":
            result.block("expression_syntax", "syntax_error", complex=True)
        elif code in {"unsupported_action_mode", "unsupported_runtime_setting"}:
            result.block("configuration", code, complex=True)
    return result
