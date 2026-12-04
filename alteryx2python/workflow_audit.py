"""Inventory migration gaps and optionally execute an isolated diagnostic run."""
from __future__ import annotations

import ast
import codecs
from copy import copy, deepcopy
from dataclasses import replace
from pathlib import Path, PureWindowsPath
import re
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

from alteryx2python.audit_contracts import contract_root, expression_contract_issue, node_contract_issues
from alteryx2python.diagnostics import attach_blocker_xml, compiler_blocker, inventory_finding
from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.expressions.parser import SUPPORTED_FUNCTIONS, parse_expression
from alteryx2python.expressions.lexer import KEYWORDS, tokenize
from alteryx2python.generator.macro_sources import ordered_macro_outputs, resolve_macro_path
from alteryx2python.input_bindings import portable_staging_bindings
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.app_config import (
    INTERFACE, SUPPORTED_ACTION_TYPES, VALUE_ACTION_TYPES, _action_destination, _apply_dynamic_action,
    _destination, _file_action_tool, _value, action_uses_file_exists, prepare_workflow, question_manifest,
)
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.scheduling import container_guards, detour_exclusions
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
        timing = {'before': 'BeforeRun', 'beforerun': 'BeforeRun', 'after': 'AfterRun', 'afterrun': 'AfterRun'}
        program = value('cmd_Program', 'Command', 'ProgramName')
        kind = value('EventType', 'Type', 'name') or 'RunCommand'
        if value('SendMail').strip().casefold() in {'true', '1'}:
            kind = 'Email'
        # Keep saved events even when the runtime cannot interpret their timing or settings.
        yield _command_pattern(
            program, value('cmd_CommandArguments', 'cmd_CommandLine', 'Arguments', 'CommandArguments'),
            value('InputFile'), value('OutputFile'), working_dir=value('cmd_WorkingDir', 'WorkingDir', 'WorkingDirectory'),
            source=f"Event:{timing.get(when.casefold(), when or 'Unspecified')}", event_id=str(index),
            event_type=kind, enabled=enabled and (value('Enabled') or 'True').strip().casefold() in {'true', '1'},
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
        # Notebook magics or incomplete code can still contain recognizable API calls.
        return [f'{owner}.{method}' for owner, method in
                re.findall(r'\b(Alteryx|Package)\s*\.\s*([A-Za-z_]\w*)\s*\(', script)]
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
        path = resolve_macro_path(reference, config.get('base_dir', Path(workflow.source_file).parent), embedded)
    except (OSError, RuntimeError, ValueError):
        path = None
    sink_only = False
    if path is not None:
        try:
            macro_xml = embedded.get(str(path))
            root = ET.fromstring(macro_xml) if macro_xml is not None else ET.parse(path).getroot()
        except (OSError, ET.ParseError, ValueError):
            pass
        else:
            sink_only = not any(
                settings.get('Plugin', '').split('.')[-1].casefold() == 'macrooutput'
                or settings.get('EngineDllEntryPoint', '').casefold() == 'alteryxmacrooutput'
                for child in root.iter('Node')
                for settings in (*child.findall('GuiSettings'), *child.findall('EngineSettings'),
                                 *child.findall('Properties/EngineSettings'))
            )
    return {'node_id': node.node_id, 'basename': basename, 'kind': kind,
            'resolved': path is not None, 'sink_only': sink_only}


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


def _io_findings(node, config, engine, contracts):
    from alteryx2python.generator.native_io import target_table_format
    from alteryx2python.tools.dbfileinput import _file_attribute
    from alteryx2python.tools.dbfileoutput import delimited_output_options, excel_output_mode, xlsx_output_options
    from alteryx2python.tools.dynamicinput import READ_LIST_ACTIONS, read_list_options
    from alteryx2python.tools.table_files import EXCEL_SUFFIXES

    tool = node.tool_type
    if tool == 'DynamicInput':
        template = config.get('input_configuration', {})
        valid = {'mode': 'ReadList', 'read_list_type': 'Path', 'read_list_field': '__field__',
                 'input_configuration': {'file': '__template__.csv'}}
        action = config.get('read_list_type')
        probes = (
            {'mode': config.get('mode'), 'read_list_type': action},
            {'read_list_type': action if action in READ_LIST_ACTIONS else 'Path',
             'input_configuration': {'file': template.get('file', '')}},
            {'input_configuration': {**valid['input_configuration'], 'file_attributes': template.get('file_attributes', {})}},
            {'read_list_field': config.get('read_list_field')},
            {'error_behaviour': config.get('error_behaviour')},
        )
        for probe in probes:
            try:
                read_list_options({**valid, **probe})
            except (NotImplementedError, ValueError) as error:
                yield {**compiler_blocker(error, 'config_extract', category='io_format_or_connector'),
                       'code': 'dynamic_input_configuration'}
        raw = node.config.get('raw', {}).get('InputConfiguration', {}).get('Configuration', {})
        nested = replace(node, tool_type='DbFileInput', config={'raw': raw, 'normalized': template})
        for issue in _io_findings(nested, template, engine, contracts):
            if issue['code'] != 'missing_file_configuration':
                yield issue
        if contracts:
            for issue in node_contract_issues(nested, engine, contracts):
                if issue['code'] in {'unsupported_format_option_value', 'unimplemented_format_option',
                                     'unsupported_engine_configuration', 'target_contract_boundary'}:
                    yield issue
        return
    if tool not in {'DbFileInput', 'DbFileOutput'}:
        return
    path = str(config.get('file') or '')
    if not path:
        yield {'code': 'missing_file_configuration', 'detail': f'{tool} config requires file'}
    elif path.casefold().startswith(('odbc:', 'oledb:', 'dcm:', 'oci:', 'aka:')):
        yield {'code': 'database_connection_binding'}
    filename, _, selector = path.partition('|||')
    suffix = PureWindowsPath(filename).suffix.lower()
    file_format = _file_attribute(config, 'FileFormat')
    family = target_table_format(file_format, suffix)
    if (not family and (file_format or suffix)) or (tool == 'DbFileOutput' and (
        family == 'xml' or family == 'excel' and suffix not in EXCEL_SUFFIXES
    )):
        yield _static_finding('unsupported_file_format', value=file_format or suffix,
                              detail=f'Unsupported {tool} FileFormat: {file_format or suffix}',
                              field='Configuration/File/@FileFormat')
    checks = []
    if tool == 'DbFileInput':
        checks = _input_option_checks(config, family, selector)
    elif family == 'csv':
        checks = [('CodePage', lambda: codecs.lookup(delimited_output_options(config)[3]))]
    elif family == 'excel':
        checks = [('OutputOption', lambda: excel_output_mode(config)),
                  ('Excel options', lambda: xlsx_output_options({**config, 'format_specific_options': {
                      key: val for key, val in (config.get('format_specific_options') or {}).items()
                      if key != 'OutputOption'
                  }}, selector))]
    for field, check in checks:
        try:
            check()
        except (LookupError, NotImplementedError, ValueError) as error:
            yield {**compiler_blocker(error, 'config_extract', category='io_format_or_connector'),
                   'code': 'unsupported_format_option_value', 'field': field,
                   'detail': f'{tool} {field}: {error}'}


def _python_tool_issues(workflow, node, config):
    from alteryx2python.generator.python_tool import lower_python_script, output_anchor, saved_python_script
    from alteryx2python.generator.source_linker import SourceLinker, UnsupportedLowering
    from alteryx2python.runtime.variables import workflow_variables

    try:
        constants = workflow_variables(workflow)
    except ValueError:
        constants = {}
    inputs = {edge.target_anchor: f'_input_{index}' for index, edge in enumerate(workflow.edges)
              if edge.target_node_id == node.node_id}
    script = ''
    try:
        script = saved_python_script(config)
        _, outputs = lower_python_script(script, inputs, constants, SourceLinker())
    except UnsupportedLowering as error:
        failure = compiler_blocker(error, 'lower', category='python_tool')
        yield {**failure, 'code': 'python_tool'}
        try:
            tree = ast.parse(script)
        except SyntaxError:
            return
        imports = [item for item in ast.walk(tree) if isinstance(item, ast.ImportFrom) and item.module == 'ayx']
        aliases = {'Alteryx', *(name.asname or name.name for item in imports for name in item.names if name.name == 'Alteryx')}
        outputs = set()
        seen = {failure['message']}
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and isinstance(call.func.value, ast.Name) and call.func.value.id in aliases):
                continue
            try:
                probe = '\n'.join(ast.unparse(item) for item in (*imports, call))
                lower_python_script(probe, inputs, constants, SourceLinker())
                if call.func.attr == 'write' and isinstance(call.args[1], ast.Constant):
                    outputs.add(output_anchor(call.args[1].value))
            except UnsupportedLowering as call_error:
                if str(call_error) not in seen:
                    seen.add(str(call_error))
                    yield {**compiler_blocker(call_error, 'lower', category='python_tool'), 'code': 'python_tool'}
    used = {edge.source_anchor for edge in workflow.edges if edge.source_node_id == node.node_id}
    for anchor in sorted(used.difference(outputs)):
        yield _static_finding('python_tool', detail=f'Python Tool does not write connected output anchor: {anchor}')


