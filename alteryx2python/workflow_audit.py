"""Inventory migration gaps and optionally execute an isolated diagnostic run."""
from __future__ import annotations

import ast
import codecs
from copy import deepcopy
from dataclasses import replace
from pathlib import Path, PureWindowsPath
import re
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

from alteryx2python.app_bindings import ActionWrite, analyze_app_interface, decode_macro_caller_values
from alteryx2python.audit_contracts import contract_root, expression_contract_issue, node_contract_issues
from alteryx2python.diagnostics import (
    attach_blocker_xml, compiler_blocker, inventory_finding, is_delivery_profile_requirement, redact_report_values,
)
from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.expressions.parser import SUPPORTED_FUNCTIONS, parse_expression
from alteryx2python.expressions.lexer import KEYWORDS, tokenize
from alteryx2python.generator.macro_sources import MacroResolutionError, resolve_macro_path
from alteryx2python.input_bindings import portable_staging_bindings
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.app_config import (
    INTERFACE, _value, bind_answers, prepare_workflow,
)
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.scheduling import SchedulingConflictError, container_guards, detour_exclusions
from alteryx2python.tools.registry import TOOL_REGISTRY


_EXPRESSION_FIELDS = {
    'Filter': ('expression',), 'MultiFieldFormula': ('expression',), 'MultiRowFormula': ('expression',),
    'GenerateRows': ('expression_init', 'expression_cond', 'expression_loop'),
    'DynamicRename': ('expression',), 'DynamicSelect': ('expression',), 'DynamicReplace': ('field_expression',),
    'Message': ('filter', 'message_expression'), 'Condition': ('expression',), 'Error': ('expression',),
}


def _static_finding(code, **evidence):
    line = sys._getframe(1).f_lineno
    return {'code': code, 'location': f'alteryx2python/workflow_audit.py:{line}', **evidence}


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


def audit_side_effect(tool_type, metadata):
    from alteryx2python.parity.runner import SIDE_EFFECT_TOOLS

    if tool_type == 'PortfolioComposerRender':
        # The report adapters rebase their destinations into the audit directory.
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


def _event_checks(source_xml, *, validate_delivery=False, delivery_profile=None):
    from alteryx2python.generator.config_extractor import event_email_config
    from alteryx2python.workflow_events import workflow_events

    events = ET.fromstring(source_xml).find('./Properties/Events') if source_xml else None
    if events is None:
        return
    probe = ET.Element('AlteryxDocument')
    isolated = ET.SubElement(ET.SubElement(probe, 'Properties'), 'Events')
    enabled = events.find('Enabled')
    for index, event in enumerate(events.findall('Event')):
        def saved(name, default=""):
            value = event.find(name)
            return value.get('value', value.text or default) if value is not None else event.get(name, default)

        timing = saved('When') or saved('EventWhen') or saved('RunWhen')
        kind = saved('EventType') or saved('Type') or saved('name', 'RunCommand')
        is_email = kind.casefold() in {'email', 'sendemail', 'sendmail'} or saved('SendMail').casefold() in {'true', '1'}
        active = ((enabled is None or enabled.get('value', enabled.text or 'True').casefold() in {'true', '1'})
                  and saved('Enabled', 'True').casefold() in {'true', '1'} and timing.casefold() != 'disabled')
        origin = {'source_kind': 'workflow_event', 'event_id': str(index), 'xml_ref': ('Event', index),
                  'enabled': active, 'when': timing, 'event_kind': 'email' if is_email else 'command'}
        if not active:
            if validate_delivery and is_email:
                yield {**origin, 'code': 'disabled_email_event', 'tool_type': 'Email', 'active': False}
            continue
        isolated[:] = [deepcopy(enabled), deepcopy(event)] if enabled is not None else [deepcopy(event)]
        try:
            parsed = workflow_events(ET.tostring(probe, encoding='unicode'))
        except (ValueError, NotImplementedError) as error:
            message = re.sub(r'(?i)(\bworkflow event )0\b', rf'\g<1>{index}', str(error))
            yield {**origin, 'code': 'unsupported_workflow_event', 'message': message}
        else:
            if parsed:
                event = parsed[0]
                event_kind = event.get('kind', 'command')
                origin.update(event_kind=event_kind, when=event['when'])
                yield {**origin, 'code': 'event_not_run'}
                if validate_delivery and event.get('kind') == 'email':
                    for finding in _delivery_findings('Email', event_email_config(event), delivery_profile):
                        yield {**finding, **origin, 'tool_type': 'Email'}


def audit_events(workflow, context):
    for gap in _event_checks(workflow.source_xml):
        context.record_diagnostic({'kind': 'audit_gap', **gap})


_FILE_COMMANDS = frozenset(
    'copy xcopy robocopy move ren rename del erase mkdir md rmdir rd type dir cp mv rm'.split()
)
_ARCHIVE_COMMANDS = {'7z', '7za', 'zip', 'unzip', 'tar', 'winzip'}
_POWERSHELL_COMMANDS = {'powershell', 'pwsh'}
_SCRIPT_HOSTS = {'python', 'py', 'cscript', 'wscript'}
_IO_PATTERN_OPTIONS = ('AppendMap', 'QuoteRecordBreak', 'IgnoreQuotes', 'IgnoreErrors', 'OutputFileName')
_EMAIL_PATTERN_OPTIONS = ('Cc', 'Bcc', 'FromIsField', 'ToIsField', 'SubjectIsField',
                          'BodyIsField', 'SMTPAuth', 'Attachments', 'Encryption')
_RENDER_PATTERN_OPTIONS = ('RenderFormat', 'TempFileType', 'BatchMode', 'ShowHeader', 'ShowFooter', 'PortraitMode')
OPERATIONAL_PATTERN_SECTIONS = {
    'run_commands': 'Run commands and workflow events',
    'app_actions': 'Analytic app actions',
    'io_formats': 'Input and output formats',
    'email_and_render': 'Email and render',
    'python_tool_apis': 'Python Tool APIs',
    'macros': 'Macros',
}


def _command_pattern(program, arguments, input_file='', output_file='', *, working_dir='', **origin):
    from alteryx2python.tools.delivery import command_delay_seconds

    effective = program.strip().strip('"')
    command = PureWindowsPath(effective).name.casefold()
    shell_arguments = arguments
    shell_call = False
    if command in {'cmd', 'cmd.exe', '%comspec%'}:
        match = re.match(r'^(?:/[dsq]\s+)*/[ck]\s+(.+)', arguments.strip(), re.I)
        if match:
            inner = match[1]
            first_word = re.match(r'^"([^\s"]+)\s', inner)
            if inner.startswith('""') or (
                first_word and first_word[1].casefold().removesuffix('.exe')
                in _FILE_COMMANDS | _ARCHIVE_COMMANDS | _POWERSHELL_COMMANDS | _SCRIPT_HOSTS | {'call'}
            ):
                inner = inner[1:].removesuffix('"')
            token = re.match(r'\s*(call\s+)?(?:"([^"]+)"|([^\s"&|]+))', inner, re.I)
            if token:
                shell_call = bool(token[1])
                effective = token[2] or token[3]
                shell_arguments = inner[token.end():]
    executable = PureWindowsPath(effective).name.casefold()
    stem = executable.removesuffix('.exe')
    powershell = stem in _POWERSHELL_COMMANDS
    if not output_file and command_delay_seconds(program, arguments) is not None:
        pattern_class = 'pure_delay'
    elif stem in _FILE_COMMANDS:
        pattern_class = 'file_ops'
    elif stem in _ARCHIVE_COMMANDS or (powershell and re.search(r'\b(?:Compress|Expand)-Archive\b', shell_arguments, re.I)):
        pattern_class = 'zip_archive'
    elif powershell or executable.endswith('.ps1'):
        pattern_class = 'powershell_script'
    elif executable.endswith(('.bat', '.cmd')) or (shell_call and '.' not in executable):
        pattern_class = 'bat_or_cmd_script'
    elif stem in _SCRIPT_HOSTS or executable.endswith(('.py', '.vbs', '.exe')):
        pattern_class = 'python_or_exe'
    else:
        pattern_class = 'other'
    return {
        **origin, 'program_name': program, 'arguments': arguments, 'input_file': input_file,
        'output_file': output_file, 'pattern_class': pattern_class, 'has_read_results': bool(output_file),
        **({'working_dir': working_dir} if working_dir else {}),
        'has_unc_path': any(re.search(r'\\\\[^\\/\s]+[\\/]|(?:^|[\s"])(?://)[^/\s]+/', value)
                            for value in (program, arguments, input_file, output_file, working_dir)),
    }


