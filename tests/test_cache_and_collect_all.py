import csv
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZipFile

from alteryx2python import portfolio
from alteryx2python.batch_convert import batch_convert
from alteryx2python.cli import main
from alteryx2python.workflow_generator import WorkflowBuilder


def _zip(target, entries):
    with ZipFile(target, 'w') as archive:
        for name, contents in entries.items():
            archive.writestr(name, contents)


def _read_json(path):
    return json.loads(path.read_bytes())


def _builder():
    builder = WorkflowBuilder()
    source = builder.add_text_input(['Code'], [['CONFIDENTIAL_CELL']])
    builder.connect(source, builder.add_csv_output('output.csv'))
    return builder, source


def _macro(builder, reference):
    node = builder.next_tool_id
    builder.next_tool_id += 1
    builder.nodes_xml.append(
        f'<Node ToolID="{node}"><GuiSettings Plugin=""/><Properties><Configuration/></Properties>'
        f'<EngineSettings Macro="{reference}"/></Node>'
    )


def test_cache_reuses_nested_archive_across_commands_and_scans_offline(tmp_path, monkeypatch, capsys):
    cache = tmp_path / 'cache'
    archive = tmp_path / '5d71c6d2b99b011ee0379e6b.yxzp'
    nested = BytesIO()
    builder, _ = _builder()
    _zip(nested, {'files/CONFIDENTIAL_Workflow.yxmd': builder.render(), 'data.xlsx': b'secret'})
    _zip(archive, {'payload.zip': nested.getvalue()})
    monkeypatch.setattr(portfolio, '_remote', lambda path: path == archive)
    extract = portfolio._extract_definitions
    opened = []

    def track(path, *args):
        opened.append(path)
        return extract(path, *args)

    monkeypatch.setattr(portfolio, '_extract_definitions', track)
    output = tmp_path / 'scan'
    args = ['scan-portfolio', str(archive), '--cache-dir', str(cache), '--output-dir']
    assert main([*args, str(output)]) == 0
    entry, = _read_json(cache / 'cache-index.json')['sources'].values()
    workflow, = entry['workflows']
    local = Path(workflow['local_path'])
    assert local.is_file() and local.is_relative_to(cache / 'extracted')
    assert Path(entry['local_dir']).name == f'{archive.stem}__CONFIDENTIAL_Workflow'
    assert entry['source_size'] == archive.stat().st_size
    assert entry['source_mtime_ns'] == archive.stat().st_mtime_ns
    with (cache / 'catalog.csv').open(encoding='utf-8', newline='') as stream:
        catalog, = csv.DictReader(stream)
    assert catalog['archive_name'] == archive.name
    assert catalog['workflow_name'] == local.name
    assert catalog['local_cached_path'] == str(local)
    assert len(opened) == 2 and all(path.is_relative_to(cache) for path in opened)
    before = local.stat().st_mtime_ns

    def no_reextract(*args):
        raise AssertionError('Cache hit must never stage or extract the archive')

    monkeypatch.setattr(portfolio, '_extract_definitions', no_reextract)
    monkeypatch.setattr(portfolio, 'stage_remote_source', no_reextract)
    assert main([*args, str(tmp_path / 'scan-again')]) == 0
    batch_output = tmp_path / 'converted'
    assert main(['batch-convert', str(archive), '--cache-dir', str(cache), '--output-dir', str(batch_output)]) == 0
    batch = _read_json(batch_output / 'batch-report.json')['workflows'][0]
    assert batch['archive_name'] == archive.name
    assert batch['workflow_name'] == local.name
    assert batch['local_cached_path'] == str(local)
    batch_md = (batch_output / 'batch-report.md').read_text(encoding='utf-8')
    assert f'{archive.name} :: {local.name}' in batch_md and str(local) in batch_md
    assert 'CONFIDENTIAL' not in capsys.readouterr().out

    archive.unlink()
    rows, _ = portfolio.scan_portfolio([cache / 'extracted'], jobs=2)
    row, = rows
    assert row['archive_name'] == archive.name
    assert row['workflow_name'] == local.name
    assert row['source'] == str(archive)
    assert row['local_cached_path'] == str(local)
    assert local.stat().st_mtime_ns == before


