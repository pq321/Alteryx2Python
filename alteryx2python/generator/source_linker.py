"""Link audited Python helpers into generated code without project imports."""
from __future__ import annotations

import ast
import builtins
import hashlib
import inspect
import textwrap
import warnings
import re
from collections import Counter
from functools import lru_cache


class UnsupportedLowering(ValueError):
    """The compiler cannot preserve this operation using audited templates."""


def _literal(value):
    """Emit stable set literals across hash seeds. Preserve all ordered containers."""
    expr = ast.parse(repr(value), mode="eval").body
    for node in ast.walk(expr):
        if isinstance(node, ast.Set):
            node.elts.sort(key=ast.unparse)
    return expr


class _SuitePreservingTransformer(ast.NodeTransformer):
    """Ensure statement-pruning AST rewrites never leave a syntactically empty suite."""

    def _ensure_body(self, node):
        node = self.generic_visit(node)
        if not node.body:
            node.body = [ast.copy_location(ast.Pass(), node)]
        return node

    def visit_Try(self, node):
        had_final = bool(node.finalbody)
        node = self._ensure_body(node)
        if had_final and not node.handlers and not node.finalbody:
            node.finalbody = [ast.copy_location(ast.Pass(), node)]
        return node

    visit_TryStar = visit_Try
    visit_FunctionDef = _ensure_body
    visit_AsyncFunctionDef = _ensure_body
    visit_ClassDef = _ensure_body
    visit_If = _ensure_body
    visit_For = _ensure_body
    visit_AsyncFor = _ensure_body
    visit_While = _ensure_body
    visit_With = _ensure_body
    visit_AsyncWith = _ensure_body
    visit_ExceptHandler = _ensure_body
    visit_match_case = _ensure_body


class _Simplify(_SuitePreservingTransformer):
    """Remove template scaffolding using syntax and literal values only."""

    def visit_Assign(self, node):
        node = self.generic_visit(node)
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Name) and node.targets[0].id == node.value.id:
            return None
        return node

    def visit_Call(self, node):
        node = self.generic_visit(node)
        conversions = {'str': str, 'int': int, 'float': float, 'bool': bool, 'list': list, 'tuple': tuple, 'dict': dict, 'set': set}
        if isinstance(node.func, ast.Name) and node.func.id in conversions and not node.keywords:
            try:
                values = [ast.literal_eval(arg) for arg in node.args]
                return ast.copy_location(_literal(conversions[node.func.id](*values)), node)
            except (ValueError, TypeError, SyntaxError, OverflowError):
                pass
        return node

    def visit_Compare(self, node):
        node = self.generic_visit(node)
        if len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)) and isinstance(node.left, ast.Constant) and isinstance(node.comparators[0], ast.Dict):
            dictionary = node.comparators[0]
            if all(isinstance(key, ast.Constant) for key in dictionary.keys) and all(isinstance(value, (ast.Name, ast.Constant)) for value in dictionary.values):
                present = node.left.value in [key.value for key in dictionary.keys]
                return ast.copy_location(ast.Constant(not present if isinstance(node.ops[0], ast.NotIn) else present), node)
        return node

    def visit_If(self, node):
        node = self.generic_visit(node)
        if isinstance(node.test, ast.Constant):
            return node.body if node.test.value else node.orelse
        if not node.body:
            node.body = [ast.copy_location(ast.Pass(), node)]
        return node

    def visit_Subscript(self, node):
        node = self.generic_visit(node)
        if isinstance(node.value, ast.Dict) and isinstance(node.slice, ast.Constant) and all(isinstance(key, ast.Constant) for key in node.value.keys):
            if all(isinstance(value, (ast.Name, ast.Constant)) for value in node.value.values):
                for key,value in zip(node.value.keys,node.value.values):
                    if key.value == node.slice.value:
                        return ast.copy_location(value, node)
        return node