def _event_patterns(root):
    events = root.find('./Properties/Events')
    if events is None:
        return
    enabled = _value(events, 'Enabled', 'True').strip().casefold() in {'true', '1'}
    for index, event in enumerate(events.findall('Event')):
        def value(*names):
            return next((value for name in names if (value := _value(event, name))), '')

        when = value('When', 'EventWhen', 'RunWhen')
        timing = {'before': 'BeforeRun', 'beforerun': 'BeforeRun', 'after': 'AfterRun', 'afterrun': 'AfterRun',
                  'aftererror': 'AfterError', 'aftererrors': 'AfterError'}
        program = value('cmd_Program', 'Command', 'ProgramName')
        kind = value('EventType', 'Type', 'name') or 'RunCommand'
        if value('SendMail').strip().casefold() in {'true', '1'}:
            kind = 'Email'
        # Keep saved events even when the runtime cannot interpret their timing or settings.
        yield _command_pattern(
            program, value('cmd_CommandArguments', 'cmd_CommandLine', 'Arguments', 'CommandArguments'),
            value('InputFile'), value('OutputFile'), working_dir=value('cmd_WorkingDir', 'WorkingDir', 'WorkingDirectory'),
            source=f"Event:{timing.get(when.casefold(), when or 'Unspecified')}", event_id=str(index),
            event_type=kind, enabled=enabled and when.casefold() != 'disabled'
            and (value('Enabled') or 'True').strip().casefold() in {'true', '1'},
        )


def _python_api_patterns(config):
    from alteryx2python.generator.python_tool import saved_python_script
    from alteryx2python.generator.source_linker import UnsupportedLowering

    try:
        script = saved_python_script(config)
    except UnsupportedLowering:
        return []
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return []
    aliases = {'Alteryx': 'Alteryx', 'Package': 'Package'}
    for item in ast.walk(tree):
        if isinstance(item, ast.ImportFrom) and item.module == 'ayx':
            aliases.update({name.asname: name.name for name in item.names if name.asname and name.name in aliases})
    return [
        f'{aliases[call.func.value.id]}.{call.func.attr}'
        for call in ast.walk(tree)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name) and call.func.value.id in aliases
    ]


def _io_pattern(node, config, raw):
    from alteryx2python.parser.tool_parsers.common import attributes, text
    from alteryx2python.tools.dbfileinput import _file_attribute

    if node.tool_type == 'DynamicInput':
        config = config.get('input_configuration', {})
        raw = raw.get('InputConfiguration', {}).get('Configuration', {})
    options = config.get('format_specific_options') or {}

    def option(name):
        item = options.get(name, raw.get(name))
        return attributes(item).get('value', text(item))

    file_format = str(_file_attribute(config, 'FileFormat') or '').strip()
    selected = {}
    for name in _IO_PATTERN_OPTIONS:
        if name in options or name in raw:
            selected[name] = option(name) or options.get(name, raw.get(name))
        elif value := _file_attribute(config, name):
            selected[name] = value
    return {
        'node_id': node.node_id, 'tool_type': node.tool_type,
        'file_format': int(file_format) if re.fullmatch(r'[0-9]{1,12}', file_format) else file_format or None,
        'suffix': PureWindowsPath(str(config.get('file') or '').partition('|||')[0]).suffix.lower(),
        'encoding': option('Encoding') or _file_attribute(config, 'Encoding') or None,
        'code_page': option('CodePage') or _file_attribute(config, 'CodePage') or None,
        'options': selected,
    }


def _delivery_pattern(node, configuration):
    features = {}
    if configuration is not None:
        names = _EMAIL_PATTERN_OPTIONS if node.tool_type == 'Email' else _RENDER_PATTERN_OPTIONS
        for name in names:
            element = configuration.find(name)
            if element is None:
                continue
            value = _value(configuration, name).strip()
            if name in {'Cc', 'Bcc', 'Attachments'}:
                features[name] = bool(
                    (value and value.casefold() not in {'false', '0'}) or len(element)
                    or element.get('isField', '').casefold() in {'true', '1'}
                )
            elif value.casefold() in {'true', 'false', '1', '0'} and name not in {'RenderFormat', 'TempFileType'}:
                features[name] = value.casefold() in {'true', '1'}
            elif value:
                features[name] = value
        if node.tool_type == 'Email':
            for name in ('From', 'To', 'Cc', 'Bcc', 'Subject', 'Body'):
                element = configuration.find(name)
                if element is not None and any(
                    key.casefold() in {'field', 'isfield', 'fromfield'} and value.casefold() in {'true', '1'}
                    for key, value in element.attrib.items()
                ):
                    features[f'{name}IsField'] = True
    return {'node_id': node.node_id, 'tool_type': node.tool_type, 'features': features}


def _macro_pattern(workflow, node, reference):
    from alteryx2python.parser.tool_catalog import catalog_entry_for_plugin
    from alteryx2python.tools.crew_macros import crew_macro_type

    basename = PureWindowsPath(reference).name
    if crew_macro_type(reference) or basename.casefold().startswith('crew_'):
        kind = 'crew'
    elif (catalog_entry_for_plugin(reference) or catalog_entry_for_plugin(basename)
          or 'runtimedata/macros/' in reference.replace('\\', '/').casefold()):
        kind = 'alteryx_builtin'
    else:
        kind = 'custom'
    embedded = workflow.metadata.get('embedded_macros', {})
    config = node.config.get('normalized', node.config)
    try:
        path = resolve_macro_path(reference, config.get('base_dir', Path(workflow.source_file).parent), embedded,
                                  bindings=workflow.metadata.get('embedded_macro_bindings'))
    except MacroResolutionError as error:
        return {'node_id': node.node_id, 'basename': basename, 'kind': kind, 'resolved': False, 'sink_only': False,
                'resolution': error.code, 'candidates': list(map(str, error.candidates))}
    except (OSError, RuntimeError, ValueError):
        path = None
    return {'node_id': node.node_id, 'basename': basename, 'kind': kind,
            'resolved': path is not None, 'sink_only': False}


