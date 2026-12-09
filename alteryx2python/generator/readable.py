"""Deterministic phase-two compilation from preserved IR to ordinary Python."""
from __future__ import annotations

import ast
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
import hashlib
import inspect
import json
import keyword
from pathlib import Path
import re
import textwrap
from xml.etree import ElementTree as ET

from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.generator.package_compiler import (
    BindingSourceLinker, action_configuration, emit_action_code, lower_action_sqlite, lower_action_tabular,
    python_anchor_aliases,
)
from alteryx2python.generator.source_linker import UnsupportedLowering, strip_annotations, RemoveTracing, simplify_template
from alteryx2python.generator.vectorized_lowering import expression_literal
from alteryx2python.ir.models import AnchorIR, EdgeIR, NodeIR, WorkflowIR
from alteryx2python.tools.crew_macros import BARRIER_TYPES, barrier_routes, ensure_fields, ordered_anchors
from alteryx2python.tools.local_macros import FREQUENCY_OUTPUTS


TEMPLATE_VERSION = 'readable-python/2.2.0'
# Each entry uses the checked-in implementation as a versioned source template.
# Metadata stubs, opaque model wrappers and graph interpreters are deliberately absent.
SOURCE_TEMPLATES = frozenset({
    'TextInput', 'DbFileInput', 'DbFileOutput', 'Select', 'Sort', 'Summarize',
    'Join', 'JoinMultiple', 'Union', 'Unique', 'RecordID', 'Sample', 'TextToColumns',
    'RegEx', 'DateTime', 'Rank', 'RunningTotal', 'Tile', 'CrossTab', 'Transpose',
    'AppendFields', 'AutoField', 'DataCleansing', 'FieldInfo', 'FindReplace',
    'JSONParse', 'XMLParse', 'CountRecords', 'MakeColumns', 'MakeGroup',
})
SPECIAL_TEMPLATES = frozenset({'Formula', 'Filter', 'BlockUntilDone', 'ToolContainer',
    'GenerateRows', 'MultiFieldFormula', 'MultiRowFormula',
    'TextBox', 'HtmlBox', 'BrowseV2', 'Message', 'RunCommand', 'Email', 'PortfolioComposerText',
    'PortfolioComposerTable', 'PortfolioComposerLayout', 'PortfolioComposerRender', 'AlteryxReportChartGui',
    'LockInStreamOut',
    'MacroBoundaryInput', 'MacroOutput', 'MacroResult', 'MacroBatchEffect', 'ControlContainer', 'JupyterCode',
    'WaitASecond', 'WaitSeconds', 'CReWWaitASecond', 'CReWEnsureFields', 'FrequencyTable'} | BARRIER_TYPES)


def identifier(value):
    name = re.sub('[^a-zA-Z0-9_]+', '_', str(value)).strip('_').lower() or 'step'
    return 'step_' + name if name[0].isdigit() or keyword.iskeyword(name) else name


def _literal(value):
    return ast.parse(repr(value), mode='eval').body


def _series_predicate(expression, frame, string_parameters=None):
    """Lower scalar predicates with equivalent Series behavior for known dtypes."""
    from alteryx2python.expressions.ast import BinaryExpression, FieldReference, FunctionExpression, LiteralExpression, UnaryExpression
    from alteryx2python.generator.parameters import ParameterExpression

    fields = {}
    literals = {}
    used_names = set()
    string_types = {'str', 'string'}
    string_parameters = string_parameters or {}

    def field_series(field, dtypes):
        fields[field.name] = fields.get(field.name, dtypes) & dtypes
        return f'{frame}[{field.name!r}]'

    def text_series(value):
        if isinstance(value, FieldReference):
            return field_series(value, string_types)
        if not isinstance(value, FunctionExpression) or len(value.args) != 1:
            return None
        method = {'TRIM': '.fillna("").str.strip()', 'UPPERCASE': '.str.upper()',
                  'LOWERCASE': '.str.lower()'}.get(value.name.upper())
        base = text_series(value.args[0]) if method else None
        if base is not None and isinstance(value.args[0], FieldReference):
            # Match Python Unicode case conversion even with Arrow-backed strings.
            base += '.astype("string[python]")'
        return base + method if base is not None else None

    def lower(value):
        if isinstance(value, UnaryExpression) and value.operator == '!':
            operand = lower(value.operand)
            return f'~{operand}' if operand is not None else None
        if (isinstance(value, FunctionExpression) and value.name.upper() == 'ISNULL'
                and len(value.args) == 1 and isinstance(value.args[0], FieldReference)):
            series = field_series(value.args[0], {'str', 'string', 'int64', 'Int64', 'float64', 'Float64'})
            return f'{series}.isna()'
        if not isinstance(value, BinaryExpression):
            return None
        if value.operator in {'AND', 'OR'}:
            left, right = lower(value.left), lower(value.right)
            operator = '&' if value.operator == 'AND' else '|'
            return f'({left} {operator} {right})' if left is not None and right is not None else None
        methods = {'=': 'eq', '==': 'eq', '!=': 'ne', '<': 'lt', '<=': 'le', '>': 'gt', '>=': 'ge'}
        if value.operator not in methods:
            return None
        if isinstance(value.right, ParameterExpression) and value.operator in {'=', '==', '!='}:
            parameter = string_parameters.get(value.right.name)
            series = text_series(value.left) if parameter else None
            return f'{series}.{methods[value.operator]}({parameter}).fillna({value.operator == "!="!r})' if series else None
        if not isinstance(value.right, LiteralExpression):
            return None
        literal = value.right.value
        if isinstance(literal, str) and value.operator in {'=', '==', '!='}:
            series = text_series(value.left)
        elif (isinstance(value.left, FieldReference) and type(literal) is int
              and -(2**63) <= literal < 2**63):
            series = field_series(value.left, {'int64', 'Int64'})
        else:
            return None
        if series is not None:
            field = value.left
            while isinstance(field, FunctionExpression):
                field = field.args[0]
            stem = f'{identifier(field.name)}_filter_value'
            name, suffix = stem, 2
            while name in used_names or name in {frame, 'mask'}:
                name = f'{stem}_{suffix}'
                suffix += 1
            used_names.add(name)
            literals[id(value.right)] = name, literal
            return f'{series}.{methods[value.operator]}({name}).fillna({value.operator == "!="!r})'

    predicate = lower(expression)
    if predicate is None or any(not dtypes for dtypes in fields.values()):
        return None
    guards = [f'{frame}.columns.is_unique']
    for name, dtypes in fields.items():
        guards.extend([f'{name!r} in {frame}', f'str({frame}[{name!r}].dtype) in {tuple(sorted(dtypes))!r}'])
    return ' and '.join(guards), predicate, literals


def workflow_from_dict(value):
    value = deepcopy(value)
    nodes = value.pop('nodes')
    edges = value.pop('edges')
    for node in nodes:
        for key in ('input_anchors', 'output_anchors'):
            node[key] = [AnchorIR(**anchor) for anchor in node.get(key, [])]
    return WorkflowIR(**value, nodes=[NodeIR(**node) for node in nodes], edges=[EdgeIR(**edge) for edge in edges])


def read_phase_one(path):
    """Accept our literal IR assignments only; never execute an input script."""
    tree = ast.parse(Path(path).read_text(encoding='utf-8-sig'))
    values = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name) and target.id in {'NODE_DATA', 'EDGE_DATA', 'WORKFLOW_DATA'}:
                    if target.id in values:
                        raise UnsupportedLowering(f'Duplicate phase-one assignment: {target.id}')
                    try:
                        values[target.id] = ast.literal_eval(statement.value)
                    except (ValueError, SyntaxError) as exc:
                        raise UnsupportedLowering('Phase-one IR must contain literal data only') from exc
    if set(values) != {'NODE_DATA', 'EDGE_DATA', 'WORKFLOW_DATA'}:
        raise UnsupportedLowering('Not a recognized phase-one script; preserved IR is required')
    workflow = workflow_from_dict({**values['WORKFLOW_DATA'], 'nodes': values['NODE_DATA'], 'edges': values['EDGE_DATA']})
    from alteryx2python.generator.python_generator import PythonGenerator
    def shape(parsed):
        for statement in parsed.body:
            if isinstance(statement, ast.Assign) and any(isinstance(target, ast.Name) and target.id in values for target in statement.targets):
                statement.value = ast.Constant(None)
        return ast.dump(parsed, include_attributes=False)
    actual = shape(tree)
    if not any(actual == shape(ast.parse(PythonGenerator().generate(workflow, include_main=main))) for main in (False, True)):
        raise UnsupportedLowering('Phase-one Python has manual behavioral edits; export its preserved IR explicitly for review')
    return workflow


class _Specialize(ast.NodeTransformer):
    def __init__(self, config, anchors, overrides=None):
        self.config, self.anchors = config, anchors
        self.overrides = overrides or {}

    def visit_Expr(self, node):
        if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute):
            if isinstance(node.value.func.value, ast.Name) and node.value.func.value.id == 'context':
                if node.value.func.attr != 'record_node':
                    raise UnsupportedLowering(f'Observable context effect: {node.value.func.attr}')
                return None
        return self.generic_visit(node)

    def visit_Call(self, node):
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            if (node.func.value.id == 'config' and node.func.attr == 'get' and node.args
                    and isinstance(node.args[0], ast.Constant)):
                key = node.args[0].value
                if key in self.overrides:
                    return deepcopy(self.overrides[key])
                if key in self.config:
                    return ast.copy_location(_literal(self.config[key]), node)
                return self.visit(node.args[1]) if len(node.args) > 1 else ast.Constant(None)
        return self.generic_visit(node)

    def visit_Subscript(self, node):
        if isinstance(node.value, ast.Name) and node.value.id == 'inputs' and isinstance(node.slice, ast.Constant):
            if node.slice.value in self.anchors:
                return ast.copy_location(ast.Name(self.anchors[node.slice.value], ast.Load()), node)
        return self.generic_visit(node)

    def visit_Name(self, node):
        if node.id == 'config' and isinstance(node.ctx, ast.Load):
            return ast.copy_location(ast.Dict(keys=[ast.Constant(key) for key in self.config],
                values=[deepcopy(self.overrides[key]) if key in self.overrides else _literal(value)
                        for key, value in self.config.items()]), node)
        if node.id == 'inputs' and isinstance(node.ctx, ast.Load):
            return ast.copy_location(ast.Dict(keys=[ast.Constant(key) for key in self.anchors],
                values=[ast.Name(value, ast.Load()) for value in self.anchors.values()]), node)
        if node.id == 'context':
            return ast.copy_location(ast.Constant(None), node)
        return node

    def visit_Attribute(self, node):
        if isinstance(node.value, ast.Name) and node.value.id == 'context':
            raise UnsupportedLowering(f'Operation requires context.{node.attr}')
        return self.generic_visit(node)


