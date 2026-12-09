"""Lower Python Tool boundary APIs without interpreting the configured program."""
from __future__ import annotations

import ast
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from alteryx2python.generator.source_linker import UnsupportedLowering


_PYTHON_OUTPUT_ANCHORS = ('Output', 'Output2', 'Output3', 'Output4', 'Output5')
_PYTHON_OUTPUT_PORTS = {
    'Output': 1,
    **{spelling: port for port in range(1, 6) for spelling in (str(port), f'Output{port}')},
}


def canonical_python_output_port(anchor_or_index: str | int) -> int | None:
    """Resolve a JupyterCode edge spelling or index to its physical output port."""
    if isinstance(anchor_or_index, str):
        return _PYTHON_OUTPUT_PORTS.get(anchor_or_index)
    if isinstance(anchor_or_index, int) and not isinstance(anchor_or_index, bool) and 1 <= anchor_or_index <= 5:
        return anchor_or_index
    return None


def canonical_python_output_anchor(port: int) -> str:
    """Return the stable lowering/return anchor for a Python Tool port."""
    if not isinstance(port, int) or canonical_python_output_port(port) is None:
        raise UnsupportedLowering('Python Tool output must be a literal number from 1 to 5')
    return _PYTHON_OUTPUT_ANCHORS[port - 1]


def matching_python_output_anchors(
    written_ports: Iterable[int | str], connected_anchors: Iterable[str],
) -> dict[str, int]:
    """Map matching edge names to port numbers without changing the edge names."""
    ports = {canonical_python_output_port(value) for value in written_ports}
    return {anchor: port for anchor in connected_anchors
            if (port := canonical_python_output_port(anchor)) is not None and port in ports}


def skipped_python_outputs(connected_anchors):
    """Expose empty placeholders for the connected ports of a disabled tool."""
    ports = {port for anchor in connected_anchors if (port := canonical_python_output_port(anchor)) is not None}
    return tuple(canonical_python_output_anchor(port) for port in sorted(ports))


def output_anchor(number):
    """Normalize a saved Alteryx.write literal, including legacy numeric strings."""
    if isinstance(number, str) and number.lstrip('#').isdecimal():
        try:
            number = int(number.lstrip('#'))
        except ValueError as exc:
            raise UnsupportedLowering('Python Tool output must be a literal number from 1 to 5') from exc
    return canonical_python_output_anchor(number)


@dataclass(frozen=True, slots=True)
class PythonOutputPorts:
    written_ports: frozenset[int]
    conditional_written_ports: frozenset[int]
    diagnostics: tuple[str, ...]


class PythonToolBoundaryError(UnsupportedLowering):
    def __init__(self, message, reason_code, *, api=None, script_line=None, edges=()):
        super().__init__(message)
        self.reason_code = reason_code
        self.api = api
        self.script_line = script_line
        self.edges = [
            {'edge_id': edge.edge_id, 'xml_ref': edge.metadata.get('xml_ref'),
             'target_anchor': edge.target_anchor, 'connection_name': _saved_connection_name(edge)}
            for edge in edges
        ] or None

    def locate(self, script, call):
        from alteryx2python.diagnostics import redact_diagnostic_xml

        self.script_line = call.lineno
        self.script_end_line = call.end_lineno
        # AST column offsets are zero-based UTF-8 byte offsets.
        self.script_col = call.col_offset
        self.script_end_col = call.end_col_offset
        self.script_excerpt = redact_diagnostic_xml(ast.get_source_segment(script, call) or "")[:480]
        for start, cell in getattr(script, 'cell_starts', ()):
            if start > call.lineno:
                break
            self.script_cell = cell
            self.script_cell_line = call.lineno - start + 1
            self.script_cell_end_line = call.end_lineno - start + 1
        return self


def _saved_connection_name(edge):
    from alteryx2python.runtime.executor import _edge_connection_name

    return _edge_connection_name(edge)


