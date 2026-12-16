from __future__ import annotations

from difflib import get_close_matches
import json
from pathlib import Path, PureWindowsPath
import re
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree as ET
from xml.parsers import expat

import pandas as pd

from alteryx2python.runtime.trace import AnchorTrace
from alteryx2python.ir.models import NodeIR

if TYPE_CHECKING:
    from alteryx2python.ir.models import EdgeIR, WorkflowIR


_PACKAGE_ROOT = Path(__file__).resolve().parent
_STAGE_MODULES = {
    "generator/macro_sources.py": "macro_resolve",
    "generator/parameters.py": "app_prepare",
    "runtime/app_config.py": "app_prepare",
    "input_bindings.py": "config_extract",
    "generator/ir_optimizer.py": "ir_optimize",
    "generator/config_extractor.py": "config_extract",
    "generator/source_linker.py": "emit",
    "generator/package_templates.py": "emit",
}
_COMPILER_STAGES = {
    "_emit_package": "emit",
    "write": "emit",
    "compile_pipeline": "lower",
    "_render_reusable_macro_module": "lower",
    "_render_loop_macro_module": "lower",
}
_STATIC_CATEGORIES = {
    "ambiguous_macro": ("macro_resolve", "missing_macro"),
    "inferred_scheduling_conflict": ("ir_optimize", "graph_scheduling"),
    "external_path_binding": ("config_extract", "external_path_binding"),
    "app_configuration_failed": ("app_prepare", "app_action_or_question"),
    "unsupported_action_mode": ("app_prepare", "app_action_or_question"),
    "unsupported_action_destination": ("app_prepare", "app_action_or_question"),
    "unsupported_question_consumer": ("app_prepare", "app_action_or_question"),
    "unbound_question": ("app_prepare", "app_action_or_question"),
    "unresolved_macro": ("macro_resolve", "missing_macro"),
    "unreadable_macro": ("macro_resolve", "macro_lowering"),
    "recursive_macro": ("ir_optimize", "macro_lowering"),
    "macro_workflow_event": ("ir_optimize", "macro_lowering"),
    "macro_output_configuration": ("ir_optimize", "macro_lowering"),
    "delivery_profile_required": ("config_extract", "delivery_policy"),
    "delivery_configuration": ("config_extract", "delivery_configuration"),
    "missing_flat_layout": ("config_extract", "io_format_or_connector"),
    "database_connection_binding": ("config_extract", "io_format_or_connector"),
    "dynamic_input_configuration": ("config_extract", "io_format_or_connector"),
    "unsupported_file_format": ("config_extract", "io_format_or_connector"),
    "unsupported_format_option_value": ("config_extract", "io_format_or_connector"),
    "unimplemented_format_option": ("config_extract", "io_format_or_connector"),
    "expression_contract_boundary": ("lower", "expression_or_formula"),
    "expression_needs_review": ("lower", "expression_or_formula"),
    "unsupported_filter_operator": ("lower", "expression_or_formula"),
    "unsupported_datetime_format": ("lower", "expression_or_formula"),
    "unregistered_expression_functions": ("lower", "expression_or_formula"),
    "python_tool": ("lower", "python_tool"),
    "missing_file_configuration": ("config_extract", "source_workflow_issue"),
    "unsupported_tool": ("lower", "unsupported_tool"),
    "unsupported_workflow_event": ("config_extract", "source_workflow_issue"),
    "unsupported_runtime_setting": ("config_extract", "source_workflow_issue"),
    "unsupported_engine_configuration": ("config_extract", "source_workflow_issue"),
    "unsupported_configuration_value": ("config_extract", "source_workflow_issue"),
    "target_contract_boundary": ("config_extract", "io_format_or_connector"),
}


def _blocker_category(error, message, stage, tool_type, *, recursive):
    from alteryx2python.expressions.errors import ExpressionError
    from alteryx2python.generator.python_tool import PythonToolBoundaryError
    from alteryx2python.generator.source_linker import UnsupportedLowering

    if isinstance(error, PythonToolBoundaryError):
        return "python_tool"
    if isinstance(error, ExpressionError):
        return "expression_or_formula"
    if isinstance(error, ET.ParseError) and stage == "parse":
        return "source_workflow_issue"
    if isinstance(error, (SyntaxError, ImportError, AttributeError, KeyError, NameError, TypeError,
                          IndexError, AssertionError)) or any(term in message for term in (
        'unsupported global:', 'non-literal global:', 'runtime dependency remains:', 'late runtime import:',
        'malformed node or string', 'ast.literal_eval',
    )):
        return "internal_compiler_error"
    if stage == "archive_extract" or "workflow definition limit" in message:
        return "archive_limit_or_asset"
    if stage in {"discover", "parse", "validate_ir"}:
        return "source_workflow_issue"
    if is_delivery_profile_requirement(message):
        return "delivery_policy"
    if (tool_type in {"Email", "PortfolioComposerRender"}
            or any(term in message for term in ("email configuration", "email event", "portfoliocomposerrender",
                                                "render configuration", "legacy chart"))):
        # Preserve the classification for legacy, unlocated diagnostic strings.
        if stage == "lower" and tool_type is None and error.__traceback__ is None:
            return "delivery_policy"
        return "delivery_configuration"
    if ("filter operator" in message
            or ("datetime" in message or tool_type in {"DateTime", "DateTimeNow"}) and "format" in message):
        return "expression_or_formula"
    if "portable binding" in message or "drive-relative input" in message:
        return "external_path_binding"
    if "unresolved or recursive macro" in message:
        return "macro_lowering" if recursive else "missing_macro"
    if "macro" in message and any(term in message for term in ("unresolved", "not found", "missing macro", "file is unavailable")):
        return "missing_macro"
    if stage == "macro_resolve" or "batch output mode" in message or (
        "macro" in message and any(term in message for term in (
            "macro has", "macro needs", "macro mode", "macro-local", "macro recursion", "macro input",
            "macro output", "macro requires", "reusable macro", "batch macro", "macro binding", "sink-only",
        ))
    ):
        return "macro_lowering"
    if any(term in message for term in ("jupytercode", "python tool", "alteryx.", "from ayx import")) or tool_type == "JupyterCode":
        return "python_tool"
    if any(term in message for term in (
        "requires file", "requires a filename", "textinput", "cycle", "workflow constant",
        "workflow variable", "user constant", "requires an input connection", "simple filter requires a valid field",
        "disabled container",
    )):
        return "source_workflow_issue"
    if stage == "app_prepare" or any(term in message for term in (
        "question", "structural parameter", "file parameters", "parameterized excel",
    )):
        return "app_action_or_question"
    if tool_type in {"DbFileInput", "DbFileOutput", "DynamicInput", "LockInStreamOut"} or "lockinstreamout" in message:
        return "io_format_or_connector"
    if any(term in message for term in (
        "fileformat", "file format", "suffix", "xlsx", "excel", "sheet", "odbc", "oledb",
        "access database", "sharepoint", "connector", "dynamicinput", "dynamic input", "readstructured",
        "dbfileinput", "dbfileoutput",
        "codepage", "xml ignoreerrors",
    )):
        return "io_format_or_connector"
    if any(term in message for term in (
        "expression", "formula", "field type", "filter operator", "datetime format",
    )):
        return "expression_or_formula"
    if any(term in message for term in (
        "unsupported tool", "unknown tool", "unhandled stateful tool", "no executable native template",
        "not an executable template", "no deterministic template",
    )):
        return "unsupported_tool"
    return "unsupported_tool" if isinstance(error, (UnsupportedLowering, NotImplementedError)) else "internal_compiler_error"