def simplify_template(tree):
    tree = _Simplify().visit(tree)
    # The original tool returned an anchor dictionary. Its dataframes are now
    # ordinary return values, so eliminate the temporary dictionary when safe.
    outputs = next((node.value for node in tree.body if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and node.targets[0].id == 'outputs' and isinstance(node.value, ast.Dict)), None)
    parents = {child:parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    references = [node for node in ast.walk(tree) if isinstance(node,ast.Name) and node.id == 'outputs' and isinstance(node.ctx,ast.Load)]
    def in_return(reference):
        parent = parents.get(reference)
        if not isinstance(parent,ast.Subscript) or not isinstance(parent.ctx,ast.Load):
            return False
        while parent in parents:
            parent = parents[parent]
            if isinstance(parent,ast.Return):
                return True
            if not isinstance(parent,(ast.Tuple,ast.List)):
                return False
        return False
    stores = [node for node in ast.walk(tree) if isinstance(node,ast.Name) and node.id == 'outputs' and isinstance(node.ctx,ast.Store)]
    if outputs is not None and len(stores) == 1 and all(in_return(node) for node in references) and all(isinstance(value,(ast.Name,ast.Constant)) for value in outputs.values):
        class InlineOutput(ast.NodeTransformer):
            def visit_Subscript(self, node):
                if isinstance(node.value, ast.Name) and node.value.id == 'outputs':
                    node.value = outputs
                return self.generic_visit(node)
        tree = _Simplify().visit(InlineOutput().visit(tree))
        if not any(isinstance(node,ast.Name) and node.id == 'outputs' and isinstance(node.ctx,ast.Load) for node in ast.walk(tree)):
            tree.body = [node for node in tree.body if not (isinstance(node,ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0],ast.Name) and node.targets[0].id == 'outputs')]
    return tree


class _Lexical(ast.NodeTransformer):
    """Resolve globals with Python's scope tables, including comprehensions."""

    def apply(self, tree):
        import symtable
        source = ast.unparse(ast.fix_missing_locations(tree))
        parsed = ast.parse(source)
        self.scope = symtable.symtable(source, '<template>', 'exec')
        self.used_scopes = set()
        self.comprehension_bindings = []
        result = self.visit(parsed)
        return result if isinstance(tree, ast.Module) else result.body[0]

    def is_global(self, name):
        if any(name in bindings for bindings in self.comprehension_bindings):
            return False
        try:
            return self.scope.lookup(name).is_global()
        except KeyError:
            return False

    def child_scope(self, name, line):
        for scope in self.scope.get_children():
            if scope.get_name() == name and scope.get_lineno() == line and scope.get_id() not in self.used_scopes:
                self.used_scopes.add(scope.get_id())
                return scope
        raise UnsupportedLowering(f'Cannot resolve template scope: {name}:{line}')

    def visit_FunctionDef(self, node):
        node.decorator_list = [self.visit(item) for item in node.decorator_list]
        node.args = self.visit(node.args)
        if node.returns is not None:
            node.returns = self.visit(node.returns)
        parent = self.scope
        self.scope = self.child_scope(node.name, node.lineno)
        node.body = [self.visit(item) for item in node.body]
        self.scope = parent
        return node

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        node.decorator_list = [self.visit(item) for item in node.decorator_list]
        node.bases = [self.visit(item) for item in node.bases]
        node.keywords = [self.visit(item) for item in node.keywords]
        parent = self.scope
        self.scope = self.child_scope(node.name, node.lineno)
        node.body = [self.visit(item) for item in node.body]
        self.scope = parent
        return node

    def visit_Lambda(self, node):
        node.args = self.visit(node.args)
        parent = self.scope
        self.scope = self.child_scope('lambda', node.lineno)
        node.body = self.visit(node.body)
        self.scope = parent
        return node

    def comprehension(self, node, name):
        node.generators[0].iter = self.visit(node.generators[0].iter)
        parent = self.scope
        # Python 3.12 inlines list/set/dict comprehensions (PEP 709), so their
        # target bindings no longer have a child symtable. Keep them lexical.
        children = [scope for scope in parent.get_children() if scope.get_name() == name and scope.get_lineno() == node.lineno and scope.get_id() not in self.used_scopes]
        if children:
            self.scope = self.child_scope(name, node.lineno)
        elif name == 'genexpr' or parent.get_type() == 'class':
            raise UnsupportedLowering(f'Cannot resolve template comprehension: {name}:{node.lineno}')
        bindings = {item.id for generator in node.generators for item in ast.walk(generator.target) if isinstance(item, ast.Name)}
        self.comprehension_bindings.append(bindings)
        for index, generator in enumerate(node.generators):
            generator.target = self.visit(generator.target)
            if index:
                generator.iter = self.visit(generator.iter)
            generator.ifs = [self.visit(item) for item in generator.ifs]
        for attribute in ('elt', 'key', 'value'):
            if hasattr(node, attribute):
                setattr(node, attribute, self.visit(getattr(node, attribute)))
        self.scope = parent
        self.comprehension_bindings.pop()
        return node

    def visit_ListComp(self, node):
        return self.comprehension(node, 'listcomp')

    def visit_SetComp(self, node):
        return self.comprehension(node, 'setcomp')

    def visit_DictComp(self, node):
        return self.comprehension(node, 'dictcomp')

    def visit_GeneratorExp(self, node):
        return self.comprehension(node, 'genexpr')


