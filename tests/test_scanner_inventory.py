from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

import pytest

from alteryx2python import portfolio
from alteryx2python.cli import main
from alteryx2python.diagnostics import compiler_blocker, deduplicate_blockers
from alteryx2python.workflow_generator import WorkflowBuilder


def _builder():
    builder = WorkflowBuilder()
    source = builder.add_text_input(['Path'], [['input.csv']])
    builder.connect(source, builder.add_csv_output('CONFIDENTIAL_output.csv'))
    return builder, source


def _archive(path, entries):
    with ZipFile(path, 'w', compression=ZIP_DEFLATED) as archive:
        for name, body in entries.items():
            archive.writestr(name, body)


def _json(path):
    return json.loads(path.read_bytes())


def _command(builder, source, program, arguments='', options=''):
    node = builder._node('RunCommand', f'<ProgramName>{program}</ProgramName>'
                         f'<Arguments>{arguments}</Arguments>{options}', (0, 0))
    builder.connect(source, node)


def _add_event(xml, program, arguments):
    root = ET.fromstring(xml)
    events = root.find('Properties/Events')
    if events is None:
        events = ET.SubElement(root.find('Properties'), 'Events')
    enabled = events.find('Enabled')
    if enabled is None:
        enabled = ET.SubElement(events, 'Enabled')
    enabled.set('value', 'True')
    ET.SubElement(events, 'Event', When='AfterRun', cmd_Program=program, cmd_CommandArguments=arguments)
    return ET.tostring(root, encoding='unicode')


def _macro(builder, reference):
    node = builder.next_tool_id
    builder.next_tool_id += 1
    builder.nodes_xml.append(
        f'<Node ToolID="{node}"><GuiSettings Plugin=""/><Properties><Configuration/></Properties>'
        f'<EngineSettings Macro="{reference}"/></Node>'
    )


