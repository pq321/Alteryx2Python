"""Parse preserved workflow events; unknown enabled events fail explicitly."""
from __future__ import annotations

from pathlib import PureWindowsPath
from xml.etree import ElementTree as ET


def redact_email_passwords(workflow):
    """Keep imported SMTP credentials out of delivered source/IR sidecars."""
    from alteryx2python.parser.tool_parsers.email_parser import is_email_password_key

    if not workflow.source_xml:
        return
    root = ET.fromstring(workflow.source_xml)
    email_ids = {str(node.source_tool_id or node.node_id) for node in workflow.nodes if node.tool_type == "Email"}
    containers = [node.find("./Properties/Configuration") for node in root.findall(".//Nodes/Node")
                  if node.get("ToolID") in email_ids]
    containers.extend(root.findall("./Properties/Events/Event"))
    changed = False
    for container in containers:
        if container is None:
            continue
        for element in container.iter():
            for child in list(element):
                if is_email_password_key(child.tag):
                    element.remove(child)
                    changed = True
            for key in list(element.attrib):
                if is_email_password_key(key):
                    del element.attrib[key]
                    changed = True
    if changed:
        workflow.source_xml = ET.tostring(root, encoding="unicode")


def attachment_bindings(workflow, *, redirect_sinks=False):
    """Map configured sink paths to their relocated output filenames."""
    import os
    from pathlib import Path
    bindings = {}
    for node in workflow.nodes:
        config = node.config.get('normalized', node.config)
        if node.tool_type == 'DbFileOutput' and redirect_sinks:
            filename = str(config.get('file', '')).partition('|||')[0]
        elif node.tool_type == 'PortfolioComposerRender':
            filename = str(config.get('output_file') or 'report.html')
        else:
            continue
        if filename:
            for path in [Path(filename), Path(config.get('base_dir', '.')) / filename]:
                bindings[os.path.normcase(os.path.normpath(str(path)))] = Path(filename).name
    return bindings


def attachment_output(filename, bindings):
    import os
    return bindings.get(os.path.normcase(os.path.normpath(filename)))


def workflow_events(source_xml):
    if not source_xml:
        return []
    root = ET.fromstring(source_xml)
    events = root.find('./Properties/Events')
    if events is None:
        return []
    enabled = events.find('Enabled')
    if enabled is not None and enabled.get('value', enabled.text or 'True').lower() not in {'true', '1'}:
        return []
    result = []
    times = {'beforerun': 'before', 'before': 'before', 'afterrun': 'after', 'after': 'after',
             'afterrunwithout errors': 'success', 'afterrunwithouterrors': 'success',
             'afterrunwitherrors': 'failure', 'afterrunwitherrorsorwarnings': 'failure_or_warnings',
             'afterrunwithwarnings': 'warnings', 'success': 'success', 'failure': 'failure',
             'afterrunwithouterrorsorwarnings': 'clean_success', 'afternoerrors': 'success',
             'afternoerrorsnowarnings': 'clean_success',
             'aftererrors': 'failure', 'afterwarnings': 'warnings', 'aftererrorswarnings': 'failure_or_warnings'}
    times.update(aftererror='failure', afternoerror='success')
    for index, event in enumerate(events.findall('Event')):
        def value(*names, default=''):
            for name in names:
                child = event.find(name)
                if child is not None:
                    return child.get('value', child.text or default)
                if name in event.attrib:
                    return event.get(name)
            return default
        if value('Enabled', default='True').lower() not in {'true', '1'}:
            continue
        kind = value('EventType', 'Type', 'name', default='RunCommand')
        kind = kind.lower().replace(' ', '')
        mail = value('SendMail', default='False').lower() in {'true', '1'} or kind in {'sendemail', 'sendmail', 'email'}
        if kind not in {'runcommand', 'command', 'sendemail', 'sendmail', 'email'}:
            raise NotImplementedError(f'Enabled workflow event {index} has unsupported type: {kind}')
        raw_when = value('When', 'EventWhen', 'RunWhen')
        if raw_when.lower() == 'disabled':
            continue
        when = times.get(raw_when.lower().replace(' ', ''))
        if when is None:
            raise NotImplementedError(f'Unknown enabled workflow event timing: {raw_when}')
        if mail:
            security = value('email_Encryption')
            result.append({'id': str(index), 'when': when, 'kind': 'email',
                           'sender': value('email_From'), 'recipient': value('email_To'),
                           'subject': value('email_Subject'), 'body': value('email_Body'),
                           'attachments': [item.get('value', item.text or '') for item in event.findall('email_Attachments/attachment')],
                           'host': value('email_SMTPServer', 'email_SMTP'),
                           'port': value('email_Port'), 'security': security,
                           'authentication': value('email_Authentication', default='False').lower() in {'true', '1'},
                           'username': value('email_Username'), 'dcm': event.find('Connection') is not None})
            continue
        program = value('cmd_Program', 'Command', 'ProgramName')
        if not program:
            raise ValueError(f'Workflow event {index} has no command')
        result.append({'id': str(index), 'when': when, 'program': program,
                       'arguments': value('cmd_CommandArguments', 'cmd_CommandLine', 'Arguments', 'CommandArguments'),
                       'working_dir': value('cmd_WorkingDir', 'WorkingDir', 'WorkingDirectory'),
                       'timeout': int(value('cmd_Timeout', 'Timeout', default='30') or '30') or 30})
    return result