def _node_findings(workflow, node, config, engine, contracts, *, delivery_scan, app, delivery_profile):
    from alteryx2python.tools.datetime import datetime_tool_format
    from alteryx2python.tools.delivery import PROFILE, SMTP_PROFILE, XLSX_PROFILE, html_render_filename, xlsx_render_options

    tool = node.tool_type
    if delivery_scan:
        if tool in {'RunCommand', 'Email', 'PortfolioComposerRender'}:
            yield {'code': 'side_effect_delivery'}
        profiles = {'Email': {PROFILE, SMTP_PROFILE}, 'PortfolioComposerRender': {PROFILE, SMTP_PROFILE, XLSX_PROFILE}}
        if tool in profiles and delivery_profile not in profiles[tool]:
            yield _static_finding('delivery_profile_required', detail=f'{tool} requires a delivery profile')
        if tool == 'PortfolioComposerRender' and delivery_profile in profiles[tool]:
            validate = xlsx_render_options if delivery_profile == XLSX_PROFILE else html_render_filename
            try:
                validate(config)
            except (ValueError, NotImplementedError) as error:
                yield {**compiler_blocker(error, 'config_extract', category='delivery_policy'),
                       'code': 'unsupported_format_option_value'}
        if tool == 'Email' and config.get('unsupported_options'):
            yield {'code': 'unsupported_configuration_value', 'category': 'delivery_policy', 'stage': 'config_extract',
                   'detail': f"Email configuration needs a template: {config['unsupported_options']}"}
        if app and tool == 'DynamicInput':
            yield {'code': 'app_dynamic_input_preflight'}
        if tool == 'JupyterCode':
            yield from _python_tool_issues(workflow, node, config)
        yield from _io_findings(node, config, engine, contracts)
    if tool == 'DateTime':
        try:
            datetime_tool_format(config.get('format', ''))
        except ValueError as error:
            yield {**compiler_blocker(error, 'lower', category='expression_or_formula'),
                   'code': 'unsupported_datetime_format'}
    if tool == 'Filter' and (operator := config.get('unsupported_operator')):
        yield _static_finding('unsupported_filter_operator', detail=f'Unsupported Filter operator: {operator}')
    if contracts:
        for issue in node_contract_issues(node, engine, contracts):
            if not delivery_scan or issue['code'] != 'unsupported_file_format':
                yield _static_finding(**issue, impact='execution')