def test_inventory_covers_ready_compiled_and_blocked_rows_and_resumes(tmp_path, capsys, monkeypatch):
    ready, _ = _builder()
    compiled, source = _builder()
    _command(compiled, source, 'cmd.exe', '/c timeout /t 3 /nobreak')
    compiled_xml = _add_event(compiled.render(), 'timeout.exe', '/t 5')
    blocked, source = _builder()
    _command(blocked, source, 'cmd', r'/c "copy \\server\share\CONFIDENTIAL_from.csv target.csv"')
    _command(blocked, source, 'pwsh', '-File CONFIDENTIAL_script.ps1')
    _command(blocked, source, 'cmd.exe', '/c call "CONFIDENTIAL batch.cmd"')
    _command(blocked, source, 'powershell.exe', '-Command Compress-Archive input.csv output.zip')
    _command(blocked, source, 'python.exe', 'CONFIDENTIAL_script.py',
             '<InputConfiguration><Configuration><File>results.csv</File></Configuration></InputConfiguration>')
    blocked._node('DbFileInput', '<File FileFormat="21">legacy.xls|||Sheet1</File>'
                  '<FormatSpecificOptions><CodePage>1252</CodePage><IgnoreErrors value="True"/>'
                  '<AppendMap>ByName</AppendMap></FormatSpecificOptions>', (0, 0))
    blocked._node('DynamicInput', '<InputConfiguration><Configuration><File>template.yxdb</File>'
                  '</Configuration></InputConfiguration>', (0, 0))
    blocked._node('Email', '<Cc>private@example.test</Cc><Bcc/><From isField="True">from_field</From>'
                  '<ToIsField value="True"/><SMTPAuth value="True"/>'
                  '<Attachments><Attachment>CONFIDENTIAL_attachment.xlsx</Attachment></Attachments>', (0, 0))
    blocked._node('PortfolioComposerRender', '<RenderFormat>PDF</RenderFormat><BatchMode value="True"/>', (0, 0))
    blocked._node('JupyterCode', '<productionModeScript>from ayx import Alteryx as ay, Package\n'
                  'ay.read("#1")\nPackage.installPackages("CONFIDENTIAL_package")\n'
                  'ay.read("#2")\n</productionModeScript>', (0, 0))
    for reference in ('Support/SinkOnly.yxmc', 'Missing.yxmc', 'CReW_WaitASecond.yxmc', 'Cleanse.yxmc'):
        _macro(blocked, reference)
    app = blocked.render().replace('<Actions /><Questions />', """
        <Actions><Action ToolId="81"><Type>UpdateValue</Type>
          <Destination>34/Container/Disabled/@value</Destination></Action>
        <Action><Type>UpdateInput</Type><InputTool>5</InputTool></Action>
        <Condition><Expression>1</Expression><True><Action><Type>UpdateRawXml</Type>
          <Destination>22/FormatSpecificOptions/ImportLine</Destination></Action></True></Condition>
        <Action><Type>DynamicAction</Type><Destination>45/Directory</Destination></Action></Actions>""")
    app = _add_event(app, 'CONFIDENTIAL_notify.bat', '/report')
    archive, output = tmp_path / 'CONFIDENTIAL_estate.yxzp', tmp_path / 'reports'
    builtin = '<AlteryxDocument><Nodes><Node ToolID="1"><GuiSettings Plugin="MacroOutput.MacroOutput"/>'
    builtin += '</Node></Nodes></AlteryxDocument>'
    _archive(archive, {'Ready.yxmd': ready.render(), 'Compiled.yxmd': compiled_xml, 'Blocked.yxwz': app,
                       'Support/SinkOnly.yxmc': ready.render(), 'Cleanse.yxmc': builtin})
    args = ['scan-portfolio', str(archive), '--cache-dir', str(tmp_path / 'cache'), '--output-dir', str(output)]
    assert main(args) == 0
    rows = {row['workflow_name']: row for row in _json(output / 'local-details.json')['rows']}
    assert rows['Ready.yxmd']['wave'] == 1
    assert rows['Compiled.yxmd']['wave'] == 2  # Compiled workflows with saved side effects need delivery review.
    assert rows['Blocked.yxwz']['wave'] == 3
    compiled_commands = rows['Compiled.yxmd']['patterns']['run_commands']
    assert {(item['source'], item['pattern_class']) for item in compiled_commands} == {
        ('RunCommand', 'pure_delay'), ('Event:AfterRun', 'pure_delay'),
    }
    patterns = rows['Blocked.yxwz']['patterns']
    commands = {item['pattern_class']: item for item in patterns['run_commands'] if item['source'] == 'RunCommand'}
    assert commands.keys() == {'file_ops', 'powershell_script', 'bat_or_cmd_script', 'zip_archive', 'python_or_exe'}
    assert commands['file_ops']['has_unc_path']
    assert commands['python_or_exe']['has_read_results']
    assert any(item['source'] == 'Event:AfterRun' and item['program_name'] == 'CONFIDENTIAL_notify.bat'
               for item in patterns['run_commands'])
    assert {(item['action_type'], item['destination_pattern']) for item in patterns['app_actions']} == {
        ('UpdateValue', 'Container/Disabled/@value'), ('UpdateInput', ''), ('Condition', ''),
        ('UpdateRawXml', 'FormatSpecificOptions/ImportLine'), ('DynamicAction', 'Directory'),
    }
    legacy = next(item for item in patterns['io_formats'] if item['tool_type'] == 'DbFileInput')
    assert (legacy['file_format'], legacy['suffix'], legacy['code_page']) == (21, '.xls', '1252')
    assert legacy['options'] == {'AppendMap': 'ByName', 'IgnoreErrors': 'True'}
    assert any(item['tool_type'] == 'DynamicInput' and item['suffix'] == '.yxdb' for item in patterns['io_formats'])
    delivery = {item['tool_type']: item['features'] for item in patterns['email_and_render']}
    assert delivery['Email'] == {'Cc': True, 'Bcc': False, 'FromIsField': True, 'ToIsField': True,
                                 'SMTPAuth': True, 'Attachments': True}
    assert delivery['PortfolioComposerRender'] == {'RenderFormat': 'PDF', 'BatchMode': True}
    macros = {item['basename']: (item['kind'], item['resolved'], item['sink_only']) for item in patterns['macros']}
    assert macros == {'SinkOnly.yxmc': ('custom', True, True), 'Missing.yxmc': ('custom', False, False),
                      'CReW_WaitASecond.yxmc': ('crew', False, False), 'Cleanse.yxmc': ('alteryx_builtin', True, False)}
    inventory = _json(output / 'pattern-inventory.json')
    assert inventory['workflow_count'] == 3
    assert inventory['io_formats'][0]['workflow_count'] == 3
    assert [(item['pattern']['method'], item['workflow_count'], item['occurrences'])
            for item in inventory['python_tool_apis']] == [('Alteryx.read', 1, 2), ('Package.installPackages', 1, 1)]
    report = (output / 'pattern-inventory.md').read_text(encoding='utf-8')
    for value in (f'{archive.name} :: Blocked.yxwz', f'{archive.name} :: Compiled.yxmd',
                  'CONFIDENTIAL_from.csv', 'CONFIDENTIAL batch.cmd', '34/Container/Disabled/@value', 'AppendMap'):
        assert value in report

    def unexpected_scan(*args):
        pytest.fail('The archive already has a checkpoint')

    monkeypatch.setattr(portfolio, '_scan_cached', unexpected_scan)
    assert main([*args, '--resume']) == 0
    assert _json(output / 'pattern-inventory.json') == inventory
    assert (output / 'pattern-inventory.md').read_text(encoding='utf-8') == report
    checkpoint = json.loads((output / 'checkpoint.jsonl').read_text(encoding='utf-8'))
    assert next(row['patterns'] for row in checkpoint['rows'] if row['workflow_name'] == 'Blocked.yxwz') == patterns
    for shareable in (capsys.readouterr().out, (output / 'shareable-summary.json').read_text(encoding='utf-8')):
        for private in ('CONFIDENTIAL', 'Blocked.yxwz', 'Compiled.yxmd', 'timeout', 'script.ps1', 'SinkOnly.yxmc'):
            assert private not in shareable