_SCRIPT_POSITION_KEYS = ("script_line", "script_col", "script_end_line", "script_end_col",
                         "script_cell", "script_cell_line", "script_cell_end_line")
PYTHON_CALL_EVIDENCE = ("reason_code", "api", *_SCRIPT_POSITION_KEYS, "script_excerpt", "edges")


def python_call_location(issue):
    """Format a saved-script position without exposing the source or arguments."""
    if issue.get("script_cell_line"):
        return f', cell {issue["script_cell"]} line {issue["script_cell_line"]}'
    if issue.get("script_line"):
        return f', line {issue["script_line"]}'
    return ""


def compiler_blocker(error, stage, *, workflow=None, issue=None, category=None):
    """Capture the failing checkpoint and the deepest package frame while the exception is live."""
    issue = issue or {}
    code = getattr(error, "code", None)
    if code in {"ambiguous_macro", "inferred_scheduling_conflict"}:
        stage, typed_category = _STATIC_CATEGORIES[code]
        category = category or typed_category
    message = redact_diagnostic_xml(str(issue.get("reason") or str(error) or type(error).__name__))
    node_id = issue.get("node_id")
    tool_type = issue.get("tool_type")
    location = None
    node = None
    question_id = None
    action = None
    macro_stack = ()
    visited_macros = []
    macro_reference = None
    recursive = False
    event_origin = {}
    traceback = error.__traceback__
    while traceback is not None:
        frame = traceback.tb_frame
        filename = Path(frame.f_code.co_filename)
        if filename.is_relative_to(_PACKAGE_ROOT):
            module = filename.relative_to(_PACKAGE_ROOT).as_posix()
            name = frame.f_code.co_name
            location = f"alteryx2python/{module}:{traceback.tb_lineno}"
            context = frame.f_locals
            if module in {"generator/config_extractor.py", "generator/readable.py", "workflow_events.py"}:
                event = context.get("ev", context.get("event"))
                if isinstance(event, dict) and (event_id := event.get("id")) is not None:
                    event_origin = {"source_kind": "workflow_event", "event_id": str(event_id),
                                    "event_kind": event.get("kind", "command"), "when": event.get("when"),
                                    "xml_ref": ("Event", int(event_id))}
            stage = _STAGE_MODULES.get(module, stage)
            if module == "generator/package_compiler.py":
                stage = _COMPILER_STAGES.get(name, stage)
            # Generator entry points can still hold the last node of an earlier loop.
            if name not in {"generate", "_emit_package"} or module == "generator/readable.py":
                candidate = context.get("parent") if name in {"_classify_and_process_macros", "_expand_macros"} else None
                if not isinstance(candidate, NodeIR):
                    candidate = context.get("node")
                if isinstance(candidate, NodeIR):
                    node = candidate
            if module in {"runtime/app_config.py", "generator/parameters.py", "generator/action_bindings.py"}:
                question_id = context.get("action_id") or getattr(context.get("question"), "node_id", None) or question_id
                write = context.get("write")
                if isinstance(getattr(write, "source", None), ET.Element):
                    action = write.source
                for key in ('action', 'item', 'group'):
                    owner = context.get(key)
                    if isinstance(owner, ET.Element) and owner.tag in {'Action', 'Condition'}:
                        action = owner
                        break
            if module == "generator/macro_sources.py" and name == "visit" and context.get("raw"):
                visited_macros.append(str(context["raw"]))
            if name in {"_render_reusable_macro_module", "_render_loop_macro_module"}:
                spec = context.get("spec")
                if getattr(spec, "macro_path", None):
                    visited_macros.append(PureWindowsPath(spec.macro_path).name)
            if name in {"_classify_and_process_macros", "_expand_macros"}:
                stack = getattr(context.get("self"), "_macro_stack", ()) or context.get("stack", ())
                if stack:
                    macro_stack = stack
                stage = "ir_optimize"
                if "unresolved or recursive macro" in message.casefold():
                    stage = "macro_resolve"
                    macro_reference = context.get("raw")
                    resolved = context.get("path")
                    recursive = resolved is not None
        traceback = traceback.tb_next

    match = None if getattr(error, "api", None) or issue.get("api") else re.search(
        r"\b(?:node|tool)(?:[_ ]id)?[: ]+\s*#?['\"]?(\d+)\b|#(\d+)\b", message, re.I,
    )
    reported_id = (match[1] or match[2]) if match else None
    if node and (reported_id is None or reported_id in (node.node_id, node.source_tool_id)) and (
        node_id is None or node_id == node.node_id
    ):
        node_id, tool_type = node.node_id, tool_type or node.tool_type
    else:
        node = None
        node_id = node_id or reported_id or question_id
        if node_id is not None and workflow is not None:
            node = next((item for item in workflow.nodes if item.node_id == node_id), None)
            if node:
                tool_type = tool_type or node.tool_type

    chain = visited_macros or [PureWindowsPath(path).name for path in macro_stack]
    if node:
        if node.metadata.get("macro_source"):
            name = PureWindowsPath(node.metadata["macro_source"]).name
            if not chain or chain[-1] != name:
                chain.append(name)
        macro_reference = macro_reference or node.config.get("normalized", node.config).get("macro_path")
    if macro_reference and (not visited_macros or macro_reference not in visited_macros):
        chain.append(str(macro_reference))
    message = re.sub(r"^Python Tool #\d+ does not write outputs:",
                     "Python Tool does not write connected output anchor:", message)
    blocker = {
        "stage": stage,
        "category": category or _blocker_category(error, message.casefold(), stage, tool_type, recursive=recursive),
        "error_type": type(error).__name__,
        "message": message,
        "node_id": node_id,
        "tool_type": tool_type,
        "macro_chain": chain,
        "location": location,
    }
    for key in (*PYTHON_CALL_EVIDENCE, "expression"):
        if (value := issue.get(key, getattr(error, key, None))) is not None:
            blocker[key] = value
    if code in {"ambiguous_macro", "inferred_scheduling_conflict"}:
        blocker["reason_code"] = code
        for key in ("cycle", "constraints", "reference", "candidates"):
            if (value := getattr(error, key, None)) is not None:
                blocker[key] = list(map(str, value)) if key == "candidates" else value
    if event_origin:
        blocker.update(event_origin, node_id=None, tool_type="Email" if event_origin["event_kind"] == "email" else None)
    elif node is not None:
        blocker["source_kind"] = "canvas_tool"
        if tool_type == "Filter" and blocker["category"] == "expression_or_formula":
            config = node.config.get("normalized", node.config)
            if isinstance(config.get("expression"), str):
                blocker.setdefault("expression", redact_diagnostic_xml(config["expression"]))
        if node.metadata.get("macro_source"):
            blocker["source"] = node.metadata["macro_source"]
        elif workflow is not None and not chain:
            blocker["source"] = workflow.source_file
    if macro_reference:
        blocker["reference"] = str(macro_reference)
    sites = getattr(error, "macro_call_sites", ())
    if sites:
        blocker.update(sites[0])
        blocker["macro_call_sites"] = sites
    for key in ("source", "macro_chain", "macro_call_path"):
        if key in issue:
            blocker[key] = issue[key]
    if node is not None:
        blocker["source_tool_id"] = node.source_tool_id
        if node.metadata.get("macro_parent") and (sites or "macro_call_path" not in issue):
            parent_path = node.metadata["macro_parent"].split("__")
            blocker["macro_call_path"] = [*blocker.get("macro_call_path", ()), *parent_path]
            blocker["node_id"] = node.source_tool_id
            if definitions := node.metadata.get("macro_definition_chain"):
                prefix = blocker["macro_chain"] if sites else []
                blocker["macro_chain"] = [*prefix, *definitions]
                blocker["source"] = definitions[-1]
    if action is not None and workflow is not None and workflow.source_xml:
        from alteryx2python.runtime.app_config import _value

        keys = ('ToolId', 'Type', 'Destination', 'Expression', 'Variable')
        signature = tuple(_value(action, key) for key in keys)
        root = ET.fromstring(workflow.source_xml)
        matching = [index for index, element in enumerate(root.iter(action.tag))
                    if tuple(_value(element, key) for key in keys) == signature]
        if len(matching) == 1:
            blocker['xml_ref'] = (action.tag, matching[0])
            blocker['node_id'] = signature[0] or node_id
            blocker['tool_type'] = action.tag
    return blocker