def test_standalone_unc_cache_refreshes_in_new_directory(tmp_path, monkeypatch):
    cache = tmp_path / 'cache'
    source = tmp_path / 'standalone.yxmd'
    builder, _ = _builder()
    source.write_text(builder.render(), encoding='utf-8')
    monkeypatch.setattr(portfolio, '_remote', lambda path: path == source)
    rows, _ = portfolio.scan_portfolio([source], jobs=1, cache_dir=cache)
    local = Path(rows[0]['local_cached_path'])
    assert local.is_relative_to(cache / 'extracted' / 'standalone')
    again, _ = portfolio.scan_portfolio([source], jobs=1, cache_dir=cache)
    assert again[0]['local_cached_path'] == str(local)
    source.write_text(builder.render().replace('output.csv', 'replacement.csv'), encoding='utf-8')
    changed, _ = portfolio.scan_portfolio([source], jobs=1, cache_dir=cache)
    refreshed = Path(changed[0]['local_cached_path'])
    assert refreshed != local
    assert 'output.csv' in local.read_text(encoding='utf-8')
    assert 'replacement.csv' in refreshed.read_text(encoding='utf-8')


def test_node_normalization_failure_does_not_hide_later_findings(tmp_path):
    builder, _ = _builder()
    invalid = builder._node('Filter', '<Mode>Simple</Mode><Simple><Operator>=</Operator></Simple>', (0, 0))
    datetime = builder._node('DateTime', '<Format>UnsupportedPattern</Format>', (0, 0))
    source = tmp_path / 'malformed-configuration.yxmd'
    source.write_text(builder.render(), encoding='utf-8')
    rows, _ = portfolio.scan_portfolio([source], jobs=1)
    primary, *additional = rows[0]['blockers']
    assert primary['node_id'] == str(invalid) and 'Simple Filter requires' in primary['message']
    assert f'<Node ToolID="{invalid}">' in primary['xml_snippet']
    assert any(item['node_id'] == str(datetime) and 'UnsupportedPattern' in item['message'] for item in additional)