def _macro_output_findings(root, path):
    from alteryx2python.tools.macro_engine import normalize_batch_output_mode

    if not ordered_macro_outputs(root) and not any(
        'MacroOutput' in gui.get('Plugin', '') for gui in root.findall('.//Node/GuiSettings')
    ):
        yield _static_finding('macro_output_configuration', detail=f'Macro has no output: {path.name}')
    batch = root.find('./Properties/RuntimeProperties/BatchMacro')
    if batch is not None:
        mode = batch.findtext('OutputMode', 'AllSame')
        if normalize_batch_output_mode(mode) not in {'AllSame', 'AutoByName', 'AutoByPosition'}:
            yield _static_finding('macro_output_configuration', detail=f'Unsupported batch output mode: {mode}')


def _probe_dynamic_destination(root, action, path):
    # Exercise the native destination checks with a literal value on a copy of the target.
    # Saved expressions can refer to files or questions, so evaluate only this literal.
    probe_root = ET.Element('AlteryxDocument')
    tool = path.partition('/')[0]
    if tool.isdecimal() and (target := root.find(f".//Node[@ToolID='{tool}']")) is not None:
        probe_root.append(deepcopy(target))
    mapping = _value(action, 'Mapping')
    probe = ET.Element('Action', ToolId=_value(action, 'ToolId'), Destination=path, Mapping=mapping,
                       Mode=_value(action, 'Mode'), Expression='"Ascending"' if mapping == 'Update Sort Order' else '"True"')
    _apply_dynamic_action(probe_root, probe, {})