class _Rename(_Lexical):
    def __init__(self, names):
        self.names = names

    def visit_Name(self, node):
        if node.id in self.names and self.is_global(node.id):
            return ast.copy_location(ast.Name(self.names[node.id], node.ctx), node)
        return node

    def visit_Global(self, node):
        node.names = [self.names.get(name, name) for name in node.names]
        return node


class RemoveTracing(_Lexical, _SuitePreservingTransformer):
    def apply(self, tree):
        self.warnings_name = 'warnings'
        if not isinstance(tree, (ast.FunctionDef, ast.AsyncFunctionDef)) or not any(
                arg.arg == 'context' for arg in tree.args.args):
            return tree
        names = {item.id for item in ast.walk(tree) if isinstance(item, ast.Name)
                 and isinstance(item.ctx, (ast.Store, ast.Del))}
        names.update(item.arg for item in ast.walk(tree) if isinstance(item, ast.arg))
        names.update(item.asname or item.name.split('.')[0] for item in ast.walk(tree) if isinstance(item, ast.alias))
        while self.warnings_name in names:
            self.warnings_name += '_'
        self.parents = {}
        self.adapter = None
        return super().apply(tree)

    def globals(self):
        return {self.warnings_name: warnings}

    def child_scope(self, name, line):
        child = super().child_scope(name, line)
        self.parents[child.get_id()] = self.scope
        if self.adapter is None and self.scope.get_type() == 'module':
            self.adapter = child
        return child

    def _adapter_context(self, node):
        if not isinstance(node, ast.Name) or node.id != 'context':
            return False
        if any('context' in bindings for bindings in self.comprehension_bindings):
            return False
        scope = self.scope
        while scope is not self.adapter:
            try:
                if not scope.lookup('context').is_free():
                    return False
            except KeyError:
                return False
            scope = self.parents.get(scope.get_id())
            if scope is None:
                return False
            if scope.get_type() == 'class':
                scope = self.parents[scope.get_id()]
        return scope is not None

    def visit_FunctionDef(self, node):
        node = super().visit_FunctionDef(node)
        node.body = [item for item in node.body if item is not None] or [ast.Pass()]
        return node

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        node = super().visit_ClassDef(node)
        node.body = [item for item in node.body if item is not None] or [ast.Pass()]
        return node

    def visit_Expr(self, node):
        if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute):
            owner = node.value.func.value
            if self._adapter_context(owner):
                if node.value.func.attr == 'record_node':
                    return None
            if (isinstance(owner, ast.Attribute) and self._adapter_context(owner.value)
                    and owner.attr == 'traces' and node.value.func.attr == 'pop'):
                return None
        return self.generic_visit(node)

    def visit_Call(self, node):
        if (isinstance(node.func, ast.Attribute) and self._adapter_context(node.func.value)
                and node.func.attr == 'record_warning'):
            value = None
            if len(node.args) == 1 and not node.keywords and not isinstance(node.args[0], ast.Starred):
                value = node.args[0]
            elif not node.args and len(node.keywords) == 1 and node.keywords[0].arg == 'message':
                value = node.keywords[0].value
            if value is not None:
                target = ast.Attribute(ast.Name(self.warnings_name, ast.Load()), 'warn', ast.Load())
                return ast.copy_location(ast.Call(target, [self.visit(value), ast.Name('RuntimeWarning', ast.Load())], []), node)
        return self.generic_visit(node)

    def visit_Attribute(self, node):
        if self._adapter_context(node.value):
            if node.attr == 'record_warning' and isinstance(node.ctx, ast.Load):
                return ast.copy_location(ast.parse(
                    f'lambda _msg: {self.warnings_name}.warn(_msg, RuntimeWarning)', mode='eval').body, node)
            raise UnsupportedLowering(f'Observable runtime dependency: context.{node.attr}')
        return self.generic_visit(node)

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)) and self._adapter_context(node):
            raise UnsupportedLowering("Cannot rebind an adapter's runtime context")
        return node

    def visit_Nonlocal(self, node):
        if 'context' in node.names and self._adapter_context(ast.Name('context', ast.Load())):
            raise UnsupportedLowering("Cannot rebind an adapter's runtime context")
        return node