def test_live_and_interrupted_inventory_and_wave_counts(tmp_path, monkeypatch):
    valid, invalid = tmp_path / 'valid.yxmd', tmp_path / 'bad.yxmd'
    output = tmp_path / 'reports'
    builder, _ = _builder()
    valid.write_text(builder.render(), encoding='utf-8')
    invalid.write_text('<Broken', encoding='utf-8')
    original = portfolio._write_live_summary
    snapshots = []

    def observe(directory, summary):
        original(directory, summary)
        snapshots.append(_json(directory / 'pattern-inventory.json'))

    monkeypatch.setattr(portfolio, '_write_live_summary', observe)
    _, summary = portfolio.scan_portfolio([valid, invalid], jobs=1, output_dir=output, refresh_every=1)
    assert summary['scan_errors'] == 1
    assert summary['workflow_count'] == sum(summary['waves'].values()) == 1
    assert summary['waves']['wave_3'] == 0
    assert snapshots[0]['workflow_count'] == 0
    completed_inventory = _json(output / 'pattern-inventory.json')
    assert snapshots[-2] == snapshots[-1] == completed_inventory

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(portfolio, '_scan', interrupt)
    pending = tmp_path / 'pending.yxmd'
    pending.write_text(builder.render(), encoding='utf-8')
    with pytest.raises(KeyboardInterrupt):
        portfolio.scan_portfolio([valid, invalid, pending], jobs=1, output_dir=output, resume=True)
    assert _json(output / 'progress.json')['status'] == 'interrupted'
    assert _json(output / 'pattern-inventory.json') == completed_inventory


def test_static_and_primary_blockers_merge_in_report(tmp_path):
    missing, _ = _builder()
    _macro(missing, 'PublishToTableauServer.yxmc')
    dynamic, source = _builder()
    node = dynamic._node('DynamicInput', '<InputConfiguration><Configuration><File>legacy.xls|||Sheet1</File>'
                         '</Configuration></InputConfiguration><Mode>ReadList</Mode><ReadList_Type>Path</ReadList_Type>'
                         '<ReadList_Field>Path</ReadList_Field>', (0, 0))
    dynamic.connect(source, node)
    dynamic.connect(node, dynamic.add_csv_output('dynamic.csv'))
    io, _ = _builder()
    node = io._node('DbFileInput', '<File FileFormat="21">legacy.xls</File>', (0, 0))
    io.connect(node, io.add_csv_output('io.csv'))
    archive = tmp_path / 'blocked.yxzp'
    _archive(archive, {'Macro.yxmd': missing.render(), 'Dynamic.yxmd': dynamic.render(), 'IO.yxmd': io.render()})
    rows, summary = portfolio.scan_portfolio([archive], jobs=1, output_dir=tmp_path / 'scan')
    assert all(row['wave'] == 3 for row in rows), [
        (row['workflow_name'], row['wave'], [blocker['message'] for blocker in row['blockers']]) for row in rows
    ]
    reasons = ['Dynamic Input template format is unsupported: .xls', 'Unsupported DbFileInput FileFormat: 21',
               'Unresolved macro: PublishToTableauServer.yxmc']
    markdown = (tmp_path / 'scan/blocker-summary.md').read_text(encoding='utf-8')
    for reason in reasons:
        report_row, = [item for item in summary['blocker_summary']['signatures'] if item['reason'] == reason]
        assert report_row['workflow_count'] == report_row['occurrences'] == report_row['primary_workflow_count'] == 1
        assert report_row['location'].startswith('alteryx2python/')
        assert report_row['representatives'][0]['xml_snippet']
        assert markdown.count(f'| {reason} |') == 1