def _action_destination_findings(root, action, mode, location):
    path = _value(action, 'Destination')
    if mode in VALUE_ACTION_TYPES:
        path = _action_destination(root, action)
    elif mode in {'UpdateInput', 'UpdateOutput'}:
        path = f'{_file_action_tool(root, action, mode)}/File'
    elif mode == 'UpdateSelect':
        path = path or f"{_value(action, 'SelectTool')}/SelectFields"
    elif mode not in {'Dynamic', 'UpdateFieldList', 'EditExpression', 'UpdateMap'} and not path:
        return
    if mode == 'DeleteTool' and path.isdecimal() and root.find(f".//Node[@ToolID='{path}']") is not None:
        return
    try:
        if mode == 'Dynamic':
            _probe_dynamic_destination(root, action, path)
            return
        targets, attribute = _destination(root, path)
        if mode == 'UpdateSelect' and (attribute or len(targets) != 1 or targets[0].tag != 'SelectFields'):
            raise ValueError('UpdateSelect requires a SelectFields destination')
        if mode == 'UpdateFieldList' and (attribute or any(not target.tag.endswith('Fields') for target in targets)):
            raise ValueError('UpdateFieldList requires an explicit Fields destination')
    except (KeyError, SyntaxError, ValueError, NotImplementedError) as error:
        yield {**compiler_blocker(error, 'app_prepare', category='app_action_or_question'), **location,
               'code': 'unsupported_action_destination', 'destination': location['destination'] or path,
               'detail': f"Unsupported Action destination {location['destination'] or path!r}: {error}"}


def _app_findings(root, by_id, source, engine, contracts, *, delivery_scan):
    from alteryx2python.generator.parameters import _detour_condition

    actions = root.find('./Properties/RuntimeProperties/Actions')
    question_root = root.find('./Properties/RuntimeProperties/Questions')
    if question_root is None:
        question_root = root.find('Questions')
    indices = {element: (tag, index) for tag in ('Action', 'Condition', 'Question')
               for index, element in enumerate(root.iter(tag))}
    questions = []
    for element in question_root.iter() if question_root is not None and delivery_scan else ():
        if element.tag != 'Question' and not _value(element, 'Name'):
            continue
        probe = ET.Element('AlteryxDocument')
        isolated = copy(element)
        isolated[:] = [child for child in element if child.tag not in {'Question', 'Questions'}]
        ET.SubElement(probe, 'Questions').append(isolated)
        try:
            questions.extend((question, element) for question in question_manifest(probe))
        except Exception as error:
            yield {**compiler_blocker(error, 'app_prepare', category='app_action_or_question'), **source,
                   'code': 'unbound_question', 'xml_ref': indices.get(element)}

    by_question_id = {question.node_id: question.name for question, _ in questions if question.node_id}
    bindings = {}
    for connection in root.findall('./Connections/Connection'):
        origin, target = connection.find('Origin'), connection.find('Destination')
        if (origin is not None and target is not None and origin.get('Connection') == target.get('Connection') == 'Question'
                and (name := by_question_id.get(origin.get('ToolID')))):
            bindings.setdefault(target.get('ToolID'), set()).add(name)

    used_questions = set()
    deferred, detour_actions = set(), set()
    for owner in actions.iter() if actions is not None else ():
        if owner.tag not in {'Action', 'Condition'}:
            continue
        node_id = _value(owner, 'ToolId') or None
        node = by_id.get(node_id)
        location = {**source, 'node_id': node_id, 'tool_type': node.tool_type if node else owner.tag,
                    'destination': _value(owner, 'Destination') or None, 'impact': 'execution',
                    'xml_ref': indices[owner]}
        mode = _value(owner, 'Type')
        expression = _value(owner, 'Expression').strip().replace('{{INPUT}}', '[__action_input__]')
        try:
            if expression:
                for issue in _formula_issues(expression, engine, contracts):
                    yield {**location, **issue, 'field': 'RuntimeProperties/Actions/Expression'}
            used_questions.update(bindings.get(node_id, ()))
            used_questions.add(_value(owner, 'Variable'))
            used_questions.update(question.name for question, _ in questions if f'[{question.name}]' in expression)
            if delivery_scan and action_uses_file_exists(owner):
                deferred.update(owner.iter())
            if owner.tag == 'Condition':
                if delivery_scan and owner not in deferred:
                    routed = _detour_condition(root, owner, [question for question, _ in questions])
                    if routed:
                        detour_actions.update(routed)
                    else:
                        yield {**location, **_static_finding('unsupported_action_mode', mode='Condition',
                               detail='Conditional Actions require a structural parameter template')}
                continue
            if mode not in SUPPORTED_ACTION_TYPES or (delivery_scan and mode == 'UpdateRawXml'):
                yield {**location, **_static_finding('unsupported_action_mode', mode=mode,
                       detail=f'Unsupported Action mode: {mode or "unspecified"}')}
            if delivery_scan:
                if (owner not in deferred and owner not in detour_actions and questions
                        and (mode in {'Error', 'UpdateFieldList', 'EditExpression', 'UpdateMap', 'DeleteTool'}
                             or mode == 'Dynamic' and '{{INPUT}}' in _value(owner, 'Expression')
                             and _value(owner, 'Expression').strip() != '{{INPUT}}')):
                    yield {**location, 'code': 'unsupported_action_mode', 'mode': mode,
                           'detail': f'Action mode {mode} requires a structural parameter template'}
                yield from _action_destination_findings(root, owner, mode, location)
        except Exception as error:
            yield {**compiler_blocker(error, 'app_prepare', category='app_action_or_question'), **location,
                   'code': 'app_configuration_failed'}
    if questions:
        # A Question can bind directly inside a data configuration or workflow event.
        text = ET.tostring(root.find('Nodes'), encoding='unicode') if root.find('Nodes') is not None else ''
        events = root.find('./Properties/Events')
        if events is not None:
            text += ET.tostring(events, encoding='unicode')
        references = set(re.findall(r'%Question\.([^%]+)%|\[Question\.([^\]]+)\]', text))
        used_questions.update(first or second for first, second in references)
        for question, element in questions:
            if question.name not in used_questions and question.kind != 'ControlParam':
                yield {**source, 'node_id': question.node_id or None, 'tool_type': question.kind,
                       'xml_ref': indices.get(element), **_static_finding('unbound_question',
                       detail=f'Question has no recognized editable action: {question.name}')}