def inventory_finding(item):
    """Keep the original audit evidence and add the shared report fields."""
    code = item["code"]
    stage, category = _STATIC_CATEGORIES.get(code, (None, None))
    detail = item.get("detail") or item.get("message")
    if not detail and code == 'unsupported_file_format':
        detail = f"Unsupported {item['tool_type']} FileFormat: {item['value']}"
    if not detail:
        subject = (item.get("reference") or ", ".join(item.get("functions") or ())
                   or item.get("field") or item.get("mode") or item.get("tool_type"))
        detail = code.replace("_", " ").capitalize()
        if subject:
            detail = f"{detail}: {subject}"
        if 'value' in item:
            detail += f" = {item['value']}"
    return {
        "stage": stage, "category": category, "error_type": None, "location": None,
        "node_id": None, "tool_type": None, "macro_chain": [],
        **item, "message": str(detail), "detail": detail,
    }


def missing_macro_references(findings):
    return sorted({item["reference"].replace("\\", "/") for item in findings
                   if item["code"] == "unresolved_macro" and item.get("reference")}, key=lambda name: (name.casefold(), name))


def additional_blockers(primary, findings):
    """Merge matching audit evidence into the compiler blocker."""
    merged, *rest = deduplicate_blockers([{**primary, "primary": True}, *findings])
    primary.update({key: value for key, value in merged.items() if key != "primary"})
    return rest


def _normalized_reason(blocker):
    message = str(blocker.get("message") or blocker.get("detail") or "").strip()
    if blocker["category"] == "internal_compiler_error":
        return blocker.get("error_type") or message
    category = blocker["category"]
    if category == "missing_macro" or category == "macro_lowering" and (
        blocker.get("code") == "recursive_macro" or message.casefold().startswith("unresolved or recursive macro:")
    ):
        match = re.search(r'\b(?:unresolved(?: or recursive)?|missing|recursive) macro:\s*(.+)', message, re.I)
        reference = blocker.get("reference") or (match[1] if match else None)
        if reference:
            normalized = reference.strip("\"'").replace("\\", "/")
            kind = "Unresolved" if category == "missing_macro" else "Recursive"
            return f"{kind} macro: {normalized}"
    if category == "delivery_policy":
        match = re.match(r"^(.*?) requires? (?:a delivery profile|(?:an? )?explicit html-)", message, re.I)
        if match:
            return f"{match[1]} requires a delivery profile"
    message = re.sub(r"^(?:[\w.]+ )?(?:node |tool )?#\d+:\s*", "", message, flags=re.I)
    message = re.sub(r"^(?:Node|Tool|Action|DynamicInput) \d+:\s*", "", message, flags=re.I)
    if category == "io_format_or_connector":
        # Keep existing report buckets while showing the provider's more precise detail.
        if message.startswith("Flat ASCII input requires a .flat descriptor"):
            return "Unsupported DbFileInput FileFormat: 21"
        if message.startswith("Dynamic Input template format is unsupported: "):
            return message.partition(". ")[0].removesuffix(".")
    return re.sub(r"(\b(?:Node|Tool|Action|DynamicInput) )#?\d+(?=\s|:|$)", r"\1#", message, flags=re.I)


