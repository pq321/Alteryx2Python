"""Inventory migration gaps and optionally execute an isolated diagnostic run."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

from alteryx2python.audit_contracts import contract_root, expression_contract_issue, node_contract_issues
from alteryx2python.diagnostics import compiler_blocker, inventory_finding
from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.expressions.parser import SUPPORTED_FUNCTIONS, parse_expression
from alteryx2python.expressions.lexer import KEYWORDS, tokenize
from alteryx2python.generator.macro_sources import resolve_macro_path
from alteryx2python.input_bindings import portable_staging_bindings
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.app_config import INTERFACE, SUPPORTED_ACTION_TYPES, _value, prepare_workflow
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.scheduling import container_guards, detour_exclusions
from alteryx2python.tools.registry import TOOL_REGISTRY


_EXPRESSION_FIELDS = {
    'Filter': ('expression',), 'MultiFieldFormula': ('expression',), 'MultiRowFormula': ('expression',),
    'GenerateRows': ('expression_init', 'expression_cond', 'expression_loop'),
    'DynamicRename': ('expression',), 'DynamicSelect': ('expression',), 'DynamicReplace': ('field_expression',),
    'Message': ('filter', 'message_expression'), 'Condition': ('expression',), 'Error': ('expression',),
}


def feeds_control_log(node, by_id, edges):
    parent = node.config.get('container_id')
    while parent:
        container = by_id[parent]
        if container.tool_type == 'ControlContainer' and any(
            edge.source_node_id == parent and edge.source_anchor == 'Log' for edge in edges
        ):
            return True
        parent = container.config.get('container_id')
    return False


def diagnostic_message_only(node, config, by_id, edges, *, exposed=False):
    return (node.tool_type == 'Message' and (config.get('type') or 'Message').lower() == 'message' and
            (config.get('when') or 'First').lower() in {'first', 'last', 'filter', 'all'} and
            not exposed and not feeds_control_log(node, by_id, edges))


def audit_side_effect(tool_type, metadata, delivery_profile=None):
    from alteryx2python.parity.runner import SIDE_EFFECT_TOOLS
    from alteryx2python.tools.delivery import XLSX_PROFILE

    if tool_type == 'PortfolioComposerRender' and delivery_profile == XLSX_PROFILE:
        # The XLSX adapter rebases all workbook names into the audit directory.
        return False

    return (tool_type in SIDE_EFFECT_TOOLS - {'DynamicInput', 'BlobInput'} or metadata.execution_profile in {
        'local-local_runtimes', 'local-local_media', 'local-local_vision', 'local-indb',
    })


def review_message(metadata):
    def execute(inputs, config, context):
        try:
            if (config.get('when') or '').lower() == 'filter':
                parse_expression(config['filter'])
            parse_expression(config['message_expression'])
        except UnsupportedExpressionError as error:
            node_id = config['node_id']
            context.record_diagnostic({'kind': 'audit_gap', 'code': 'diagnostic_message_not_rendered',
                                       'node_id': node_id, 'message': str(error)})
            outputs = {'Output': inputs['Input'].copy()}
            context.record_node(node_id=node_id, source_tool_id=config['source_tool_id'], tool_type='Message',
                                inputs=inputs, outputs=outputs, status='diagnostic_deferred', config={})
            return outputs
        return metadata.function(inputs, config, context)

    return replace(metadata, function=execute)


def _event_checks(source_xml):
    from copy import deepcopy
    from alteryx2python.workflow_events import workflow_events

    events = ET.fromstring(source_xml).find('./Properties/Events') if source_xml else None
    if events is None:
        return
    probe = ET.Element('AlteryxDocument')
    isolated = ET.SubElement(ET.SubElement(probe, 'Properties'), 'Events')
    enabled = events.find('Enabled')
    for index, event in enumerate(events.findall('Event')):
        isolated[:] = [deepcopy(enabled), deepcopy(event)] if enabled is not None else [deepcopy(event)]
        try:
            parsed = workflow_events(ET.tostring(probe, encoding='unicode'))
        except (ValueError, NotImplementedError) as error:
            yield {'code': 'unsupported_workflow_event', 'event_id': str(index), 'message': str(error)}
        else:
            if parsed:
                yield {'code': 'event_not_run', 'event_id': str(index), 'when': parsed[0]['when']}


def audit_events(workflow, context):
    for gap in _event_checks(workflow.source_xml):
        context.record_diagnostic({'kind': 'audit_gap', **gap})


def _formula_issue(expression, engine, contracts):
    try:
        tokens = tokenize(expression)
        calls = {token.upper() for token, following in zip(tokens, tokens[1:])
                 if token.replace("_", "a").isidentifier() and following == '('}
        missing = calls - KEYWORDS - SUPPORTED_FUNCTIONS
        if contracts and (issue := expression_contract_issue(tokens, calls, missing, engine, contracts)):
            return issue
        if missing:
            return {'code': 'unregistered_expression_functions', 'functions': sorted(missing)}
        parse_expression(expression)
    except (UnsupportedExpressionError, ValueError) as error:
        return {'code': 'expression_needs_review', 'message': str(error)}
    return None


def _expressions(node, config):
    if node.tool_type == 'Formula':
        for index, field in enumerate(config.get('formula_fields', ())):
            if field.get('enabled', True):
                yield f'formula_fields[{index}].expression', field.get('expression')
    for field in _EXPRESSION_FIELDS.get(node.tool_type, ()):
        if field == 'filter' and (config.get('when') or '').lower() != 'filter':
            continue
        yield field, config.get(field)


def _io_findings(node, config, *, parameterized):
    from alteryx2python.tools.dynamicinput import read_list_options

    tool = node.tool_type
    path = str(config.get('file') or '')
    if tool in {'DbFileInput', 'DbFileOutput'}:
        if not path:
            yield {'code': 'missing_file_configuration', 'detail': f'{tool} config requires file'}
        elif path.casefold().startswith(('odbc:', 'oledb:', 'dcm:', 'oci:', 'aka:')):
            yield {'code': 'database_connection_binding'}
    elif tool == 'DynamicInput':
        try:
            read_list_options(config)
        except (NotImplementedError, ValueError) as error:
            yield {'code': 'dynamic_input_configuration', 'detail': str(error)}


def _python_tool_issue(workflow, node, config):
    from alteryx2python.generator.python_tool import lower_python_script, saved_python_script
    from alteryx2python.generator.source_linker import SourceLinker, UnsupportedLowering
    from alteryx2python.runtime.variables import workflow_variables

    try:
        constants = workflow_variables(workflow)
    except ValueError:
        return None  # The compiler reports invalid workflow constants during preparation.
    inputs = {edge.target_anchor: f'_input_{index}' for index, edge in enumerate(workflow.edges)
              if edge.target_node_id == node.node_id}
    try:
        lower_python_script(saved_python_script(config), inputs, constants, SourceLinker())
    except UnsupportedLowering as error:
        return {**compiler_blocker(error, 'lower', category='python_tool'), 'code': 'python_tool'}
    return None


def _inventory(workflow, engine, contracts, call_path=(), parents=(), inactive=False, messages_exposed=False, *,
               delivery_scan=False, app=False, macro_chain=(), delivery_profile=None):
    by_id = {node.node_id: node for node in workflow.nodes}
    _, detour_skips = detour_exclusions(workflow.nodes, workflow.edges)
    for node in workflow.nodes:
        config = node.config.get('normalized', node.config)
        skipped = inactive or node.node_id in detour_skips or None in container_guards(node, by_id, workflow.edges)
        location = {'source': workflow.source_file, 'macro_call_path': list(call_path), 'macro_chain': list(macro_chain),
                    'node_id': node.node_id, 'tool_type': node.tool_type, 'active': not skipped}
        if delivery_scan:
            if node.tool_type in {'RunCommand', 'Email', 'PortfolioComposerRender'}:
                yield {**location, 'code': 'side_effect_delivery'}
            if node.tool_type in {'Email', 'PortfolioComposerRender'} and delivery_profile is None:
                yield {**location, 'code': 'delivery_profile_required'}
            if app and node.tool_type == 'DynamicInput':
                yield {**location, 'code': 'app_dynamic_input_preflight'}
            if node.tool_type == 'JupyterCode' and (issue := _python_tool_issue(workflow, node, config)):
                yield {**issue, **location}
            for issue in _io_findings(node, config, parameterized=app or bool(macro_chain)):
                yield {**location, **issue}
        if contracts:
            for issue in node_contract_issues(node, engine, contracts):
                yield {**location, **issue, 'impact': 'execution'}
        diagnostic_only = diagnostic_message_only(node, config, by_id, workflow.edges, exposed=messages_exposed)
        for field, expression in _expressions(node, config):
            if isinstance(expression, str) and expression.strip() and (
                issue := _formula_issue(expression, engine, contracts)
            ):
                yield {**location, **issue, 'field': field, 'impact': 'diagnostic' if diagnostic_only else 'execution'}
        if node.tool_type in INTERFACE:
            continue
        metadata = TOOL_REGISTRY._registry.get(node.tool_type)
        if node.tool_type.startswith('Macro_'):
            reference = config.get('macro_path', '')
            chain = (*macro_chain, reference) if reference else macro_chain
            call_site = {**location, 'macro_chain': list(chain), 'reference': reference}
            try:
                embedded = workflow.metadata.get('embedded_macros', {})
                base = config.get('base_dir', Path(workflow.source_file).parent)
                path = resolve_macro_path(reference, base, embedded) if reference else None
                if path is None:
                    yield {**call_site, 'code': 'unresolved_macro'}
                elif path in parents:
                    yield {**call_site, 'code': 'recursive_macro'}
                else:
                    parser = XmlWorkflowParser()
                    xml = embedded.get(str(path))
                    child = parser.parse_xml(xml, path) if xml is not None else parser.parse(path)
                    child.metadata['embedded_macros'] = embedded
                    exposed = messages_exposed or feeds_control_log(node, by_id, workflow.edges)
                    yield from _inventory(child, engine, contracts, (*call_path, node.node_id), (*parents, path),
                                          skipped, exposed, delivery_scan=delivery_scan, app=app,
                                          macro_chain=chain, delivery_profile=delivery_profile)
            except (OSError, ValueError, ET.ParseError) as error:
                yield {**compiler_blocker(error, 'macro_resolve', category='macro_lowering'),
                       **call_site, 'code': 'unreadable_macro'}
        elif metadata is None or metadata.execution_profile == 'unavailable':
            yield {**location, 'code': 'unsupported_tool'}

    if workflow.source_xml:
        root = ET.fromstring(workflow.source_xml)
        source = {'source': workflow.source_file, 'macro_call_path': list(call_path),
                  'macro_chain': list(macro_chain), 'active': not inactive}
        for gap in _event_checks(workflow.source_xml):
            if delivery_scan or gap['code'] == 'unsupported_workflow_event':
                if delivery_scan and macro_chain:
                    gap = {**gap, 'code': 'macro_workflow_event'}
                yield {**gap, **source}
        record_limit = root.find('./Properties/GlobalRecordLimit')
        if record_limit is not None and record_limit.get('value', '').strip() not in {'', '0'}:
            yield {**source,
                   'code': 'unsupported_runtime_setting', 'field': 'GlobalRecordLimit', 'impact': 'execution'}
        actions = root.find('./Properties/RuntimeProperties/Actions')
        for owner in actions.iter() if actions is not None else ():
            node_id = _value(owner, 'ToolId') or None
            node = by_id.get(node_id)
            location = {**source, 'node_id': node_id, 'tool_type': node.tool_type if node else None,
                        'destination': _value(owner, 'Destination') or None, 'impact': 'execution'}
            mode = _value(owner, 'Type')
            if owner.tag == 'Action' and mode not in SUPPORTED_ACTION_TYPES:
                yield {**location, 'code': 'unsupported_action_mode', 'mode': mode}
            expression = _value(owner, 'Expression').strip().replace('{{INPUT}}', '[__action_input__]')
            if expression and (issue := _formula_issue(expression, engine, contracts)):
                yield {**location, **issue, 'field': 'RuntimeProperties/Actions/Expression'}


def collect_workflow_inventory(workflow, *, answers=None, delivery_scan=False, delivery_profile=None, prepare=True):
    """Inspect original and prepared IR without lowering or running the workflow."""
    from alteryx2python.runtime.executor import workflow_uses_amp

    engine = 'amp' if workflow_uses_amp(workflow.source_xml) else 'classic'
    scan_options = {'delivery_scan': delivery_scan, 'app': Path(workflow.source_file).suffix.lower() == '.yxwz',
                    'delivery_profile': delivery_profile}
    original = []
    try:
        contracts = contract_root()
        original.extend(_inventory(workflow, engine, contracts, **scan_options))
    except (KeyError, OSError, ValueError) as error:
        contracts = None
        try:
            original = list(_inventory(workflow, engine, contracts, **scan_options))
        except Exception as inventory_error:
            original.append({**compiler_blocker(inventory_error, 'inventory', workflow=workflow),
                             'code': 'audit_failed', 'active': True})
        original.append({'code': 'contract_audit_unavailable', 'message': str(error), 'active': True})
    except Exception as error:
        original.append({**compiler_blocker(error, 'inventory', workflow=workflow), 'code': 'audit_failed', 'active': True})
    if not prepare:
        return [inventory_finding(item) for item in original], None
    issues = original
    prepared = None
    try:
        prepared = prepare_workflow(workflow, answers)
    except Exception as error:
        issues.append({**compiler_blocker(error, 'app_prepare', workflow=workflow),
                       'code': 'app_configuration_failed', 'active': True})
    else:
        if prepared is not workflow:
            issues = []
            try:
                issues.extend(_inventory(prepared, engine, contracts, **scan_options))
            except Exception as error:
                issues.extend(item for item in original if item not in issues)
                issues.append({**compiler_blocker(error, 'inventory', workflow=prepared),
                               'code': 'audit_failed', 'active': True})
            else:
                issues.extend(({**item, 'active': False, 'saved_only': True}
                               if item['code'] not in {'contract_audit_unavailable', 'audit_failed'} else item)
                              for item in original if item not in issues)
    return [inventory_finding(item) for item in issues], prepared


def audit_workflow(workflow, *, run=False, answers=None, runtime=None, parameter_mode='dynamic', delivery_profile=None,
                   log_event_ids=(), staged_input_preflight=False, delivery_scan=False):
    from alteryx2python.generator.package_compiler import ModularPackageGenerator
    from alteryx2python.runtime.executor import run_workflow_graph

    issues, prepared = collect_workflow_inventory(
        workflow, answers=answers, delivery_scan=delivery_scan, delivery_profile=delivery_profile,
    )
    target_format = 'package' if parameter_mode == 'dynamic' or delivery_scan else 'single-file'
    compilation = {'status': 'compiled'}
    simulated_inputs = {}
    stage = 'config_extract'
    try:
        if staged_input_preflight and prepared is not None:
            simulated_inputs = portable_staging_bindings(prepared)
        input_bindings = {**simulated_inputs, **((runtime or {}).get('input_bindings') or {})}
        stage = 'lower'
        if target_format == 'single-file':
            from alteryx2python.generator.readable import ReadablePythonGenerator

            ReadablePythonGenerator().generate(workflow, answers=answers, parameter_mode=parameter_mode,
                                               delivery_profile=delivery_profile, log_event_ids=log_event_ids,
                                               input_bindings=input_bindings, collect_expression_issues=True)
        else:
            package = ModularPackageGenerator().generate(
                workflow, answers=answers, parameter_mode=parameter_mode, delivery_profile=delivery_profile,
                log_event_ids=log_event_ids, input_bindings=input_bindings,
            )
            if delivery_scan:
                compilation['file_outputs'] = len(package.config_spec.outputs)
    except Exception as error:
        blockers = [
            {**issue, **compiler_blocker(error, stage, workflow=prepared or workflow, issue=issue)}
            for issue in getattr(error, 'issues', None) or [{}]
        ]
        for blocker in blockers:
            blocker.setdefault('reason', blocker['message'])
        if target_format == 'package' and not delivery_scan:
            # Package lowering stops at the first failure. Preserve independently diagnosed syntax gaps.
            blockers.extend(
                {**item, 'reason': item.get('message') or f"Unknown functions: {', '.join(item['functions'])}"}
                for item in issues if item['active'] and item['code'] in {
                    'unregistered_expression_functions', 'expression_needs_review',
                }
            )
        compilation.update(status='blocked', issues=blockers)
    if simulated_inputs:
        compilation['staged_input_nodes'] = list(simulated_inputs)

    execution = {'status': 'not_requested'}
    if run and prepared is None:
        execution = {'status': 'blocked_by_app_configuration'}
    elif run:
        with TemporaryDirectory(prefix='alteryx-audit-') as directory:
            context = WorkflowContext({**(runtime or {}), 'answers': answers, '_workflow_audit': True,
                                       'capture_output_dir': directory,
                                       'output_dir': directory, 'delivery_profile': delivery_profile})
            failure = None
            try:
                run_workflow_graph(prepared, context)
            except Exception as error:
                failure = {'type': type(error).__name__, 'message': str(error)}
            outcomes = {trace.node_id: {'node_id': trace.node_id, 'tool_type': trace.tool_type, 'status': trace.status,
                                       **{key: trace.config[key] for key in ('reason', 'error_message', 'blocked_by') if key in trace.config},
                                       'output_rows': {anchor: value.row_count for anchor, value in trace.outputs.items()}}
                        for trace in context.traces}
            execution = {'status': 'stopped' if failure else 'completed', 'failure': failure,
                         'nodes': [outcomes.get(node.node_id, {'node_id': node.node_id, 'tool_type': node.tool_type,
                                                             'status': 'not_run'}) for node in prepared.nodes],
                         'warnings': list(context.warnings),
                         'deferred_checks': [entry for entry in context.diagnostics if entry.get('kind') == 'audit_gap']}
    status = 'needs_review' if (any(item['active'] for item in issues) or compilation['status'] != 'compiled' or
                                execution.get('failure') or execution.get('deferred_checks') or
                                any(node['status'] in {'failed', 'blocked', 'not_run'} for node in execution.get('nodes', ()))) else 'completed'
    return {'command': 'audit', 'status': status, 'source': workflow.source_file,
            'inventory': issues, 'phase_two': compilation, 'execution': execution}
