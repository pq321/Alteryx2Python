"""Resolve workflow variables with explicit, nested execution scopes."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import math
import re
from xml.etree import ElementTree as ET

from alteryx2python.app_bindings import EXPRESSION_REFERENCE
from alteryx2python.engine_variables import engine_constants, TEMP_TOKEN


ACTIVE_VARIABLES = ContextVar('alteryx_workflow_variables', default={})
TOKEN = re.compile(r'(?<!\[)%((?i:Engine|User|Global|Question))\.([^%]+)%')
EXPRESSION_KEYS = {
    "Expression", "expression", "Filter", "filter",
    "MessageExpression", "message_expression", "DefaultAnnotationText",
}


def workflow_variables(workflow, overrides=None):
    values = {'Engine.' + name: value for name, value in engine_constants(workflow.source_file).items()}
    if workflow.source_xml:
        root = ET.fromstring(workflow.source_xml)
        for item in root.findall('./Properties/Constants/Constant'):
            namespace = item.findtext('Namespace', 'User')
            name = item.findtext('Name', '')
            if not name:
                raise ValueError('Workflow constant has no name')
            if namespace == 'Question':
                continue
            value = item.findtext('Value', '')
            numeric = item.find('IsNumeric')
            if numeric is not None and numeric.get('value', numeric.text or '').lower() in {'true', '1'}:
                value = float(value)
                if not math.isfinite(value):
                    raise ValueError(f'Workflow constant must be finite: {name}')
                value = int(value) if value.is_integer() else value
            key = namespace + '.' + name
            if key in values and namespace != 'Engine':
                raise ValueError(f'Duplicate workflow constant: {key}')
            values[key] = value
    values.update({'Question.' + name: value for name, value in workflow.metadata.get('answers', {}).items()})
    for name, value in (overrides or {}).items():
        if name not in values:
            raise ValueError(f'Unknown workflow constant override: {name}')
        if not isinstance(value, (str, int, float, bool)) or isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f'Invalid workflow constant override: {name}')
        values[name] = value
    return values


def resolve_variable_tokens(value, variables, *, preserve_quoted_question=False, preserve_quoted_user=False):
    if isinstance(value, str):
        def replace(match):
            name = match.group(1).title() + '.' + match.group(2)
            if name not in variables:
                before = value[match.start() - 1:match.start()]
                after = value[match.end():match.end() + 1]
                preserve = (
                    preserve_quoted_question and name.startswith("Question.")
                    or preserve_quoted_user and name.startswith("User.")
                )
                if preserve and before in {"'", '"'} and before == after:
                    return match.group(0)
                raise ValueError(f'Unresolved workflow variable: {name}')
            return str(variables[name])
        value = TOKEN.sub(replace, value)
        return TEMP_TOKEN.sub(lambda match: str(variables['Engine.TempFilePath']), value)
    if isinstance(value, list):
        return [
            resolve_variable_tokens(
                item, variables,
                preserve_quoted_question=preserve_quoted_question,
                preserve_quoted_user=preserve_quoted_user,
            )
            for item in value
        ]
    if isinstance(value, dict):
        return {
            key: resolve_variable_tokens(
                item, variables,
                preserve_quoted_question=preserve_quoted_question or key in EXPRESSION_KEYS,
                preserve_quoted_user=preserve_quoted_user and (not isinstance(item, str) or key == "expression"),
            )
            for key, item in value.items()
        }
    return value


def _bind_scoped_config(value, aliases, *, is_expression=False):
    if isinstance(value, str) and is_expression:
        def replace(match):
            alias = match[1]
            return "[" + aliases[alias] + "]" if alias in aliases else match[0]

        return EXPRESSION_REFERENCE.sub(replace, value)
    if isinstance(value, dict):
        return {key: _bind_scoped_config(item, aliases, is_expression="expression" in key.casefold())
                for key, item in value.items()}
    if isinstance(value, list):
        return [_bind_scoped_config(item, aliases) for item in value]
    return value


def bind_workflow_variables(workflow, overrides=None, *, preserve_formula_user_literals=False,
                            preserve_scoped_questions=False, analysis=None):
    from alteryx2python.app_bindings import analyze_app_interface
    from alteryx2python.file_capabilities import use_xlsx_for_biff97
    from alteryx2python.tools.blobinput import blob_filename_options

    result = deepcopy(workflow)
    values = workflow_variables(result, overrides)
    scopes = result.metadata.get("scoped_question_references", {})
    if analysis is not None or (result.metadata.get("answers") and "scoped_question_references" not in result.metadata):
        analysis = analysis or analyze_app_interface(result)
        scopes = analysis.scoped_references
    if analysis is not None:
        conflict = next((message for message in analysis.blockers if message.startswith("Wireless Question")), None)
        if conflict:
            raise ValueError(conflict)
    connected = {edge.target_node_id for edge in result.edges if edge.target_anchor == "Input"}
    for node in result.nodes:
        aliases = scopes.get(node.node_id, {})
        local = dict(values)
        renamed = {}
        for alias, name in aliases.items():
            source = "Question." + name
            if source not in values:
                continue
            # Numbered aliases are local to the receiving node, not global
            # constants; namespace them before the execution scope is installed.
            scoped = f"Question.__wireless_{node.node_id}_{alias}"
            renamed[alias] = scoped
            values[scoped] = local[scoped] = values[source]
            if alias.startswith("Question."):
                local[alias] = values[source]
        if renamed and not preserve_scoped_questions:
            node.config = _bind_scoped_config(node.config, renamed)
        normalized = node.config.get("normalized", node.config)
        replacement = use_xlsx_for_biff97(node.tool_type, normalized)
        if replacement is not normalized:
            if "normalized" in node.config:
                node.config["normalized"] = replacement
            else:
                node.config = replacement
        if node.tool_type in {"BlobInput", "BlobOutput"} and node.node_id in connected:
            normalized = node.config.get("normalized", node.config)
            try:
                mode, field = blob_filename_options(normalized, implicit_field=node.tool_type == "BlobInput")
            except NotImplementedError:
                mode, field = None, None
            if mode == "path" and field:
                normalized["file_name"] = ""
                node.config.pop("FileName", None)
                node.config.get("raw", {}).pop("FileName", None)
        node.config = resolve_variable_tokens(
            node.config, local,
            preserve_quoted_user=preserve_formula_user_literals and node.tool_type == "Formula",
        )
        node.metadata['workflow_constants'] = local
    result.metadata['workflow_constants'] = values
    return result


@contextmanager
def variable_scope(values):
    token = ACTIVE_VARIABLES.set(values)
    try:
        yield
    finally:
        ACTIVE_VARIABLES.reset(token)