class _RemoveContextArguments(_Lexical):
    def __init__(self, namespace):
        self.namespace = namespace

    def visit_Call(self, node):
        if isinstance(node.func, ast.Name) and self.is_global(node.func.id):
            function = self.namespace.get(node.func.id)
            if inspect.isfunction(function) and function.__module__.startswith('alteryx2python.'):
                parameters = list(inspect.signature(function).parameters)
                if 'context' in parameters:
                    position = parameters.index('context')
                    if len(node.args) > position:
                        node.args.pop(position)
                    node.keywords = [item for item in node.keywords if item.arg != 'context']
        return self.generic_visit(node)


def strip_annotations(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node.returns = None
        elif isinstance(node, ast.arg):
            node.annotation = None
        elif isinstance(node, ast.AnnAssign):
            node.annotation = ast.Name('object', ast.Load())
    return tree


@lru_cache(maxsize=256)
def _share_scalar_helper(function, names):
    """Skip cloning long helpers when literal arguments can remove little code."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(function))).body[0]
    size = tree.end_lineno - tree.lineno
    if size < 16:
        return False
    conditional = sum(
        node.end_lineno - node.lineno
        for node in ast.walk(tree)
        if isinstance(node, (ast.If, ast.IfExp))
        and any(isinstance(ref, ast.Name) and ref.id in names for ref in ast.walk(node.test))
    )
    return conditional * 4 < size


class SourceLinker:
    """Copy a closed, versioned source dependency set; never import the runtime."""

    def __init__(self):
        self.imports = {'from __future__ import annotations', 'import pandas as pd'}
        self.definitions = {}
        self.digests = {}
        self._active = set()
        self._names = {}

    def function(self, function, bindings=None):
        module = function.__module__
        text_cell_normalizer = (
            module == 'alteryx2python.parser.tool_parsers.textinput_parser'
            and function.__name__ == 'normalize_cell_text'
        )
        if not text_cell_normalizer and not module.startswith(('alteryx2python.tools.', 'alteryx2python.expressions.functions',
                                  'alteryx2python.expressions.numeric',
                                  'alteryx2python.expressions.fields',
                                  'alteryx2python.expressions.verified_functions',
                                  'alteryx2python.expressions.standard_functions',
                                  'alteryx2python.expressions.finance_functions',
                                  'alteryx2python.expressions.errors', 'alteryx2python.comparison.schema_diff',
                                  'alteryx2python.workflow_logging', 'alteryx2python.yxdb_file',
                                  'alteryx2python.yxdb_writer')) and not (
                                      module == 'alteryx2python.file_capabilities'
                                      and function.__name__ in {'option_has_content', 'split_table_reference', 'split_file_selection', 'xlsx_replacement_reference'}
                                  ) and not (
                                      module == 'alteryx2python.generator.native_io'
                                      and function.__name__ in {'csv_text_fields', 'effective_table_binding', 'read_json_table', 'read_xml_table', 'target_read_blob_rows'}
                                  ) and not (
                                      module == 'alteryx2python.generator.native_directory'
                                      and function.__name__ in {'directory_frame', '_windows_entries', '_portable_entries'}
                                  ) and not (
                                      module == 'alteryx2python.runtime.app_config'
                                      and function.__name__ in {'select_field_states', '_field_list'}
                                  ) and not (
                                      module == 'alteryx2python.generator.native_fields'
                                      and function.__name__ == 'project_batch_schema'
                                  ) and not (
                                      module == 'alteryx2python.generator.native_relational'
                                      and function.__name__ in {'resolve_join_output_names', 'project_join_columns'}
                                  ) and not (
                                      module == 'alteryx2python.generator.native_document'
                                      and function.__name__ in {
                                          'parse_json_field', 'json_source_fields', 'json_result_frame',
                                          'json_compact', 'flatten_json_arrays', 'unnest_json_objects',
                                          'parse_xml_field', 'xml_without_tail', 'xml_direct_text', 'xml_auto_element',
                                          'xml_partial_root', 'xml_values',
                                      }
                                  ):
            raise UnsupportedLowering(f'Helper outside audited source boundary: {module}.{function.__name__}')
        identity = (module, function.__qualname__, repr(sorted((bindings or {}).items())))
        if identity not in self._names:
            base = '_' + module.rsplit('.', 1)[-1] + '_' + function.__name__.lstrip('_')
            base = {
                "_numeric_arithmetic_operand": "_number",
                "_numeric_compare_values": "_compare",
                "_numeric_add_nullable": "_add",
                "_numeric_apply_binary_series": "_apply_binary_series",
                "_fields_field_value": "_field",
                "_fields_record_fields": "_record_fields",
                "_select_inherit_projection": "_inherit_schema",
                "_formula_convert_formula_field": "_cast_field",
            }.get(base, base)
            name, suffix = base, 1
            while name in self._names.values():
                suffix += 1
                name = f'{base}_{suffix}'
            self._names[identity] = name
        name = self._names[identity]
        if name in self.definitions or name in self._active:
            return name
        self._active.add(name)
        source = textwrap.dedent(inspect.getsource(function))
        tree = strip_annotations(ast.parse(source).body[0])
        if not isinstance(tree, (ast.FunctionDef, ast.ClassDef)):
            raise UnsupportedLowering(f'Non-function helper: {name}')
        tree.decorator_list = []
        inline_config = bindings and 'config' in bindings
        if inline_config:
            parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
            namespace = function.__globals__
            for item in ast.walk(tree):
                if not isinstance(item, ast.Name) or item.id != 'config':
                    continue
                parent = parents.get(item)
                allowed = (isinstance(item.ctx, ast.Load) and
                           (isinstance(parent, ast.Attribute) and parent.value is item and parent.attr in {'get', 'keys', 'items', 'values'} or
                            isinstance(parent, ast.Subscript) and parent.value is item and isinstance(parent.ctx, ast.Load) and isinstance(parent.slice, ast.Constant)))
                if isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name):
                    callee = namespace.get(parent.func.id)
                    allowed |= isinstance(item.ctx, ast.Load) and (parent.func.id in {'bool', 'len', 'str'} or
                        inspect.isfunction(callee) and callee.__module__.startswith('alteryx2python.tools.'))
                if not allowed:
                    raise UnsupportedLowering(f'Configuration escapes read-only helper specialization: {function.__name__}')
            if any(isinstance(item, ast.arg) and item.arg == 'config' for line in tree.body for item in ast.walk(line)):
                raise UnsupportedLowering('Nested helper shadows bound configuration')
            class InlineConfig(ast.NodeTransformer):
                def visit_Name(self, node):
                    return ast.copy_location(_literal(bindings['config']), node) if node.id == 'config' and isinstance(node.ctx, ast.Load) else node
            tree = InlineConfig().visit(tree)
        tracing = RemoveTracing()
        tree = tracing.apply(tree)
        if isinstance(tree, ast.FunctionDef):
            tree.args.args = [arg for arg in tree.args.args if arg.arg != 'context']
            if bindings:
                defaults = dict(zip([arg.arg for arg in tree.args.args[-len(tree.args.defaults):]], tree.args.defaults)) if tree.args.defaults else {}
                tree.args.args = [arg for arg in tree.args.args if arg.arg not in bindings]
                tree.args.defaults = [defaults[arg.arg] for arg in tree.args.args if arg.arg in defaults]
                pairs = [(arg, default) for arg, default in zip(tree.args.kwonlyargs, tree.args.kw_defaults) if arg.arg not in bindings]
                tree.args.kwonlyargs = [arg for arg, _ in pairs]
                tree.args.kw_defaults = [default for _, default in pairs]
                tree.body[0:0] = [ast.Assign(targets=[ast.Name(id=key, ctx=ast.Store())], value=_literal(value)) for key, value in bindings.items() if key != 'config' or not inline_config]
        from alteryx2python.generator.partial_eval import specialize
        if not isinstance(tree, ast.ClassDef):
            tree = specialize(tree)
        tree.name = name
        namespace = {**vars(inspect.getmodule(function)), **tracing.globals()}
        if inspect.isfunction(function):
            namespace.update(inspect.getclosurevars(function).nonlocals)
        tree = self.bind_globals(tree, namespace)
        self.definitions[name] = ast.unparse(ast.fix_missing_locations(tree))
        self.digests[name] = hashlib.sha256(source.encode()).hexdigest()
        self._active.remove(name)
        return name

    def bind_globals(self, tree, namespace):
        tree = _RemoveContextArguments(namespace).apply(tree)
        from alteryx2python.generator.partial_eval import specialize
        if not isinstance(tree, ast.ClassDef):
            tree = specialize(tree)
        linker = self
        calls = Counter(
            node.func.id for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        )
        class BindStaticCalls(_Lexical):
            def visit_Call(self, node):
                node = self.generic_visit(node)
                if isinstance(node.func, ast.Name) and not self.is_global(node.func.id):
                    return node
                function = namespace.get(node.func.id) if isinstance(node.func, ast.Name) else None
                if not inspect.isfunction(function) or not function.__module__.startswith('alteryx2python.'):
                    return node
                # These audited boundary helpers only select a frame or return
                # outputs after tracing has been removed. Resolve their static
                # anchor maps before ordinary helper specialization.
                if function.__module__ == 'alteryx2python.tools.local_macros':
                    if function.__name__ == '_in' and len(node.args) == 1 and isinstance(node.args[0], ast.Dict):
                        if not node.args[0].values:
                            raise UnsupportedLowering('Local macro requires a connected dataframe')
                        linker.digests['native_macro_input'] = hashlib.sha256(inspect.getsource(function).encode()).hexdigest()
                        return node.args[0].values[0]
                    if function.__name__ == '_done' and len(node.args) >= 3:
                        linker.digests['native_macro_output'] = hashlib.sha256(inspect.getsource(function).encode()).hexdigest()
                        return node.args[2]
                module = function.__module__.removeprefix('alteryx2python.tools.')
                fixed_frame = function.__name__ == '_input_frame' and module in {
                    'buffer', 'createpoints', 'distance', 'generalize', 'polybuild',
                    'polysplit', 'smooth', 'spatialinfo', 'spatialprocess', 'tradearea',
                    'dynamicselect', 'detour'}
                named_frame = function.__name__ == '_frame' and module in {'spatialmatch', 'findnearest', 'expectequal', 'appendfields'}
                if (fixed_frame or named_frame) and node.args and isinstance(node.args[0], ast.Dict):
                    anchor = 'Input' if fixed_frame else ast.literal_eval(node.args[1])
                    frame = next((value for key, value in zip(node.args[0].keys, node.args[0].values)
                                  if isinstance(key, ast.Constant) and key.value == anchor), None)
                    if frame is None:
                        raise UnsupportedLowering(f'{module} requires a connected {anchor} anchor')
                    linker.definitions['require_dataframe'] = 'def require_dataframe(frame):\n    if not isinstance(frame, pd.DataFrame):\n        raise TypeError("Input anchor must contain a pandas DataFrame")\n    return frame'
                    linker.digests['native_input_' + module] = hashlib.sha256(inspect.getsource(function).encode()).hexdigest()
                    return ast.Call(func=ast.Name(id='require_dataframe', ctx=ast.Load()), args=[frame], keywords=[])
                if module == 'datacleansing' and function.__name__ == '_input_frame' and node.args and isinstance(node.args[0], ast.Dict):
                    for anchor in ('Input2', 'Input'):
                        for key, value in zip(node.args[0].keys, node.args[0].values):
                            if isinstance(key, ast.Constant) and key.value == anchor:
                                linker.digests['native_input_datacleansing'] = hashlib.sha256(inspect.getsource(function).encode()).hexdigest()
                                return value
                    raise UnsupportedLowering('DataCleansing requires a connected Input2 or Input anchor')
                signature = inspect.signature(function)
                if any(arg.kind in (arg.VAR_POSITIONAL, arg.VAR_KEYWORD) for arg in signature.parameters.values()):
                    return node
                parameters = [key for key, arg in signature.parameters.items() if key != 'context' and arg.kind in (arg.POSITIONAL_ONLY, arg.POSITIONAL_OR_KEYWORD)]
                bindings, remove = {}, set()
                for index, argument in enumerate(node.args):
                    if index >= len(parameters):
                        return node
                    try:
                        bindings[parameters[index]] = ast.literal_eval(argument)
                        remove.add(index)
                    except (ValueError, TypeError):
                        pass
                for item in node.keywords:
                    if item.arg in signature.parameters:
                        try:
                            bindings[item.arg] = ast.literal_eval(item.value)
                        except (ValueError, TypeError):
                            pass
                if not bindings:
                    return node
                if (calls.get(node.func.id, 0) > 1 and "config" not in bindings
                        and all(isinstance(value, (bool, int, float, str, type(None))) for value in bindings.values())
                        and _share_scalar_helper(function, tuple(sorted(bindings)))):
                    return node
                node.func.id = linker.function(function, bindings)
                node.args = [argument for index, argument in enumerate(node.args) if index not in remove]
                node.keywords = [item for item in node.keywords if item.arg not in bindings]
                return node
        tree = BindStaticCalls().apply(tree)
        # symtable distinguishes function locals/comprehension bindings from globals.
        import symtable
        source = ast.unparse(ast.fix_missing_locations(tree))
        table = symtable.symtable(source, '<template>', 'exec')
        globals_used = set()

        def collect(scope):
            for symbol in scope.get_symbols():
                if symbol.is_global() and symbol.is_referenced():
                    globals_used.add(symbol.get_name())
            for child in scope.get_children():
                collect(child)

        collect(table)
        imports = {}
        module_name = namespace.get('__name__', '')
        module = inspect.getmodule(next((value for value in namespace.values()
                                        if inspect.isfunction(value) and value.__module__ == module_name), None))
        if module is not None:
            for statement in ast.parse(inspect.getsource(module)).body:
                if isinstance(statement, ast.Import):
                    for alias in statement.names:
                        imports[alias.asname or alias.name.split('.')[0]] = ast.Import(names=[alias])
                elif isinstance(statement, ast.ImportFrom) and statement.module:
                    for alias in statement.names:
                        imports[alias.asname or alias.name] = ast.ImportFrom(module=statement.module, names=[alias], level=0)
        renames = {}
        for name in sorted(globals_used):
            if name in self.definitions or name in self._active:
                continue
            if name in {'eval', 'exec', '__import__', 'compile'}:
                raise UnsupportedLowering(f'Dynamic execution in template: {name}')
            if name not in namespace:
                if hasattr(builtins, name):
                    continue
                raise UnsupportedLowering(f'Unbound template symbol: {name}')
            value = namespace[name]
            origin = getattr(value, '__module__', '')
            if inspect.isfunction(value) and origin.startswith('alteryx2python.'):
                renames[name] = self.function(value)
            elif isinstance(value, type) and origin.startswith('alteryx2python.tools.') and name.startswith('_'):
                renames[name] = self.function(value)
            elif isinstance(value, re.Pattern):
                self.imports.add('import re')
                constant = '_' + module_name.rsplit('.', 1)[-1] + '_' + name
                self.definitions[constant] = f'{constant} = re.compile({value.pattern!r}, {value.flags!r})'
                renames[name] = constant
            elif isinstance(value, type) and origin == 'alteryx2python.expressions.errors':
                self.definitions[name] = f'class {name}(ValueError):\n    pass'
            elif name in imports and not isinstance(value, (dict, list, tuple, set, str, int, float, bool, type(None))):
                statement = imports[name]
                if isinstance(statement, ast.ImportFrom) and statement.module.startswith('alteryx2python'):
                    raise UnsupportedLowering(f'Runtime dependency remains: {statement.module}.{name}')
                self.imports.add(ast.unparse(statement))
            elif inspect.ismodule(value) and not value.__name__.startswith('alteryx2python'):
                self.imports.add(f'import {value.__name__} as {name}')
            elif isinstance(value, (dict, list, tuple, set, str, int, float, bool, type(None))):
                constant = '_' + module_name.rsplit('.', 1)[-1] + '_' + name
                try:
                    literal = _literal(value)
                    ast.literal_eval(literal)
                except (ValueError, SyntaxError) as exc:
                    raise UnsupportedLowering(f'Non-literal global: {name}') from exc
                self.definitions[constant] = f'{constant} = {ast.unparse(literal)}'
                renames[name] = constant
            elif not hasattr(builtins, name):
                raise UnsupportedLowering(f'Unsupported global: {name}')
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or '').startswith('alteryx2python'):
                raise UnsupportedLowering(f'Late runtime import: {node.module}')
        return _Rename(renames).apply(tree)

    def future_imports(self):
        return sorted(item for item in self.imports if item.startswith('from __future__ import '))

    def retain_dependencies(self, roots, *, shared=None):
        """Keep the transitive dependencies of emitted calls. Reuse proven equal helper closures."""
        def loads(code):
            return {n.id for n in ast.walk(ast.parse(code)) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}

        dependencies = {name: loads(code) for name, code in self.definitions.items()}
        reusable = set()
        if shared is not None:
            # A suffix is only local to one linker. Equal names and even equal
            # bodies can refer to different specializations further down.
            candidates = {name for name, code in self.definitions.items() if shared.definitions.get(name) == code}
            symbols = self.definitions.keys() | shared.definitions.keys()
            while True:
                rejected = {name for name in candidates if dependencies[name] & (symbols - candidates)}
                if not rejected:
                    break
                candidates -= rejected
            reusable = {name for identity, name in self._names.items()
                        if name in candidates and shared._names.get(identity) == name}

        pending, keep, borrowed = set(roots), set(), set()
        while pending:
            name = pending.pop()
            if name in reusable:
                borrowed.add(name)
            elif name in dependencies and name not in keep:
                keep.add(name)
                pending.update(dependencies[name])
        self.definitions = {name: code for name, code in self.definitions.items() if name in keep}
        used = set(roots).union(*(dependencies[name] for name in keep))
        imports = set(self.future_imports())
        for source in self.imports - imports:
            for statement in ast.parse(source).body:
                statement.names = [alias for alias in statement.names if (alias.asname or alias.name.split('.')[0]) in used]
                if statement.names:
                    imports.add(ast.unparse(statement))
        if borrowed:
            imports.add(f"from .helpers import {', '.join(sorted(borrowed))}")
        self.imports = imports

    def render(self, *, include_future=True):
        future = self.future_imports()
        ordinary = sorted(self.imports.difference(future))
        return '\n'.join([*(future if include_future else []), *ordinary]) + '\n\n' + '\n\n'.join(self.definitions.values())