def collect_operational_patterns(workflow):
    """Read saved operational settings without lowering or executing them."""
    patterns = {section: [] for section in OPERATIONAL_PATTERN_SECTIONS}
    if not workflow.source_xml:
        return patterns
    root = ET.fromstring(workflow.source_xml)
    xml_nodes = {node.get('ToolID'): node for node in root.iter('Node')}
    by_id = {node.node_id: node for node in workflow.nodes}
    try:
        _, detour_skips = detour_exclusions(workflow.nodes, workflow.edges)
    except (ValueError, KeyError, NotImplementedError):
        detour_skips = ()

    patterns['run_commands'].extend(_event_patterns(root))
    if Path(workflow.source_file).suffix.casefold() == '.yxwz':
        for action in root.iter():
            if action.tag not in {'Action', 'Condition'}:
                continue
            destination = _value(action, 'Destination')
            normalized = re.sub(r'^\d+(?:/|$)', '', destination.strip())
            details = {name: value for name, tag in (
                ('input_tool', 'InputTool'), ('expression', 'Expression'), ('variable', 'Variable'),
            ) if (value := _value(action, tag))}
            patterns['app_actions'].append({
                'node_id': _value(action, 'ToolId') or None,
                'action_type': 'Condition' if action.tag == 'Condition' else _value(action, 'Type') or 'Action',
                'destination_pattern': normalized, 'destination': destination, **details,
            })

    for node in workflow.nodes:
        tool = node.tool_type
        config = node.config.get('normalized', node.config)
        raw = node.config.get('raw', {})
        element = xml_nodes.get(node.source_tool_id or node.node_id)
        if element is not None:
            for settings in element.findall('EngineSettings') + element.findall('Properties/EngineSettings'):
                if reference := settings.get('Macro'):
                    patterns['macros'].append(_macro_pattern(workflow, node, reference))
                    break
        if tool == 'RunCommand' and node.node_id not in detour_skips:
            try:
                active = None not in container_guards(node, by_id, workflow.edges)
            except ValueError:
                active = True
            if active:
                patterns['run_commands'].append(_command_pattern(
                    config.get('program_name', ''), config.get('arguments', ''), config.get('input_file', ''),
                    config.get('output_file', ''), working_dir=config.get('working_dir', ''),
                    source='RunCommand', node_id=node.node_id,
                ))
        elif tool in {'DbFileInput', 'DbFileOutput', 'DynamicInput'}:
            patterns['io_formats'].append(_io_pattern(node, config, raw))
        elif tool in {'Email', 'PortfolioComposerRender'}:
            configuration = element.find('Properties/Configuration') if element is not None else None
            patterns['email_and_render'].append(_delivery_pattern(node, configuration))
        elif tool == 'JupyterCode':
            methods = _python_api_patterns(config)
            patterns['python_tool_apis'].append({'node_id': node.node_id, 'methods': methods})
    return patterns


def _formula_issues(expression, engine, contracts):
    try:
        tokens = tokenize(expression)
    except (UnsupportedExpressionError, ValueError) as error:
        yield {'code': 'expression_needs_review', 'message': str(error)}
        return
    calls = {token.upper() for token, following in zip(tokens, tokens[1:])
             if token.replace("_", "a").isidentifier() and following == '('}
    missing = calls - KEYWORDS - SUPPORTED_FUNCTIONS
    try:
        issue = expression_contract_issue(tokens, calls, missing, engine, contracts) if contracts else None
    except (KeyError, OSError, ValueError) as error:
        issue = None
        yield {'code': 'contract_audit_unavailable', 'message': str(error)}
    if issue:
        yield _static_finding(**issue)
    if missing and (not issue or issue['code'] != 'unregistered_expression_functions'):
        yield _static_finding('unregistered_expression_functions', functions=sorted(missing))
    try:
        # Validate the remaining syntax even if an unknown call precedes the parse error.
        probe = expression if not missing else ' '.join(
            'Abs' if token.upper() in missing and following == '(' else token
            for token, following in zip(tokens, [*tokens[1:], ''])
        )
        parse_expression(probe)
    except (UnsupportedExpressionError, ValueError) as error:
        if not issue or issue['code'] != 'expression_contract_boundary':
            yield {'code': 'expression_needs_review', 'message': str(error)}


def _expressions(node, config):
    if node.tool_type == 'Formula':
        for index, field in enumerate(config.get('formula_fields', ())):
            if field.get('enabled', True):
                yield f'formula_fields[{index}].expression', field.get('expression')
    for field in _EXPRESSION_FIELDS.get(node.tool_type, ()):
        if field == 'filter' and (config.get('when') or '').lower() != 'filter':
            continue
        yield field, config.get(field)


def _input_option_checks(config, family, selector):
    from alteryx2python.generator.native_io import csv_field_length
    from alteryx2python.tools.dbfileinput import (
        _encoding, _import_line, _record_limit, excel_selection_options, input_file_options,
    )

    yield '@ImportLine', lambda: _import_line(config)
    yield '@RecordLimit', lambda: _record_limit(config)
    yield 'OutputFileName', lambda: input_file_options(config)
    if family == 'csv':
        yield 'FieldLen', lambda: csv_field_length(config)
        yield 'CodePage', lambda: codecs.lookup(_encoding(config) or 'utf-8')
    if family == 'excel':
        yield 'Excel selector', lambda: excel_selection_options(selector, {})


def _io_findings(workflow, node, config):
    from alteryx2python.file_capabilities import inspect_file_capability, split_table_reference
    from alteryx2python.tools.dbfileoutput import (
        _max_records, delimited_output_options, excel_output_selection, excel_skip_field_names,
        validate_excel_output_options, validate_excel_output_sheet,
    )
    from alteryx2python.tools.dynamicinput import READ_LIST_ACTIONS
    from alteryx2python.tools.table_files import validate_wildcard_pattern

    tool = node.tool_type
    if tool in {'BlobInput', 'BlobOutput'}:
        connected = any(edge.target_node_id == node.node_id and edge.target_anchor == 'Input'
                        for edge in workflow.edges)
        yield from _blob_findings(config, tool, connected)
        return
    if tool not in {'DbFileInput', 'DbFileOutput', 'DynamicInput'}:
        return
    dynamic = tool == 'DynamicInput'
    file_config = (config.get('input_configuration') or {}) if dynamic else config
    path = str(file_config.get('file') or '')
    if dynamic:
        yield from _dynamic_list_findings(config, READ_LIST_ACTIONS)
    if path.casefold().startswith(('odbc:', 'oledb:', 'dcm:', 'oci:', 'aka:')):
        yield {'code': 'database_connection_binding'}
        return
    spec, problems = inspect_file_capability(tool, config, parameterized=not path and not dynamic)
    if not path:
        if spec.supported and not dynamic:
            detail = ('Set the input path in config.toml before running' if spec.direction == 'input'
                      else 'Review the generated output filename in config.toml')
            yield _runtime_io_check('missing_file_configuration', detail, 'Configuration/File')
        else:
            yield {'code': 'missing_file_configuration', 'detail': f'{tool} config requires file'}
    for code, detail, field in problems:
        if path or code != 'unsupported_file_format':
            yield _io_finding(code, detail, 'Configuration/' + field)
    if (dynamic and config.get('mode') == 'ReadList' and config.get('read_list_type') in READ_LIST_ACTIONS - {'Path'}
            and spec.format_name == 'excel' and not spec.selector):
        yield _io_finding('dynamic_input_configuration',
                          'Dynamic Input workbook name actions require a saved worksheet selector', 'Configuration/File')
    if dynamic and config.get('read_list_type') == 'Path':
        yield _runtime_io_check('dynamic_input_row_reference',
                                'Check effective Dynamic Input paths and selectors from the input field at runtime',
                                'Configuration/ReadList_Field', field_name=config.get('read_list_field'))
    if spec.direction == 'input' and spec.format_name == 'excel':
        yield _runtime_io_check('excel_input_payload',
                                'Check effective Excel input readability and workbook bytes at runtime',
                                'Configuration/File')
    if spec.direction == 'input':
        yield from _audit_option_checks(tool, _input_option_checks(file_config, spec.format_name, spec.selector or ''))
        if tool == 'DbFileInput':
            filename = PureWindowsPath(split_table_reference(path, spec.format_id)[0])
            try:
                validate_wildcard_pattern(filename)
            except ValueError as error:
                yield _io_finding('invalid_wildcard_input', str(error), 'Configuration/File')
            else:
                if '*' in filename.name or '?' in filename.name:
                    yield _runtime_io_check('wildcard_input_matches',
                                            'Check matched input files at runtime', 'Configuration/File')
    else:
        checks = [('File/@MaxRecords', lambda: _max_records(config))]
        if spec.format_name == 'excel':
            if not config.get('multi_file') or config.get('multi_file_type', '').casefold() == 'suffix':
                checks.append(('File', lambda: validate_excel_output_sheet(excel_output_selection(spec.selector)[0])))
            else:
                yield _runtime_io_check('excel_output_row_reference',
                                        'Check all Excel destinations before publishing any workbook',
                                        'Configuration/MultiFileField', field_name=config.get('multi_file_field'))
            checks.extend([
                ('FormatSpecificOptions', lambda: validate_excel_output_options(config)),
                ('FormatSpecificOptions/SkipFieldNames', lambda: excel_skip_field_names(config)),
            ])
        elif spec.format_name == 'csv':
            checks.append(('FormatSpecificOptions/CodePage', lambda: codecs.lookup(delimited_output_options(config)[3])))
        yield from _audit_option_checks(tool, checks)


