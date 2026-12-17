"""Lay out lowered expressions without evaluating untaken branches."""

from __future__ import annotations

import ast

from alteryx2python.generator.stage_names import _field_name


def column_list(prefix, names, suffix="", *, width=95):
    """Wrap between columns, preserving exact names and column order."""
    line = prefix + repr(names) + suffix
    if len(line) <= width:
        return [line]
    indent = " " * (len(prefix) - len(prefix.lstrip()))
    lines = [prefix + "["]
    row = ""
    for name in names:
        value = repr(name) + ","
        if row and len(indent) + len(row) + len(value) + 5 > width:
            lines.append(indent + "    " + row)
            row = ""
        row = f"{row} {value}" if row else value
    if row:
        lines.append(indent + "    " + row)
    return [*lines, indent + "]" + suffix]


def _condition(test: ast.expr) -> str:
    if isinstance(test, ast.BoolOp) and len(ast.unparse(test)) > 78:
        op = "and" if isinstance(test.op, ast.And) else "or"
        # Parenthesize mixed boolean operators to preserve grouping.
        parts = [f"({ast.unparse(v)})" if isinstance(v, ast.BoolOp) else ast.unparse(v) for v in test.values]
        return "(\n    " + f"\n    {op} ".join(parts) + "\n)"
    return ast.unparse(test)


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.BinOp):
        return {ast.Mult: "product", ast.Sub: "difference", ast.Div: "ratio"}.get(type(node.op), "amount")
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id == "_number" and node.args:
            return _name(node.args[0])
        if node.func.id == "_field" and len(node.args) == 2 and isinstance(node.args[1], ast.Constant):
            return _field_name(str(node.args[1].value))
        return {"_add": "total", "_compare": "matches", "_apply_binary_series": "series"}.get(
            node.func.id, "value"
        )
    return "value"


def _split_value(node: ast.expr, reserved: set[str], lines: list[str]) -> str:
    """Split eager arithmetic in evaluation order. Keep lazy operands intact."""

    def local(value):
        if isinstance(value, (ast.Constant, ast.Name)):
            return value
        code = render(value)
        stem = _name(value)
        name = stem
        index = 1
        while name in reserved:
            index += 1
            name = f"{stem}_{index}"
        reserved.add(name)
        lines.append(f"{name} = {code}")
        return ast.Name(id=name, ctx=ast.Load())

    def render(value):
        code = ast.unparse(value)
        if len(code) <= 78:
            return code
        if isinstance(value, ast.BinOp):
            value.left = local(value.left)
            value.right = local(value.right)
        elif isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and not value.keywords:
            value.args = [local(arg) for arg in value.args]
        elif isinstance(value, ast.BoolOp):
            return _condition(value)
        return ast.unparse(value)

    return render(node)


def row_helper(name: str, expression: str, *, multirow: bool = False) -> list[str]:
    """Build a named calculation from an already bound Python expression."""
    root = ast.parse(expression, mode="eval").body
    reserved = {node.id for node in ast.walk(root) if isinstance(node, ast.Name)}
    args = "row, _field_types" if multirow else "row"
    lines = [f"def {name}({args}):"]

    def add(indent, code):
        lines.extend(indent + line for line in code.splitlines())

    def emit(value, indent, target="return "):
        if isinstance(value, ast.IfExp):
            # For IF test THEN X + Y ELSE X, evaluate the condition first and X
            # exactly once. In particular Y can depend on a missing previous row.
            yes, no = value.body, value.orelse
            if (
                isinstance(yes, ast.Call)
                and isinstance(yes.func, ast.Name)
                and yes.func.id == "_add"
                and len(yes.args) == 2
                and ast.dump(yes.args[0]) == ast.dump(no)
                and isinstance(no, ast.BinOp)
                and not reserved.intersection({"matches", "current"})
            ):
                reserved.update({"matches", "current"})
                add(indent, f"matches = {_condition(value.test)}")
                emit(no, indent, "current = ")
                add(indent, "if matches:")
                add(indent + "    ", f"{target}_add(current, {ast.unparse(yes.args[1])})")
                add(indent, "else:")
                add(indent + "    ", target + "current")
                return
            keyword = "if"
            while isinstance(value, ast.IfExp):
                add(indent, f"{keyword} {_condition(value.test)}:")
                emit(value.body, indent + "    ", target)
                keyword, value = "elif", value.orelse
            add(indent, "else:")
            emit(value, indent + "    ", target)
        else:
            bindings = []
            code = _split_value(value, reserved, bindings)
            for binding in bindings:
                add(indent, binding)
            add(indent, target + code)

    if (
        isinstance(root, ast.Call)
        and isinstance(root.func, ast.Name)
        and root.args
        and isinstance(root.args[0], ast.IfExp)
        and "selected" not in reserved
    ):
        reserved.add("selected")
        emit(root.args[0], "    ", "selected = ")
        root.args[0] = ast.Name(id="selected", ctx=ast.Load())
    emit(root, "    ")
    return lines


def _leading_operand(node: ast.expr):
    """Find the first eager operand. Never descend into a condition or a lazy branch."""
    if isinstance(node, ast.BinOp):
        return node, "left"
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute):
            receiver = node.func
            while isinstance(receiver.value, ast.Attribute):
                receiver = receiver.value
            return receiver, "value"
        if isinstance(node.func, ast.Name) and node.args and not isinstance(node.args[0], ast.Starred):
            return node, "args"
    return None


def series_assignment(target: str, expression: str) -> list[str]:
    """Keep chained vector operations in evaluation order with one named intermediate."""
    if len(target) + len(expression) <= 108:
        return [f"{target} = {expression}"]
    node = ast.parse(expression, mode="eval").body
    names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
    stem = _field_name(target.split("[", 1)[-1].strip("]'\""))
    temp = f"_{stem}_part"
    while temp in names:
        temp += "_"
    lines = []

    def emit(dest, value):
        leading = _leading_operand(value)
        if len(ast.unparse(value)) + len(dest) > 100 and leading:
            parent, attr = leading
            child = parent.args[0] if attr == "args" else getattr(parent, attr)
            if isinstance(child, (ast.BinOp, ast.Call)) and len(ast.unparse(child)) > 48:
                emit(temp, child)
                local = ast.Name(id=temp, ctx=ast.Load())
                if attr == "args":
                    parent.args[0] = local
                else:
                    setattr(parent, attr, local)
        code = ast.unparse(value)
        if len(code) + len(dest) > 108 and isinstance(value, ast.Call) and (value.args or value.keywords):
            lines.append(f"{dest} = {ast.unparse(value.func)}(")
            lines.extend(f"    {ast.unparse(arg)}," for arg in [*value.args, *value.keywords])
            lines.append(")")
        else:
            lines.append(f"{dest} = {code}")

    emit(target, node)
    return lines
