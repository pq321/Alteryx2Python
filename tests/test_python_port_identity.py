import pandas as pd
import pytest

from alteryx2python.generator.python_tool import (
    canonical_python_output_anchor,
    canonical_python_output_port,
    inspect_python_output_ports,
    lower_python_script,
    matching_python_output_anchors,
)
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.tools.jupytercode import jupytercode_tool
from alteryx2python.workflow_generator import WorkflowBuilder


WRITE_PORT_ONE = '''from ayx import Alteryx
import pandas as pd
df = pd.DataFrame({"value": [17]})
Alteryx.write(df, 1)
'''


def python_workflow(tmp_path, anchors):
    builder = WorkflowBuilder()
    config = f'<productionModeScript><![CDATA[{WRITE_PORT_ONE}]]></productionModeScript>'
    python = builder._node('JupyterCode', config, (0, 0))
    consumers = []
    for index, anchor in enumerate(anchors):
        consumer = builder._node('BrowseV2', '', (100, index * 40))
        builder.connect(python, consumer, source_anchor=anchor)
        consumers.append(str(consumer))
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / 'python_ports.yxmd')
    return workflow, str(python), consumers


@pytest.mark.parametrize('port', range(1, 6))
def test_canonical_port_spellings(port):
    assert canonical_python_output_port(port) == port
    assert canonical_python_output_port(str(port)) == port
    assert canonical_python_output_port(f'Output{port}') == port
    anchor = canonical_python_output_anchor(port)
    assert anchor == ('Output' if port == 1 else f'Output{port}')
    assert canonical_python_output_port(anchor) == port


@pytest.mark.parametrize('invalid', [0, 6, -1, True, 1.0, '0', '6', 'Output6', 'Input', '', '01', None])
def test_invalid_canonical_ports_are_not_coerced(invalid):
    assert canonical_python_output_port(invalid) is None
    with pytest.raises(UnsupportedLowering, match='1 to 5'):
        canonical_python_output_anchor(invalid)


def test_matching_preserves_original_edge_names():
    assert matching_python_output_anchors({1, 'Output3'}, ('Output', 'Output1', '1', 'Output2', '3', 'Log')) == {
        'Output': 1, 'Output1': 1, '1': 1, '3': 3,
    }


@pytest.mark.parametrize('anchors', [('Output',), ('Output1',), ('Output', 'Output1', '1', 'Output1')])
def test_graph_routes_all_port_one_edges_to_a_single_frame(tmp_path, workflow_context, anchors):
    workflow, python, consumers = python_workflow(tmp_path, anchors)
    result = run_workflow_graph(workflow, workflow_context)
    outputs = result.node_results[python].outputs
    assert set(outputs) == {'Output'}
    assert outputs['Output']['value'].tolist() == [17]
    for anchor, consumer in zip(anchors, consumers):
        assert anchor in outputs
        assert outputs[anchor] is outputs['Output']
        assert outputs.get(anchor) is outputs['Output']
        assert result.node_results[consumer].trace.inputs['Input'].row_count == 1


def test_connected_output_two_is_not_satisfied_by_port_one(tmp_path, workflow_context):
    with pytest.raises(UnsupportedLowering, match=r'connected output anchor: Output2$'):
        lower_python_script(WRITE_PORT_ONE, {}, connected_anchors=('Output1', 'Output2'))
    workflow, _, _ = python_workflow(tmp_path, ('Output2',))
    with pytest.raises(KeyError, match='Missing output anchor Output2'):
        run_workflow_graph(workflow, workflow_context)


def test_conditional_write_has_runtime_check_and_is_not_statically_missing():
    script = '''df = Alteryx.read("#1")
flag = df.loc[0, "flag"]
if flag:
    Alteryx.write(df, 1)
'''
    inspection = inspect_python_output_ports(script)
    assert inspection.written_ports == set()
    assert inspection.conditional_written_ports == {1}
    assert inspection.diagnostics == ()

    body, anchors = lower_python_script(script, {'Input': 'frame'}, connected_anchors=('Output1',))
    assert anchors == ('Output',)
    namespace = {}
    exec('def run(frame):\n' + '\n'.join(f'    {line}' for line in body), namespace)
    assert namespace['run'](pd.DataFrame({'flag': [True]}))['flag'].tolist() == [True]
    with pytest.raises(ValueError, match=r'did not write dataframe to Output1$'):
        namespace['run'](pd.DataFrame({'flag': [False]}))
    with pytest.raises(UnsupportedLowering, match=r'connected output anchor: Output2$'):
        lower_python_script(script, {'Input': 'frame'}, connected_anchors=('Output2',))


def test_branch_loop_try_and_helper_writes_are_conditional():
    inspection = inspect_python_output_ports('''
Alteryx.write(df, 1)
if flag:
    Alteryx.write(df, 1)
else:
    Alteryx.write(df, 2)
for frame in frames:
    Alteryx.write(frame, 3)
try:
    Alteryx.write(df, 4)
except ValueError:
    pass
def emit(frame):
    Alteryx.write(frame, 5)
''')
    assert inspection.written_ports == {1}
    assert inspection.conditional_written_ports == {1, 2, 3, 4, 5}
    assert inspection.diagnostics == ()


@pytest.mark.parametrize('write', ['out_port = 1; Alteryx.write(df, out_port)',
                                  'out_port = "#1"; Alteryx.write(df, out_port)'])
def test_literal_alias_is_resolved(write, workflow_context):
    script = 'df = Alteryx.read("#1")\n' + write
    assert inspect_python_output_ports(script).written_ports == {1}
    result = jupytercode_tool({'Input': pd.DataFrame({'value': [17]})}, {
        'production_mode_script': script,
    }, workflow_context)
    assert result['Output1'] is result['Output']


def test_helper_writes_to_enclosing_port_only_when_called(workflow_context):
    script = '''from ayx import Alteryx as ayx
def emit(frame):
    """Keep the docstring above generated declarations."""
    ayx.write(frame, 1)
df = ayx.read("#1")
'''
    inspection = inspect_python_output_ports(script + 'emit(df)')
    assert inspection.written_ports == set()
    assert inspection.conditional_written_ports == {1}
    inputs = {'Input': pd.DataFrame({'value': [17]})}
    result = jupytercode_tool(inputs, {'production_mode_script': script + 'emit(df)'}, workflow_context)
    pd.testing.assert_frame_equal(result['Output'], inputs['Input'])
    with pytest.raises(ValueError, match=r'did not write dataframe to Output$'):
        jupytercode_tool(inputs, {'production_mode_script': script}, workflow_context)


@pytest.mark.parametrize('setup', ['', 'if flag:\n    port_var = 1\n', 'port_var = 1\nport_var = 2\n',
                                   'port_var = 1\nimport thing as port_var\n'])
def test_dynamic_or_ambiguous_port_fails_closed_without_running(setup, workflow_context):
    script = 'raise RuntimeError("scan must not execute this")\n' + setup + 'Alteryx.write(df, port_var)'
    inspection = inspect_python_output_ports(script)
    assert not inspection.written_ports
    assert not inspection.conditional_written_ports
    assert len(inspection.diagnostics) == 1
    assert 'dynamic output port: port_var' in inspection.diagnostics[0]
    with pytest.raises(UnsupportedLowering, match='dynamic output port: port_var'):
        jupytercode_tool({}, {'production_mode_script': script}, workflow_context)
    assert not workflow_context.traces