def _io_finding(code, detail, field):
    return _static_finding(code, detail=detail, field=field, category='io_format_or_connector', stage='config_extract')


def _dynamic_list_findings(config, supported_actions):
    mode, action = config.get('mode'), config.get('read_list_type')
    if mode != 'ReadList' or action not in supported_actions:
        yield _io_finding('dynamic_input_configuration',
                          f'Dynamic Input requires a supported ReadList action, got {mode!r} / {action!r}',
                          'Configuration/ReadList_Type')
    if mode == 'ReadList':
        if not config.get('read_list_field'):
            yield _io_finding('dynamic_input_configuration', 'Dynamic Input requires a ReadList_Field',
                              'Configuration/ReadList_Field')
        behaviour = (config.get('error_behaviour') or 'Error').strip().lower()
        if behaviour not in {'error', 'warning'}:
            yield _io_finding('dynamic_input_configuration', f'Unsupported Dynamic Input ErrorBehaviour: {behaviour!r}',
                              'Configuration/ErrorBehaviour')


def _runtime_io_check(code, detail, field, **evidence):
    return _static_finding(code, detail=detail, field=field, verification='runtime_required', **evidence)


def _blob_findings(config, tool, connected):
    from alteryx2python.tools.blobinput import blob_filename_options, blob_input_options

    input_side = tool == 'BlobInput'
    try:
        mode, field = blob_filename_options(config, implicit_field=input_side)
    except NotImplementedError as error:
        yield _io_finding('unsupported_blob_filename_mode', str(error), 'Configuration/ModifyMethod')
    else:
        row_path = (not input_side or connected) and mode != 'none' and bool(mode or field)
        if row_path and not field:
            yield _io_finding('missing_blob_filename_field', f'{tool} filename mode requires a configured field',
                              'Configuration/ModifyFilenameField')
        if row_path and field:
            yield _runtime_io_check('blob_row_path', f'Check {tool} paths derived from field {field!r}',
                                    'Configuration/ModifyFilenameField', path_mode=mode or 'fallback',
                                    path_field=field)
        if not config.get('file_name') and not (row_path and mode in {'', 'path'}):
            yield _io_finding('missing_blob_filename', f'{tool} requires a filename or a field replacing the entire path',
                              'Configuration/FileName')
    if input_side:
        # Inspect the chunk settings independently if the filename modifier is invalid.
        chunk_config = {**config, 'modify_method': 'none'}
        yield from _audit_option_checks(tool, [('Configuration/BlobChunkSize', lambda: blob_input_options(chunk_config))])
    elif not config.get('blob_field'):
        yield _io_finding('missing_blob_field', 'Blob Output requires a blob field', 'Configuration/BlobField')


def _audit_option_checks(tool, checks):
    for field, check in checks:
        try:
            check()
        except (LookupError, NotImplementedError, ValueError) as error:
            yield _io_finding('unsupported_format_option_value', f'{tool} {field}: {error}', field)


def _python_tool_issues(workflow, node, config):
    from alteryx2python.generator.python_tool import (
        inspect_python_output_ports, lower_python_script, matching_python_output_anchors, saved_python_script,
    )
    from alteryx2python.generator.source_linker import SourceLinker, UnsupportedLowering
    from alteryx2python.runtime.variables import workflow_variables

    try:
        script = saved_python_script(config)
        ports = inspect_python_output_ports(script)
    except UnsupportedLowering as error:
        yield {**compiler_blocker(error, 'lower', category='python_tool'), 'code': 'python_tool'}
        return
    for message in ports.diagnostics:
        yield _static_finding('python_tool', detail=message, reason_code='invalid_output_write')

    used = {edge.source_anchor for edge in workflow.edges if edge.source_node_id == node.node_id}
    definite = matching_python_output_anchors(ports.written_ports, used)
    conditional = matching_python_output_anchors(ports.conditional_written_ports, used - definite.keys())
    for anchor in sorted(conditional):
        yield _static_finding('python_output_conditional', detail=f'Python Tool conditionally writes connected output anchor: {anchor}')
    if not ports.diagnostics:
        for anchor in sorted(used - definite.keys() - conditional.keys()):
            yield _static_finding('python_tool', detail=f'Python Tool does not write connected output anchor: {anchor}',
                                  reason_code='missing_output_anchor', anchor=anchor)
    from alteryx2python.runtime.executor import _next_input_anchor_name

    inputs, input_edges = {}, {}
    for edge in workflow.edges:
        if edge.target_node_id == node.node_id:
            anchor = _next_input_anchor_name(inputs, edge.target_anchor)
            inputs[anchor] = f'_input_{len(inputs)}'
            input_edges[anchor] = edge
    try:
        constants = workflow_variables(workflow)
    except ValueError:
        constants = {}
    errors = []
    try:
        lower_python_script(script, inputs, constants, SourceLinker(), audit_errors=errors, input_edges=input_edges)
    except UnsupportedLowering as error:
        errors.append(error)
    for error in errors:
        yield {**compiler_blocker(error, 'lower', category='python_tool'), 'code': 'python_tool'}


def _delivery_findings(tool, config, profile):
    from alteryx2python.generator.config_extractor import validate_delivery_config
    from alteryx2python.tools.delivery import PROFILE, XLSX_PROFILE

    validation = validate_delivery_config(tool, config, profile)
    if tool == 'Email' and config.get('enabled', True) and profile in {None, XLSX_PROFILE}:
        yield _static_finding('email_draft_default', category='delivery_policy',
                              detail='Email defaults to local .eml drafts. No SMTP connection is required.')
    if validation['requires_profile']:
        candidates = [candidate for candidate in (PROFILE, XLSX_PROFILE)
                      if not validate_delivery_config(tool, config, candidate)['defects']]
        yield _static_finding('delivery_profile_required', detail=f'{tool} requires a delivery profile',
                              preflight_profiles=candidates)
    for defect in validation['defects']:
        category = 'io_format_or_connector' if defect['code'] in {
            'unsupported_render_format', 'unsupported_email_options', 'unsupported_email_dcm',
        } else 'delivery_configuration'
        yield _static_finding('delivery_configuration', category=category,
                              detail=defect['detail'], reason_code=defect['code'])


