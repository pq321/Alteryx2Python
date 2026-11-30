from __future__ import annotations

import re

from alteryx2python.expressions.errors import UnsupportedExpressionError

KEYWORDS = {"IF", "THEN", "ELSE", "ELSEIF", "ENDIF", "AND", "OR", "NOT", "IN"}
_NUMBER = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def tokenize(expression: str) -> list[str]:
    logical_operators = {"&&": "AND", "||": "OR", "<>": "!="}
    punctuation = "(),+-*/><!=^%"
    tokens: list[str] = []
    index = 0
    while index < len(expression):
        char = expression[index]
        if char.isspace():
            index += 1
            continue
        if expression.startswith("//", index):
            end = expression.find("\n", index + 2)
            index = len(expression) if end < 0 else end + 1
            continue
        if expression.startswith("/*", index):
            end = expression.find("*/", index + 2)
            if end < 0:
                raise UnsupportedExpressionError("Unterminated expression comment")
            index = end + 2
            continue
        if char == "#":
            end = expression.find("#", index + 1)
            if end < 0:
                raise UnsupportedExpressionError("Unterminated date literal")
            tokens.append(expression[index:end + 1])
            index = end + 1
            continue
        if char in {'"', "'"}:
            quote = char
            end = index + 1
            escaped = False
            while end < len(expression):
                if expression[end] == quote and not escaped:
                    break
                escaped = quote == '"' and expression[end] == "\\" and not escaped
                if expression[end] != "\\":
                    escaped = False
                end += 1
            if end >= len(expression):
                tokens.append(expression[index:])
                break
            tokens.append(expression[index : end + 1])
            index = end + 1
            continue
        if char == "[":
            end = expression.find("]", index + 1)
            if end == -1:
                tokens.append(expression[index:])
                break
            tokens.append(expression[index : end + 1])
            index = end + 1
            continue
        pair = expression[index : index + 2]
        if pair in {">=", "<=", "==", "!="} or pair in logical_operators:
            tokens.append(logical_operators.get(pair, pair))
            index += 2
            continue
        number = _NUMBER.match(expression, index)
        if number is not None:
            tokens.append(number[0])
            index = number.end()
            continue
        if char in punctuation:
            tokens.append(char)
            index += 1
            continue
        end = index
        while (
            end < len(expression)
            and not expression[end].isspace()
            and expression[end] not in punctuation
            and expression[end : end + 2] not in logical_operators
        ):
            end += 1
        tokens.append(expression[index:end])
        index = end
    return tokens
