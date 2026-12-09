"""Shared report fragments for local Render and Email adapters."""
from __future__ import annotations

import html
import json
import re

import pandas as pd
from alteryx2python.tools.report_charts import chart_options, report_chart


def report_table(frame, fields, groups, show_header):
    if "Table" in groups:
        raise ValueError("Table cannot also be a group field")
    partitions = frame.groupby(groups, sort=True, dropna=False, observed=True) if groups else [((), frame)]
    records = []
    for keys, partition in partitions:
        if not isinstance(keys, tuple):
            keys = (keys,)
        selected = partition.loc[:, fields] if fields else partition
        table = json.loads(selected.to_json(orient="split", index=False, date_format="iso", double_precision=15))
        table.update(kind="table", header=show_header)
        records.append({**dict(zip(groups, keys)), "Table": json.dumps({"report_blocks": [table]})})
    return pd.DataFrame(records, columns=[*groups, "Table"])


def report_field(frame, field):
    if field in frame:
        return field
    aliases = [name for name in ("Table", "Layout", "Report", "Chart") if name in frame]
    if field in {"Table", "Layout", "Report"} and len(aliases) == 1:
        return aliases[0]
    raise ValueError(f"Report field is missing: {field!r}")


def report_fragment(cell):
    if not isinstance(cell, str):
        raise ValueError("Expected a report fragment string")
    if cell.startswith('{"report_blocks":'):
        fragment = json.loads(cell)
        return fragment
    # Existing workflows can bind literal HTML or plain body strings to Email.
    return {"report_blocks": [{"kind": "literal", "html": cell}]}


def report_html(cell):
    fragment = report_fragment(cell)
    pieces = []
    for block in fragment["report_blocks"]:
        if block["kind"] == "table":
            frame = pd.DataFrame(block["data"], columns=block["columns"], dtype=object)
            pieces.append(frame.to_html(index=False, border=0, header=block["header"], escape=True))
        elif block["kind"] == "image":
            if block["mime"] != "image/png":
                raise ValueError("Unsupported report image format")
            data = html.escape(block["data_b64"], quote=True)
            alt = html.escape(block.get("alt", ""), quote=True)
            pieces.append(f'<img src="data:image/png;base64,{data}" alt="{alt}">')
        elif block["kind"] in {"text", "literal"}:
            pieces.append(block["html"])
        else:
            raise NotImplementedError(f"Unsupported report fragment: {block['kind']}")
    body = "\n".join(pieces)
    return f"<section data-name=\"{html.escape(fragment['section_name'])}\">{body}</section>" if "section_name" in fragment else body


def report_text(block, output_field):
    return pd.DataFrame({output_field: [json.dumps({"report_blocks": [block]})]})


def report_text_wrapper(frame, field, block, header=True):
    field = report_field(frame, field)
    result = frame.copy()
    cells = []
    for value in frame[field]:
        fragment = report_fragment(value)
        blocks = fragment["report_blocks"]
        fragment["report_blocks"] = [block, *blocks] if header else [*blocks, block]
        cells.append(json.dumps(fragment))
    result[field] = cells
    return result


def report_layout(frame, groups, fields, section_field, per_record):
    if "Layout" in groups:
        raise ValueError("Layout cannot also be a group field")
    if not len(frame.columns):
        raise ValueError("Report Layout requires an input schema with report fields")
    if missing := [field for field in groups if field not in frame]:
        raise ValueError(f"Report Layout group fields are missing: {missing!r}")
    fields = [report_field(frame, field) for field in fields]
    if per_record:
        partitions = [((), frame.iloc[index:index + 1]) for index in range(len(frame))]
    elif groups:
        partitions = frame.groupby(groups, sort=True, dropna=False, observed=True)
    else:
        partitions = [((), frame)]
    records = []
    for keys, rows in partitions:
        keys = keys if isinstance(keys, tuple) else (keys,)
        record = rows.drop(columns=fields).iloc[0].to_dict() if per_record else dict(zip(groups, keys))
        fragments = [report_fragment(row[field]) for row in rows.to_dict("records") for field in fields]
        layout = {"report_blocks": [block for fragment in fragments for block in fragment["report_blocks"]]}
        if section_field is not None:
            label = record[section_field]
            if pd.isna(label):
                raise ValueError(f"Layout section field {section_field!r} contains a null value")
            layout["section_name"] = str(label)
        records.append({**record, "Layout": json.dumps(layout)})
    columns = [column for column in frame.columns if column not in fields] if per_record else groups
    return pd.DataFrame(records, columns=[*columns, "Layout"])