def _node_findings(workflow, node, config, engine, contracts, *, delivery_scan, app, delivery_profile):
    from alteryx2python.tools.datetime import datetime_tool_format

    tool = node.tool_type
    if tool in {'Email', 'PortfolioComposerRender'}:
        yield from _delivery_findings(tool, config, delivery_profile)
    if tool in {'PortfolioComposerTable', 'PortfolioComposerText', 'PortfolioComposerLayout', 'AlteryxReportChartGui'}:
        from alteryx2python.tools.report_fragments import report_operation

        try:
            report_operation(tool, config)
        except (ValueError, NotImplementedError) as exc:
            rich = tool == 'PortfolioComposerText' and config.get('rich_text_mode')
            reason = ('unsupported_rtf_structure' if isinstance(exc, NotImplementedError) else 'invalid_rtf') if rich else 'unsupported_report_fragment'
            yield _static_finding('delivery_configuration', detail=str(exc), reason_code=reason,
                                  field='Configuration/RichTextString' if rich else 'Configuration')
    if tool in {'LockInInput', 'LockInDynamicInput'}:
        from alteryx2python.tools.indb import sqlite_input_options

        try:
            _, _, mapped = sqlite_input_options(config)
        except (ValueError, NotImplementedError) as exc:
            yield _static_finding('indb_connection', detail=str(exc), field='Configuration/Connection',
                                  reason_code='unsupported_indb_provider' if isinstance(exc, NotImplementedError)
                                  else 'invalid_indb_configuration', category='io_format_or_connector',
                                  stage='config_extract')
        else:
            if mapped:
                yield _static_finding('indb_mapping_required', field='Configuration/Connection',
                                      detail='Execution requires an approved A2P_INDB_CONNECTIONS mapping',
                                      reason_code='indb_mapping_required')
    if tool == 'LockInStreamOut':
        from alteryx2python.tools.indb import stream_out_options

        try:
            stream_out_options(config)
        except (ValueError, NotImplementedError) as exc:
            yield _static_finding('indb_connection', detail=str(exc), field='Configuration',
                                  reason_code='invalid_indb_stream_out', category='io_format_or_connector')
    if tool == 'JupyterCode':
        yield from _python_tool_issues(workflow, node, config)
    if delivery_scan:
        if tool in {'RunCommand', 'Email', 'PortfolioComposerRender'}:
            yield {'code': 'side_effect_delivery'}
        if app and tool == 'DynamicInput':
            yield {'code': 'app_dynamic_input_preflight'}
        yield from _io_findings(workflow, node, config)
    if tool == 'DateTime':
        try:
            datetime_tool_format(config.get('format', ''))
        except ValueError as error:
            yield {**compiler_blocker(error, 'lower', category='expression_or_formula'),
                   'code': 'unsupported_datetime_format'}
    if tool == 'Filter' and str(config.get('mode') or '').strip() == 'Simple' and 'unsupported_operator' in config:
        operator = config['unsupported_operator'] or '(empty)'
        yield _static_finding('unsupported_filter_operator', detail=f'Unsupported Filter operator: {operator}',
                              field='Configuration/Simple/Operator', mode='Simple')
    if contracts and tool not in {'Email', 'PortfolioComposerRender', 'PortfolioComposerTable',
                                  'PortfolioComposerText', 'PortfolioComposerLayout', 'AlteryxReportChartGui'}:
        for issue in node_contract_issues(node, engine, contracts):
            if delivery_scan and tool in {'BlobInput', 'BlobOutput'} and (issue.get('field') or '').endswith('/ModifyMethod'):
                continue  # The execution normalizer accepts native aliases.
            if delivery_scan and tool in {'DbFileInput', 'DbFileOutput', 'DynamicInput'}:
                # Direction, format and options are checked by the compiler's providers.
                field = issue.get('field') or ''
                if field.endswith('/@FileFormat') or ('/FormatSpecificOptions/' in field
                                                       and not field.endswith(('/MipSensitivity', '/MipTenantId'))):
                    continue
            yield _static_finding(**issue, impact='execution')


def _macro_output_findings(child, path, has_effects, output_connected):
    from alteryx2python.tools.macro_engine import normalize_batch_output_mode

    if not any(node.tool_type == 'MacroOutput' for node in child.nodes):
        if has_effects and not output_connected:
            yield _static_finding('effect_only_macro', detail=f'Macro has effects without an output anchor: {path.name}',
                                  resolved_macro=str(path))
        else:
            yield _static_finding('macro_output_configuration', detail=f'Macro has no output: {path.name}')
    root = ET.fromstring(child.source_xml)
    batch = root.find('./Properties/RuntimeProperties/BatchMacro')
    if batch is not None:
        mode = batch.findtext('OutputMode', 'AllSame')
        if normalize_batch_output_mode(mode) not in {'AllSame', 'AutoByName', 'AutoByPosition'}:
            yield _static_finding('macro_output_configuration', detail=f'Unsupported batch output mode: {mode}')


def _app_findings(workflow, root, by_id, source, answers, *, delivery_scan):
    from alteryx2python.generator.action_bindings import lower_action_bindings

    try:
        analysis = analyze_app_interface(root)
    except Exception as error:
        yield {**compiler_blocker(error, 'app_prepare', workflow=workflow, category='app_action_or_question'),
               **source, 'code': 'app_configuration_failed'}
        return
    indices = {element: (tag, index) for tag in ('Action', 'Condition')
               for index, element in enumerate(root.iter(tag))}
    pending = list(reversed(analysis.actions))
    reported = set()
    while pending:
        write = pending.pop()
        if not isinstance(write, ActionWrite):
            pending.extend(reversed((*write.true_writes, *write.false_writes)))
        elif write.blocker:
            reported.add(write.blocker)
            code = 'unsupported_action_destination' if write.destination_error else 'unsupported_action_mode'
            if write.destination_error and write.mode:
                detail = f'{write.mode}: {write.blocker}'
            else:
                detail = write.blocker
            yield {**source, **_static_finding(code, detail=detail),
                   'node_id': write.action_id or None, 'tool_type': 'Action', 'mode': write.mode,
                   'destination': _value(write.source, 'Destination') or None, 'xml_ref': indices[write.source]}
    for message in analysis.blockers:
        if message not in reported:
            yield {**source, **_static_finding('app_configuration_failed', detail=message)}

    if delivery_scan:
        for question in analysis.questions:
            if question.name in analysis.unused_questions and question.kind != 'ControlParam':
                yield {**source, **_static_finding('unused_question', detail=f'Unused canvas question: {question.name}'),
                       'node_id': question.node_id or None, 'tool_type': question.kind}
        unbound = {q.node_id for q in analysis.questions if q.name in analysis.unsupported_questions}
        for consumer in analysis.data_question_connections:
            if consumer.source_id not in unbound:
                continue
            node = by_id.get(consumer.target_id)
            metadata = TOOL_REGISTRY._registry.get(node.tool_type) if node is not None else None
            if metadata is not None and metadata.execution_profile != 'unavailable':
                yield {**source, **_static_finding('unsupported_question_consumer',
                       detail=f'Unsupported Question consumer on tool #{node.node_id}: {node.tool_type}'),
                       'node_id': node.node_id, 'tool_type': node.tool_type}
    if analysis.blockers or not (analysis.actions or analysis.scoped_scalar_destinations):
        return
    try:
        _, actual = bind_answers(root, answers, native_value_targets=True, static=True, analysis=analysis)
        lower_action_bindings(root, analysis, workflow, actual, {q.name for q in analysis.questions})
    except Exception as error:
        yield {**compiler_blocker(error, 'app_prepare', workflow=workflow, category='app_action_or_question'),
               **source, 'code': 'app_configuration_failed'}