def _blocker_key(blocker):
    category = blocker["category"]
    return (category, _normalized_reason(blocker).casefold(),
            blocker.get("location") if category == "internal_compiler_error" else None)


def _blocker_site(blocker):
    reference = blocker.get("xml_ref")
    chain = tuple(PureWindowsPath(path).name.casefold() for path in blocker.get("macro_chain") or ())
    node = tuple(reference) if reference else blocker.get("node_id")
    call = (blocker.get("api"), *(blocker.get(key) for key in _SCRIPT_POSITION_KEYS)) if blocker.get("script_line") is not None else None
    return chain, tuple(blocker.get("macro_call_path") or ()), node, call


def _evidence_rank(item):
    return bool(item.get("primary")), bool(item.get("error_type")), bool(item.get("location"))


def _merge_blockers(left, right):
    preferred, other = (left, right) if _evidence_rank(left) >= _evidence_rank(right) else (right, left)
    merged = {**other, **preferred}
    for key in ("node_id", "tool_type", "location", "source", "macro_chain"):
        if not merged.get(key) and other.get(key):
            merged[key] = other[key]
    observations = []
    for item in (left, right):
        evidence = item.get("observations") or [{
            key: item[key] for key in ("origin", "code", "stage", "location", "source", "xml_line")
            if item.get(key) is not None
        }]
        for observation in evidence:
            if observation and observation not in observations:
                observations.append(observation)
    if observations:
        merged["observations"] = observations
    if snippet := max((left.get("xml_snippet") or "", right.get("xml_snippet") or ""), key=len):
        merged["xml_snippet"] = snippet
    return merged


def without_missing_macro_duplicates(findings):
    """At a known missing macro call, discard the generic unsupported-tool diagnosis."""
    def site(item):
        return item.get("node_id"), tuple(item.get("macro_call_path") or ())

    missing = {site(item) for item in findings
               if item.get("node_id") is not None and item.get("code") == "unresolved_macro"}
    return [item for item in findings
            if item.get("category") != "unsupported_tool" or site(item) not in missing]


def deduplicate_blockers(blockers):
    """Keep distinct node occurrences and merge unambiguous incomplete compiler evidence."""
    by_key = {}
    for item in without_missing_macro_duplicates(list(blockers)):
        if item["category"] is None:
            continue
        key = _blocker_key(item)
        if key[0] == "internal_compiler_error":
            key = (*key, item.get("message"))
        sites = by_key.setdefault(key, {})
        site = _blocker_site(item)
        sites[site] = _merge_blockers(sites[site], item) if site in sites else item

    unique = []
    for sites in by_key.values():
        for site, item in list(sites.items()):
            chain, call_path, node, call = site
            matches = [
                other for other in sites if other != site and other[2] is not None
                and (node is None or other[2] == node)
                and (not chain or chain == other[0])
                and (not call_path or call_path == other[1])
                and (call is None or call == other[3])
            ]
            if len(matches) == 1:
                match = matches[0]
                sites[match] = _merge_blockers(sites[match], item)
                del sites[site]
        unique.extend(sites.values())
    return sorted(unique, key=lambda item: not item.get("primary", False))


def workflow_identity(source, members, cached_path=None):
    outer = PureWindowsPath(source)
    inner = PureWindowsPath(members[-1]) if members else outer
    return {
        'archive_name': outer.name if outer.suffix.lower() in {'.yxzp', '.zip'} else None,
        'workflow_name': inner.name if inner.suffix.lower() in {'.yxmd', '.yxwz'} else None,
        'local_cached_path': str(cached_path) if cached_path is not None else None,
    }


def workflow_label(entry):
    identity = workflow_identity(entry['source'], entry['members'])
    archive = entry.get('archive_name', identity['archive_name'])
    workflow = entry.get('workflow_name', identity['workflow_name'])
    return ' :: '.join(filter(None, (archive, workflow))) or PureWindowsPath(entry['source']).name


