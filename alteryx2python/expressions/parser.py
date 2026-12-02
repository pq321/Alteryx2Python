from __future__ import annotations

from datetime import datetime
from sys import float_info

from alteryx2python.expressions.ast import (
    BinaryExpression,
    ConditionalExpression,
    FieldReference,
    FunctionExpression,
    LiteralExpression,
    UnaryExpression,
)
from alteryx2python.expressions.errors import UnsupportedExpressionError
from alteryx2python.expressions.lexer import tokenize


from alteryx2python.expressions.functions import FUNCTION_REGISTRY

SUPPORTED_FUNCTIONS = frozenset(FUNCTION_REGISTRY) | {"IIF", "SWITCH"}


class _ExpressionParser:
    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens
        self.position = 0

    def parse(self):
        node = self._parse_logical()
        if self._peek() is not None:
            raise UnsupportedExpressionError(f"Unexpected expression token: {self._peek()}")
        return node

    def _parse_if(self):
        conditional = self._parse_if_tail()
        self._expect_keyword("ENDIF")
        return conditional

    def _parse_if_tail(self):
        condition = self._parse_logical()
        self._expect_keyword("THEN")
        true_value = self._parse_logical(stop_keywords={"ELSE", "ELSEIF"})
        if self._match_keyword("ELSEIF"):
            false_value = self._parse_if_tail()
        else:
            self._expect_keyword("ELSE")
            false_value = self._parse_logical(stop_keywords={"ENDIF"})
        return ConditionalExpression(condition=condition, true_value=true_value, false_value=false_value)

    def _parse_logical(self, stop_keywords: set[str] | None = None):
        # Formula2 gives AND and OR the same precedence and groups from the left.
        node = self._parse_comparison(stop_keywords)
        while (self._peek() or "").upper() in {"AND", "OR"}:
            operator = self._advance().upper()
            node = BinaryExpression(node, operator, self._parse_comparison(stop_keywords))
        return node

    def _parse_comparison(self, stop_keywords: set[str] | None = None):
        node = self._parse_additive(stop_keywords)
        negate_membership = [
            token.upper() for token in self.tokens[self.position:self.position + 2]
        ] == ["NOT", "IN"]
        if negate_membership:
            self._advance()
        if self._match_keyword("IN", stop_keywords):
            self._expect("(")
            options = [self._parse_logical()]
            while self._peek() == ",":
                self._advance()
                options.append(self._parse_logical())
            self._expect(")")
            membership = FunctionExpression("In", [node, *options])
            return UnaryExpression("!", membership) if negate_membership else membership
        while self._peek() in {">", ">=", "<", "<=", "=", "==", "!="}:
            operator = self._advance()
            node = BinaryExpression(node, operator, self._parse_additive(stop_keywords))
        return node

    def _parse_additive(self, stop_keywords: set[str] | None = None):
        node = self._parse_multiplicative(stop_keywords)
        while self._peek() in {"+", "-"}:
            operator = self._advance()
            node = BinaryExpression(node, operator, self._parse_multiplicative(stop_keywords))
        return node

    def _parse_multiplicative(self, stop_keywords: set[str] | None = None):
        node = self._parse_unary(stop_keywords)
        while self._peek() in {"*", "/", "%"}:
            operator = self._advance()
            node = BinaryExpression(node, operator, self._parse_unary(stop_keywords))
        return node

    def _parse_unary(self, stop_keywords: set[str] | None = None):
        if self._peek() in {"!", "-"}:
            operator = self._advance()
            operand = self._parse_unary(stop_keywords)
            if operator == "-" and isinstance(operand, LiteralExpression) and isinstance(operand.value, float) and operand.value == 0:
                return LiteralExpression(0.0)
            return UnaryExpression(operator, operand)
        if self._match_keyword("NOT", stop_keywords):
            return UnaryExpression("!", self._parse_unary(stop_keywords))
        if self._peek() == "+":
            self._advance()
            return self._parse_unary(stop_keywords)
        node = self._parse_primary(stop_keywords)
        if self._peek() == "^":
            self._advance()
            return BinaryExpression(node, "^", self._parse_unary(stop_keywords))
        return node

    def _parse_primary(self, stop_keywords: set[str] | None = None):
        token = self._peek()
        if token is None:
            raise UnsupportedExpressionError("Unexpected end of expression")
        if stop_keywords and token.upper() in stop_keywords:
            raise UnsupportedExpressionError(f"Unexpected expression terminator: {token}")
        if self._match_keyword("IF"):
            return self._parse_if()
        if token == "(":
            self._advance()
            node = self._parse_logical()
            self._expect(")")
            return node
        if token.startswith("[") and token.endswith("]"):
            self._advance()
            return FieldReference(token[1:-1])
        if (token.startswith('"') and token.endswith('"')) or (token.startswith("'") and token.endswith("'")):
            self._advance()
            return LiteralExpression(token[1:-1])
        if token.upper() in {'TRUE', 'FALSE'} and not self._looks_like_function():
            self._advance()
            return LiteralExpression(token.upper() == 'TRUE')
        if _is_number(token):
            self._advance()
            if any(marker in token.lower() for marker in ".e"):
                number = float(token)
                return LiteralExpression(0.0 if abs(number) < float_info.min else number)
            integer = int(token)
            return LiteralExpression(integer if integer <= (1 << 63) - 1 else float(token))
        if token.startswith("#"):
            self._advance()
            value = token[1:-1]
            try:
                return LiteralExpression(datetime.fromisoformat(value).isoformat(sep=" "))
            except ValueError as error:
                raise UnsupportedExpressionError(f"Invalid date literal: {token}") from error
        if self._looks_like_function():
            return self._parse_function()
        if _is_identifier(token):
            self._advance()
            return FieldReference(token)
        raise UnsupportedExpressionError(f"Unsupported expression token: {token}")

    def _parse_function(self):
        name = self._advance()
        normalized_name = name.upper()
        if normalized_name not in SUPPORTED_FUNCTIONS:
            raise UnsupportedExpressionError(f"Unsupported expression function: {name}")
        self._expect("(")
        args = []
        if self._peek() != ")":
            while True:
                args.append(self._parse_logical())
                if self._peek() != ",":
                    break
                self._advance()
        self._expect(")")
        if normalized_name == "IIF":
            if len(args) != 3:
                raise UnsupportedExpressionError("IIF requires three arguments")
            return ConditionalExpression(*args)
        if normalized_name == "SWITCH":
            if len(args) < 4 or len(args) % 2:
                raise UnsupportedExpressionError("Switch requires a value, default and at least one case/result pair")
            selector, result, *pairs = args
            for index in range(len(pairs) - 2, -1, -2):
                condition = BinaryExpression(selector, "=", pairs[index])
                result = ConditionalExpression(condition, pairs[index + 1], result)
            return result
        return FunctionExpression(name=name, args=args)

    def _looks_like_function(self) -> bool:
        return self.position + 1 < len(self.tokens) and self.tokens[self.position + 1] == "("

    def _peek(self) -> str | None:
        if self.position >= len(self.tokens):
            return None
        return self.tokens[self.position]

    def _advance(self) -> str:
        token = self._peek()
        if token is None:
            raise UnsupportedExpressionError("Unexpected end of expression")
        self.position += 1
        return token

    def _expect(self, expected: str) -> None:
        token = self._advance()
        if token != expected:
            raise UnsupportedExpressionError(f"Expected {expected}, got {token}")

    def _expect_keyword(self, keyword: str) -> None:
        token = self._advance()
        if token.upper() != keyword:
            raise UnsupportedExpressionError(f"Expected {keyword}, got {token}")

    def _match_keyword(self, keyword: str, stop_keywords: set[str] | None = None) -> bool:
        token = self._peek()
        if token is None:
            return False
        if stop_keywords and token.upper() in stop_keywords:
            return False
        if token.upper() != keyword:
            return False
        self.position += 1
        return True


def _is_number(token: str) -> bool:
    if not token[0].isdigit() and not token.startswith("."):
        return False
    try:
        float(token)
    except ValueError:
        return False
    return True


def _is_identifier(token: str) -> bool:
    return token.replace("_", "").isalnum() and not token[0].isdigit()


def parse_expression(expression: str):
    stripped = expression.strip()
    if not stripped:
        raise UnsupportedExpressionError("Empty expressions are not supported")
    return _ExpressionParser(tokenize(stripped)).parse()