def _inventory(workflow, engine, contracts, call_path=(), parents=(), inactive=False, messages_exposed=False, *,
               delivery_scan=False, app=False, macro_chain=(), delivery_profile=None, answers=None, effects=None):
    from alteryx2python.generator.macro_effects import POTENTIAL_EFFECT_TOOLS, summarize_macro_effects

    by_id = {node.node_id: node for node in workflow.nodes}
    try:
        _, detour_skips = detour_exclusions(workflow.nodes, workflow.edges)
    except SchedulingConflictError as error:
        detour_skips = ()
        yield {**compiler_blocker(error, 'inventory', workflow=workflow), 'code': error.code,
               'active': not inactive, 'source': workflow.source_file}
    except Exception as error:
        detour_skips = ()
        yield {**compiler_blocker(error, 'inventory', workflow=workflow), 'code': 'audit_failed', 'active': not inactive}
    for node in workflow.nodes:
        config = node.config.get('normalized', node.config)
        location = {'source': workflow.source_file, 'source_kind': 'canvas_tool',
                    'macro_call_path': list(call_path), 'macro_chain': list(macro_chain),
                    'node_id': node.node_id, 'tool_type': node.tool_type, 'active': not inactive}
        if node.metadata.get('saved_metadata_placeholder'):
            yield {**location, **_static_finding('saved_metadata_placeholder',
                                                detail='Disconnected saved metadata placeholder',
                                                impact='observation')}
            continue
        try:
            skipped = inactive or node.node_id in detour_skips or None in container_guards(node, by_id, workflow.edges)
            location['active'] = not skipped
            if not skipped and effects is not None:
                if node.tool_type in POTENTIAL_EFFECT_TOOLS or (
                    node.tool_type == 'Message' and not diagnostic_message_only(
                        node, config, by_id, workflow.edges, exposed=messages_exposed,
                    )
                ):
                    effects.add(node.tool_type)
            for issue in _node_findings(workflow, node, config, engine, contracts, delivery_scan=delivery_scan,
                                        app=app, delivery_profile=delivery_profile):
                yield {**issue, **location}
        except Exception as error:
            yield {**compiler_blocker(error, 'inventory', workflow=workflow), **location, 'code': 'audit_failed'}
        try:
            diagnostic_only = diagnostic_message_only(node, config, by_id, workflow.edges, exposed=messages_exposed)
            for field, expression in _expressions(node, config):
                if isinstance(expression, str) and (expression.strip() or (
                        node.tool_type == 'Filter' and not config.get('unsupported_operator')
                        and config.get('mode') != 'Simple')):
                    for issue in _formula_issues(expression, engine, contracts):
                        yield {**location, **issue, 'field': field,
                               **({'expression': expression} if node.tool_type == 'Filter' else {}),
                               'impact': 'diagnostic' if diagnostic_only else 'execution',
                               **({'category': None} if diagnostic_only and delivery_scan else {})}
        except Exception as error:
            yield {**compiler_blocker(error, 'inventory', workflow=workflow), **location, 'code': 'audit_failed'}
        if node.tool_type in INTERFACE:
            continue
        metadata = TOOL_REGISTRY._registry.get(node.tool_type)
        if node.tool_type.startswith('Macro_'):
            reference = config.get('macro_path', '')
            chain = (*macro_chain, reference) if reference else macro_chain
            call_site = {**location, 'macro_chain': list(chain), 'reference': reference}
            try:
                embedded = workflow.metadata.get('embedded_macros', {})
                macro_bindings = workflow.metadata.get('embedded_macro_bindings', {})
                base = config.get('base_dir', Path(workflow.source_file).parent)
                path = resolve_macro_path(reference, base, embedded, bindings=macro_bindings) if reference else None
                if path is None:
                    yield {**call_site, **_static_finding('unresolved_macro')}
                elif path in parents:
                    yield {**call_site, **_static_finding('recursive_macro')}
                else:
                    parser = XmlWorkflowParser()
                    xml = embedded.get(str(path))
                    if xml is None:
                        xml = path.read_bytes()
                    try:
                        child = parser.parse_xml(xml, path)
                    except Exception as error:
                        child, parse_issues = recover_inventory_workflow(xml, path, error)
                        if child is None:
                            raise
                        attach_blocker_xml(parse_issues, xml)
                        for issue in parse_issues:
                            yield {**issue, 'source': child.source_file, 'macro_chain': list(chain),
                                   'macro_call_path': [*call_path, node.node_id], 'active': location['active']}
                    child.metadata['embedded_macros'] = embedded
                    child.metadata['embedded_macro_bindings'] = macro_bindings
                    from alteryx2python.generator.ir_optimizer import _extract_macro_caller_answers

                    try:
                        decoded = decode_macro_caller_values(_extract_macro_caller_answers(config), child)
                    except ValueError as error:
                        yield {**compiler_blocker(error, 'macro_resolve', category='macro_lowering'),
                               **call_site, 'code': 'macro_caller_configuration'}
                        child_answers = None
                    else:
                        child_answers = decoded.answers
                        if (decoded.macro_settings.get('BatchMacroGroupBy') and
                                (child_root := ET.fromstring(child.source_xml)).find(
                                    './Properties/RuntimeProperties/BatchMacro'
                                ) is not None):
                            from alteryx2python.tools.macro_engine import parse_batch_group_by
                            from alteryx2python.runtime.app_config import question_manifest

                            controls = [question.name for question in question_manifest(child_root)
                                        if question.kind == 'ControlParam']
                            incoming = [edge.target_anchor for edge in workflow.edges
                                        if edge.target_node_id == node.node_id]
                            control_anchor = config.get('control_anchor') or (
                                controls[0] if len(controls) == 1 and 'Control' not in incoming else 'Control'
                            )
                            input_names = [
                                child_root.findtext(f".//Node[@ToolID='{tool.node_id}']/Properties/Configuration/Name")
                                or 'Input'
                                for tool in child.nodes if tool.tool_type == 'MacroInput'
                            ]
                            try:
                                parse_batch_group_by(
                                    decoded.macro_settings['BatchMacroGroupBy'], input_names, incoming, control_anchor,
                                )
                            except ValueError as error:
                                yield {**call_site, **_static_finding(
                                    'unsupported_batch_group_by',
                                    detail=f'Batch macro {path.name} at node #{node.node_id} has unsupported '
                                           f'BatchMacroGroupBy bindings: {error}',
                                    field='Configuration/Value[@name="BatchMacroGroupBy"]',
                                    category='macro_lowering', stage='macro_resolve',
                                )}
                    exposed = messages_exposed or feeds_control_log(node, by_id, workflow.edges)
                    child_effects = set()
                    findings = list(_inventory(child, engine, contracts, (*call_path, node.node_id), (*parents, path),
                                               not location['active'], exposed, delivery_scan=delivery_scan, app=app,
                                               macro_chain=chain, delivery_profile=delivery_profile,
                                               answers=child_answers, effects=child_effects))
                    if effects is not None:
                        effects.update(child_effects)
                    if delivery_scan or child_effects:
                        connected = any(edge.source_node_id == node.node_id for edge in workflow.edges)
                        disabled_python = not child_effects and summarize_macro_effects(child).has_disabled_python
                        for issue in _macro_output_findings(child, path, bool(child_effects) or disabled_python, connected):
                            yield {**call_site, **issue}
                    if delivery_scan:
                        attach_blocker_xml(findings, xml, source=child.source_file)
                    yield from findings
            except MacroResolutionError as error:
                yield {**compiler_blocker(error, 'macro_resolve'), **call_site, 'code': error.code}
            except Exception as error:
                yield {**compiler_blocker(error, 'macro_resolve', category='macro_lowering'),
                       **call_site, 'code': 'unreadable_macro'}
        elif metadata is None or metadata.execution_profile == 'unavailable':
            plugin = node.metadata.get('plugin_name') or node.tool_type
            subject = f'{node.tool_type} ({plugin})' if plugin != node.tool_type else node.tool_type
            if node.tool_type in {'SharePointListOutput', 'SharePointListInput'}:
                yield {**location, **_static_finding(
                    'external_connector_required', plugin_id=plugin, category='io_format_or_connector',
                    stage='config_extract', detail=f'{node.tool_type} requires a configured SharePoint connector',
                )}
            else:
                yield {**location, **_static_finding('unsupported_tool', plugin_id=plugin, detail=f'Unsupported tool: {subject}')}

    if workflow.source_xml:
        root = ET.fromstring(workflow.source_xml)
        source = {'source': workflow.source_file, 'macro_call_path': list(call_path),
                  'macro_chain': list(macro_chain), 'active': not inactive}
        for gap in _event_checks(workflow.source_xml, validate_delivery=True, delivery_profile=delivery_profile):
            if delivery_scan or gap['code'] != 'event_not_run':
                if delivery_scan and macro_chain and gap['code'] == 'event_not_run':
                    gap = {**gap, 'code': 'macro_workflow_event'}
                yield {**source, **gap, 'active': not inactive and gap.get('active', True)}
        record_limit = root.find('./Properties/GlobalRecordLimit')
        if record_limit is not None and record_limit.get('value', '').strip() not in {'', '0'}:
            yield {**source,
                   'code': 'unsupported_runtime_setting', 'field': 'GlobalRecordLimit', 'impact': 'execution'}
        if not workflow.metadata.get('configuration_applied'):
            yield from _app_findings(workflow, root, by_id, source, answers, delivery_scan=delivery_scan)