def _logical_inputs(inputs, input_edges):
    """Map saved names first, then assign free compatibility numbers in edge order."""
    explicit = defaultdict(list)
    for key, edge in input_edges.items():
        if name := _saved_connection_name(edge):
            explicit[name].append(key)

    reserved = set(explicit)
    logical = {}
    number = 1
    for key in inputs:
        edge = input_edges.get(key)
        name = _saved_connection_name(edge) if edge is not None else ''
        if not name:
            physical = edge.target_anchor if edge is not None else key
            legacy = re.fullmatch(r'(?:Input|#)?([1-9][0-9]*)', physical)
            if legacy and f'#{legacy[1]}' not in reserved:
                name = f'#{legacy[1]}'
            else:
                while f'#{number}' in reserved:
                    number += 1
                name = f'#{number}'
            reserved.add(name)
        logical.setdefault(name, key)

    conflicts = {}
    for name, keys in explicit.items():
        claimed = [*keys, name] if name in inputs and name not in keys else keys
        if len(claimed) > 1:
            conflicts[name] = tuple(input_edges[key] for key in claimed if key in input_edges)
    return logical, conflicts


class _NotebookSource(str):
    def __new__(cls, value, cell_starts):
        source = super().__new__(cls, value)
        source.cell_starts = tuple(cell_starts)
        return source


def saved_python_script(config):
    script = config.get('production_mode_script', '')
    if script and str(script).strip():
        return str(script)
    notebook = config.get('notebook')
    if not notebook:
        return ''
    try:
        notebook = json.loads(notebook) if isinstance(notebook, str) else notebook
        cells = notebook['cells']
        parts, starts, line = [], [], 1
        for index, cell in enumerate(cells, start=1):
            if cell.get('cell_type') == 'code':
                value = ''.join(cell.get('source', []))
                starts.append((line, index))
                parts.append(value)
                line += len(re.findall(r'\r\n?|\n', value)) + 1
        return _NotebookSource('\n'.join(parts), starts)
    except (ValueError, KeyError, TypeError) as exc:
        raise UnsupportedLowering('Invalid saved Python Tool notebook') from exc


def _parse_python_script(script):
    if not script or not str(script).strip():
        raise UnsupportedLowering('Python Tool has no saved production script')
    try:
        return ast.parse(script)
    except SyntaxError as exc:
        raise UnsupportedLowering(f'Invalid saved Python Tool script: {exc}') from exc


def _python_names(tree):
    aliases, packages = {'Alteryx'}, set()
    bindings = Counter()
    for item in ast.walk(tree):
        if isinstance(item, ast.ImportFrom) and item.module == 'ayx':
            for name in item.names:
                if name.name == 'Alteryx':
                    aliases.add(name.asname or name.name)
                else:
                    packages.add(name.asname or name.name)
                    bindings[name.asname or name.name] += 1
        elif isinstance(item, (ast.Import, ast.ImportFrom)):
            bindings.update(name.asname or name.name.split('.')[0] for name in item.names)
        elif isinstance(item, ast.Name) and isinstance(item.ctx, (ast.Store, ast.Del)):
            bindings[item.id] += 1
        elif isinstance(item, ast.arg):
            bindings[item.arg] += 1
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                               ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and item.name:
            bindings[item.name] += 1
        elif isinstance(item, ast.MatchMapping) and item.rest:
            bindings[item.rest] += 1
    if aliases.intersection(bindings):
        raise UnsupportedLowering('Python Tool vendor API aliases must not be rebound')
    if any(isinstance(item, (ast.Global, ast.Nonlocal)) for item in ast.walk(tree)):
        raise UnsupportedLowering('Python Tool global/nonlocal statements need a module isolation template')
    return aliases, packages, bindings


def _boundary_method(node, aliases):
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name) and node.func.value.id in aliases):
        return node.func.attr
    return None


def _inspect_python_writes(tree, aliases, bindings):
    # Only consider single-binding literal aliases after their module-level
    # assignment. Branch assignments and names shadowed in any scope are ambiguous.
    literals = {}
    write_statements = {}
    written_ports, conditional_written_ports = set(), set()
    diagnostics = []
    for statement in tree.body:
        expressions = {item.value: item for item in ast.walk(statement) if isinstance(item, ast.Expr)}
        for call in ast.walk(statement):
            if _boundary_method(call, aliases) != 'write':
                continue
            write = expressions.get(call)
            if (write is None or len(call.args) not in {2, 3}
                    or len(call.keywords) > (0 if len(call.args) == 3 else 1)
                    or any(item.arg != 'columns' for item in call.keywords)
                    or any(isinstance(arg, ast.Starred) for arg in call.args)):
                diagnostics.append(f'Python Tool write at line {call.lineno} requires a standalone statement with dataframe and literal output number')
                continue
            arg = call.args[1]
            literal = literals.get(arg.id) if isinstance(arg, ast.Name) else arg
            if not isinstance(literal, ast.Constant):
                diagnostics.append(f'Python Tool write at line {call.lineno} has a dynamic output port: {ast.unparse(arg)}; expected a literal number from 1 to 5')
                continue
            try:
                anchor = output_anchor(literal.value)
            except UnsupportedLowering as exc:
                diagnostics.append(f'Python Tool write at line {call.lineno}: {exc}')
                continue
            port = _PYTHON_OUTPUT_PORTS[anchor]
            write_statements[write] = port
            (written_ports if write is statement else conditional_written_ports).add(port)

        if (isinstance(statement, ast.Assign) and len(statement.targets) == 1
                and isinstance(statement.targets[0], ast.Name) and isinstance(statement.value, ast.Constant)):
            name = statement.targets[0].id
            if bindings[name] == 1 and '*' not in bindings:
                literals[name] = statement.value

    return PythonOutputPorts(frozenset(written_ports), frozenset(conditional_written_ports), tuple(diagnostics)), write_statements