class _ReturnFrames(ast.NodeTransformer):
    def __init__(self, outputs):
        self.outputs = outputs
        self.entered = False

    def visit_FunctionDef(self, node):
        if self.entered:
            return node
        self.entered = True
        return self.generic_visit(node)

    def visit_Return(self, node):
        value = node.value or ast.Constant(None)
        node.value = (ast.Subscript(value=value, slice=ast.Constant(self.outputs[0]), ctx=ast.Load()) if len(self.outputs) == 1 else
            ast.Tuple(elts=[ast.Subscript(value=deepcopy(value),slice=ast.Constant(anchor),ctx=ast.Load()) for anchor in self.outputs],ctx=ast.Load()) if self.outputs else ast.Constant(None))
        return node


@dataclass
class ReadableArtifact:
    source: str
    manifest: dict
    workflow: WorkflowIR
    verification_source: str = ''

    def write(self, destination):
        destination = Path(destination)
        paths = [destination, destination.with_suffix('.manifest.json'), destination.with_suffix('.ir.json')]
        if any(path.exists() for path in paths):
            raise FileExistsError('Use a fresh destination; generated output may contain human changes')
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(self.source, encoding='utf-8', newline='')
        paths[1].write_text(json.dumps(self.manifest, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        paths[2].write_text(json.dumps(asdict(self.workflow), indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        return paths


class ReadablePythonGenerator:
    def __init__(self):
        self.linker = BindingSourceLinker()
        self.functions = []
        self.mapping = []
        self.profile = None
        self.parameter_expressions = {}
        self.parameters = []
        self.parameter_names = {}
        self.reusable = None
        self.effect_batches = {}

    def expression(self, expression, literal_names=None):
        from alteryx2python.generator.parameters import ParameterExpression
        from alteryx2python.expressions.ast import (LiteralExpression, FieldReference, BinaryExpression,
            ConditionalExpression, UnaryExpression, FunctionExpression)
        from alteryx2python.expressions.functions import FUNCTION_REGISTRY
        from alteryx2python.expressions.numeric import add_nullable, arithmetic_operand, compare_values, divide, modulo

        def render(child):
            return self.expression(child, literal_names)

        if isinstance(expression, ParameterExpression):
            return self.parameter_names[expression.name]
        if isinstance(expression, LiteralExpression):
            return (literal_names or {}).get(id(expression), expression_literal(expression.value))
        if isinstance(expression, FieldReference):
            constant = expression.name.strip('%')
            parameters = getattr(self, 'current_parameter_names', {})
            if constant.startswith('Question.') and constant[9:] in parameters:
                return f'row.get({expression.name!r}, {parameters[constant[9:]]})'
            values = getattr(self, 'current_constants', {})
            if constant in values:
                if self.reusable:
                    raise UnsupportedLowering(f'Workflow variable needs an explicit transform argument: {constant}')
                import hashlib
                name = identifier(constant).upper() + '_' + hashlib.sha256(repr(values[constant]).encode()).hexdigest()[:8].upper()
                self.linker.definitions[name] = f'{name} = {values[constant]!r}'
                return f'row.get({expression.name!r}, {name})'
            return f'row[{expression.name!r}]'
        if isinstance(expression, ConditionalExpression):
            return f'({render(expression.true_value)} if bool({render(expression.condition)}) else {render(expression.false_value)})'
        if isinstance(expression, UnaryExpression) and expression.operator == '!':
            return f'(not bool({render(expression.operand)}))'
        if isinstance(expression, UnaryExpression) and expression.operator == '-':
            return f'(-{self.linker.function(arithmetic_operand)}({render(expression.operand)}))'
        if isinstance(expression, FunctionExpression):
            function = FUNCTION_REGISTRY.get(expression.name.upper())
            if function is None:
                raise UnsupportedLowering(f'Unknown expression function: {expression.name}')
            name = self.linker.function(function)
            if expression.name.upper() in {'DATETIMENOW', 'DATETIMETODAY', 'DATETIMESTART'}:
                if expression.args:
                    raise UnsupportedLowering(f'{expression.name} takes no arguments')
                if self.reusable:
                    self.reusable.needs_clock = True
                return f'{name}(as_of)'
            return f'{name}(' + ', '.join(render(arg) for arg in expression.args) + ')'
        if isinstance(expression, BinaryExpression):
            left, right = render(expression.left), render(expression.right)
            operator = expression.operator
            if operator in {'AND', 'OR'}:
                return f'(bool({left}) {operator.lower()} bool({right}))'
            if operator == '+':
                return f'{self.linker.function(add_nullable)}({left}, {right})'
            if operator == '%':
                return f'{self.linker.function(modulo)}({left}, {right})'
            if operator == '/':
                return f'{self.linker.function(divide)}({left}, {right})'
            if operator in {'-', '*', '^'}:
                operand = self.linker.function(arithmetic_operand)
                power = '**' if operator == '^' else operator
                if not isinstance(expression.left, LiteralExpression) or expression.left.value is None:
                    left = f'{operand}({left})'
                if not isinstance(expression.right, LiteralExpression) or expression.right.value is None:
                    right = f'{operand}({right})'
                return f'({left} {power} {right})'
            if operator in {'=', '==', '!=', '>', '>=', '<', '<='}:
                return f'{self.linker.function(compare_values)}({left}, {right}, {operator!r})'
        raise UnsupportedLowering(f'Unsupported expression AST: {type(expression).__name__}')

    def _expand_macros(self, workflow, stack=()):
        from alteryx2python.app_bindings import decode_macro_caller_values
        from alteryx2python.generator.ir_optimizer import _extract_macro_caller_answers
        from alteryx2python.generator.macro_effects import summarize_macro_effects
        from alteryx2python.generator.macro_sources import resolve_macro_path
        from alteryx2python.parser.xml_parser import XmlWorkflowParser
        from alteryx2python.runtime.app_config import prepare_workflow
        result = deepcopy(workflow)
        for parent in list(result.nodes):
            if not parent.tool_type.startswith('Macro_'):
                continue
            config = parent.config.get('normalized', parent.config)
            raw = config.get('macro_path', '')
            embedded = workflow.metadata.get('embedded_macros', {})
            bindings = workflow.metadata.get('embedded_macro_bindings', {})
            path = resolve_macro_path(raw, config.get('base_dir', '.'), embedded, bindings=bindings)
            if path is None or str(path) in stack:
                raise UnsupportedLowering(f'Unresolved or recursive macro: {raw}')
            xml = embedded.get(str(path)) or path.read_text(encoding='utf-8-sig')
            root = ET.fromstring(xml)
            from alteryx2python.workflow_events import workflow_events
            if workflow_events(xml):
                raise UnsupportedLowering(f'Macro-local workflow events require a dedicated template: {raw}')
            parsed = XmlWorkflowParser().parse_xml(xml, path)
            parsed.metadata["embedded_macros"] = embedded
            parsed.metadata["embedded_macro_bindings"] = bindings
            decoded = decode_macro_caller_values(_extract_macro_caller_answers(config), parsed)
            effects = summarize_macro_effects(parsed, embedded, bindings=bindings, stack=(*stack, str(path)))
            boundaries = {node.node_id: root.findtext(f".//Node[@ToolID='{node.node_id}']/Properties/Configuration/Name")
                          for node in parsed.nodes if node.tool_type in {'MacroInput', 'MacroOutput'}}
            has_outputs = any(node.tool_type == 'MacroOutput' for node in parsed.nodes)
            if not has_outputs:
                if connected := sorted({edge.source_anchor for edge in result.edges if edge.source_node_id == parent.node_id}):
                    raise UnsupportedLowering(f"Macro {path.name} has no MacroOutput anchor; connected outputs: {connected}")
                if not (effects.has_effects or effects.has_disabled_python):
                    raise UnsupportedLowering(f"Macro {path.name} has neither a MacroOutput boundary nor side effects")
            if root.find('./Properties/RuntimeProperties/IterativeMacro') is not None:
                raise UnsupportedLowering(f'Iterative macro needs package export: {raw}')
            if root.find('./Properties/RuntimeProperties/BatchMacro') is not None:
                if has_outputs:
                    raise UnsupportedLowering(f'Use package export for a batch macro with data outputs: {raw}')
                if decoded.macro_settings.get("BatchMacroGroupBy"):
                    raise UnsupportedLowering("Batch macro group-by bindings are unsupported")
                from alteryx2python.runtime.app_config import question_manifest

                controls = [q.name for q in question_manifest(root) if q.kind == "ControlParam"]
                if not controls:
                    raise UnsupportedLowering(f"Batch macro has no ControlParam: {raw}")
                self.effect_batches[id(parent)] = (parsed, tuple(controls), decoded, boundaries, (*stack, str(path)))
                parent.tool_type = 'MacroBatchEffect'
                parent.output_anchors = []
                from dataclasses import asdict

                parent.metadata["macro_effects"] = asdict(effects)
                continue
            child = prepare_workflow(parsed, decoded.answers, static=True)
            from alteryx2python.runtime.variables import bind_workflow_variables
            child = bind_workflow_variables(child)
            child.metadata['embedded_macros'] = embedded
            child = self._expand_macros(child, (*stack, str(path)))
            names = boundaries
            prefix = parent.node_id + '__'
            incoming = [edge for edge in result.edges if edge.target_node_id == parent.node_id]
            result.edges = [edge for edge in result.edges if edge.target_node_id != parent.node_id]
            outputs = []
            for node in child.nodes:
                original = node.node_id
                node.node_id = prefix + original
                if node.config.get('container_id'):
                    node.config['container_id'] = prefix + node.config['container_id']
                elif parent.config.get('container_id'):
                    node.config['container_id'] = parent.config['container_id']
                if node.config.get('child_node_ids'):
                    node.config['child_node_ids'] = [prefix + value for value in node.config['child_node_ids']]
                node.metadata.setdefault('macro_source', str(path))
                node.metadata['macro_definition_chain'] = [str(path), *node.metadata.get('macro_definition_chain', ())]
                node.metadata['macro_parent'] = prefix + node.metadata['macro_parent'] if node.metadata.get('macro_parent') else parent.node_id
                if node.tool_type == 'MacroInput':
                    node.tool_type = 'MacroBoundaryInput'
                    name = names[original] or "Input"
                    if field_map := decoded.input_field_maps.get(name):
                        node.metadata["macro_input_field_map"] = field_map
                    matches = [edge for edge in incoming if edge.target_anchor == name]
                    if not matches and len(incoming) == 1:
                        matches = incoming
                    if len(matches) != 1:
                        raise UnsupportedLowering(f'Macro input binding is ambiguous: {path}/{original}')
                    edge = replace(matches[0], target_node_id=node.node_id, target_anchor='Input')
                    result.edges.append(edge)
                elif node.tool_type == 'MacroOutput' and original in names:
                    name = names[original] or "Output"
                    outputs.append(name)
                    result.edges.append(EdgeIR(prefix + 'return_' + original, node.node_id, 'Output', parent.node_id, name))
                result.nodes.append(node)
            for edge in child.edges:
                result.edges.append(replace(edge, edge_id=prefix + edge.edge_id,
                    source_node_id=prefix + edge.source_node_id, target_node_id=prefix + edge.target_node_id))
            if not outputs:
                result.nodes.remove(parent)
                continue
            parent.tool_type = 'MacroResult'
            from alteryx2python.generator.macro_sources import ordered_macro_outputs
            ordered = ordered_macro_outputs(root)
            if ordered:
                parent.metadata['ordered_macro_outputs'] = ordered
            parent.output_anchors = [AnchorIR(name, 'output') for name in outputs]
        return result

    def _special_body(self, node, config, arguments, outputs):
        from alteryx2python.expressions.parser import parse_expression
        from alteryx2python.tools import delivery
        kind = node.tool_type
        if kind in {'WaitASecond', 'WaitSeconds', 'CReWWaitASecond'}:
            import math
            from alteryx2python.tools.wait import wait_for_frame

            seconds = float(config.get('seconds', 1))
            if not math.isfinite(seconds) or seconds < 0:
                raise UnsupportedLowering('Wait duration must be finite and nonnegative')
            if len(arguments) != 1:
                raise UnsupportedLowering('Wait tool requires a single Input frame')
            function = self.linker.function(wait_for_frame)
            return [f'return {function}({next(iter(arguments.values()))}, {seconds!r}, {config.get("per_record", False)!r})']
        frame = next(iter(arguments.values()), None)
        if kind == 'Message':
            when = (config.get('when') or 'First').lower()
            severity = (config.get('type') or 'Message').lower()
            if frame is None or when not in {'first', 'last', 'filter', 'all'} or severity not in {'message', 'warning', 'error', 'errorstop'}:
                raise UnsupportedLowering(f'Unsupported Message configuration: {when}/{severity}')
            expression = self.expression(parse_expression(config['message_expression']))
            if severity in {'error', 'errorstop'}:
                error = f'ValueError(str({expression}))'
                emit = f'raise {error}' if config['_cancel_on_error'] else f'workflow_errors.append({error})'
            elif severity == 'warning':
                self.linker.imports.add('import warnings')
                emit = f'warnings.warn(str({expression}), RuntimeWarning)'
            else:
                self.linker.imports.add('import logging')
                emit = f'logging.getLogger("alteryx.message").info(str({expression}))'
            if when == 'all':
                return ['def emit():', '    row = {}', f'    {emit}',
                        'deferred_messages.append(emit)', f'return {frame}.copy()']
            if when == 'filter':
                predicate = self.expression(parse_expression(config['filter']))
                rows = f'((index, row) for index, row in enumerate({frame}.to_dict("records")) if {predicate})'
            else:
                take = 'head' if when == 'first' else 'tail'
                index = '0' if when == 'first' else f'len({frame})'
                rows = f'[({index}, ({frame}.{take}(1).to_dict("records") or [{{}}])[0])]'
            stop = [f'    return {frame}.iloc[:record_index].copy()'] if severity == 'errorstop' and not config['_cancel_on_error'] else []
            return [f'for record_index, row in {rows}:', f'    {emit}', *stop, f'return {frame}.copy()']
        if kind == 'GenerateRows':
            from alteryx2python.expressions.standard_functions import to_date
            field = config.get('update_field_name') if config.get('update_field') else config.get('create_field_name')
            if not field:
                raise UnsupportedLowering('GenerateRows needs a target field')
            initial, condition, loop = [self.expression(parse_expression(config[key])) for key in ('expression_init','expression_cond','expression_loop')]
            if not config.get('update_field') and config.get('create_field_type') == 'Date':
                cast = self.linker.function(to_date)
                initial, loop = f'{cast}({initial})', f'{cast}({loop})'
            return [f'seeds = {frame}.to_dict("records")' if frame else 'seeds = [{}]', 'rows = []',
                'for seed in seeds:', '    row = dict(seed)', f'    row[{field!r}] = {initial}',
                f'    while bool({condition}):', '        rows.append(dict(row))',
                '        if len(rows) > 100000:', '            raise RuntimeError("GenerateRows exceeded safety limit of 100000 rows")',
                f'        row[{field!r}] = {loop}', 'return pd.DataFrame(rows)']
        if kind == 'MultiFieldFormula':
            expression = self.expression(parse_expression(config['expression']))
            fields = [str(field) for field in config.get('fields', [])]
            explicit = [field for field in fields if field != '*Unknown']
            lines = [f'output = {frame}.copy()', f'fields = [field for field in {explicit!r} if field in {frame}.columns]']
            if '*Unknown' in fields:
                lines += [f'fields.extend(column for column in {frame}.columns if column not in fields)']
            lines += [f'fields = fields or list({frame}.columns)', 'for field in fields:']
            addon = str(config.get('new_field_add_on', ''))
            target = ('field' if not config.get('copy_output') else f'{addon!r} + field' if str(config.get('new_field_add_on_pos', 'Suffix')).lower() == 'prefix' else f'field + {addon!r}')
            return lines + [f'    output_field = {target}', '    values = []',
                '    for row in output.to_dict("records"):', '        row["_CurrentField_"] = row[field]',
                f'        values.append({expression})', '    output[output_field] = values', 'return output']
        if kind == 'MultiRowFormula':
            from alteryx2python.tools.multirowformula import _empty_row_values, _empty_value_for, _target_field, other_rows_mode
            from alteryx2python.expressions.ast import FieldReference
            from dataclasses import fields, is_dataclass
            target = _target_field(config)
            parsed = parse_expression(config['expression'])
            expression = self.expression(parsed)
            groups, dtype = config.get('group_by_fields', []), config.get('create_field_type', '')
            references = {}
            def collect(value):
                if isinstance(value, FieldReference):
                    matched = re.fullmatch(r'Row(-?\d+):(.+)', value.name)
                    if matched and 0 < abs(int(matched[1])) <= int(config.get('num_rows', 1)):
                        references[value.name] = (int(matched[1]), matched[2])
                elif is_dataclass(value):
                    for field in fields(value):
                        collect(getattr(value, field.name))
                elif isinstance(value, list):
                    for item in value:
                        collect(item)
            collect(parsed)
            group_key = f'tuple(row.get(field) for field in {groups!r})' if groups else '()'
            other_rows = other_rows_mode(config)
            empty = other_rows == 'Empty'
            lines = [f'rows = {frame}.copy().to_dict("records")']
            if empty and references:
                lines.append(f'boundary = {self.linker.function(_empty_row_values)}({frame})')
            if not config.get('update_field'):
                initial = _empty_value_for(dtype)
                lines += ['for row in rows:', f'    row[{target!r}] = {initial!r}']
                if empty and references:
                    lines.append(f'boundary[{target!r}] = {initial!r}')
            lines += ['positions_by_group = {}', 'for index, row in enumerate(rows):',
                f'    positions_by_group.setdefault({group_key}, []).append(index)',
                'for positions in positions_by_group.values():', '    for position, index in enumerate(positions):']
            loop = ['    record = rows[index]', '    row = dict(record)']
            for reference, (offset, field) in references.items():
                fallback = '(positions[0] if relative < 0 else positions[-1])' if other_rows == 'Nearest' else 'None'
                boundary_value = f'boundary.get({field!r})' if empty else 'None'
                loop += [f'    relative = position + {offset}', f'    neighbor = positions[relative] if 0 <= relative < len(positions) else {fallback}',
                         f'    row[{reference!r}] = {boundary_value} if neighbor is None else rows[neighbor].get({field!r})']
            conversion = ('bool' if dtype.lower() == 'bool' else 'int' if dtype.lower() in {'byte','int16','int32','int64'} else 'float' if dtype.lower() in {'fixeddecimal','double','float'} else None)
            computed = f'computed if computed is None or pd.isna(computed) else {conversion}(computed)' if conversion else 'computed'
            loop += ['    try:', f'        computed = {expression}', '    except TypeError:', '        computed = None',
                     f'    record[{target!r}] = {computed}']
            tail = [
                f'output = {frame}.copy()',
                f'output[{target!r}] = pd.Series([row[{target!r}] for row in rows], index=output.index, dtype=object)',
            ]
            if not config.get('update_field') and dtype and (config.get('create_field_size') or dtype != 'FixedDecimal'):
                from alteryx2python.generator.native_fields import coerce, declaration
                from alteryx2python.tools.field_contracts import STRING_TYPES

                contract_size = config.get('create_field_size') if dtype in STRING_TYPES | {'FixedDecimal'} else None
                tail += [
                    f'output[{target!r}] = {coerce(self, f"output[{target!r}]", dtype, contract_size)}',
                    declaration(self, 'output', target, dtype, contract_size),
                ]
            return lines + ['    ' + line for line in loop] + tail + ['return output']
        if kind == 'Formula':
            lines = [f'output = {frame}.copy()']
            for index, field in enumerate(config.get('formula_fields', [])):
                if field.get('enabled', True):
                    parsed = self.parameter_expressions.get((node.node_id,('formula_fields',index,'expression')), parse_expression(field['expression']))
                    expression = self.expression(parsed)
                    from alteryx2python.expressions.ast import LiteralExpression
                    from alteryx2python.generator.parameters import ParameterExpression
                    values = f'[{expression}] * len(output)' if isinstance(parsed, (LiteralExpression, ParameterExpression)) else f'[{expression} for row in output.to_dict("records")]'
                    if field.get('type'):
                        from alteryx2python.generator.native_fields import coerce, declaration
                        values = f'pd.Series({values}, index=output.index, dtype=object)'
                    lines.append(f'output[{field["field"]!r}] = {values}')
                    if field.get('type'):
                        series = f'output[{field["field"]!r}]'
                        lines.append(f'{series} = {coerce(self, series, field["type"], field.get("size"))}')
                        lines.append(declaration(self, 'output', field['field'], field['type'], field.get('size')))
            return lines + ['return output']
        if kind == 'Filter':
            if config.get('unsupported_operator'):
                raise UnsupportedLowering(f"Simple Filter operator requires a template: {config['unsupported_operator']}")
            parsed = self.parameter_expressions.get((node.node_id, ('expression',)), parse_expression(config['expression']))
            string_parameters = {item['name']: item['python_name'] for item in self.parameters if item['expression_text']}
            vector = _series_predicate(parsed, frame, string_parameters)
            literals = vector[2] if vector else {}
            expression = self.expression(parsed, {key: name for key, (name, _) in literals.items()})
            scalar = f'mask = pd.Series([bool({expression}) for row in {frame}.to_dict("records")], index={frame}.index, dtype=bool)'
            if vector:
                guard, predicate, _ = vector
                lines = [f'{name} = {value!r}' for name, value in literals.values()]
                lines.extend([f'if {guard}:', f'    mask = {predicate}', 'else:', f'    {scalar}'])
            else:
                lines = [scalar]
            return [*lines, f'return {frame}.loc[mask].copy(), {frame}.loc[~mask].copy()']
        if kind == 'BlockUntilDone':
            return [f'return {frame}.copy(), {frame}.copy(), {frame}.copy()']
        if kind in BARRIER_TYPES:
            try:
                routes = barrier_routes(arguments, outputs)
            except ValueError as exc:
                raise UnsupportedLowering(f'{kind} #{node.node_id}: {exc}') from exc
            return ['return ' + ', '.join(f'{arguments[routes[anchor]]}.copy()' for anchor in outputs)]
        if kind in {'CReWEnsureFields', 'FrequencyTable'}:
            if kind == 'CReWEnsureFields':
                function = self.linker.function(ensure_fields)
                value = config.get('fields', [])
            else:
                from alteryx2python.tools.local_macros import _field, frequency_counts

                function = self.linker.function(frequency_counts)
                value = _field(config)
            result = ', '.join('out.copy()' for _ in outputs) if len(outputs) > 1 else 'out'
            return [f'out = {function}({frame}, {value!r})', f'return {result}']
        if kind in {'MacroBoundaryInput', 'MacroOutput'}:
            if field_map := node.metadata.get("macro_input_field_map"):
                from alteryx2python.app_bindings import apply_macro_input_field_map

                mapper = self.linker.function(apply_macro_input_field_map)
                return [f"return {mapper}({frame}, {field_map!r}, {config.get('fields', ())!r})"]
            return [f'return {frame}.copy()']
        if kind == 'MacroResult':
            return ['return ' + ', '.join(arguments[anchor] for anchor in outputs)]
        if kind == 'ControlContainer':
            if not outputs:
                return ['return None']
            from alteryx2python.tools.canvas import control_log_frame

            active = f'len({arguments["Control"]}.index) > 0' if 'Control' in arguments else 'True'
            if config.get('_disabled_parameter'):
                active = f'(not ({config["_disabled_parameter"]})) and ({active})'
            elif config.get('disabled'):
                active = 'False'
            log = self.linker.function(control_log_frame)
            return [f'return {log}({config["node_id"]!r}, {active})']
        if kind in {'ToolContainer', 'TextBox', 'HtmlBox', 'BrowseV2'}:
            return ['return None']
        if kind == 'RunCommand':
            function = self.linker.function(delivery.run_checked_command)
            try:
                write_options = delivery.command_source_options(config.get('input_file', ''), config.get('write_source_options'))
            except (ValueError, NotImplementedError) as exc:
                raise UnsupportedLowering(str(exc)) from exc
            parameters = config.get('_command_parameters', {})
            program, arguments, directory = [parameters.get(key, repr(config.get(key, ''))) for key in ('program_name', 'arguments', 'working_dir')]
            source_file, result_file = (config.get(key, '') for key in ('input_file', 'output_file'))
            return [f'program = {program}',
                    'if not Path(program).is_absolute() and (input_dir / program).is_file():',
                    '    program = str((input_dir / program).resolve())',
                    f'source_file, result_file = {source_file!r}, {result_file!r}',
                    'if not command_working_dir:',
                    '    source_file = str(input_dir.resolve() / source_file) if source_file else ""',
                    '    result_file = str(input_dir.resolve() / result_file) if result_file else ""',
                    f'return {function}(program, {arguments}, command_working_dir or input_dir / ({directory}), '
                    f'{frame}, source_file, result_file, allowed_commands, '
                    'timeout=command_timeout_seconds, skip_delays=skip_delay_commands, '
                    f'write_source_options={write_options!r}, '
                    'isolate_write_source=bool(command_working_dir))']
        if kind == 'LockInStreamOut':
            from alteryx2python.tools.indb import stream_out_frame, stream_out_options

            try:
                fields, directions = stream_out_options(config)
            except (ValueError, NotImplementedError) as exc:
                raise UnsupportedLowering(str(exc)) from exc
            function = self.linker.function(stream_out_frame)
            return [f'return {function}({frame}, {fields!r}, {directions!r})']
        if kind in {'PortfolioComposerTable', 'PortfolioComposerText', 'PortfolioComposerLayout', 'AlteryxReportChartGui'}:
            from alteryx2python.tools.report_fragments import report_operation, report_text

            try:
                operation, options = report_operation(kind, config)
            except (ValueError, NotImplementedError) as exc:
                raise UnsupportedLowering(str(exc)) from exc
            function = self.linker.function(operation)
            arguments = [repr(value) for value in options]
            if operation is not report_text:
                arguments.insert(0, frame)
            return [f"return {function}({', '.join(arguments)})"]
        if kind == 'PortfolioComposerRender':
            try:
                entry = delivery.render_options(config, self.profile)
            except (ValueError, NotImplementedError) as exc:
                raise UnsupportedLowering(str(exc)) from exc
            function = self.linker.function(delivery.render_report)
            resolve_output = self.linker.function(delivery.delivery_output_path)
            lines = [f'entry = {entry!r}']
            if file_parameter := config.get('_file_parameter'):
                bind = self.linker.function(delivery.render_options)
                settings = {name: value for name, value in config.items() if name in delivery.RENDER_BINDING_SETTINGS}
                lines = [f'entry = {bind}({{**{settings!r}, "output_file": str({file_parameter})}}, {self.profile!r})']
            lines.extend([f'destination = {resolve_output}(entry["path"], output_dir, input_dir, use_workflow_output_paths)',
                     f'paths = {function}({frame}, destination, entry, '
                     'workflow_base=input_dir if use_workflow_output_paths else None)'])
            if config.get('_track_email_outputs'):
                lines.extend(['if len(paths) == 1:',
                              '    email_outputs[os.path.normcase(os.path.normpath(entry["path"]))] = next(iter(paths))'])
            return [*lines, 'return None']
        if kind == 'Email':
            from alteryx2python.generator.config_extractor import validate_delivery_config

            validation = validate_delivery_config(kind, config, self.profile)
            if validation["requires_profile"]:
                raise UnsupportedLowering("Email requires explicit html-draft-v1 or html-smtp-v1 profile")
            if validation["defects"]:
                raise UnsupportedLowering("; ".join(issue["detail"] for issue in validation["defects"]))
            send = self.linker.function(delivery.deliver_native_email)
            queue = self.linker.function(delivery.queue_email_delivery)
            spec = {key: value for key, value in config.items() if key not in {"base_dir", "expected_output_schema"}}
            draft = f'output_dir / {"email-" + node.node_id + ".eml"!r}' if self.profile == delivery.PROFILE else "None"
            subject = spec.pop('_email_subject', None)
            settings = repr(spec) if subject is None else f'{{**{spec!r}, "subject": str({subject})}}'
            return [f"snapshot = {frame}.copy()",
                    f"{queue}(email_queue, lambda: {send}(snapshot, {settings}, {self.profile!r}, "
                    f"input_dir, output_dir, destination={draft}, attachment_aliases=email_outputs))", "return None"]
        raise UnsupportedLowering(f'No deterministic template for {kind}')

    def _batch_effect_body(self, node, arguments):
        from alteryx2python.app_bindings import apply_macro_input_field_map

        child, controls, decoded, boundaries, stack = self.effect_batches[id(node)]
        node_cfg = node.config.get("normalized", node.config)
        control_anchor = node_cfg.get("control_anchor") or ("Control" if "Control" in arguments else controls[0])
        if control_anchor not in arguments:
            raise UnsupportedLowering(f"Batch macro control input is missing: {control_anchor}")
        data_args = {key: value for key, value in arguments.items() if key != control_anchor}
        macro_inputs = {}
        mapped_inputs = []
        for boundary in child.nodes:
            if boundary.tool_type != "MacroInput":
                continue
            name = boundaries[boundary.node_id] or "Input"
            value = data_args.get(name)
            if value is None and len(data_args) == 1 and sum(n.tool_type == "MacroInput" for n in child.nodes) == 1:
                value = next(iter(data_args.values()))
            if value is None:
                raise UnsupportedLowering(f"Batch macro data input is missing: {name}")
            if field_map := decoded.input_field_maps.get(name):
                declared = boundary.config.get("normalized", boundary.config).get("fields", ())
                mapper = self.linker.function(apply_macro_input_field_map)
                value = f"{mapper}({value}, {field_map!r}, {declared!r})"
            param = "macro_input_" + boundary.node_id
            macro_inputs[boundary.node_id] = param
            mapped_inputs.append(f"{param}={value}")
        artifact = ReadablePythonGenerator().generate(
            child, answers=decoded.answers, delivery_profile=self.profile, _macro_inputs=macro_inputs,
            _macro_stack=stack, _dynamic_questions=set(controls),
        )
        control_names = {param["name"]: param["python_name"] for param in artifact.manifest["parameters"]}
        control_columns = [decoded.control_fields.get(name) for name in controls]
        if len(controls) == 1 and "control_field" in node_cfg:
            control_columns = [node_cfg["control_field"]]
        # Localize the already lowered body, not a second graph/expression runtime.
        tree = ast.parse(artifact.source)
        setup = [statement for statement in tree.body
                 if not isinstance(statement, ast.If)
                 and not (isinstance(statement, ast.ImportFrom) and statement.module == "__future__")
                 and not isinstance(statement, ast.Expr)]
        frame = arguments[control_anchor]
        options = ["input_dir", "allowed_commands", "command_working_dir",
                   "use_workflow_output_paths", "command_timeout_seconds", "skip_delay_commands", "as_of"]
        inputs = [*(f"{key}={key}" for key in options), *mapped_inputs,
                  "output_dir=None if use_workflow_output_paths else output_dir", "email_queue=email_queue",
                  "email_outputs=email_outputs"]
        inputs.append("**dict(zip(" + repr([control_names[key] for key in controls]) + ", values))")
        return [
            f"if len({frame}) == 0:",
            "    return None",
            f"columns = {control_columns!r}",
            f"if columns == [None] and len({frame}.columns) == 1:",
            f"    columns = list({frame}.columns)",
            f"if any(column not in {frame} for column in columns):",
            "    raise ValueError('Batch macro requires a valid control field for each parameter')",
            *ast.unparse(ast.Module(body=setup, type_ignores=[])).splitlines(),
            f"for values in {frame}[columns].itertuples(index=False, name=None):",
            f"    run_workflow({', '.join(inputs)})",
            "return None",
        ]

    def generate(self, workflow, *, answers=None, constants=None, parameter_mode='dynamic', delivery_profile=None,
                 log_event_ids=(), input_bindings=None, collect_expression_issues=False,
                 _macro_inputs=None, _macro_stack=(), _dynamic_questions=None):
        # Generator instances are reusable without leaking previous helpers/configuration.
        self.__init__()
        self.profile = delivery_profile
        from alteryx2python.generator.parameters import prepare_parameters, ParameterExpression
        from alteryx2python.runtime.executor import (
            _edge_connection_name, _next_input_anchor_name, _normalized_config, _topological_order, cancels_on_error,
        )
        from alteryx2python.runtime.scheduling import container_guards
        from alteryx2python.tools.registry import TOOL_REGISTRY
        original = deepcopy(workflow)
        if parameter_mode in {'dynamic', 'reusable'}:
            prepared, self.parameter_expressions, self.parameters = prepare_parameters(
                workflow, answers, constants, dynamic_questions=_dynamic_questions)
        elif parameter_mode == 'specialized':
            from alteryx2python.runtime.app_config import prepare_workflow
            prepared = prepare_workflow(deepcopy(workflow), answers, static=True)
        else:
            raise ValueError(f'Unknown parameter mode: {parameter_mode}')
        if parameter_mode == 'reusable':
            from alteryx2python.generator.reusable import ReusablePipeline, active_transform_graph, validate_runtime_variables

            prepared, omitted = active_transform_graph(prepared)
            unbound = prepared
        from alteryx2python.runtime.variables import bind_workflow_variables
        prepared = bind_workflow_variables(prepared, constants)
        if parameter_mode == 'reusable':
            validate_runtime_variables(unbound, prepared)
            self.reusable = ReusablePipeline(prepared, omitted)
        if input_bindings:
            if parameter_mode == 'reusable':
                raise UnsupportedLowering('Pass input paths when running the reusable script')
            from alteryx2python.input_bindings import apply_input_bindings

            apply_input_bindings(prepared, input_bindings)
            for key in ('parameter_bindings', 'action_bindings'):
                prepared.metadata[key] = [
                    item for item in prepared.metadata.get(key, [])
                    if item['kind'] != 'file' or item['node_id'] not in input_bindings
                ]
        reserved_parameters = {'input_dir', 'output_dir', 'allowed_commands', 'event_working_dir', 'command_working_dir',
            'checkpoints', 'config', 'inputs', 'context', 'pd', 'math', 'warnings', 're', 'html', 'os', 'hashlib', 'mimetypes', 'shlex', 'shutil',
            'subprocess', 'argparse', 'logging', 'log_run', 'workflow_error', 'workflow_log', 'as_of', 'deferred_messages',
            'bounded_text', 'nullable_integer', 'declare_field', 'workflow_warnings', 'workflow_errors', 'command_error',
            'use_workflow_output_paths', 'command_timeout_seconds', 'skip_delay_commands', 'email_queue', 'email_outputs'}
        import builtins
        reserved_parameters.update(dir(builtins))
        if self.reusable:
            reserved_parameters.update(self.reusable.reserved_names | {'transform', 'bindings'})
        for parameter in self.parameters:
            base = identifier(parameter['name'])
            if base in reserved_parameters or base.endswith('_frame'):
                base += '_input'
            name, suffix = base, 1
            while name in reserved_parameters:
                suffix += 1
                name = f'{base}_{suffix}'
            reserved_parameters.add(name)
            parameter['python_name'] = name
            self.parameter_names[parameter['name']] = name
        workflow = self._expand_macros(prepared, _macro_stack)
        bindings_by_id = {}
        self.parameter_names['__as_of__'] = 'as_of'
        for binding in prepared.metadata.get('action_bindings', ()):
            if binding['kind'] != 'expression':
                bindings_by_id.setdefault(binding['node_id'], []).append(binding)
        dynamic_containers = {node_id for node_id, bindings in bindings_by_id.items()
                              if any(binding['kind'] == 'disabled' for binding in bindings)}
        has_email = any(node.tool_type in {'Email', 'MacroBatchEffect'} for node in workflow.nodes)
        from alteryx2python.runtime.executor import workflow_uses_amp

        sort_summary_groups = not workflow_uses_amp(prepared.source_xml)
        for node in workflow.nodes:
            if node.node_id in dynamic_containers:
                node.config.get('normalized', node.config)['disabled'] = False
        by_id = {node.node_id: node for node in workflow.nodes}
        has_messages = any(node.tool_type == 'Message' for node in workflow.nodes)
        stop_on_error = cancels_on_error(prepared.source_xml)
        continue_after_append_error = not stop_on_error and any(
            node.tool_type == 'AppendFields' and str(_normalized_config(node).get('cartesian_mode', 'Error')).casefold() == 'error'
            for node in workflow.nodes
        )
        if self.reusable and continue_after_append_error:
            raise UnsupportedLowering('Reusable single-file export cannot preserve AppendFields output writes with CancelOnError=False. Use package export.')
        continue_after_command_error = not stop_on_error and any(node.tool_type == 'RunCommand' for node in workflow.nodes)
        continue_after_message_error = not stop_on_error and any(
            node.tool_type == 'Message' and (node.config.get('normalized', node.config).get('type') or '').lower() in {'error', 'errorstop'}
            for node in workflow.nodes
        )
        possibly_missing_outputs = set()
        order = _topological_order(workflow.nodes, workflow.edges)
        if self.reusable:
            self.reusable.validate_order(order)
        shared_group_keys = {}
        for edge in workflow.edges:
            source, sink = by_id[edge.source_node_id], by_id[edge.target_node_id]
            if source.tool_type != 'Summarize' or sink.tool_type != 'Sort' or {source.node_id, sink.node_id} & bindings_by_id.keys():
                continue
            source_config = source.config.get('normalized', source.config)
            sink_config = sink.config.get('normalized', sink.config)
            group_fields = [field for field in source_config.get('summarize_fields', []) if field['action'] == 'GroupBy']
            groups = [field['field'] for field in group_fields]
            columns = [field.get('rename') or field['field'] for field in source_config.get('summarize_fields', [])]
            if (groups and len(columns) == len(set(columns))
                    and all(not field.get('rename') or field['rename'] == field['field'] for field in group_fields)
                    and groups == [field['field'] for field in sink_config.get('sort_fields', [])]):
                key_name = identifier('summary_group_keys_' + source.node_id).upper()
                self.linker.definitions[key_name] = f'{key_name} = {groups!r}'
                shared_group_keys.update({source.node_id: key_name, sink.node_id: key_name})
        variables = {}
        native_python_functions = set()
        used_names = {'run_workflow', 'transform'}
        calls = [
            '    ' + emit_action_code(validation, self.parameter_names, self.linker)
            for validation in prepared.metadata.get('action_validations', ())
        ]
        issues = []
        for node_id in order:
            call_start = len(calls)
            node = by_id[node_id]
            if node.metadata.get('saved_metadata_placeholder'):
                continue
            config = deepcopy(_normalized_config(node))
            config.update(node_id=node_id, source_tool_id=node.source_tool_id,
                          expected_output_schema=node.expected_output_schema)
            if node_id in shared_group_keys:
                config['_shared_group_keys'] = shared_group_keys[node_id]
            arguments, input_vars, connection_names = {}, {}, {}
            python_input_edges = {}
            for edge in workflow.edges:
                if edge.target_node_id != node_id:
                    continue
                anchor = _next_input_anchor_name(arguments, edge.target_anchor)
                arguments[anchor] = identifier(anchor) + '_frame'
                input_vars[anchor] = variables.get((edge.source_node_id, edge.source_anchor), 'missing_input')
                if node.tool_type == 'JupyterCode':
                    python_input_edges[anchor] = edge
                connection_name = _edge_connection_name(edge)
                if connection_name:
                    connection_names[anchor] = connection_name
            if connection_names:
                config['input_connection_names'] = connection_names
            annotation = node.metadata.get('annotation', {}).get('Name', '')
            if isinstance(annotation, dict):
                annotation = annotation.get('text', '')
            roles = {'DbFileInput': 'load_data', 'TextInput': 'reference_data', 'Select': 'select_fields',
                     'Formula': 'calculate_fields', 'Filter': 'filter_rows', 'Sort': 'sort_rows',
                     'Summarize': 'summarize_rows', 'MacroBoundaryInput': 'macro_input',
                     'MacroOutput': 'macro_output', 'MacroResult': 'macro_result'}
            if node.tool_type == 'Formula':
                fields = [field['field'] for field in config.get('formula_fields', []) if field.get('enabled', True)]
                roles['Formula'] = 'calculate_' + '_and_'.join(fields[:2]) if fields else 'calculate_fields'
            elif node.tool_type == 'Select':
                fields = [field.get('rename') or field['source'] for field in config.get('select_fields', []) if field.get('selected', True) and field.get('source') != '*Unknown']
                roles['Select'] = 'select_' + '_and_'.join(fields[:2]) if fields else 'select_fields'
            elif node.tool_type in {'Sort', 'Rank'}:
                fields = [field['field'] for field in config.get('sort_fields', [])]
                roles[node.tool_type] = node.tool_type.lower() + '_by_' + '_and_'.join(fields[:2])
            elif node.tool_type == 'Summarize':
                fields = [field['field'] for field in config.get('summarize_fields', []) if field.get('action') == 'GroupBy']
                roles['Summarize'] = 'summarize_by_' + '_and_'.join(fields[:2]) if fields else 'summarize_rows'
            base_name = identifier(annotation or roles.get(node.tool_type, node.tool_type))
            prefix = 'python_' if node.tool_type == 'JupyterCode' else '_operation_'
            name, suffix = prefix + base_name, 1
            while name in used_names:
                suffix += 1
                name = f'{prefix}{base_name}_{suffix}'
            used_names.add(name)
            if node.tool_type == 'JupyterCode':
                native_python_functions.add(name)
            try:
                metadata = TOOL_REGISTRY.get(node.tool_type) if node.tool_type not in {'MacroResult', 'MacroBoundaryInput', 'MacroBatchEffect'} else None
                outputs = tuple(anchor.name for anchor in node.output_anchors) if node.tool_type in {'MacroResult', 'MacroBatchEffect', 'ControlContainer', 'DateTimeNow'} else (
                    ('Output',) if node.tool_type in {'MacroBoundaryInput', 'MacroInput'} else metadata.output_anchors)
                if node.tool_type in BARRIER_TYPES | {'CReWEnsureFields', 'FrequencyTable'}:
                    outputs = tuple(ordered_anchors(
                        anchor.name for anchor in node.output_anchors
                        if node.tool_type != 'FrequencyTable' or anchor.name in FREQUENCY_OUTPUTS
                    )) or ('Output',)
                runtime_arguments = (['as_of'] if node.tool_type in {'DateTimeNow', 'Formula', 'Filter', 'GenerateRows', 'MultiFieldFormula', 'MultiRowFormula', 'Message'} else
                    ['input_dir'] if node.tool_type in {'DbFileInput', 'DynamicInput', 'BlobInput'} else
                    ['input_dir', 'output_dir', 'use_workflow_output_paths'] if node.tool_type == 'BlobOutput' else
                    ['input_dir', 'command_working_dir', 'allowed_commands', 'command_timeout_seconds',
                     'skip_delay_commands'] if node.tool_type == 'RunCommand' else
                    ['output_dir'] if node.tool_type in {'DbFileOutput', 'Email', 'PortfolioComposerRender'} else [])
                if node.tool_type in {'DbFileOutput', 'PortfolioComposerRender'}:
                    runtime_arguments.extend(['input_dir', 'use_workflow_output_paths'])
                if node.tool_type == 'AppendFields' and not stop_on_error:
                    config['_cancel_on_error'] = False
                    if str(config.get('cartesian_mode', 'Error')).casefold() == 'error':
                        runtime_arguments.append('workflow_errors')
                if node.tool_type == 'Message':
                    config['_cancel_on_error'] = stop_on_error
                    if continue_after_message_error and (config.get('type') or '').lower() in {'error', 'errorstop'}:
                        runtime_arguments.append('workflow_errors')
                    parent = node.config.get('container_id')
                    while parent:
                        container = by_id[parent]
                        if container.tool_type == 'ControlContainer' and any(
                            edge.source_node_id == parent and edge.source_anchor == 'Log' for edge in workflow.edges
                        ):
                            raise UnsupportedLowering('Message in a connected Control Container log requires a dedicated template')
                        parent = container.config.get('container_id')
                    runtime_arguments.append('deferred_messages')
                parameter_names = set()
                def collect_parameters(value):
                    from dataclasses import fields, is_dataclass
                    if isinstance(value, ParameterExpression):
                        parameter_names.add(self.parameter_names[value.name])
                    elif is_dataclass(value):
                        for field in fields(value):
                            collect_parameters(getattr(value,field.name))
                    elif isinstance(value,list):
                        for item in value:
                            collect_parameters(item)
                for (parameter_node,_), expression in self.parameter_expressions.items():
                    if parameter_node == node_id:
                        collect_parameters(expression)
                self.current_parameter_names = {} if node.metadata.get('macro_parent') else self.parameter_names
                def collect_question_fields(value):
                    if isinstance(value, str):
                        for question, python_name in self.current_parameter_names.items():
                            if f'[Question.{question}]' in value or f'[%Question.{question}%]' in value:
                                parameter_names.add(python_name)
                    elif isinstance(value, dict):
                        for item in value.values():
                            collect_question_fields(item)
                    elif isinstance(value, list):
                        for item in value:
                            collect_question_fields(item)
                collect_question_fields(config)
                bindings = bindings_by_id.get(node_id, ())
                from alteryx2python.generator.action_bindings import BindingExpression

                for binding in bindings:
                    code = emit_action_code(binding['expression'], self.parameter_names, self.linker)
                    parameter_names.update(self.parameter_names[key]
                                           for key in BindingExpression.from_dict(binding['expression']).parameters)
                    if binding['kind'] == 'file':
                        config['_file_parameter'] = code
                    elif binding['kind'] == 'file_format':
                        raise UnsupportedLowering("FileFormat Actions require a generated modular package")
                    elif binding['kind'] == 'cell':
                        config.setdefault('_cell_parameters', {})[':'.join(map(str, binding['path'][1:]))] = code
                    elif binding['kind'] == 'disabled':
                        config['_disabled_parameter'] = code
                    elif binding['kind'] == 'command':
                        config.setdefault('_command_parameters', {})[binding['path'][0]] = code
                    elif binding['kind'] == 'option' and node.tool_type == 'Email' and binding['path'] == ['subject']:
                        config['_email_subject'] = code
                if node.tool_type == 'Email':
                    runtime_arguments.extend(['input_dir', 'email_queue', 'email_outputs'])
                elif (has_email or _macro_stack) and node.tool_type in {'DbFileOutput', 'PortfolioComposerRender'}:
                    config['_track_email_outputs'] = True
                    runtime_arguments.append('email_outputs')
                    self.linker.imports.add('import os')
                elif node.tool_type == 'MacroBatchEffect':
                    runtime_arguments.extend(['input_dir', 'output_dir', 'allowed_commands', 'command_working_dir',
                                              'use_workflow_output_paths', 'command_timeout_seconds',
                                              'skip_delay_commands', 'as_of', 'email_queue', 'email_outputs'])
                elif _macro_inputs and node_id in _macro_inputs:
                    runtime_arguments.append(_macro_inputs[node_id])
                runtime_arguments.extend(sorted(parameter_names))
                if self.reusable:
                    self.reusable.bind_io(config, node_id, runtime_arguments)
                    if node.tool_type == 'DateTimeNow':
                        self.reusable.needs_clock = True
                from alteryx2python.generator.native_io import lower_io
                self.current_constants = node.metadata.get('workflow_constants', prepared.metadata.get('workflow_constants', {}))
                from alteryx2python.generator.native_tabular import lower_tabular
                from alteryx2python.generator.native_relational import lower_relational
                from alteryx2python.generator.native_reshape import lower_reshape
                aliases = {}
                if node.tool_type == 'JupyterCode':
                    from alteryx2python.generator.python_tool import (
                        lower_python_script, saved_python_script, skipped_python_outputs,
                    )

                    connected = {edge.source_anchor for edge in workflow.edges if edge.source_node_id == node_id}
                    if None in container_guards(node, by_id, workflow.edges, dynamic_containers=dynamic_containers):
                        body, outputs = ['return None'], skipped_python_outputs(connected)
                    else:
                        body, outputs = lower_python_script(
                            saved_python_script(config), arguments, self.current_constants, self.linker,
                            input_edges=python_input_edges,
                        )
                    aliases = python_anchor_aliases(outputs, connected, node_id)
                elif node.tool_type == 'LockInInput':
                    body = lower_action_sqlite(config, bindings, self.parameter_names, self.linker)
                elif node.tool_type == 'MacroBatchEffect':
                    body = self._batch_effect_body(node, arguments)
                elif _macro_inputs and node_id in _macro_inputs:
                    body = [f'return {_macro_inputs[node_id]}.copy()']
                else:
                    frame = next(iter(arguments.values()), None)
                    body = lower_action_tabular(self, node.tool_type, config, frame, bindings, self.parameter_names,
                                                sort_groups=sort_summary_groups)
                    if body is None:
                        body = lower_io(node.tool_type, config, frame, self)
                if node.tool_type == "Summarize":
                    config["sort_groups"] = sort_summary_groups
                if body is None:
                    body = lower_tabular(self, node.tool_type, config, next(iter(arguments.values()), None))
                if body is None:
                    join_selection = None
                    if node.tool_type == "Join" and any(binding["path"][0] == "select_fields" for binding in bindings):
                        join_selection = action_configuration(
                            config, "select_fields", bindings, self.parameter_names, self.linker,
                        )
                    body = lower_relational(self, node.tool_type, config, arguments, join_selection=join_selection)
                if body is None:
                    body = lower_reshape(self, node.tool_type, config, next(iter(arguments.values()), None))
                if body is not None:
                    parameters = ', '.join(arguments.values())
                    signature = parameters + ((', ' if parameters else '') + '*, ' + ', '.join(runtime_arguments) if runtime_arguments else '')
                    self.functions.append(f'def {name}({signature}):\n' + textwrap.indent('\n'.join(body), '    '))
                    template_hash = hashlib.sha256((inspect.getsource(lower_io) + inspect.getsource(lower_tabular) + inspect.getsource(lower_relational) + inspect.getsource(lower_reshape)).encode()).hexdigest()
                elif node.tool_type in SOURCE_TEMPLATES or (metadata is not None and node.tool_type not in SPECIAL_TEMPLATES and metadata.execution_profile != 'unavailable'):
                    function = inspect.unwrap(metadata.function)
                    if function.__module__.endswith(('.baseline', '.unavailable', '.reporting')):
                        raise UnsupportedLowering('Metadata/passthrough implementation is not an executable template')
                    source = textwrap.dedent(inspect.getsource(function))
                    tree = strip_annotations(ast.parse(source).body[0])
                    tree.name, tree.decorator_list = name, []
                    tracing = RemoveTracing()
                    tree = tracing.apply(tree)
                    tree.args = ast.arguments(posonlyargs=[], args=[ast.arg(value) for value in arguments.values()],
                        kwonlyargs=[ast.arg(value) for value in runtime_arguments],
                        kw_defaults=[None for value in runtime_arguments], defaults=[], vararg=None, kwarg=None)
                    overrides = {}
                    if node.tool_type in {'DbFileInput', 'DbFileOutput'}:
                        overrides['base_dir'] = ast.parse('str(input_dir)' if node.tool_type == 'DbFileInput' else 'str(output_dir)', mode='eval').body
                        raw_file = str(config.get('file', ''))
                        path, separator, selector = raw_file.partition('|||')
                        if node.tool_type == 'DbFileOutput':
                            expression = f'str(output_dir / {Path(path).name!r})'
                            if separator:
                                expression += f' + {separator + selector!r}'
                            overrides['file'] = ast.parse(expression, mode='eval').body
                        else:
                            from alteryx2python.generator.native_io import _portable_input

                            configured_path = _portable_input(
                                path, config.get('base_dir'), explicit_binding=bool(config.get('explicit_input_binding')),
                            )
                            overrides['file'] = ast.Constant(configured_path + separator + selector)
                    tree = _Specialize(config, arguments, overrides).visit(tree)
                    # Return ordinary dataframes/tuples rather than runtime anchor objects.
                    tree = _ReturnFrames(outputs).visit(tree)
                    tree = simplify_template(tree)
                    namespace = {**function.__globals__, **inspect.getclosurevars(function).nonlocals, **tracing.globals()}
                    tree = self.linker.bind_globals(tree, namespace)
                    tree = simplify_template(tree)
                    self.functions.append(ast.unparse(ast.fix_missing_locations(tree)))
                    template_hash = hashlib.sha256(source.encode()).hexdigest()
                else:
                    body = self._special_body(node, config, arguments, outputs)
                    parameters = ', '.join(arguments.values())
                    signature = parameters + ((', ' if parameters else '') + '*, ' + ', '.join(runtime_arguments) if runtime_arguments else '')
                    self.functions.append(f'def {name}({signature}):\n' + textwrap.indent('\n'.join(body), '    '))
                    template_hash = hashlib.sha256(inspect.getsource(type(self)._special_body).encode()).hexdigest()
                variable_name = name.removeprefix('_operation_')
                node_vars = [variable_name + (('' if variable_name.endswith('_data') else '_data') if len(outputs) == 1 else '_' + {'True': 'matched', 'False': 'unmatched'}.get(anchor, identifier(anchor))) for anchor in outputs]
                node_vars = [variable + '_result' if variable in reserved_parameters else variable for variable in node_vars]
                for anchor, variable in zip(outputs, node_vars):
                    variables[node_id, anchor] = variable
                for alias, canonical in aliases.items():
                    variables[node_id, alias] = variables[node_id, canonical]
                args = ', '.join(input_vars.values())
                kwargs = ', '.join(f'{value}={value}' for value in runtime_arguments)
                call = f'{name}(' + ', '.join(value for value in [args, kwargs] if value) + ')'
                calls.append('    # ' + node.tool_type + ' / source node ' + node_id)
                guards = container_guards(node, by_id, workflow.edges, dynamic_containers=dynamic_containers)
                conditions = ['False' if guard is None else f'len({variables[guard]}.index) > 0' for guard in guards]
                missing_inputs = sorted((set(input_vars.values()) | {variables[guard] for guard in guards if guard is not None}) & possibly_missing_outputs)
                parent = node.config.get('container_id')
                while parent:
                    for binding in bindings_by_id.get(parent, ()):
                        if binding['kind'] == 'disabled':
                            test = emit_action_code(binding['expression'], self.parameter_names, self.linker)
                            conditions.append(f'not ({test})')
                    parent = by_id[parent].config.get('container_id')
                start = len(calls)
                if conditions:
                    condition = ' and '.join(conditions)
                    calls.append('    if ' + condition + ':')
                    calls.append('        ' + (', '.join(node_vars) + ' = ' if node_vars else '') + call)
                    if node_vars:
                        calls.append('    else:')
                        empty = next(iter(input_vars.values()), None)
                        if node.tool_type == 'Select' and empty:
                            empty_args = ', '.join(f'{value}.iloc[:0].copy()' for value in input_vars.values())
                            calls.append('        ' + ', '.join(node_vars) + ' = ' + name + '('
                                         + ', '.join(value for value in [empty_args, kwargs] if value) + ')')
                        else:
                            from alteryx2python.generator.native_fields import empty_frame
                            for variable in node_vars:
                                calls.extend('        ' + line for line in empty_frame(self, node.tool_type, config, empty, node.expected_output_schema, variable))
                else:
                    calls.append('    ' + (', '.join(node_vars) + ' = ' if node_vars else '') + call)
                if continue_after_command_error and node.tool_type == 'RunCommand':
                    self.linker.imports.add('from subprocess import CalledProcessError, TimeoutExpired')
                    calls[start:] = ['    try:', *['    ' + line for line in calls[start:]],
                                     '    except (CalledProcessError, TimeoutExpired, FileNotFoundError) as command_error:',
                                     '        workflow_errors.append(command_error)',
                                     *[f'        {variable} = None' for variable in node_vars]]
                    possibly_missing_outputs.update(node_vars)
                if missing_inputs:
                    test = ' and '.join(f'{variable} is not None' for variable in missing_inputs)
                    calls[start:] = ['    if ' + test + ':', *['    ' + line for line in calls[start:]]]
                    if node_vars:
                        calls.extend(['    else:', *[f'        {variable} = None' for variable in node_vars]])
                    possibly_missing_outputs.update(node_vars)
                checkpoint = '{' + ', '.join(f'{anchor!r}: {variable}.copy()' for anchor, variable in zip(outputs, node_vars)) + '}'
                if possibly_missing_outputs.intersection(node_vars):
                    available = ' and '.join(f'{variable} is not None' for variable in node_vars)
                    checkpoint = f'{checkpoint} if {available} else {{}}'
                calls.extend(['    if checkpoints is not None:', f'        checkpoints[{node_id!r}] = {checkpoint}'])
                self.mapping.append({'node_id': node_id, 'source_tool_id': node.source_tool_id,
                    'tool_type': node.tool_type, 'function': name, 'template_sha256': template_hash,
                    'inputs': dict(input_vars), 'variables': dict(zip(outputs, node_vars)),
                    'template_version': TEMPLATE_VERSION, 'outputs': list(outputs), 'config_sha256': hashlib.sha256(json.dumps(config, sort_keys=True, default=str).encode()).hexdigest()})
                if self.reusable:
                    self.reusable.partition(node_id, calls, call_start, input_vars, node_vars)
            except (UnsupportedLowering, UnsupportedExpressionError, KeyError, ValueError) as exc:
                from alteryx2python.diagnostics import PYTHON_CALL_EVIDENCE

                if isinstance(exc, UnsupportedExpressionError) and not collect_expression_issues:
                    raise
                issue = {'node_id': node_id, 'tool_type': node.tool_type, 'reason': str(exc)}
                issue.update({key: value for key in PYTHON_CALL_EVIDENCE
                              if (value := getattr(exc, key, None)) is not None})
                if parent := node.metadata.get('macro_parent'):
                    issue.update(node_id=node.source_tool_id, macro_call_path=parent.split('__'),
                                 macro_chain=node.metadata['macro_definition_chain'], source=node.metadata['macro_source'])
                issues.append(issue)
        if issues:
            error = UnsupportedLowering(json.dumps({'status': 'blocked', 'nodes': issues}, indent=2))
            error.issues = issues
            raise error
        self.linker.imports.add('from pathlib import Path')
        header = '"""Editable Python generated with deterministic templates. See the sidecar manifest."""\n'
        private_signature = ""
        if _macro_stack:
            private_signature = ''.join(f', {key}' for key in (_macro_inputs or {}).values())
        if has_email or _macro_stack:
            private_signature += ', email_queue=None, email_outputs=None'
        parameter_signature = ''.join(f', {item["python_name"]}={item["default"]!r}' for item in self.parameters)
        pipeline = ('\n\ndef run_workflow(*, input_dir=None, output_dir=None, allowed_commands=(), '
                    'event_working_dir=None, command_working_dir=None, checkpoints=None, as_of=None, '
                    'use_workflow_output_paths=False, command_timeout_seconds=30, skip_delay_commands=False'
                    + parameter_signature + private_signature + '):\n')
        self.linker.imports.add("from datetime import datetime as _RunClock")
        pipeline += '    as_of = as_of or _RunClock.now().isoformat()\n'
        pipeline += '    if use_workflow_output_paths and output_dir is not None:\n'
        pipeline += '        raise ValueError("Choose workflow output paths or an isolated output directory")\n'
        pipeline += '    input_dir = Path(input_dir or Path(__file__).resolve().parent).resolve()\n'
        pipeline += '    output_dir = Path(output_dir or Path(__file__).resolve().parent / "output").resolve()\n'
        pipeline += '    if not use_workflow_output_paths:\n'
        pipeline += '        output_dir.mkdir(parents=True, exist_ok=True)\n'
        if has_messages:
            pipeline += '    deferred_messages = []\n'
            calls.extend(['    for emit in deferred_messages:', '        emit()'])
        if continue_after_command_error or continue_after_message_error or continue_after_append_error:
            pipeline += '    workflow_errors = []\n'
            calls.extend([
                '    if workflow_errors:',
                '        workflow_errors[0]._alteryx_run_errors = tuple(map(str, workflow_errors))',
                '        raise workflow_errors[0]',
            ])
        if has_email or _macro_stack:
            from alteryx2python.tools.delivery import flush_email_deliveries

            if not _macro_stack:
                pipeline += '    email_queue = []\n'
                pipeline += '    email_outputs = {}\n'
                flush = self.linker.function(flush_email_deliveries)
                calls.append(f'    {flush}(email_queue)')
        for item in self.parameters:
            name = item['python_name']
            from alteryx2python.generator.parameters import validation_lines
            if item['kind'] == 'NumericUpDown':
                self.linker.imports.add('import math')
            elif item['kind'] == 'Date':
                self.linker.imports.add('from datetime import date')
            pipeline += textwrap.indent('\n'.join(validation_lines(item, name)), '    ') + '\n'
        from alteryx2python.workflow_events import workflow_events, attachment_bindings, attachment_output, bind_logging_events
        from alteryx2python.workflow_logging import configure_workflow_logging, start_workflow_log, emit_workflow_log
        from alteryx2python.tools.delivery import run_checked_command, deliver_event_email, PROFILE
        from alteryx2python.runtime.variables import resolve_variable_tokens, TOKEN
        raw_events = bind_logging_events(workflow_events(original.source_xml), log_event_ids)
        has_log = any(event.get('kind') == 'logging' for event in raw_events)
        event_constants = prepared.metadata.get('workflow_constants', {})
        events = resolve_variable_tokens(raw_events, event_constants)
        event_outputs = attachment_bindings(workflow, redirect_sinks=True)
        if events:
            def event_value(value):
                pieces, start = [], 0
                for match in TOKEN.finditer(value):
                    question = match.group(2) if match.group(1).casefold() == 'question' else None
                    if question not in self.parameter_names:
                        continue
                    pieces.extend([repr(resolve_variable_tokens(value[start:match.start()], event_constants)),
                                   f'str({self.parameter_names[question]})'])
                    start = match.end()
                pieces.append(repr(resolve_variable_tokens(value[start:], event_constants)))
                return ' + '.join(pieces)
            def event_calls(timings, success=False, error='None'):
                result = []
                for event in raw_events:
                    timing = event['when']
                    condition = ('bool(workflow_warnings)' if timing in {'warnings', 'failure_or_warnings'} else
                                 'not workflow_warnings' if timing == 'clean_success' else None)
                    if timing not in timings and not (success and condition):
                        continue
                    if event.get('kind') == 'logging':
                        function = self.linker.function(emit_workflow_log)
                        error = 'None' if success else 'workflow_error'
                        call = (f'{function}(log_run, {Path(original.source_file).stem!r}, {event["id"]!r}, '
                                f'input_dir, len(workflow_warnings), {int(not success)}, {error})')
                    elif event.get('kind') == 'email':
                        from alteryx2python.generator.config_extractor import validate_event_email

                        validation = validate_event_email(event, delivery_profile)
                        if validation["requires_profile"]:
                            raise UnsupportedLowering('Email events require an explicit html-draft-v1 or html-smtp-v1 profile')
                        if validation["defects"]:
                            raise UnsupportedLowering("; ".join(issue["detail"] for issue in validation["defects"]))
                        function = self.linker.function(deliver_event_email)
                        arguments = ', '.join(event_value(event[key]) for key in ('sender', 'recipient', 'subject', 'body'))
                        attachments = []
                        for item in event['attachments']:
                            resolved = resolve_variable_tokens(item, event_constants)
                            produced = attachment_output(resolved, event_outputs)
                            dynamic = any(match.group(1).casefold() == 'question' and match.group(2) in self.parameter_names
                                          for match in TOKEN.finditer(item))
                            value = event_value(item)
                            path = 'input_dir / (' + value + ')'
                            if dynamic:
                                for sink in workflow.nodes:
                                    settings = sink.config.get('normalized', sink.config)
                                    if sink.tool_type == 'DbFileOutput':
                                        source = repr(str(settings.get('file', '')).partition('|||')[0])
                                        binding = next((binding for binding in prepared.metadata.get('parameter_bindings', [])
                                            if binding['node_id'] == sink.node_id and binding['kind'] == 'file'), None)
                                        if binding:
                                            source = self.parameter_names[binding['name']]
                                    elif sink.tool_type == 'PortfolioComposerRender':
                                        source = repr(settings.get('output_file') or 'report.html')
                                    else:
                                        continue
                                    path = f'(output_dir / Path({source}).name if input_dir / Path({value}) == input_dir / Path({source}) else {path})'
                            elif produced:
                                path = f'output_dir / {produced!r}'
                            attachments.append(path)
                        attachments = '[' + ', '.join(attachments) + ']'
                        destination = f'output_dir / {"event-" + event["id"] + ".eml"!r}' if delivery_profile == PROFILE else 'None'
                        options = ', '.join(event_value(event[key]) for key in ('host', 'port', 'security'))
                        call = (
                            f'{function}({arguments}, {attachments}, {destination}, {options}, '
                            f'{event["authentication"]!r}, {event_value(event["username"])}, '
                            f'workflow_name={Path(original.source_file).stem!r}, working_dir=event_working_dir or input_dir, '
                            f'warnings=[item.message for item in workflow_warnings], error={error})'
                        )
                    else:
                        command = self.linker.function(run_checked_command)
                        program = event_value(event['program'])
                        resolved = f'(str(input_dir / ({program})) if (input_dir / ({program})).is_file() else ({program}))'
                        call = f'{command}({resolved}, {event_value(event["arguments"])}, event_working_dir or input_dir / ({event_value(event["working_dir"])}), None, "", "", allowed_commands, {event["timeout"]!r})'
                    result.append(('if ' + condition + ':\n    ' if condition and timing not in timings else '') + call)
                return result
            self.linker.imports.add('import warnings')
            if has_log:
                start = self.linker.function(start_workflow_log)
                pipeline += f'    log_run = {start}()\n'
            pipeline += '    try:\n'
            pipeline += '        with warnings.catch_warnings(record=True) as workflow_warnings:\n'
            pipeline += '            warnings.simplefilter("always", RuntimeWarning)\n'
            pipeline += textwrap.indent('\n'.join(event_calls({'before'})), '            ') + '\n'
            pipeline += textwrap.indent('\n'.join(calls), '        ') + '\n'
            pipeline += '    except Exception as workflow_error:\n'
            pipeline += textwrap.indent('\n'.join(event_calls({'failure', 'after', 'failure_or_warnings'}, error='workflow_error') + ['raise']), '        ') + '\n'
            pipeline += '    else:\n'
            pipeline += textwrap.indent('\n'.join(event_calls({'success', 'after'}, success=True) + ['pass']), '        ') + '\n'
        else:
            pipeline += '\n'.join(calls) + '\n'
        pipeline += '    return output_dir\n'
        log_config = self.linker.function(configure_workflow_logging) if has_log else None
        main = ('\n\nif __name__ == "__main__":\n    import argparse\n'
            '    parser = argparse.ArgumentParser(description="Run the migrated Python workflow")\n'
            '    parser.add_argument("--input-dir", type=Path)\n'
            '    parser.add_argument("--output-dir", type=Path)\n'
            '    parser.add_argument("--use-workflow-output-paths", action="store_true")\n'
            '    parser.add_argument("--event-working-dir", type=Path)\n'
            '    parser.add_argument("--command-working-dir", type=Path)\n'
            '    parser.add_argument("--command-timeout-seconds", type=float, default=30)\n'
            '    parser.add_argument("--skip-delay-commands", action="store_true")\n'
            '    parser.add_argument("--allow-command", action="append", default=[])\n'
            '    parser.add_argument("--as-of")\n'
            + ('    parser.add_argument("--workflow-log", type=Path)\n'
               '    parser.add_argument("--workflow-log-columns", type=Path)\n' if has_log else '')
            + ''.join(f'    parser.add_argument("--{item["python_name"].replace("_","-")}", type={"float" if item["kind"] == "NumericUpDown" else "str"}, default={item["default"]!r})\n' for item in self.parameters)
            + '    args = parser.parse_args()\n'
            + ('    import logging\n    logging.basicConfig(level=logging.INFO)\n' if has_messages else '')
            + (f'    {log_config}(args.workflow_log, args.workflow_log_columns)\n' if has_log else '')
            + '    print(run_workflow(input_dir=args.input_dir, output_dir=args.output_dir, event_working_dir=args.event_working_dir, command_working_dir=args.command_working_dir, allowed_commands=args.allow_command, as_of=args.as_of, use_workflow_output_paths=args.use_workflow_output_paths'
            + ', command_timeout_seconds=args.command_timeout_seconds, skip_delay_commands=args.skip_delay_commands'
            + ''.join(f', {item["python_name"]}=args.{item["python_name"]}' for item in self.parameters) + '))\n')
        entry_points = self.reusable.render(calls, self.parameters, self.linker) if self.reusable else pipeline + main
        source = header + self.linker.render() + '\n\n' + '\n\n'.join(self.functions) + entry_points
        from alteryx2python.generator.business_source import assemble
        source, verification_source = assemble(source, self.mapping, native_python_functions)
        parsed_source = ast.parse(source)
        from alteryx2python.generator.business_source import validate_business_source
        validate_business_source(parsed_source, native_python_functions)
        for item in ast.walk(parsed_source):
            modules = [item.module or ''] if isinstance(item, ast.ImportFrom) else [alias.name for alias in item.names] if isinstance(item, ast.Import) else []
            if any(module.startswith(('alteryx2python', 'alteryx_runtime')) for module in modules):
                raise UnsupportedLowering('A project dependency remained in generated Python')
        forbidden = ('run_workflow_graph', 'WorkflowContext', 'NODE_DATA', 'EDGE_DATA', 'evaluate_expression', 'parse_expression')
        if any(token in source for token in forbidden):
            raise UnsupportedLowering('Opaque runtime or expression interpreter remained in generated source')
        lines = source.splitlines()
        for item in self.mapping:
            item['line'] = next(index + 1 for index, line in enumerate(lines) if line.startswith('def ' + item['function'] + '('))
        manifest = {'format_version': 1, 'template_version': TEMPLATE_VERSION,
            'workflow_id': original.workflow_id, 'source_sha256': original.source_hash,
            'generated_sha256': hashlib.sha256(source.encode()).hexdigest(),
            'delivery_profile': delivery_profile, 'bound_answers': {} if self.reusable else prepared.metadata.get('answers', {}),
            'parameter_mode': parameter_mode, 'constant_overrides': constants or {},
            'native_equivalence': 'unverified', 'python_differential': 'unverified',
            'helper_sha256': self.linker.digests, 'nodes': self.mapping}
        manifest['events'] = events
        if input_bindings:
            manifest['input_bindings'] = input_bindings
        manifest['workflow_constants'] = prepared.metadata.get('workflow_constants', {})
        manifest['parameters'] = [{key: value for key, value in item.items() if key != 'default'}
                                  for item in self.parameters] if self.reusable else self.parameters
        if self.reusable:
            manifest['reusable'] = self.reusable.manifest()
        manifest['verification_sha256'] = hashlib.sha256(verification_source.encode()).hexdigest()
        manifest['compiler_sha256'] = {name:hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                                       for name in ('readable.py','source_linker.py','parameters.py', 'native_io.py', 'native_tabular.py', 'native_relational.py', 'native_reshape.py', 'native_fields.py', 'business_source.py', 'reusable.py', 'partial_eval.py', 'python_tool.py')}
        package = Path(__file__).resolve().parents[1]
        compiler_paths = {Path(__file__).with_name(name).resolve() for name in manifest['compiler_sha256']}
        manifest['semantic_sha256'] = {path.relative_to(package).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                                       for path in sorted(package.rglob('*.py')) if path.resolve() not in compiler_paths}
        from alteryx2python.tools.field_contracts import DEFAULT_SIZES, INTEGER_BYTES, STRING_TYPES
        from alteryx2python.tools.rank import RANK_METHODS
        manifest['semantic_constants'] = {'field_default_sizes': dict(DEFAULT_SIZES), 'integer_bytes': dict(INTEGER_BYTES),
                                          'string_types': sorted(STRING_TYPES), 'rank_methods': dict(RANK_METHODS)}
        import pandas as pd
        import platform
        manifest['compiler_environment'] = {'python': platform.python_version(), 'pandas': pd.__version__}
        return ReadableArtifact(source, manifest, original, verification_source)