_RTF_TOKEN = re.compile(r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|([^{}\\]+)")


def rich_text_block(source):
    """Read a bounded RTF 1 text subset with scoped styles and Unicode."""
    if not source.startswith(r"{\rtf1") or not source.rstrip().endswith("}"):
        raise ValueError("Malformed RTF document")
    stack = []
    state = {"b": False, "i": False, "ul": False, "size": None, "color": None,
             "align": "left", "uc": 1, "skip": False, "colors": False}
    palette = None
    rgb = {}
    runs, paragraphs = [], []
    fallback = 0
    position = 0
    alignment = "left"

    def write(value, *, unicode=False):
        nonlocal fallback, alignment
        if state["skip"]:
            return
        if not unicode and fallback:
            ignored = min(len(value), fallback)
            fallback -= ignored
            value = value[ignored:]
        if not value:
            return
        alignment = state["align"]
        style = (state["b"], state["i"], state["ul"], state["size"], state["color"])
        if runs and runs[-1][0] == style:
            runs[-1][1].append(value)
        else:
            runs.append((style, [value]))

    def finish_paragraph():
        paragraphs.append((alignment, runs.copy()))
        runs.clear()

    for match in _RTF_TOKEN.finditer(source):
        if match.start() != position:
            raise ValueError("Malformed RTF control sequence")
        position = match.end()
        word, argument, byte, symbol, brace, literal = match.groups()
        if brace == "{":
            if state["colors"]:
                raise ValueError("Malformed RTF color table group")
            stack.append(state.copy())
            state["start"] = True
            continue
        if brace == "}":
            if not stack:
                raise ValueError("Unbalanced RTF document")
            if state["colors"] and (rgb or not palette):
                raise ValueError("Incomplete RTF color table")
            state = stack.pop()
            continue
        if not stack:
            if literal and not literal.strip():
                continue
            raise ValueError("RTF content outside its top-level group")
        at_start = state.pop("start", False)
        if at_start and word in {"fonttbl", "generator"}:
            state["skip"] = True
        if state["skip"]:
            continue
        number = int(argument) if argument is not None else None
        if at_start and word == "colortbl":
            if palette is not None:
                raise ValueError("Multiple RTF color tables")
            palette = []
            state["colors"] = True
        elif state["colors"]:
            if word in {"red", "green", "blue"} and number is not None and 0 <= number <= 255 and word not in rgb:
                rgb[word] = number
            elif literal is not None and not literal.replace(";", "").strip():
                for _ in range(literal.count(";")):
                    palette.append("#" + "".join(f"{rgb.get(channel, 0):02x}"
                                                for channel in ("red", "green", "blue")) if rgb else None)
                    rgb.clear()
            else:
                raise ValueError("Invalid RTF color table entry")
        elif word == "cf":
            if number is None or number < 0 or (number and (palette is None or number >= len(palette))):
                raise ValueError("Invalid RTF foreground color index")
            state["color"] = palette[number] if palette else None
        elif word in {"b", "i", "ul"}:
            state[word] = number != 0
        elif word == "ulnone":
            state["ul"] = False
        elif word in {"ql", "qc", "qr", "qj"}:
            state["align"] = {"ql": "left", "qc": "center", "qr": "right", "qj": "justify"}[word]
        elif word == "pard":
            state["align"] = "left"
        elif word == "plain":
            state.update(b=False, i=False, ul=False, size=None, color=None)
        elif word == "uc" and number is not None and 0 <= number <= 8:
            state["uc"] = number
        elif word == "u" and number is not None and -32768 <= number <= 65535:
            write(chr(number % 65536), unicode=True)
            fallback = state["uc"]
        elif word == "par":
            finish_paragraph()
        elif word in {"line", "tab"}:
            write("\n" if word == "line" else "\t")
        elif word == "fs" and number is not None and 0 < number <= 2000:
            state["size"] = number / 2
        elif word in {"rtf", "ansi", "deff", "deflang", "f", "viewkind"} or (word == "ansicpg" and number == 1252):
            continue
        elif word:
            raise NotImplementedError(f"Unsupported RTF structure: \\{word}")
        elif byte:
            write(bytes.fromhex(byte).decode("cp1252"))
        elif symbol in {"\\", "{", "}", "~", "_", "-"}:
            write({"~": "\u00a0", "_": "\u2011", "-": "\u00ad"}.get(symbol, symbol))
        elif symbol:
            raise NotImplementedError(f"Unsupported RTF structure: \\{symbol}")
        elif literal:
            write(literal.replace("\r", "").replace("\n", ""))
    if stack or position != len(source):
        raise ValueError("Unbalanced or malformed RTF document")
    if runs or not paragraphs:
        finish_paragraph()
    plain, styled, structured = [], [], []
    for alignment, paragraph in paragraphs:
        text_runs = []
        html_runs = []
        structured_runs = []
        for styles, pieces in paragraph:
            try:
                text = "".join(pieces).encode("utf-16", "surrogatepass").decode("utf-16")
            except UnicodeError as error:
                raise ValueError("RTF contains malformed Unicode") from error
            text_runs.append(text)
            rendered = html.escape(text).replace("\n", "<br>").replace("\t", "&#9;")
            for enabled, tag in zip(styles, ("strong", "em", "u")):
                if enabled:
                    rendered = f"<{tag}>{rendered}</{tag}>"
            bold, italic, underline, size, color = styles
            structured_runs.append(dict(text=text, bold=bold, italic=italic, underline=underline,
                                        size_pt=size, color=color))
            css = ([f"font-size:{size:g}pt"] if size is not None else []) + ([f"color:{color}"] if color else [])
            if css:
                rendered = f'<span style="{";".join(css)}">{rendered}</span>'
            html_runs.append(rendered)
        plain.append("".join(text_runs))
        styled.append(f'<p style="text-align:{alignment}">{"".join(html_runs)}</p>')
        structured.append({"align": alignment, "runs": structured_runs})
    return {"kind": "text", "text": "\n".join(plain), "html": "\n".join(styled), "paragraphs": structured}


def report_operation(kind, config):
    """Validate saved report configuration and return its explicit lowering."""
    if kind == "AlteryxReportChartGui":
        return report_chart, (chart_options(config),)
    if kind == "PortfolioComposerTable":
        if config.get("table_mode", "Basic") != "Basic" or config.get("show_bar_graph"):
            raise NotImplementedError("Only a Basic reporting table is supported")
        return report_table, (config.get("table_fields", []), config.get("grouping_fields", []),
                              config.get("show_header") is not False)
    if kind == "PortfolioComposerText":
        if config.get("raw_mode"):
            raise NotImplementedError("Raw report text requires a verified template")
        if config.get("rich_text_mode"):
            block = rich_text_block(config.get("rich_text", ""))
        else:
            message = config.get("message", "")
            block = {"kind": "text", "text": message, "html": f"<p>{html.escape(message)}</p>"}
        if config.get("header_mode"):
            position = (config.get("position") or "Above").casefold()
            if position not in {"above", "below"}:
                raise NotImplementedError(f"Unsupported report text wrapper position: {position!r}")
            return report_text_wrapper, (config.get("header_field") or "Report", block, position == "above")
        return report_text, (block, config.get("output_field") or "Report")
    if kind == "PortfolioComposerLayout":
        mode = config.get("grouping_mode") or "PerRecord"
        groups = config.get("grouping_fields") or []
        fields = config.get("layout_fields") or ["Report"]
        orientation = str(config.get("orientation", "")).lower()
        separator = str(config.get("separator", "")).lower()
        section = config.get("section_name_for_group") or None
        breaking = orientation == "breaking" or separator == "breaking"
        if (mode not in {"PerRecord", "PerGroup", "PerRun", "AllRecords", "All"} or (mode == "PerGroup" and not groups)
                or orientation not in {"", "v", "vertical", "breaking"}
                or separator not in {"", "continuous", "breaking"} or config.get("section_name_for_all_records")):
            raise NotImplementedError("Only vertical report layout per record, group or all rows is supported")
        if (breaking and (mode != "PerGroup" or section not in groups)) or (section and not breaking):
            raise NotImplementedError("Report section breaks require a name among the group fields")
        return report_layout, (groups if mode == "PerGroup" else [], fields, section, mode == "PerRecord")
    raise NotImplementedError(f"No deterministic report fragments for {kind}")