def inspect_python_output_ports(script: str) -> PythonOutputPorts:
    """Inspect writes without executing; ports may occur in both classifications."""
    tree = _parse_python_script(script)
    aliases, _, bindings = _python_names(tree)
    ports, _ = _inspect_python_writes(tree, aliases, bindings)
    return ports


def lower_python_script(script, inputs, constants=None, linker=None, *, connected_anchors: Iterable[str] = (),
                        audit_errors: list[PythonToolBoundaryError] | None = None, input_edges=None):
    """Return native statements and canonical anchors; never execute the script here."""
    tree = _parse_python_script(script)
    input_edges = input_edges or {}
    logical_inputs, conflicts = _logical_inputs(inputs, input_edges)
    reported_conflicts = set()
    aliases, packages, bindings = _python_names(tree)
    ports, write_statements = _inspect_python_writes(tree, aliases, bindings)
    if ports.diagnostics and audit_errors is None:
        raise UnsupportedLowering('; '.join(ports.diagnostics))
    connected_anchors = tuple(connected_anchors)
    matches = matching_python_output_anchors(ports.written_ports | ports.conditional_written_ports, connected_anchors)
    if missing := set(connected_anchors).difference(matches):
        raise PythonToolBoundaryError(
            'Python Tool does not write connected output anchor: ' + ', '.join(sorted(missing)),
            'missing_output_anchor',
        )
    package_aliases = {
        name.asname or name.name
        for item in ast.walk(tree) if isinstance(item, ast.ImportFrom) and item.module == 'ayx'
        for name in item.names if name.name == 'Package'
    }
    dynamic_bindings = '*' in bindings or any(
        isinstance(item, ast.Call) and isinstance(item.func, ast.Name) and item.func.id in {'exec', 'globals', 'locals'}
        for item in ast.walk(tree)
    )

    reserved = set(bindings) | {item.id for item in ast.walk(tree) if isinstance(item, ast.Name)}

    def fresh(base):
        name = base
        while name in reserved:
            name += '_'
        reserved.add(name)
        return name

    pandas = fresh('_python_pandas')
    logging = None
    captured_inputs = {anchor: fresh('_python_input') for anchor in inputs}
    output_ports = sorted(ports.written_ports | ports.conditional_written_ports)
    outputs = {port: fresh('_python_' + canonical_python_output_anchor(port).lower()) for port in output_ports}

    def metadata_helper(name):
        from alteryx2python.tools import python_metadata
        if linker is None:
            raise UnsupportedLowering('Python Tool metadata requires the native source linker')
        return linker.function(getattr(python_metadata, name))

    def input_conflict(name, api=None, line=None):
        reported_conflicts.add(name)
        edges = conflicts[name]
        identities = ', '.join(edge.edge_id for edge in edges)
        return PythonToolBoundaryError(f'Python Tool input name {name!r} conflicts on saved edges: {identities}',
                                       'conflicting_input_name', api=api, script_line=line, edges=edges)

    class Boundaries(ast.NodeTransformer):
        scope_outputs = None

        def visit_Module(self, node):
            self.literals = {}
            body = []
            for statement in node.body:
                # Capture the saved assignment, not a literal introduced by
                # lowering another boundary call in its right-hand side.
                targets = statement.targets if isinstance(statement, ast.Assign) else (
                    [statement.target] if isinstance(statement, ast.AnnAssign) else [])
                literal = statement.value if targets else None
                lowered = self.visit(statement)
                if lowered is not None:
                    body.append(lowered)
                if (not dynamic_bindings and isinstance(literal, ast.Constant) and isinstance(literal.value, str)
                        and all(isinstance(target, ast.Name) for target in targets)):
                    self.literals.update((target.id, literal) for target in targets if bindings[target.id] == 1)
            node.body = body
            return node

        def _ensure_body(self, node):
            node = self.generic_visit(node)
            if isinstance(node.body, list) and not node.body:
                node.body = [ast.copy_location(ast.Pass(), node)]
            return node

        def visit_Try(self, node):
            had_final = bool(node.finalbody)
            node = self._ensure_body(node)
            if had_final and not node.handlers and not node.finalbody:
                node.finalbody = [ast.copy_location(ast.Pass(), node)]
            return node

        visit_TryStar = visit_Try
        visit_If = _ensure_body
        visit_For = _ensure_body
        visit_AsyncFor = _ensure_body
        visit_While = _ensure_body
        visit_With = _ensure_body
        visit_AsyncWith = _ensure_body
        visit_ExceptHandler = _ensure_body
        visit_match_case = _ensure_body

        def visit_ImportFrom(self, node):
            if node.module == 'ayx':
                return None
            return node

        def visit_Import(self, node):
            if any(name.name == 'ayx' or name.name.startswith('ayx.') for name in node.names):
                raise UnsupportedLowering('Use an explicit from ayx import Alteryx boundary import')
            return node

        def api(self, node):
            return _boundary_method(node, aliases)

        def visit_FunctionDef(self, node):
            outer_outputs, self.scope_outputs = self.scope_outputs, set()
            try:
                node = self._ensure_body(node)
                if self.scope_outputs:
                    index = 1 if ast.get_docstring(node) is not None else 0
                    node.body.insert(index, ast.Nonlocal(names=sorted(self.scope_outputs)))
                return node
            finally:
                self.scope_outputs = outer_outputs

        visit_AsyncFunctionDef = visit_FunctionDef
        visit_ClassDef = visit_FunctionDef

        def visit_Expr(self, node):
            port = write_statements.get(node)
            if port is None:
                return self.generic_visit(node)
            call = node.value
            name = outputs[port]
            if self.scope_outputs is not None:
                self.scope_outputs.add(name)
            value = self.visit(call.args[0])
            columns = call.args[2] if len(call.args) == 3 else call.keywords[0].value if call.keywords else None
            if columns is not None and not (isinstance(columns, ast.Constant) and columns.value is None):
                value = ast.Call(func=ast.Name(id=metadata_helper('write_dataframe_metadata'), ctx=ast.Load()),
                                 args=[value, self.visit(columns)], keywords=[])
            return ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=ast.Call(func=ast.Attribute(value=value, attr='copy', ctx=ast.Load()), args=[], keywords=[]))

        def visit_Call(self, node):
            # A failed call can contain other calls; collect its original span
            # before visiting the arguments to continue the audit.
            try:
                return self.lower_call(node)
            except PythonToolBoundaryError as error:
                error.locate(script, node)
                if audit_errors is None:
                    raise
                audit_errors.append(error)
                # Continue visiting the original arguments and later calls.
                return self.generic_visit(node)

        def lower_call(self, node):
            nonlocal logging
            method = self.api(node)
            if method is None:
                if _boundary_method(node, package_aliases) == 'installPackages':
                    raise PythonToolBoundaryError(
                        'Python Tool Package.installPackages requires a declared package environment',
                        'package_setup', api='Package.installPackages', script_line=node.lineno,
                    )
                return self.generic_visit(node)
            if method == 'write' and audit_errors is not None:
                # Port diagnostics already describe this invalid write.
                return self.generic_visit(node)
            api = f'Alteryx.{method}'
            positional = len(node.args) == 1 and not node.keywords and not isinstance(node.args[0], ast.Starred)
            named = not node.args and len(node.keywords) == 1 and node.keywords[0].arg == 'incoming_connection_name'
            argument = node.args[0] if positional else node.keywords[0].value if named else None
            literal = self.literals.get(argument.id, argument) if isinstance(argument, ast.Name) else argument
            if (method in {'read', 'readMetadata'} and isinstance(literal, ast.Constant)
                    and isinstance(literal.value, str)):
                name = literal.value
                if name in conflicts:
                    raise input_conflict(name, api, node.lineno)
                anchor = logical_inputs.get(name, name)
                if anchor not in inputs or (name.startswith('#') and name not in logical_inputs):
                    raise PythonToolBoundaryError(f'Python Tool input is not connected: {name}', 'missing_input_anchor',
                                                  api=api, script_line=node.lineno, edges=input_edges.values())
                value = ast.parse(captured_inputs[anchor] + '.copy()', mode='eval').body
                if method == 'readMetadata':
                    value = ast.Call(func=ast.Name(id=metadata_helper('dataframe_metadata'), ctx=ast.Load()), args=[value], keywords=[])
                return value
            if method == 'readMetadata' and positional and not isinstance(literal, ast.Constant):
                return ast.Call(func=ast.Name(id=metadata_helper('python_tool_dataframe_metadata'), ctx=ast.Load()),
                                args=[self.visit(argument)], keywords=[])
            if method in {'getWorkflowConstants', 'getWorkflowConstantNames'} and not node.args and not node.keywords:
                values = dict(constants or {}) if method == 'getWorkflowConstants' else list(constants or {})
                return ast.parse(repr(values), mode='eval').body
            if method in {'getIncomingConnectionNames', 'getIncomingAnchorNames'} and not node.args and not node.keywords:
                if conflicts:
                    errors = [input_conflict(name, api, node.lineno).locate(script, node) for name in conflicts]
                    if audit_errors is None:
                        raise errors[0]
                    audit_errors.extend(errors)
                return ast.parse(repr(list(logical_inputs)), mode='eval').body
            if method == 'getWorkflowConstant' and len(node.args) == 1 and isinstance(node.args[0], ast.Constant) and not node.keywords:
                name = node.args[0].value
                if name not in (constants or {}):
                    raise PythonToolBoundaryError(f'Python Tool constant is unresolved: {name}', 'missing_constant',
                                                  api=api, script_line=node.lineno)
                return ast.parse(repr(constants[name]), mode='eval').body
            if method == 'write_to_debug':
                if logging is None:
                    logging = fresh('_python_logging')
                target = ast.parse(f'{logging}.getLogger("workflow.python").debug', mode='eval').body
                return ast.Call(func=target, args=[self.visit(arg) for arg in node.args],
                                keywords=[self.visit(keyword) for keyword in node.keywords])
            if method in {'read', 'readMetadata', 'getWorkflowConstants', 'getWorkflowConstantNames',
                          'getIncomingConnectionNames', 'getIncomingAnchorNames', 'getWorkflowConstant'}:
                raise PythonToolBoundaryError(f'Python Tool API call has an unsupported signature: {api}',
                                              'unsupported_api_signature', api=api, script_line=node.lineno)
            raise PythonToolBoundaryError(f'Python Tool API requires a native mapping: {api}',
                                          'unsupported_api', api=api, script_line=node.lineno)

    tree = Boundaries().visit(tree)
    for name in conflicts:
        if name in reported_conflicts:
            continue
        error = input_conflict(name)
        if audit_errors is None:
            raise error
        audit_errors.append(error)
    residual = {item.id for item in ast.walk(tree) if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load) and item.id in aliases | packages}
    if residual and not audit_errors:
        raise UnsupportedLowering('Unmapped Python Tool vendor API: ' + ', '.join(sorted(residual)))
    anchors = tuple(canonical_python_output_anchor(port) for port in output_ports)
    prefix = [ast.Import(names=[ast.alias(name='pandas', asname=pandas)])]
    if logging is not None:
        prefix.append(ast.Import(names=[ast.alias(name='logging', asname=logging)]))
    prefix += [ast.Assign(targets=[ast.Name(id=captured_inputs[anchor], ctx=ast.Store())],
                          value=ast.parse(value + '.copy()', mode='eval').body) for anchor, value in inputs.items()]
    prefix += [ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=ast.Constant(None)) for name in outputs.values()]
    checks = []
    for port, name in outputs.items():
        label = ', '.join(sorted(anchor for anchor, matched_port in matches.items() if matched_port == port))
        message = f'Python Tool did not write dataframe to {label or canonical_python_output_anchor(port)}'
        checks.append(ast.parse(f'if not isinstance({name}, {pandas}.DataFrame):\n    raise ValueError({message!r})').body[0])
    values = [ast.Name(id=name, ctx=ast.Load()) for name in outputs.values()]
    returned = values[0] if len(values) == 1 else ast.Tuple(elts=values, ctx=ast.Load()) if values else ast.Constant(None)
    tree.body = prefix + tree.body + checks + [ast.Return(value=returned)]
    return ast.unparse(ast.fix_missing_locations(tree)).splitlines(), anchors