def recover_inventory_workflow(xml, path, failure):
    """Recover an inventory after a tool configuration failed to normalize in the parser."""
    if xml is None:
        return None, []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None, []
    original = ET.tostring(root, encoding='unicode')
    parser = XmlWorkflowParser()
    issues = []
    while True:
        trace = failure.__traceback__
        while trace is not None and trace.tb_frame.f_code is not XmlWorkflowParser.parse_xml.__code__:
            trace = trace.tb_next
        if trace is None:
            return None, issues
        context = trace.tb_frame.f_locals
        node_id = context.get('node_id')
        if node_id is None:
            return None, issues
        candidate = next(((parent, child) for parent in root.iter() for child in parent.findall('Node')
                          if child.get('ToolID') == node_id), None)
        if candidate is None:
            return None, issues
        parent, failed_node = candidate
        issue = {'node_id': node_id, 'tool_type': context.get('tool_type')}
        issues.append({**compiler_blocker(failure, 'parse', issue=issue), 'code': 'invalid_workflow', 'active': True})
        parent.extend(failed_node.findall('./ChildNodes/Node'))
        parent.remove(failed_node)
        try:
            workflow = parser.parse_xml(ET.tostring(root, encoding='unicode'), path)
        except Exception as error:
            failure = error
        else:
            workflow.source_xml = original
            return workflow, issues


def collect_workflow_inventory(workflow, *, answers=None, delivery_scan=False, delivery_profile=None, prepare=True):
    """Inspect original and prepared configurations without executing the workflow."""
    from alteryx2python.runtime.executor import workflow_uses_amp

    engine = 'amp' if workflow_uses_amp(workflow.source_xml) else 'classic'
    scan_options = {'delivery_scan': delivery_scan, 'app': Path(workflow.source_file).suffix.lower() == '.yxwz',
                    'delivery_profile': delivery_profile, 'answers': answers}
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
        prepared = prepare_workflow(workflow, answers, native_value_targets=True, static=True)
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
                               if item['code'] not in {'contract_audit_unavailable', 'audit_failed', 'unused_question',
                                                       'unsupported_question_consumer', 'app_configuration_failed',
                                                       'unsupported_action_mode', 'unsupported_action_destination'}
                               else item)
                              for item in original if item not in issues)
    return [inventory_finding(item) for item in issues], prepared


def _compile_with_delivery_preflight(generate, profile, issues):
    from alteryx2python.tools.delivery import PROFILE, XLSX_PROFILE

    try:
        return generate(profile), profile
    except Exception as error:
        if not is_delivery_profile_requirement(str(error)):
            raise
        required = [set(item['preflight_profiles']) for item in issues
                    if item['active'] and item['code'] == 'delivery_profile_required']
        common = set.intersection(*required) if required else {PROFILE}
        probe = XLSX_PROFILE if XLSX_PROFILE in common and PROFILE not in common else PROFILE
        if probe == profile:
            raise
    # This is a compiler-only probe, not an operator's choice or permission to deliver.
    return generate(probe), probe


def _canonical_python_compile_workflow(workflow):
    """Give pre-canonical compiler callers a graph with the same physical port IDs."""
    from alteryx2python.generator.python_tool import canonical_python_output_anchor, canonical_python_output_port

    python_ids = {node.node_id for node in workflow.nodes if node.tool_type == 'JupyterCode'}
    aliases = {}
    for edge in workflow.edges:
        if edge.source_node_id in python_ids and (port := canonical_python_output_port(edge.source_anchor)) is not None:
            anchor = canonical_python_output_anchor(port)
            if anchor != edge.source_anchor:
                aliases[edge.source_node_id, edge.source_anchor] = anchor
    if not aliases:
        return workflow
    xml = workflow.source_xml
    if xml:
        root = ET.fromstring(xml)
        for origin in root.findall('./Connections/Connection/Origin'):
            if anchor := aliases.get((origin.get('ToolID'), origin.get('Connection'))):
                origin.set('Connection', anchor)
        xml = ET.tostring(root, encoding='unicode')
    # Do not change the saved edge spelling in reports or runtime execution.
    edges = [replace(edge, source_anchor=aliases[edge.source_node_id, edge.source_anchor])
             if (edge.source_node_id, edge.source_anchor) in aliases else edge for edge in workflow.edges]
    return replace(workflow, source_xml=xml, edges=edges)


def _file_path_evidence(workflow, prepared, input_bindings, staged):
    from alteryx2python.file_capabilities import split_table_reference
    from alteryx2python.tools.blobinput import blob_filename_options

    def paths(graph):
        connected = {edge.target_node_id for edge in graph.edges if edge.target_anchor == 'Input'}
        for node in graph.nodes:
            tool = node.tool_type
            if tool not in {'DbFileInput', 'DbFileOutput', 'DynamicInput', 'BlobInput', 'BlobOutput'}:
                continue
            config = node.config.get('normalized', node.config)
            if tool in {'BlobInput', 'BlobOutput'}:
                try:
                    mode, field = blob_filename_options(config, implicit_field=tool == 'BlobInput')
                except NotImplementedError:
                    mode, field = None, None
                if node.node_id not in connected:
                    mode, field = 'none', ''
                yield node.node_id, (tool, config.get('file_name'), mode, field)
                continue
            if tool == 'DynamicInput':
                mode = config.get('read_list_type')
                field = config.get('read_list_field')
                template = (config.get('input_configuration') or {}).get('file')
                yield node.node_id, (tool, template, mode, field)
            elif tool == 'DbFileOutput' and config.get('multi_file'):
                yield node.node_id, (tool, config.get('file'), config.get('multi_file_type'), config.get('multi_file_field'))
            else:
                yield node.node_id, (tool, config.get('file'), None, None)

    effective = dict(paths(prepared)) if prepared else {}
    evidence = []
    original_configs = {node.node_id: node.config.get('normalized', node.config) for node in workflow.nodes}
    for node_id, (tool_type, saved, _, _) in paths(workflow):
        _, path, mode, field = effective.get(node_id, (None, None, None, None))
        extra = {}
        original = original_configs[node_id]
        if tool_type == 'DynamicInput':
            original = original.get('input_configuration') or {}
        replaced_xls = '_saved_biff97_file' in original
        if replaced_xls:
            saved = original['_saved_biff97_file']
        if node_id in input_bindings:
            binding = str(input_bindings[node_id])
            file_format = (original.get('file_attributes') or {}).get('FileFormat')
            _, separator, selector = split_table_reference(path, file_format)
            path = binding if split_table_reference(binding, file_format)[1] else binding + separator + selector
            origin = 'staged_preflight' if node_id in staged else 'input_binding'
        elif node_id not in effective:
            origin = 'unavailable'
        elif tool_type in {'DynamicInput', 'DbFileOutput'} and field and str(mode).casefold() == 'path':
            extra.update(path_mode='path', path_field=field, path_template=path)
            path, origin = None, 'row_field'
        elif replaced_xls:
            origin = 'biff97_xlsx_replacement'
        elif tool_type in {'BlobInput', 'BlobOutput'} and field and mode != 'none':
            extra.update(path_mode=mode or 'fallback', path_field=field)
            if mode not in {'path', ''}:
                extra['path_template'] = path
            elif not mode:
                extra['fallback_path'] = path
            path, origin = None, 'row_field'
        else:
            origin = 'prepared' if path != saved else 'saved'
        evidence.append({'node_id': node_id, 'tool_type': tool_type, 'saved_path': saved,
                         'effective_path': path, 'effective_origin': origin, **extra})
    return evidence