def test_collect_all_reports_exact_node_and_action_xml_and_keeps_public_reports_private(tmp_path, capsys):
    builder, source = _builder()
    saved_input = builder._node('DbFileInput', '<File FileFormat="0">saved.csv</File>', (0, 0))
    filter_id = builder._node('Filter', '<Mode>Simple</Mode><Simple><Field>Code</Field>'
                              '<Operator>DateRange</Operator></Simple>', (0, 0))
    builder.connect(source, filter_id)
    for pattern in ('Quarter-YYYY', 'UnsupportedPattern'):
        datetime = builder._node('DateTime', f'<Format>{pattern}</Format><InputFieldName>Code</InputFieldName>', (0, 0))
        builder.connect(source, datetime)
    builder._node('DynamicInput', '<Mode>ReadList</Mode><ReadList_Type>Path</ReadList_Type>'
                  '<ReadList_Field>Code</ReadList_Field><ErrorBehaviour>UnknownBehaviour</ErrorBehaviour>'
                  '<InputConfiguration><Configuration><File FileFormat="8">example.xls</File>'
                  '<FormatSpecificOptions><ImportLine>Invalid</ImportLine></FormatSpecificOptions>'
                  '</Configuration></InputConfiguration>', (0, 0))
    builder._node('DbFileInput', '<File FileFormat="23">CONFIDENTIAL_SOURCE.txt</File>', (0, 0))
    formula = builder.add_formula([('A', 'Int32', '4', 'PrivateFn([Code]) + OtherFn(')])
    builder.connect(source, formula)
    _macro(builder, 'Support/Missing.yxmc')
    _macro(builder, 'EmptyMacro.yxmc')
    python = builder._node('JupyterCode', '<productionModeScript>Alteryx.firstApi()\nAlteryx.secondApi()'
                           '</productionModeScript>', (0, 0))
    builder.connect(python, builder.add_csv_output('python.csv'))
    builder.nodes_xml.append(f'<Node ToolID="{builder.next_tool_id}"><GuiSettings Plugin="Desk.SecretTool"/>'
                             '<Properties><Configuration/></Properties></Node>')
    raw_action = f"<Action  ToolId='102'><Type>UpdateRawXml</Type><Destination>{filter_id}/Missing/@value</Destination></Action>"
    runtime = f'''<ModuleType>Wizard</ModuleType>
    <Questions>
      <Question><Type>FileBrowse</Type><Name>workbook</Name><Default/></Question>
      <Question><Type>TextBox</Type><Name>CONFIDENTIAL_Unbound</Name><Default>value</Default></Question>
    </Questions>
    <Actions><NoCondition><True><Action><Type>UpdateInput</Type><Variable>workbook</Variable>
      <InputTool>{saved_input}</InputTool><Required value="True"/>
    </Action></True></NoCondition><Condition><Expression>1</Expression>
      <True>{raw_action}</True><False><Action ToolId="103"><Type>DynamicAction</Type>
        <Destination>{filter_id}/AnotherMissing/@expression</Destination></Action></False>
    </Condition></Actions>'''
    xml = builder.render().replace('<Actions /><Questions />', runtime)
    empty_macro = WorkflowBuilder()
    empty_macro.add_text_input(['Code'], [['CONFIDENTIAL_CELL']])
    macro_xml = empty_macro.render().replace(
        '<Actions /><Questions />', '<BatchMacro><OutputMode>PrivateMode</OutputMode></BatchMacro>'
    )
    archive = tmp_path / 'archive.yxzp'
    name = 'CONFIDENTIAL_Workflow.yxwz'
    _zip(archive, {name: xml, 'EmptyMacro.yxmc': macro_xml})
    cache, output = tmp_path / 'cache', tmp_path / 'reports'
    assert main(['scan-portfolio', str(archive), '--cache-dir', str(cache), '--output-dir', str(output)]) == 0
    row, = _read_json(output / 'portfolio-scan.json')['rows']
    assert row['wave'] == 3
    diagnostics = '\n'.join(item['message'] for item in row['blockers'])
    assert 'template format is unsupported: .xls' not in diagnostics
    tokens = ('DateRange', 'Quarter-YYYY', 'UnsupportedPattern',
              'unknownbehaviour', '@ImportLine', 'Unsupported DbFileInput FileFormat: 23', 'PRIVATEFN', 'OTHERFN',
              'Support/Missing.yxmc', 'Macro has no output: EmptyMacro.yxmc', 'Unsupported batch output mode: PrivateMode',
              'Alteryx.firstApi', 'Alteryx.secondApi', 'connected output anchor: Output', 'Desk.SecretTool',
              'DynamicAction', 'UpdateRawXml', 'Missing/@value')
    for token in tokens:
        assert token in diagnostics, token
    assert 'CONFIDENTIAL_Unbound' not in diagnostics
    assert 'file action requires a path' not in diagnostics.lower()
    for filename in ('blocker-summary.md', 'blocker-details.md', 'workflows.csv'):
        report = (output / filename).read_text(encoding='utf-8')
        assert f'{archive.name} :: {name}' in report
        assert row['local_cached_path'] in report
    summary = (output / 'blocker-summary.md').read_text(encoding='utf-8')
    assert 'DateRange' in summary and 'FileFormat: 23' in summary and 'Missing/@value' in summary
    details = (output / 'blocker-details.md').read_text(encoding='utf-8')
    assert '<File FileFormat="23">CONFIDENTIAL_SOURCE.txt</File>' in details
    assert raw_action in details
    assert 'AnotherMissing/@expression' in details
    assert '<Node ToolID="' in details and '```xml' in details
    assert 'CONFIDENTIAL' not in capsys.readouterr().out
    for filename in ('shareable-summary.json', 'portfolio-aggregate-summary.json'):
        assert 'CONFIDENTIAL' not in (output / filename).read_text(encoding='utf-8')

    batch = batch_convert([archive], tmp_path / 'batch', cache_dir=cache)
    assert batch['workflows'][0]['local_cached_path'] == row['local_cached_path']