def test_dedup_preserves_distinct_nodes_and_richest_evidence():
    reason = 'Dynamic Input template format is unsupported: .xls'
    first = {'category': 'io_format_or_connector', 'message': reason, 'node_id': '5',
             'location': 'alteryx2python/generator/native_io.py:123', 'primary': True,
             'xml_snippet': '<Node/>'}
    static = {'category': first['category'], 'message': f'DynamicInput #5: {reason}', 'node_id': '5',
              'location': 'alteryx2python/workflow_audit.py:23', 'xml_snippet': '<Node ToolID="5">config</Node>'}
    other = {**static, 'node_id': '6'}
    merged, separate = deduplicate_blockers([first, static, other])
    assert merged['primary'] and merged['location'] == first['location']
    assert merged['xml_snippet'] == static['xml_snippet']
    assert separate['node_id'] == '6'
    recommendation = {**first, 'message': 'Convert business migration inputs to XLSX before compiling'}
    assert len(deduplicate_blockers([recommendation, {**recommendation, 'primary': False}])) == 1


@pytest.mark.parametrize(('error', 'category'), [
    *((kind('broken compiler'), 'internal_compiler_error')
      for kind in (SyntaxError, ImportError, AttributeError, KeyError, NameError, TypeError)),
    *((ValueError(text), 'internal_compiler_error') for text in (
        'Unsupported global: cls', 'Non-literal global: names', 'Runtime dependency remains: x',
        'Late runtime import: x', 'malformed node or string', 'error in ast.literal_eval',
    )),
    (ValueError('Unsupported DateTime format: Private'), 'expression_or_formula'),
    (NotImplementedError('DateTimeNow output format is not supported: Private'), 'expression_or_formula'),
    (NotImplementedError('Unsupported Filter operator: Unknown'), 'expression_or_formula'),
    (NotImplementedError('Email configuration needs a template: Bcc'), 'delivery_policy'),
    (NotImplementedError('Unsupported PortfolioComposerRender option: PDF'), 'delivery_policy'),
    (NotImplementedError('Unsupported DbFileOutput option: Private'), 'io_format_or_connector'),
    (ValueError('Simple Filter requires a valid field name'), 'source_workflow_issue'),
])
def test_compiler_category(error, category):
    assert compiler_blocker(error, 'lower')['category'] == category


@pytest.mark.parametrize('command', ['scan-portfolio', 'batch-convert'])
def test_max_xml_mb_threads_through_standalone_and_cached_archive(tmp_path, command):
    builder, _ = _builder()
    xml = builder.render().replace('</AlteryxDocument>', f'<!--{"x" * 1024**2}--></AlteryxDocument>')
    archive, standalone = tmp_path / 'large.yxzp', tmp_path / 'standalone.yxmd'
    _archive(archive, {'Packed.yxmd': xml})
    standalone.write_text(xml, encoding='utf-8')
    cache = tmp_path / 'cache'
    common = [command, str(archive), str(standalone), '--cache-dir', str(cache), '--output-dir']
    assert main([*common, str(tmp_path / 'allowed'), '--max-xml-mb', '2']) == 0
    output = tmp_path / 'blocked'
    code = main([*common, str(output), '--max-xml-mb', '1'])
    assert portfolio.MAX_XML_BYTES == 128 * 1024**2
    if command == 'scan-portfolio':
        assert code == 1
        rows = _json(output / 'local-details.json')['rows']
    else:
        rows = _json(output / 'batch-report.json')['workflows']
    assert len(rows) == 2
    for row in rows:
        blocker = row['blockers'][0]
        assert blocker['category'] == 'archive_limit_or_asset'
        assert '1,048,576-byte (1 MiB)' in blocker['message']


def test_cache_publish_retries_and_reuses_concurrent_entry(tmp_path, monkeypatch):
    builder, _ = _builder()
    archive = tmp_path / 'input.yxzp'
    _archive(archive, {'Workflow.yxmd': builder.render()})
    cache_dir = tmp_path / 'cache'
    caches = [portfolio._ExtractionCache(cache_dir) for _ in range(2)]
    rename = Path.rename
    attempts, delays = [], []

    def retry_publish(path, target):
        if path.is_dir() and path.name.endswith('.tmp'):
            attempts.append(target)
            if len(attempts) <= 2:
                raise PermissionError('simulated Windows Access Denied')
        return rename(path, target)

    monkeypatch.setattr(Path, 'rename', retry_publish)
    monkeypatch.setattr(portfolio, 'sleep', delays.append)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(lambda cache: cache.get(archive), caches)
    assert first == second
    assert len(attempts) == 3 and len(set(attempts)) == 1
    assert delays == [0.15, 0.30]
    assert Path(first['workflows'][0]['local_path']).is_file()
    assert len(list((cache_dir / 'extracted').iterdir())) == 1