def _macro_compile_deferral(error, issues):
    """Separate known compiler integration gaps from invalid saved macro configurations."""
    effect_paths = {item['resolved_macro'] for item in issues if item['code'] == 'effect_only_macro'}
    message = str(error)
    unknown_answers = 'Unknown question answers: '
    if not (message.startswith('Macro has no output: ') or message.startswith(unknown_answers)):
        return None
    trace = error.__traceback__
    while trace is not None:
        frame = trace.tb_frame
        if frame.f_code.co_name == '_classify_and_process_macros':
            context = frame.f_locals
            path = context.get('path')
            if path is not None and str(path) in effect_paths and message == f'Macro has no output: {path.name}':
                return f'Package compilation has not verified effect-only macro: {path.name}'
            if (path is not None and message.startswith(unknown_answers)
                    and context.get('caller_answers') and context.get('root') is not None):
                try:
                    decoded = decode_macro_caller_values(context['caller_answers'], context['root'])
                    reported = ast.literal_eval(message.removeprefix(unknown_answers))
                except (ValueError, SyntaxError):
                    return None
                if (decoded.input_field_maps and isinstance(reported, list) and reported
                        and all(isinstance(key, str) and key.startswith('Input.') and key not in decoded.answers
                                for key in reported)):
                    return f'Package compilation has not verified Macro Input field maps: {path.name}'
        trace = trace.tb_next
    return None


def audit_branches(prepared, *, run, answers=None, runtime=None, delivery_profile=None, probe_schemas=None,
                   order_trace=None):
    """Run independent branches in isolation and check inferred schemas separately."""
    from alteryx2python.branch_diagnostics import analyze
    from alteryx2python.runtime.executor import run_workflow_graph

    execution = {'status': 'not_requested'}
    context = None
    trace_result = None
    if run and prepared is None:
        execution = {'status': 'blocked_by_app_configuration'}
    elif run:
        with TemporaryDirectory(prefix='alteryx-audit-') as directory:
            context = WorkflowContext({**(runtime or {}), 'answers': answers, '_workflow_audit': True, 'execute_commands': False,
                                       'capture_output_dir': directory,
                                       'output_dir': directory, 'delivery_profile': delivery_profile})
            failure = None
            try:
                result = run_workflow_graph(prepared, context)
            except Exception as error:
                failure = {'type': type(error).__name__, 'message': str(error)}
            else:
                if order_trace:
                    try:
                        trace_result = order_trace(result.node_results)
                    except Exception as error:
                        trace_result = {"unavailable": type(error).__name__}
                del result
            outcomes = {trace.node_id: {'node_id': trace.node_id, 'tool_type': trace.tool_type, 'status': trace.status,
                                       **{key: trace.config[key] for key in ('reason', 'error_message', 'blocked_by') if key in trace.config},
                                       'output_rows': {anchor: value.row_count for anchor, value in trace.outputs.items()}}
                        for trace in context.traces}
            execution = {'status': 'stopped' if failure else 'completed', 'failure': failure,
                         'nodes': [outcomes.get(node.node_id, {'node_id': node.node_id, 'tool_type': node.tool_type,
                                                             'status': 'not_run'}) for node in prepared.nodes],
                         'warnings': list(context.warnings),
                         'deferred_checks': [entry for entry in context.diagnostics if entry.get('kind') == 'audit_gap']}
    try:
        diagnostics = analyze(prepared, context, probe_schemas) if prepared is not None else {
            "failure": {"type": "App configuration", "message": "Unable to prepare the active graph"}}
    except Exception as error:
        diagnostics = {"failure": {"type": type(error).__name__, "message": str(error)}}
    diagnostics["mode"] = "audit" if run else "static"
    if order_trace:
        diagnostics["order_trace"] = trace_result or {"unavailable": "audit_incomplete"}
    if execution.get("failure"):
        diagnostics["execution_failure"] = execution["failure"]
    return redact_report_values({"execution": execution, "diagnostics": diagnostics})


def audit_workflow(workflow, *, run=False, answers=None, runtime=None, parameter_mode='dynamic', delivery_profile=None,
                   log_event_ids=(), staged_input_preflight=False, delivery_scan=False, diagnose=False):
    from alteryx2python.generator.package_compiler import ModularPackageGenerator

    issues, prepared = collect_workflow_inventory(
        workflow, answers=answers, delivery_scan=delivery_scan, delivery_profile=delivery_profile,
    )
    target_format = 'package' if parameter_mode == 'dynamic' or delivery_scan else 'single-file'
    compilation = {'status': 'compiled'}
    simulated_inputs = {}
    explicit_inputs = (runtime or {}).get('input_bindings') or {}
    input_bindings = explicit_inputs
    stage = 'config_extract'
    try:
        if staged_input_preflight and prepared is not None:
            simulated_inputs = portable_staging_bindings(prepared)
        input_bindings = {**simulated_inputs, **explicit_inputs}
        stage = 'lower'
        compile_workflow = _canonical_python_compile_workflow(workflow)
        if target_format == 'single-file':
            from alteryx2python.generator.readable import ReadablePythonGenerator

            ReadablePythonGenerator().generate(compile_workflow, answers=answers, parameter_mode=parameter_mode,
                                               delivery_profile=delivery_profile, log_event_ids=log_event_ids,
                                               input_bindings=input_bindings, collect_expression_issues=True)
        else:
            def generate(profile):
                return ModularPackageGenerator().generate(
                    compile_workflow, answers=answers, parameter_mode=parameter_mode, delivery_profile=profile,
                    log_event_ids=log_event_ids, input_bindings=input_bindings,
                )

            if delivery_scan:
                package, probe_profile = _compile_with_delivery_preflight(generate, delivery_profile, issues)
                compilation['file_outputs'] = len(package.config_spec.outputs)
                from .excel_diagnostics import configuration_warnings
                if warnings := configuration_warnings(prepared or workflow, package.config_spec):
                    compilation['excel_warnings'] = warnings
                if probe_profile != delivery_profile:
                    compilation['preflight_delivery_profile'] = probe_profile
            else:
                generate(delivery_profile)
    except Exception as error:
        deferred = _macro_compile_deferral(error, issues)
        blockers = [] if deferred else [
            {**issue, **compiler_blocker(error, stage, workflow=prepared or workflow, issue=issue)}
            for issue in getattr(error, 'issues', None) or getattr(error, 'macro_call_sites', None) or [{}]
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
        compilation.update(status='deferred' if deferred and not blockers else 'blocked', issues=blockers)
        if deferred:
            compilation['deferred_reason'] = deferred
    if simulated_inputs:
        compilation['staged_input_nodes'] = list(simulated_inputs)
    file_paths = _file_path_evidence(workflow, prepared, input_bindings, simulated_inputs.keys() - explicit_inputs.keys())

    branch_report = (audit_branches(prepared, run=run, answers=answers, runtime=runtime, delivery_profile=delivery_profile)
                     if run or diagnose else {"execution": {"status": "not_requested"}})
    execution = branch_report["execution"]
    status = 'needs_review' if (any(item['active'] for item in issues) or compilation['status'] != 'compiled' or
                                execution.get('failure') or execution.get('deferred_checks') or
                                any(node['status'] in {'failed', 'blocked', 'not_run'} for node in execution.get('nodes', ()))) else 'completed'
    return redact_report_values({'command': 'audit', 'status': status, 'source': workflow.source_file,
                                 'inventory': issues, 'phase_two': compilation, **branch_report,
                                 'file_paths': file_paths})