_XML_EVIDENCE_TAGS = {'Node', 'Action', 'Condition', 'Question', 'Event'}
_START_TAG = re.compile(rb'''<[^\s/>]+(?:[^"'>]|"[^"]*"|'[^']*')*>''')
_XML_MARKUP = re.compile(
    r"""<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>|<(?P<close>/)?(?P<tag>[\w.:-]+)(?:[^"'>]|"[^"]*"|'[^']*')*>""",
    re.S,
)
_XML_ATTRIBUTE = re.compile(r"""(\s+([\w.:-]+)\s*=\s*)(["'])(.*?)\3""", re.S)
_REDACTED = "[REDACTED]"
_SECRET_KEYS = {
    "password", "passwd", "pwd", "smtppassword", "emailpassword", "encryptedpassword", "smtpauthpassword",
    "dbpassword", "connectionpassword", "token", "authtoken", "accesstoken", "refreshtoken", "idtoken",
    "bearertoken", "oauthtoken", "sessiontoken", "securitytoken", "apikey", "xapikey", "secret",
    "secretkey", "clientsecret", "consumersecret", "accesskey", "accesskeyid", "secretaccesskey",
    "credential", "credentials", "connectioncredential", "privatekey", "authorization", "proxyauthorization",
    "cookie", "setcookie", "sessioncookie", "sessionid",
}
_XML_DOUBLE_QUOTE = r"(?:&quot;|&#0*34;|&#x0*22;)"
_XML_SINGLE_QUOTE = r"(?:&apos;|&#0*39;|&#x0*27;)"
_QUOTED_VALUE = (
    rf"""{_XML_DOUBLE_QUOTE}[^\r\n]*?{_XML_DOUBLE_QUOTE}|"""
    rf"""{_XML_SINGLE_QUOTE}[^\r\n]*?{_XML_SINGLE_QUOTE}|"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'"""
)
_SECRET_ASSIGNMENT = re.compile(
    r"""(?P<prefix>(?:^|[\s?;&(,]|&amp;)(?:--)?(?P<key>[\w-]+)[ \t]*(?:=(?!=)[ \t]*|:[ \t]+))"""
    rf"""(?:{_QUOTED_VALUE}|\[REDACTED\]|\{{[^{{}}]*\}}|[^;\s&#<>"']+)""", re.M,
)
_PYTHON_SECRET_MAPPING = re.compile(
    r"""(?P<prefix>(?P<quote>['"])(?P<key>[\w-]+)(?P=quote)[ \t]*:[ \t]*)"""
    rf"""(?:{_QUOTED_VALUE})""",
)
_SECRET_FLAG = re.compile(
    r"""(?P<prefix>(?:^|\s)--(?P<key>[a-z][\w-]*)[ \t]+)"""
    rf"""(?:{_QUOTED_VALUE}|[^\s<>"']+)""", re.I,
)
_SECRET_HEADER = re.compile(
    r"(?P<prefix>\b(?:authorization|proxy-authorization|set-cookie|cookie):[ \t]*)[^\r\n<>]+", re.I,
)
_URL_USERINFO = re.compile(r"(?P<protocol>\b[a-z][a-z0-9+.-]*://)[^/\s@<>]+:[^/\s@<>]+@", re.I)
_JSON_STRING = re.compile(r'"(?:[^"\\\x00-\x1f]|\\.)*"')
_JSON_PROPERTY_SEPARATOR = re.compile(r"\s*:\s*")
_JSON_DECODER = json.JSONDecoder()


def is_delivery_profile_requirement(message):
    return bool(re.match(
        r"^(?:PortfolioComposerRender requires a delivery profile\b|"
        r"Email(?: events)? requires? (?:an? )?explicit html-draft-v1 or html-smtp-v1 profile\b)",
        message, re.I,
    ))


def _diagnostic_secret_key(name):
    local = str(name).rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return re.sub(r"[^a-z0-9]", "", local.casefold()) in _SECRET_KEYS


def _redact_json_credentials(text):
    parts, cursor = [], 0
    for name in _JSON_STRING.finditer(text):
        if name.start() < cursor:
            continue
        separator = _JSON_PROPERTY_SEPARATOR.match(text, name.end())
        if separator is None:
            continue
        try:
            if not _diagnostic_secret_key(_JSON_DECODER.decode(name[0])):
                continue
            _, end = _JSON_DECODER.raw_decode(text, separator.end())
        except (ValueError, RecursionError):
            continue
        parts.extend((text[cursor:separator.end()], json.dumps(_REDACTED)))
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _redact_inline_credentials(text, *, attribute=False):
    def assignment(match):
        # Within XML attributes, only redact values structured as a connection string or query.
        key = match["key"]
        delimiter = match["prefix"][0]
        if attribute and match.start() != 0 and delimiter not in "?;&" and not match["prefix"].lstrip().startswith("--"):
            return match[0]
        if _diagnostic_secret_key(key) or (delimiter in "?&" and key.casefold() in {"sig", "signature"}):
            return match["prefix"] + _REDACTED
        return match[0]

    text = _redact_json_credentials(text) if '"' in text and ":" in text else text
    if "&" in text and ":" in text:
        decoded = re.sub(_XML_DOUBLE_QUOTE, '"', text)
        if decoded != text and (redacted := _redact_json_credentials(decoded)) != decoded:
            text = redacted.replace('"', "&quot;")
    text = _SECRET_HEADER.sub(lambda match: match["prefix"] + _REDACTED, text)
    text = _URL_USERINFO.sub(lambda match: match["protocol"] + _REDACTED + "@", text)
    text = _PYTHON_SECRET_MAPPING.sub(assignment, text)
    return _SECRET_FLAG.sub(assignment, _SECRET_ASSIGNMENT.sub(assignment, text))


def redact_diagnostic_xml(text):
    """Remove structurally identified credentials while preserving readable source snippets."""
    if "--" not in text and not any(character in text for character in "<=:"):
        return text

    parts, cursor = [], 0
    hidden_tag, depth = None, 0
    for markup in _XML_MARKUP.finditer(text):
        tag = markup["tag"]
        if hidden_tag is not None:
            if tag == hidden_tag:
                if markup["close"]:
                    depth -= 1
                    if depth == 0:
                        parts.append(markup[0])
                        cursor, hidden_tag = markup.end(), None
                elif not markup[0].endswith("/>"):
                    depth += 1
            continue
        parts.append(_redact_inline_credentials(text[cursor:markup.start()]))
        cursor = markup.end()
        if markup[0].startswith("<![CDATA["):
            parts.extend(("<![CDATA[", _redact_inline_credentials(markup[0][9:-3]), "]]>"))
            continue
        if tag is None or markup["close"]:
            parts.append(_redact_inline_credentials(markup[0]))
            continue
        attributes = list(_XML_ATTRIBUTE.finditer(markup[0]))
        credential = _diagnostic_secret_key(tag) or any(
            match[2].casefold() in {"name", "key", "header"} and _diagnostic_secret_key(match[4])
            for match in attributes
        )

        def redact_attribute(match):
            name, value = match[2], match[4]
            hidden = _diagnostic_secret_key(name) or credential and name.casefold() in {"value", "text", "content", "data"}
            rewritten = _REDACTED if hidden else _redact_inline_credentials(value, attribute=True)
            return f"{match[1]}{match[3]}{rewritten}{match[3]}"

        parts.append(_XML_ATTRIBUTE.sub(redact_attribute, markup[0]) if attributes else markup[0])
        if credential and not markup[0].endswith("/>"):
            parts.append(_REDACTED)
            hidden_tag, depth = tag, 1
    if hidden_tag is None:
        parts.append(_redact_inline_credentials(text[cursor:]))
    return "".join(parts)


