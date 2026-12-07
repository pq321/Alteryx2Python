from __future__ import annotations

from typing import Any

from alteryx2python.parser.tool_parsers.common import ToolParserResult, text, child, as_list


def _text_operand(value: str) -> str:
    if '"' not in value:
        return f'"{value}"'
    if "'" not in value:
        return f"'{value}'"
    return " + CharFromInt(34) + ".join(f'"{part}"' for part in value.split('"'))


def parse_filter_config(raw_config: dict[str, Any], *, amp: bool = False) -> ToolParserResult:
    normalized = {
        "expression": text(raw_config.get("Expression"), ""),
        "mode": text(raw_config.get("Mode"), "Unknown"),
    }
    if normalized['mode'].strip() == 'Simple' and 'Simple' in raw_config:
        simple = child(raw_config, 'Simple')
        field = text(child(simple, 'Field'))
        operator = text(child(simple, 'Operator'))
        operand_config = child(simple, 'Operands')
        if not amp and 'Operands' not in simple:
            operand_config = child(raw_config, 'Operands')
        operands = [text(item) for item in as_list(child(operand_config, 'Operand'))]
        normalized['expression'] = ''
        if not field or ']' in field:
            raise ValueError('Simple Filter requires a valid field name')
        if operator in {'=', '!=', '>', '>=', '<', '<='} and len(operands) == 1:
            operand = _text_operand(operands[0])
            normalized['expression'] = f'[{field}] {operator} FilterOperand([{field}], {operand})'
        elif operator in {'IsNull', 'IsNotNull', 'IsEmpty', 'IsNotEmpty'}:
            function = 'IsNull' if 'Null' in operator else 'IsEmpty'
            normalized['expression'] = ('!' if 'Not' in operator else '') + f'{function}([{field}])'
        elif operator in {'IsTrue', 'IsFalse'}:
            normalized['expression'] = f'[{field}] = {operator == "IsTrue"}'
        elif operator in {'Contains', 'DoesNotContain', 'NotContains'} and len(operands) == 1:
            negate = '!' if operator != 'Contains' else ''
            normalized['expression'] = f'{negate}Contains([{field}], {_text_operand(operands[0])})'
        else:
            normalized['unsupported_operator'] = operator
        if len(operands) == 1 and operator in {'=', '!=', '>', '>=', '<', '<=', 'Contains', 'DoesNotContain', 'NotContains'}:
            normalized['simple_operand_path'] = (
                ("Simple", "Operands", "Operand") if 'Operands' in simple else ("Operands", "Operand")
            )
            normalized['simple_field'] = field
            normalized['simple_operator'] = operator
    return ToolParserResult(normalized_config=normalized)