def _inventory(workflow, engine, contracts, call_path=(), parents=(), inactive=False, messages_exposed=False, *,
               delivery_scan=False, app=False, macro_chain=(), delivery_profile=None):
    by_id = {node.node_id: node for node in workflow.nodes}
    try:
        _, detour_skips = detour_exclusions(workflow.nodes, workflow.edges)
    except Exception as error:
        detour_skips = ()
        yield {**compiler_blocker(error, 'inventory', workflow=workflow), 'code': 'audit_failed', 'active': not inactive}
    for node in workflow.nodes:
        config = node.config.get('normalized', node.config)
        location = {'source': workflow.source_file, 'macro_call_path': list(call_path), 'macro_chain': list(macro_chain),
                    'node_id': node.node_id, 'tool_type': node.tool_type, 'active': not inactive}
        try:
            skipped = inactive or node.node_id in detour_skips or None in container_guards(node, by_id, workflow.edges)
            location['active'] = not skipped
            for issue in _node_findings(workflow, node, config, engine, contracts, delivery_scan=delivery_scan,
                                        app=app, delivery_profile=delivery_profile):
                yield {**issue, **location}
        except Exception as error:
            yield {**compiler_blocker(error, 'inventory', workflow=workflow), **location, 'code': 'audit_failed'}
        try:
            diagnostic_only = diagnostic_message_only(node, config, by_id, workflow.edges, exposed=messages_exposed)
            for field, expression in _expressions(node, config):
                if isinstance(expression, str) and expression.strip():
                    for issue in _formula_issues(expression, engine, contracts):
                        yield {**location, **issue, 'field': field,
                               'impact': 'diagnostic' if diagnostic_only else 'execution'}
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
                base = config.get('base_dir', Path(workflow.source_file).parent)
                path = resolve_macro_path(reference, base, embedded) if reference else None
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
                    if delivery_scan:
                        for issue in _macro_output_findings(ET.fromstring(child.source_xml), path):
                            yield {**call_site, **issue}
                    exposed = messages_exposed or feeds_control_log(node, by_id, workflow.edges)
                    findings = list(_inventory(child, engine, contracts, (*call_path, node.node_id), (*parents, path),
                                               not location['active'], exposed, delivery_scan=delivery_scan, app=app,
                                               macro_chain=chain, delivery_profile=delivery_profile))
                    if delivery_scan:
                        attach_blocker_xml(findings, xml, source=child.source_file)
                    yield from findings
            except Exception as error:
                yield {**compiler_blocker(error, 'macro_resolve', category='macro_lowering'),
                       **call_site, 'code': 'unreadable_macro'}
        elif metadata is None or metadata.execution_profile == 'unavailable':
            plugin = node.metadata.get('plugin_name') or node.tool_type
            subject = f'{node.tool_type} ({plugin})' if plugin != node.tool_type else node.tool_type
            yield {**location, **_static_finding('unsupported_tool', plugin_id=plugin, detail=f'Unsupported tool: {subject}')}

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
        yield from _app_findings(root, by_id, source, engine, contracts, delivery_scan=delivery_scan)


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