def redact_report_values(value):
    """Sanitize report structures before they reach checkpoints or renderers."""
    if isinstance(value, dict):
        named_secret = any(_diagnostic_secret_key(item) for key, item in value.items()
                           if str(key).casefold() in {"field", "key", "name", "header"})
        secret = next((item for key, item in value.items() if str(key).casefold() == "value"), None) if named_secret else None
        result = {}
        for key, item in value.items():
            name = str(key).casefold()
            if _diagnostic_secret_key(key) or named_secret and name in {"value", "text", "content", "data"}:
                result[key] = _REDACTED
            else:
                if isinstance(secret, str) and secret and isinstance(item, str) and name in {"detail", "message", "reason"}:
                    item = item.replace(secret, _REDACTED)
                result[key] = redact_report_values(item)
        return result
    if isinstance(value, list):
        return [redact_report_values(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_report_values(item) for item in value)
    return redact_diagnostic_xml(value) if isinstance(value, str) else value


def attach_blocker_xml(items, xml, *, source=None):
    """Attach snippets by source XML element, preserving the original spelling and whitespace."""
    pending = [item for item in items if item.get('category', _STATIC_CATEGORIES.get(item.get('code'))) is not None
               and (item.get('xml_ref') or item.get('node_id') is not None)]
    pending = [item for item in pending if source is None or item.get('source', source) == source]
    if not pending or not xml:
        return
    if isinstance(xml, bytes):
        if xml.startswith((b'\xff\xfe', b'\xfe\xff')):
            encoding = 'utf-16'
        elif xml.startswith(b'<\x00'):
            encoding = 'utf-16-le'
        elif xml.startswith(b'\x00<'):
            encoding = 'utf-16-be'
        else:
            declaration = re.match(rb'''(?:\xef\xbb\xbf)?<\?xml[^>]*encoding\s*=\s*["']([^"']+)''', xml)
            encoding = declaration[1].decode('ascii') if declaration else 'utf-8-sig'
        try:
            xml = xml.decode(encoding)
        except (LookupError, UnicodeError):
            return
    data = xml.encode('utf-8')
    parser = expat.ParserCreate('utf-8')
    refs = {tuple(item['xml_ref']) if item.get('xml_ref') else ('Node', str(item['node_id'])) for item in pending}
    snippets, counts, elements = {}, {}, []

    def start(tag, attributes):
        key = None
        if tag in _XML_EVIDENCE_TAGS:
            ordinal = counts.get(tag, 0)
            counts[tag] = ordinal + 1
            key = (tag, attributes.get('ToolID')) if tag == 'Node' else (tag, ordinal)
        elements.append((key, parser.CurrentByteIndex) if key in refs else (None, 0))

    def end(tag):
        key, offset = elements.pop()
        if key is None:
            return
        opener = _START_TAG.match(data, offset)
        if opener is None:
            return
        end_offset = opener.end() if opener[0].endswith(b'/>') else data.find(b'>', parser.CurrentByteIndex) + 1
        if end_offset <= offset:
            return
        # Redact first: cropping through a password element could expose its prefix.
        snippet = redact_diagnostic_xml(data[offset:end_offset].decode('utf-8'))
        lines = snippet.splitlines(keepends=True)
        cropped = ''.join(lines[:35])[:2000]
        snippets[key] = cropped + ('\n<!-- snippet truncated -->' if len(cropped) < len(snippet) else '')

    parser.StartElementHandler, parser.EndElementHandler = start, end
    try:
        parser.Parse(data, True)
    except expat.ExpatError:
        return
    for item in pending:
        key = tuple(item['xml_ref']) if item.get('xml_ref') else ('Node', str(item['node_id']))
        if key in snippets:
            item['xml_snippet'] = snippets[key]


def blocker_summary(entries):
    """Rank by distinct workflow rows and count individual pieces of blocker evidence."""
    categories = {}
    signatures = {}

    def record(groups, key, index, names, primary):
        group = groups.setdefault(key, {"workflows": set(), "primary": set(), "occurrences": 0,
                                        "examples": [], "representatives": []})
        group["workflows"].add(index)
        group["occurrences"] += 1
        if primary:
            group["primary"].add(index)
        for name in names:
            if name not in group["examples"] and len(group["examples"]) < 3:
                group["examples"].append(name)
        return group

    for index, entry in enumerate(entries):
        sources = entry.get('occurrences') or [entry]
        names = [workflow_label(item) + (f" ({item['local_cached_path']})" if item.get('local_cached_path') else '')
                 for item in sources]
        for blocker in deduplicate_blockers(entry.get("blockers", ())):
            category = blocker["category"]
            if category is None:
                continue
            primary = blocker.get("primary", False)
            signature = _blocker_key(blocker)
            record(categories, (category,), index, names, primary)
            group = record(signatures, signature, index, names, primary)
            preferred = group.get('blocker')
            if preferred is None or _evidence_rank(blocker) > _evidence_rank(preferred):
                group['blocker'] = blocker
            if len(group['representatives']) < 3:
                group['representatives'].append({
                    **workflow_identity(entry['source'], entry['members'], entry.get('local_cached_path')),
                    'label': workflow_label(entry), 'source': entry['source'],
                    'definition_source': blocker.get('source'),
                    **{key: blocker.get(key) for key in ('node_id', 'tool_type', 'message', 'xml_snippet',
                        'source_kind', 'event_id', 'event_kind', 'when', 'enabled', 'macro_chain', 'macro_call_path',
                        'reason_code', 'api', *_SCRIPT_POSITION_KEYS, 'script_excerpt', 'expression',
                        'edges', 'cycle', 'constraints', 'candidates')},
                })

    def ranked(groups):
        rows = [
            {"category": key[0], "workflow_count": len(group["workflows"]),
             "primary_workflow_count": len(group["primary"]), "occurrences": group["occurrences"],
             "examples": group["examples"],
             **({'reason': _normalized_reason(group['blocker']), 'stage': group['blocker']['stage'],
                 'location': group['blocker']['location']} if 'blocker' in group else {}),
             **({'representatives': group['representatives']} if group['representatives'] else {})}
            for key, group in groups.items()
        ]
        return sorted(rows, key=lambda row: (
            -row["workflow_count"], -row["occurrences"], row["category"], row.get("reason", ""), row.get("location") or ""
        ))

    return {
        "categories": ranked(categories),
        "signatures": ranked(signatures),
    }


def markdown_cell(value):
    return " ".join(str(value).splitlines()).replace("|", r"\|")


def blocker_summary_markdown(summary):
    if not summary["categories"]:
        return ["No blockers detected."]
    lines = ["| Category | Workflows | Primary workflows | Occurrences | Examples |",
             "| --- | ---: | ---: | ---: | --- |"]
    for row in summary["categories"]:
        lines.append("| " + " | ".join(map(markdown_cell, (
            row["category"], row["workflow_count"], row["primary_workflow_count"], row["occurrences"],
            ", ".join(row["examples"]),
        ))) + " |")
    lines.extend(["", "| Category | Reason | Stage | Compiler location | Workflows | Primary workflows | Occurrences | Examples |",
                  "| --- | --- | --- | --- | ---: | ---: | ---: | --- |"])
    for row in summary["signatures"]:
        lines.append("| " + " | ".join(map(markdown_cell, (
            row["category"], row["reason"], row["stage"], row["location"] or "—",
            row["workflow_count"], row["primary_workflow_count"], row["occurrences"], ", ".join(row["examples"]),
        ))) + " |")
    return lines


def blocker_details_markdown(summary):
    def fenced(value, language=''):
        ticks = max((len(run) for run in re.findall(r'`+', value)), default=0)
        fence = '`' * max(3, ticks + 1)
        return [f'{fence}{language}', value, fence, '']

    if not summary['signatures']:
        return ['No blockers detected.']
    lines = []
    for row in summary['signatures']:
        lines.extend([f"## {markdown_cell(row['reason'])}", '',
                      f"- Category `{row['category']}`", f"- Stage `{row['stage']}`",
                      f"- Compiler location `{row['location'] or '—'}`",
                      f"- Workflows {row['workflow_count']} · Primary workflows {row['primary_workflow_count']}", ''])
        for item in row['representatives']:
            lines.extend([f"### {markdown_cell(item['label'])}", ''])
            evidence_keys = ['archive_name', 'workflow_name', 'local_cached_path' if item['local_cached_path'] else 'source',
                             'node_id', 'tool_type']
            if item['definition_source'] and item['definition_source'] != (item['local_cached_path'] or item['source']):
                evidence_keys.append('definition_source')
            evidence_keys.extend(key for key in (
                'source_kind', 'event_id', 'event_kind', 'when', 'enabled', 'macro_chain', 'macro_call_path',
                'reason_code', 'api', *_SCRIPT_POSITION_KEYS, 'edges', 'cycle', 'constraints', 'candidates',
            ) if item.get(key) is not None and item[key] != [])
            lines.extend(f'- {key} `{item[key] if item[key] is not None else "—"}`' for key in evidence_keys)
            lines.extend(['', *fenced(item['message'])])
            if item.get('script_excerpt'):
                lines.extend(fenced(item['script_excerpt'], 'python'))
            if item.get('expression') is not None:
                lines.extend(fenced(item['expression']))
            if item['xml_snippet']:
                lines.extend(fenced(item['xml_snippet'], 'xml'))
    return lines


def build_node_failure_diagnostic(
    *,
    workflow: "WorkflowIR",
    node: "NodeIR",
    exc: Exception,
    inputs: dict[str, pd.DataFrame],
    config: dict[str, object] | None = None,
) -> dict[str, Any]:
    expected_fields = _expected_fields(node, config or {})
    actual_columns = _actual_columns(inputs)
    missing_fields = [field for field in expected_fields if field not in actual_columns]
    code = _classify_error(exc, missing_fields)
    return {
        "code": code,
        "severity": "error",
        "summary": _summary(code, node, exc),
        "likely_cause": _likely_cause(code, missing_fields),
        "suggested_fix": _suggested_fix(code, node, missing_fields),
        "error": {"type": type(exc).__name__, "message": str(exc)},
        "workflow": _workflow_summary(workflow),
        "node": _node_summary(node, config or {}),
        "graph_context": _graph_context(workflow, node.node_id),
        "inputs": {
            anchor: AnchorTrace.from_frame(frame).to_dict()
            for anchor, frame in inputs.items()
            if isinstance(frame, pd.DataFrame)
        },
        "expected_fields": expected_fields,
        "missing_fields": missing_fields,
        "field_suggestions": _field_suggestions(missing_fields, actual_columns),
    }


def build_routing_failure_diagnostic(
    *,
    workflow: "WorkflowIR",
    node: "NodeIR",
    edge: "EdgeIR",
    exc: Exception,
    upstream_outputs: dict[str, pd.DataFrame] | None = None,
) -> dict[str, Any]:
    return {
        "code": "missing_upstream_output_anchor",
        "severity": "error",
        "summary": (
            f"Node {node.node_id} ({node.tool_type}) could not receive "
            f"{edge.source_node_id}:{edge.source_anchor}."
        ),
        "likely_cause": (
            "The upstream tool did not emit the anchor referenced by this workflow edge. "
            "This usually means the parsed workflow topology, macro expansion, or tool "
            "implementation no longer matches the source Alteryx workflow."
        ),
        "suggested_fix": (
            "Check the upstream node output anchors, then verify the source workflow edge "
            "and any macro/interface wiring that produced this connection."
        ),
        "error": {"type": type(exc).__name__, "message": str(exc)},
        "workflow": _workflow_summary(workflow),
        "node": _node_summary(node, {}),
        "graph_context": _graph_context(workflow, node.node_id),
        "edge": {
            "id": edge.edge_id,
            "from_node": edge.source_node_id,
            "from_anchor": edge.source_anchor,
            "to_node": edge.target_node_id,
            "to_anchor": edge.target_anchor,
        },
        "available_upstream_outputs": sorted((upstream_outputs or {}).keys()),
    }


def _workflow_summary(workflow: "WorkflowIR") -> dict[str, Any]:
    return {
        "id": workflow.workflow_id,
        "name": workflow.workflow_name,
        "source_file": workflow.source_file,
        "node_count": len(workflow.nodes),
        "edge_count": len(workflow.edges),
    }


def _node_summary(node: "NodeIR", config: dict[str, object]) -> dict[str, Any]:
    return {
        "id": node.node_id,
        "source_tool_id": node.source_tool_id,
        "tool_type": node.tool_type,
        "tool_name": node.tool_name,
        "supported_status": node.supported_status,
        "input_anchors": [anchor.name for anchor in node.input_anchors],
        "output_anchors": [anchor.name for anchor in node.output_anchors],
        "macro_context": _macro_context(node),
        "config_summary": _config_summary(node, config),
        "warnings": list(node.warnings),
        "errors": list(node.errors),
    }


def _graph_context(workflow: "WorkflowIR", node_id: str) -> dict[str, Any]:
    nodes_by_id = {node.node_id: node for node in workflow.nodes}
    incoming = []
    outgoing = []
    for edge in workflow.edges:
        edge_summary = {
            "id": edge.edge_id,
            "from": f"{edge.source_node_id}:{edge.source_anchor}",
            "to": f"{edge.target_node_id}:{edge.target_anchor}",
        }
        if edge.target_node_id == node_id:
            source = nodes_by_id.get(edge.source_node_id)
            incoming.append({**edge_summary, "source_tool_type": source.tool_type if source else None})
        if edge.source_node_id == node_id:
            target = nodes_by_id.get(edge.target_node_id)
            outgoing.append({**edge_summary, "target_tool_type": target.tool_type if target else None})
    return {"incoming": incoming, "outgoing": outgoing}


def _config_summary(node: "NodeIR", config: dict[str, object]) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "node_id": config.get("node_id", node.node_id),
        "source_tool_id": config.get("source_tool_id", node.source_tool_id),
    }
    for key in (
        "file",
        "select_fields",
        "formula_fields",
        "joins",
        "mode",
        "expression",
        "node_input_anchors",
        "node_output_anchors",
    ):
        if key in config:
            summary[key] = config[key]
    return summary