def test_resume_hashes_same_size_archive_and_repairs_changed_cached_member(tmp_path):
    builder, _ = _builder()
    original = builder.render()
    changed = original.replace('FileFormat="0"', 'FileFormat="9"')
    assert original != changed and len(original) == len(changed)
    archive = tmp_path / 'portfolio.yxzp'
    cache = tmp_path / 'cache'
    report = tmp_path / 'report'

    def save_archive(xml):
        with ZipFile(archive, 'w') as package:
            member = ZipInfo('base.yxmd', (2026, 1, 1, 0, 0, 0))
            package.writestr(member, xml, compress_type=ZIP_STORED)

    def compiled_status():
        row, = _json(report / 'local-details.json')['rows']
        return row['compilation']['status']

    save_archive(original)
    args = ['scan-portfolio', str(archive), '--cache-dir', str(cache), '--output-dir', str(report), '--workers', '1']
    assert main(args) == 0
    assert compiled_status() == 'compiled'

    saved = archive.stat()
    save_archive(changed)
    os.utime(archive, ns=(saved.st_atime_ns, saved.st_mtime_ns))
    assert (archive.stat().st_size, archive.stat().st_mtime_ns) == (saved.st_size, saved.st_mtime_ns)
    assert main([*args, '--resume']) == 0
    assert compiled_status() == 'blocked'
    assert _json(report / 'progress.json')['scanned_sources'] == 1

    entry, = _json(cache / 'cache-index.json')['sources'].values()
    cached = Path(entry['workflows'][0]['local_path'])
    cached_stamp = cached.stat()
    cached.write_bytes(original.encode('utf-8'))
    os.utime(cached, ns=(cached_stamp.st_atime_ns, cached_stamp.st_mtime_ns))
    assert (cached.stat().st_size, cached.stat().st_mtime_ns) == (cached_stamp.st_size, cached_stamp.st_mtime_ns)
    assert main([*args, '--resume']) == 0
    assert compiled_status() == 'blocked'
    entry, = _json(cache / 'cache-index.json')['sources'].values()
    assert Path(entry['workflows'][0]['local_path']).read_text(encoding='utf-8') == changed
    assert main([*args, '--resume']) == 0
    assert _json(report / 'progress.json')['reused_sources'] == 1


def test_resume_invalidates_a_unchanged_canvas_when_nested_macro_bytes_change(tmp_path):
    workflow, _ = _builder()
    _macro(workflow, 'macros/outer.yxmc')
    source = tmp_path / 'pipeline.yxmd'
    source.write_text(workflow.render(), encoding='utf-8')
    macros = tmp_path / 'macros'
    macros.mkdir()
    outer, _ = _builder()
    _macro(outer, 'inner.yxmc')
    (macros / 'outer.yxmc').write_text(outer.render(), encoding='utf-8')
    inner, _ = _builder()
    _macro(inner, 'ProbeMissingA.yxmc')
    child = macros / 'inner.yxmc'
    child.write_text(inner.render(), encoding='utf-8')
    report = tmp_path / 'report'
    args = ['scan-portfolio', str(source), '--macro-root', str(macros), '--output-dir', str(report), '--workers', '1']
    assert main(args) == 0
    report_before = _json(report / 'local-details.json')
    assert 'ProbeMissingA.yxmc' in json.dumps(report_before)

    stamp = child.stat()
    child.write_bytes(child.read_bytes().replace(b'ProbeMissingA.yxmc', b'ProbeMissingB.yxmc'))
    os.utime(child, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert (child.stat().st_size, child.stat().st_mtime_ns) == (stamp.st_size, stamp.st_mtime_ns)
    assert main([*args, '--resume']) == 0
    report_after = json.dumps(_json(report / 'local-details.json'))
    assert 'ProbeMissingB.yxmc' in report_after and 'ProbeMissingA.yxmc' not in report_after
    assert _json(report / 'progress.json')['scanned_sources'] == 1
    assert main([*args, '--resume']) == 0
    assert _json(report / 'progress.json')['reused_sources'] == 1
