from __future__ import annotations

import re
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, snapshot_schema
from alteryx2python.expressions.functions import normalize_regex_pattern, normalize_regex_replacement
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool


def regex_match_series(values, pattern):
    return pd.array(
        [None if pd.isna(value) else pattern.fullmatch(str(value)) is not None for value in values],
        dtype="boolean",
    )


def regex_replace_series(values, pattern, template, copy_unmatched):
    replacement = normalize_regex_replacement(template)

    def replace(value):
        if pd.isna(value):
            return None
        text = str(value)
        if copy_unmatched:
            return pattern.sub(replacement, text)
        return "".join(match.expand(replacement) for match in pattern.finditer(text))

    return values.map(replace)


def _regex_flags(config: dict[str, Any]) -> int:
    return re.IGNORECASE if config.get("case_insensitive", True) else 0


def _tokens(value, pattern):
    if pd.isna(value):
        return []
    group = 1 if pattern.groups else 0
    return [match.group(group) for match in pattern.finditer(str(value))]


def tokenize_rows(frame, field, pattern):
    tokens = frame[field].map(lambda value: _tokens(value, pattern) or [None])
    output = frame.assign(**{field: tokens}).explode(field, ignore_index=True)
    values = output[field].astype(object)
    output[field] = values.where(values.notna(), None)
    return output


def tokenize_columns(frame, field, pattern, names):
    parts = [_tokens(value, pattern) for value in frame[field]]
    output = frame.copy()
    for index, name in enumerate(names):
        output[name] = pd.Series([row[index] if index < len(row) else None for row in parts],
                                 index=output.index, dtype=object)
    return output, [value for value, row in zip(frame[field], parts) if len(row) > len(names)]


def tokenize_settings(config):
    settings = config.get("parse_simple", {})
    mode = settings.get("error_handling", "")
    if mode not in {"", "Warn", "Ignore", "Error"}:
        raise ValueError(f"Unsupported RegEx Tokenize error handling: {mode}")
    split = bool(settings.get("split_to_rows"))
    count = int(settings.get("num_fields", 1))
    if not split and count < 1:
        raise ValueError("RegEx Tokenize requires at least one output column")
    root = settings.get("root_name", config["field"])
    return split, mode, [f"{root}{index}" for index in range(1, count + 1)]


def token_overflow_message(value):
    return f'The Value "{value}" had too many parts to fit the configured output columns.'


def regex_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    if "Input" not in inputs:
        raise KeyError("RegEx tool requires an Input anchor")
    input_frame = inputs["Input"]
    if not isinstance(input_frame, pd.DataFrame):
        raise TypeError("Input anchor must contain a pandas DataFrame")
    field = str(config.get("field", ""))
    ensure_fields_exist(input_frame, [field])
    method = str(config.get("method", "Match"))
    expression = str(config.get("regex_expression", ""))
    if method in {"Match", "Replace"}:
        expression = normalize_regex_pattern(expression)
    pattern = re.compile(expression, flags=_regex_flags(config))
    output = input_frame.copy()
    if method == "Match":
        match_field = str(config.get("match_field", f"{field}_Matched"))
        output[match_field] = regex_match_series(output[field], pattern)
    elif method == "Replace":
        template = str(config.get("replace_expression", ""))
        copy_unmatched = bool(config.get("copy_unmatched", True))
        output[field] = regex_replace_series(output[field], pattern, template, copy_unmatched)
    elif method == "ParseComplex":
        fields = [str(item) for item in config.get("parse_complex_fields", [])]
        for field_name in fields:
            output[field_name] = ""
        for index, value in output[field].items():
            match = pattern.search("" if pd.isna(value) else str(value))
            if match is None:
                continue
            for field_name, group in zip(fields, match.groups()):
                output.at[index, field_name] = "" if group is None else group
    elif method == "ParseSimple":
        split, mode, names = tokenize_settings(config)
        if split:
            output = tokenize_rows(input_frame, field, pattern)
        else:
            output, overflow = tokenize_columns(input_frame, field, pattern, names)
            if overflow and mode == "Error":
                raise NotImplementedError("RegEx Tokenize Error mode requires native streaming failure boundaries")
            if overflow and not mode:
                raise NotImplementedError("RegEx Tokenize overflow requires explicit ErrorHandling")
            if mode == "Warn":
                for value in overflow:
                    context.record_warning(token_overflow_message(value))
    else:
        raise NotImplementedError(f"RegEx method is not supported: {method}")

    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="RegEx",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Input": input_frame},
        outputs=outputs,
        status="success",
        config={
            "field": field,
            "method": method,
            "input_schema": snapshot_schema(input_frame),
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class RegExTool(BaseTool):
    tool_type = "RegEx"
    input_anchors = ("Input",)
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return regex_tool(inputs, config, context)