def bind_logging_events(events, ids, *, migrate_known_script=False):
    """Replace selected post-run commands without changing their timing."""
    selected = set(map(str, ids))
    eligible = {event["id"] for event in events if "program" in event and event["when"] != "before"}
    if selected - eligible:
        raise ValueError(
            "Logging event IDs must identify enabled After Run command events (including conditional timings): "
            + ", ".join(sorted(selected - eligible))
        )
    if migrate_known_script:
        selected.update(
            event["id"] for event in events if event["id"] in eligible
            and PureWindowsPath(event["program"]).name.casefold() == "alteryxlogtest.bat"
        )
    return [
        {"id": event["id"], "when": event["when"], "kind": "logging"}
        if event["id"] in selected else event
        for event in events
    ]


def run_events(events, phase, context, attachment_paths=None, *, log_run=None, workflow_name=None, error=None,
               recorded_errors=()):
    from pathlib import Path
    from alteryx2python.tools.delivery import flush_email_deliveries, run_checked_command
    runtime = context.runtime_config or {}
    # A macro inherits its caller's queue and cannot commit or discard it.
    if not runtime.get('macro_stack'):
        if phase == 'before':
            runtime['_native_email_queue'] = []
        elif (queue := runtime.pop('_native_email_queue', None)) is not None:
            if phase == 'success':
                flush_email_deliveries(queue)
            else:
                queue.clear()
    if runtime.get('skip_workflow_events'):
        return
    warned = bool(context.warnings)
    selected = {'before'} if phase == 'before' else (
        {'after', 'failure', 'failure_or_warnings'} if phase == 'failure' else
        {'after', 'success', 'warnings' if warned else 'clean_success',
         'failure_or_warnings' if warned else 'success'})
    for event in events:
        if event['when'] not in selected:
            continue
        base = Path(runtime.get('input_dir') or runtime.get('workflow_dir') or Path.cwd())
        if event.get("kind") == "logging":
            from alteryx2python.workflow_logging import emit_workflow_log

            record = emit_workflow_log(log_run, workflow_name, event["id"], base, len(context.warnings),
                                       max(len(context.errors), int(error is not None)), error)
            context.record_diagnostic({"kind": "workflow_log", "record": record})
            continue
        if event.get('kind') == 'email':
            from alteryx2python.tools.delivery import deliver_event_email, email_delivery_profile, PROFILE, SMTP_PROFILE
            profile = email_delivery_profile(runtime.get('delivery_profile'), event=True)
            if event['dcm'] and profile == SMTP_PROFILE:
                raise NotImplementedError('Email event DCM connection needs an explicit SMTP adapter')
            output_dir = Path(runtime.get('output_dir') or base / 'output')
            destination = output_dir / f"event-{event['id']}.eml" if profile == PROFILE else None
            attachments = []
            for item in event['attachments']:
                produced = attachment_output(item, attachment_paths or {})
                attachments.append(output_dir / produced if produced else base / item)
            deliver_event_email(event['sender'], event['recipient'], event['subject'], event['body'],
                attachments, destination,
                event['host'], event['port'], event['security'], event['authentication'], event['username'],
                workflow_name=workflow_name or "workflow", working_dir=runtime.get('event_working_dir') or base,
                warnings=context.warnings, error=error, recorded_errors=recorded_errors)
            context.record_diagnostic({'kind': 'workflow_event', 'event_id': event['id'],
                'when': event['when'], 'status': 'success', 'sent': profile == SMTP_PROFILE,
                'draft_file': str(destination) if destination else None})
            continue
        directory = Path(event['working_dir']) if event['working_dir'] else base
        if not directory.is_absolute():
            directory = base / directory
        directory = runtime.get('event_working_dir') or directory
        program = event['program']
        if not Path(program).is_absolute() and (base / program).is_file():
            program = str((base / program).resolve())
        run_checked_command(program, event['arguments'], directory, None, '', '',
                            runtime.get('allowed_commands', ()), event['timeout'])
        context.record_diagnostic({'kind': 'workflow_event', 'event_id': event['id'],
                                   'when': event['when'], 'status': 'success'})