def _macro_context(node: "NodeIR") -> dict[str, Any] | None:
    plugin_name = str(node.metadata.get("plugin_name", node.tool_name))
    if ".yxmc" not in plugin_name.lower() and ".yxwz" not in plugin_name.lower():
        return None
    return {
        "macro_name": plugin_name,
        "expanded": False,
        "message": "This node is backed by an Alteryx macro; inspect macro wiring if the local node context is not enough.",
    }


def _classify_error(exc: Exception, missing_fields: list[str]) -> str:
    message = str(exc).lower()
    if isinstance(exc, FileNotFoundError) or "no such file" in message:
        return "missing_input_file"
    if missing_fields or "missing input fields" in message:
        return "missing_input_fields"
    if "requires an input anchor" in message or "missing upstream result" in message:
        return "missing_input_anchor"
    if "unsupported workflow tool" in message:
        return "unsupported_tool"
    if "not supported" in message:
        return "unsupported_behavior"
    return "node_execution_failed"


def _summary(code: str, node: "NodeIR", exc: Exception) -> str:
    if code == "missing_input_fields":
        return f"Node {node.node_id} ({node.tool_type}) failed because required input columns are missing."
    if code == "missing_input_file":
        return f"Node {node.node_id} ({node.tool_type}) failed because an input file could not be read."
    if code == "unsupported_tool":
        return f"Node {node.node_id} ({node.tool_type}) is not implemented by the pipeline runtime."
    return f"Node {node.node_id} ({node.tool_type}) failed during pipeline execution: {exc}"


