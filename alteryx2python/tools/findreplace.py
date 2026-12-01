from __future__ import annotations

import re
from typing import Any

import pandas as pd

from alteryx2python.comparison.schema_diff import ensure_fields_exist, snapshot_schema
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.tools.base_tool import BaseTool


FIND_MODES = ("FindAny", "FindBegin", "FindWhole")
REPLACE_MODES = ("Replace", "Append")
# Designer 2025.1.2 checks the adjacent UTF-16 unit with UCRT iswspace/iswpunct.
WORD_BREAK = (
    r"[\u0009-\u000d\u0020-\u002f\u003a-\u0040\u005b-\u0060\u007b-\u007e\u0085\u00a0-\u00bf"
    r"\u00d7\u00f7\u037e\u0387\u055a-\u055f\u0589-\u058a\u05be\u05c0\u05c3\u05c6\u05f3-\u05f4"
    r"\u0609-\u060a\u060c-\u060d\u061b\u061e-\u061f\u066a-\u066d\u06d4\u0700-\u070d\u07f7-\u07f9"
    r"\u0964-\u0965\u0970\u0df4\u0e4f\u0e5a-\u0e5b\u0f04-\u0f12\u0f3a-\u0f3d\u0f85\u0fd0-\u0fd4"
    r"\u104a-\u104f\u10fb\u1361-\u1368\u166d-\u166e\u1680\u169b-\u169c\u16eb-\u16ed\u1735-\u1736"
    r"\u17d4-\u17d6\u17d8-\u17da\u1800-\u180a\u180e\u1944-\u1945\u19de-\u19df\u1a1e-\u1a1f"
    r"\u1b5a-\u1b60\u1c3b-\u1c3f\u1c7e-\u1c7f\u2000-\u200a\u2010-\u2029\u202f-\u2043\u2045-\u2051"
    r"\u2053-\u205f\u207d-\u207e\u208d-\u208e\u2329-\u232a\u2768-\u2775\u27c5-\u27c6\u27e6-\u27ef"
    r"\u2983-\u2998\u29d8-\u29db\u29fc-\u29fd\u2cf9-\u2cfc\u2cfe-\u2cff\u2e00-\u2e2e\u2e30\u3000-\u3003"
    r"\u3008-\u3011\u3014-\u301f\u3030\u303d\u30a0\u30fb\ua60d-\ua60f\ua673\ua67e\ua874-\ua877"
    r"\ua8ce-\ua8cf\ua92e-\ua92f\ua95f\uaa5c-\uaa5f\ufd3e-\ufd3f\ufe10-\ufe19\ufe30-\ufe52\ufe54-\ufe61"
    r"\ufe63\ufe68\ufe6a-\ufe6b\uff01-\uff03\uff05-\uff0a\uff0c-\uff0f\uff1a-\uff1b\uff1f-\uff20"
    r"\uff3b-\uff3d\uff3f\uff5b\uff5d\uff5f-\uff65]"
)


def findreplace_modes(config):
    modes = []
    for key, label, allowed in (
        ("find_mode", "FindMode", FIND_MODES),
        ("replace_mode", "ReplaceMode", REPLACE_MODES),
    ):
        value = config.get(key, "")
        if not value:
            raise ValueError(f"FindReplace requires {label}")
        mode = next((item for item in allowed if item.lower() == str(value).lower()), None)
        if mode is None:
            raise ValueError(f"FindReplace unknown {label} {value!r}. Expected {', '.join(allowed)}")
        modes.append(mode)
    if modes[1] == "Replace" and "replace_multiple_found" not in config:
        raise ValueError("FindReplace requires ReplaceMultipleFound in Replace mode")
    if modes[1] == "Append" and not config.get("append_fields"):
        raise ValueError("FindReplace: No fields selected to append")
    return tuple(modes)


def _input_frame(inputs: dict[str, pd.DataFrame], anchor: str) -> pd.DataFrame:
    if anchor not in inputs:
        raise KeyError(f"FindReplace tool requires a {anchor} anchor")
    frame = inputs[anchor]
    if not isinstance(frame, pd.DataFrame):
        raise TypeError(f"{anchor} anchor must contain a pandas DataFrame")
    return frame