def _likely_cause(code: str, missing_fields: list[str]) -> str:
    if code == "missing_input_fields":
        fields = ", ".join(missing_fields) if missing_fields else "one or more required fields"
        return (
            f"Upstream data no longer provides {fields}. This is commonly caused by a "
            "column rename, changed input file, changed sheet, or upstream Select/Formula edit."
        )
    if code == "missing_input_file":
        return "The workflow input path is missing, points to the wrong file, or cannot be resolved from the workflow base directory."
    if code == "unsupported_tool":
        return "The source workflow reached an Alteryx tool that has no registered Python implementation yet."
    return "The node raised an exception after receiving its inputs. Inspect the node config and input traces."


def _suggested_fix(code: str, node: "NodeIR", missing_fields: list[str]) -> str:
    if code == "missing_input_fields":
        fields = ", ".join(missing_fields) if missing_fields else "the missing fields"
        return (
            f"Check node {node.node_id}'s upstream input schema, then update the source input, "
            f"add a rename step, or change this {node.tool_type} config to use the current name for {fields}."
        )
    if code == "missing_input_file":
        return "Verify the file path/sheet selector in the DbFileInput config and rerun with the correct input fixture."
    if code == "unsupported_tool":
        return "Add or map an implementation for this tool, or target an upstream certifiable slice while this node remains unsupported."
    return "Use the graph_context, config_summary, and input traces in this diagnostic to isolate the failing change request."


def _expected_fields(node: "NodeIR", config: dict[str, object]) -> list[str]:
    fields: list[str] = []
    if node.tool_type == "Select":
        for item in _list_config(config.get("select_fields")):
            source = item.get("source")
            if source and source != "*Unknown":
                fields.append(str(source))
    if node.tool_type == "Formula":
        for item in _list_config(config.get("formula_fields")):
            expression = item.get("expression")
            if expression:
                fields.extend(re.findall(r"\[([^\]]+)\]", str(expression)))
    return _dedupe(fields)


def _list_config(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _actual_columns(inputs: dict[str, pd.DataFrame]) -> list[str]:
    columns: list[str] = []
    for frame in inputs.values():
        if isinstance(frame, pd.DataFrame):
            columns.extend(str(column) for column in frame.columns)
    return _dedupe(columns)


def _field_suggestions(missing_fields: list[str], actual_columns: list[str]) -> dict[str, list[str]]:
    lower_to_actual = {column.lower(): column for column in actual_columns}
    lower_columns = list(lower_to_actual)
    suggestions: dict[str, list[str]] = {}
    for field in missing_fields:
        matches = get_close_matches(field.lower(), lower_columns, n=3, cutoff=0.45)
        suggestions[field] = [lower_to_actual[match] for match in matches]
    return suggestions


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result