def findreplace_frames(
    targets, source, field_find, field_search, find_mode, replace_mode,
    replace_field, append_fields, no_case, whole_word, replace_multiple,
):
    ensure_fields_exist(targets, [field_find])
    fields = append_fields if replace_mode == "Append" else [replace_field]
    ensure_fields_exist(source, [field_search, *fields])
    output = targets.copy()

    def key(value):
        return value.lower() if no_case else value

    rows = {}
    for row in source.to_dict("records"):
        term = row[field_search]
        if pd.notna(term) and str(term):
            rows[key(str(term))] = row
    # At each position Designer chooses the longest key, with the last copy of a duplicate key.
    alternatives = "|".join(re.escape(term) for term in sorted(rows, key=len, reverse=True))
    pattern = f"(?:{alternatives})"
    if whole_word and find_mode != "FindWhole":
        pattern = rf"(?:\A|(?<={WORD_BREAK})){pattern}(?=\Z|\x00|{WORD_BREAK})"
    if find_mode in ("FindBegin", "FindWhole"):
        pattern = rf"\A{pattern}"
    if find_mode == "FindWhole":
        pattern = rf"{pattern}\Z"
    matcher = re.compile(pattern, re.IGNORECASE if no_case else 0) if rows else None

    def match_row(match):
        return rows.get(key(match[0]))

    if replace_mode == "Append":
        matched = output[field_find].map(
            lambda value: match_row(match)
            if matcher is not None and pd.notna(value) and (match := matcher.search(str(value))) else None
        )
        seen = {str(name).casefold() for name in output.columns}
        for field in fields:
            name = field
            suffix = 2
            while name.casefold() in seen:
                name = f"{field}{suffix}"
                suffix += 1
            seen.add(name.casefold())
            output[name] = pd.Series(
                [None if not isinstance(row, dict) else row[field] for row in matched],
                index=output.index, dtype=object,
            )
        return output

    if matcher is not None:
        def substitute(match):
            row = match_row(match)
            if row is None:
                return match[0]
            value = row[replace_field]
            return "" if pd.isna(value) else str(value)

        count = 0 if find_mode == "FindAny" and replace_multiple else 1
        output[field_find] = output[field_find].map(
            lambda value: matcher.sub(substitute, str(value), count) if pd.notna(value) else value
        )
        for field in targets.attrs.get("alteryx_schema", []):
            if field["name"] == field_find and field.get("type") in ("String", "WString", "V_String", "V_WString"):
                output[field_find] = output[field_find].str.slice(0, int(field["size"]))
                break
    return output


def findreplace_tool(
    inputs: dict[str, pd.DataFrame],
    config: dict[str, Any],
    context: WorkflowContext,
) -> dict[str, pd.DataFrame]:
    targets = _input_frame(inputs, "Targets")
    source = _input_frame(inputs, "Source")
    field_find = str(config.get("field_find", ""))
    find_mode, replace_mode = findreplace_modes(config)
    output = findreplace_frames(
        targets, source, field_find, config.get("field_search", ""), find_mode, replace_mode,
        config.get("replace_found_field", ""), config.get("append_fields", []),
        config.get("no_case", False), config.get("match_whole_word", False), config.get("replace_multiple_found", True),
    )

    outputs = {"Output": output}
    context.record_node(
        node_id=str(config.get("node_id", "unknown")),
        tool_type="FindReplace",
        source_tool_id=config.get("source_tool_id"),
        inputs={"Targets": targets, "Source": source},
        outputs=outputs,
        status="success",
        config={
            "field_find": field_find,
            "field_search": config.get("field_search"),
            "replace_mode": replace_mode,
            "input_schema": {"Targets": snapshot_schema(targets), "Source": snapshot_schema(source)},
            "output_schema": snapshot_schema(output),
        },
    )
    return outputs


class FindReplaceTool(BaseTool):
    tool_type = "FindReplace"
    input_anchors = ("Targets", "Source")
    output_anchors = ("Output",)

    def execute(
        self,
        inputs: dict[str, pd.DataFrame],
        config: dict[str, Any],
        context: WorkflowContext,
    ) -> dict[str, pd.DataFrame]:
        return findreplace_tool(inputs, config, context)
