"""Bounded, synthetic examples for observed configuration shapes.

Never use a profile value as a path, executable expression or arbitrary XML.
Round-trip every example through discovery before assigning its profile ID.
"""
from __future__ import annotations

from xml.etree import ElementTree as ET

from ..config_patterns import extract_patterns, pattern_id
from ..workflow_generator import WorkflowBuilder, escape
from .config_context import add_neighbors, wrap_containers

_FIELDS = ("Key", "Label", "Amount", "Seq")
_ROWS = [["B", "blue", 4, 1], ["A", "red", 2, 2], ["B", "blue", 4, 1],
         ["", "red", 7, 3], ["A", "green", 5, 4], ["B", "green", 6, 5]]
_PORTS = {"Unique": ("Unique", "Duplicates"), "Filter": ("True", "False"),
          "Join": ("Join", "Left", "Right"), "BlockUntilDone": ("Output", "Output2", "Output3"),
          "CountRecords": ("Output9",)}
_SUPPORTED = {*_PORTS, "Sort", "Select", "RecordID", "Sample", "Union", "Formula", "Summarize",
              "TextInput", "TextToColumns", "SelectRecords", "DbFileInput", "DbFileOutput"}


def _config(tool, settings):
    """Choose substitutions from closed sets. Extra or missing options fail the round trip."""
    values = {path.removeprefix("Configuration/"): value for path, value in settings}

    def all_of(suffix):
        return [v for path, v in settings if path.endswith(suffix)]

    if tool == "BlockUntilDone":
        return ""
    if tool == "Unique":
        count = len(all_of("/@field"))
        if 1 <= count <= len(_FIELDS):
            return "<UniqueFields>" + "".join(f'<Field field="{k}" />' for k in _FIELDS[:count]) + "</UniqueFields>"
    if tool == "Sort":
        orders = all_of("/@order")
        if 1 <= len(orders) <= len(_FIELDS) and all(x in ("Ascending", "Descending") for x in orders):
            fields = "".join(f'<Field field="{k}" order="{v}"/>' for k, v in zip(_FIELDS, orders))
            return f'<SortInfo locale="0">{fields}</SortInfo>'
    if tool == "Sample":
        mode = values.get("Mode")
        count = len(all_of("/Field/@name"))
        if mode in ("First", "Skip", "Last", "Sample") and count <= 3:
            groups = "".join(f'<Field name="{k}" />' for k in _FIELDS[:count])
            return f'<Mode>{mode}</Mode><N>2</N><GroupFields orderChanged="False">{groups}</GroupFields>'
    if tool == "RecordID":
        kind, size, pos = (values.get(k) for k in ("FieldType", "FieldSize", "Position"))
        if kind in ("Int32", "Int64", "String") and size in ("2", "3", "6", "10", "16", "20") and pos in ("0", "1"):
            return (f"<FieldName>RowID</FieldName><StartValue>7</StartValue><FieldType>{kind}</FieldType>"
                    f"<FieldSize>{size}</FieldSize><Position>{pos}</Position>")
    if tool == "Union":
        mode, error = values.get("Mode"), values.get("ByName_ErrorMode")
        ordered = values.get("SetOutputOrder/@value") is True
        if mode in ("ByName", "ByPos") and error in ("Ignore", "Warning", "Error"):
            order = "<OutputOrder><Connection>#2</Connection><Connection>#1</Connection></OutputOrder>" if ordered else ""
            return (f"<ByName_ErrorMode>{error}</ByName_ErrorMode><ByName_OutputMode>All</ByName_OutputMode>"
                    f'<Mode>{mode}</Mode><SetOutputOrder value="{ordered}"/>{order}')
    if tool in ("Select", "Join"):
        selection = all_of("/@selected")
        if not selection or len(selection) > 5 or not any(selection):
            return None
        columns = [*_FIELDS[:len(selection) - 1], "*Unknown"]
        fields = "".join(f'<SelectField field="{k}" selected="{v is True}"/>' for k, v in zip(columns, selection))
        select = ('<OrderChanged value="False"/><CommaDecimal value="False"/>'
                  f'<SelectFields>{fields}</SelectFields>')
        if tool == "Select":
            return select
        if len(selection) == 1:
            key = "OtherKey" if values.get("JoinInfo/Field/@field") == "field_2" else "Key"
            return ('<JoinInfo connection="Left"><Field field="Key"/></JoinInfo>'
                    f'<JoinInfo connection="Right"><Field field="{key}"/></JoinInfo>'
                    f'<SelectConfiguration><Configuration outputConnection="Join">{select}</Configuration></SelectConfiguration>')
    if tool == "Summarize":
        actions = all_of("/@action")
        if actions in (["Sum"], ["Count"], ["GroupBy"], ["GroupBy", "Count"], ["GroupBy", "Sum"]):
            fields = all_of("/@field")
            renames = all_of("/@rename")
            names = {}
            entries = []
            for action, field, rename in zip(actions, fields, renames):
                col = names.setdefault(field, "Amount" if action == "Sum" else ("Label" if names else "Key"))
                target = names.setdefault(rename, "Total")
                entries.append(f'<SummarizeField action="{action}" field="{col}" rename="{target}"/>')
            return "<SummarizeFields>" + "".join(entries) + "</SummarizeFields>"
    if tool == "TextToColumns":
        count = values.get("NumFields/@value")
        if count in ("2", "3", "4", "5"):
            return ('<Field>Label</Field><ErrorHandling>Last</ErrorHandling><RootName>Part</RootName>'
                    f'<Delimeters value="|"/><NumFields value="{count}"/><Flags value="0"/>')
    if tool == "Formula":
        kind, size = (values.get("FormulaFields/FormulaField/@" + k) for k in ("type", "size"))
        if kind in ("V_WString", "V_String") and size in ("1073741823", "32767", "254", "255", "50", "100"):
            expr = values.get("FormulaFields/FormulaField/@expression", [])
            examples = {("string",): '"Example"', ("field_1",): "[Key]", ("field_1", "+", "string"): '[Key]+"!"',
                        ("field_1", "+", "field_2"): "[Key]+[Label]",
                        ("field_1", "+", "string", "+", "field_2"): '[Key]+":"+[Label]',
                        ("IF", "field_1", "=", "field_2", "THEN", "string", "ELSE", "string", "ENDIF"):
                            'IF [Key]=[Label] THEN "yes" ELSE "no" ENDIF'}
            expression = examples.get(tuple(expr))
            if expression:
                name = "Key" if expr[0] == "field_1" and values.get("FormulaFields/FormulaField/@field") == "field_1" else "Result"
                return (f'<FormulaFields><FormulaField field="{name}" type="{kind}" size="{size}" '
                        f'expression="{escape(expression)}"/></FormulaFields>')
    if tool == "Filter":
        if values.get("Mode") == "Custom":
            examples = {("field_1", "=", "string"): '[Key]="B"', ("field_1", "!=", "string"): '[Key]!="B"',
                        ("CONTAINS", "(", "field_1", ",", "string", ")"): 'Contains([Key],"B")',
                        ("ISNULL", "(", "field_1", ")"): "IsNull([Key])"}
            expression = examples.get(tuple(values.get("Expression", [])))
            if expression:
                return f"<Expression>{escape(expression)}</Expression><Mode>Custom</Mode>"
        op = values.get("Simple/Operator")
        if op in ("=", "!=", "IsNull", "IsNotNull", "Contains", "DoesNotContain", "IsEmpty", "IsNotEmpty"):
            arg = "" if values.get("Simple/Operands/Operand") == "empty" else "B"
            operands = {"IgnoreTimeInDateTime": "True", "DateType": "fixed", "PeriodDate": "2025-01-01",
                        "PeriodType": "", "PeriodCount": "1", "Operand": arg,
                        "StartDate": "2025-01-01", "EndDate": "2025-01-02"}
            tags = "".join(f"<{k}>{operands[k]}</{k}>" for k in
                           (p.rsplit("/", 1)[-1] for p in values if p.startswith("Simple/Operands/")) if k in operands)
            return (f"<Mode>Simple</Mode><Simple><Operator>{op}</Operator><Field>Key</Field>"
                    f"<Operands>{tags}</Operands></Simple>")


def _excel_output(builder, p, y):
    settings = dict(p["settings"])
    option = settings.get("Configuration/FormatSpecificOptions/OutputOption")
    if option not in ("Overwrite", "RemoveFile", "OverwriteFile", "Create"):
        return None
    dynamic = settings.get("Configuration/MultiFile/@value") is True
    first = builder.add_text_input(_FIELDS, _ROWS, (60, y))
    if dynamic:
        formula = builder.add_formula([("Path", "V_WString", "128", f'"book_{first}.xlsx|||Data"')], (240, y))
        builder.connect(first, formula)
        first = formula
    config = (f'<File FileFormat="25" MaxRecords="">result_{first}.xlsx|||Data</File><Passwords/>')
    if "Configuration/Disable" in settings:
        config += "<Disable>False</Disable>"
    config += "<FormatSpecificOptions>"
    for name in ("PreserveFormat", "UNCLocal", "SkipFieldNames"):
        if f"Configuration/FormatSpecificOptions/{name}" in settings:
            config += f"<{name}>False</{name}>"
    config += f'<OutputOption>{option}</OutputOption></FormatSpecificOptions><MultiFile value="{dynamic}"/>'
    if dynamic:
        keep = settings.get("Configuration/KeepField/@value") is True
        config += f'<MultiFileType>Path</MultiFileType><MultiFileField>Path</MultiFileField><KeepField value="{keep}"/>'
    node = builder._node("DbFileOutput", config, (500, y))
    builder.connect(first, node)
    return {"node": str(node), "sinks": {str(node): "File"}, "id": p["id"], "tool": p["tool"]}


def _branch(builder, p, y):
    tool = p["tool"]
    if tool == "DbFileOutput":
        return _excel_output(builder, p, y)
    if tool == "DbFileInput":
        node = builder._node(tool, (
            '<Passwords/><File FileFormat="25" OutputFileName="" RecordLimit="" SearchSubDirs="False">'
            'seed.xlsx|||`Data$`</File><FormatSpecificOptions><FirstRowData>False</FirstRowData>'
            '<ImportLine>1</ImportLine></FormatSpecificOptions>'), (250, y))
    elif tool in ("CountRecords", "SelectRecords"):
        first = builder.add_text_input(_FIELDS, _ROWS, (60, y))
        node = builder._tool_id()
        config = '<Value name="Ranges">2-4</Value>' if tool == "SelectRecords" else ""
        builder.nodes_xml.append(
            f'<Node ToolID="{node}"><GuiSettings Plugin=""><Position x="250" y="{y}"/></GuiSettings>'
            f'<Properties><Configuration>{config}</Configuration></Properties>'
            f'<EngineSettings Macro="{tool}.yxmc"/></Node>')
        builder.connect(first, node, target_anchor="Input8" if tool == "CountRecords" else "Input")
    elif tool == "TextInput":
        n = sum(k.endswith("Field/@name") for k, _ in p["settings"])
        if n not in range(1, 5):
            return None
        node = builder.add_text_input(_FIELDS[:n], [r[:n] for r in _ROWS], (250, y))
    else:
        xml = _config(tool, p["settings"])
        if xml is None:
            return None
        rows = _ROWS
        if tool == "TextToColumns":
            rows = [["X", text, 1, i] for i, text in enumerate(("a|b|c", "a", "|d", "e||f|g|h|i"))]
        fields = _FIELDS
        if tool == "Select" and xml.count('selected="False"') == len(_FIELDS) and '*Unknown" selected="True"' in xml:
            fields = (*_FIELDS, "Extra")
            rows = [[*r, i] for i, r in enumerate(rows)]
        first = builder.add_text_input(fields, rows, (60, y))
        node = builder._node(tool, xml, (250, y))
        builder.connect(first, node, target_anchor="Left" if tool == "Join" else "Input")
        if tool == "Union":
            cols = _FIELDS if ">Error<" in xml else ("Key", "Other", "Amount", "Seq")
            second = builder.add_text_input(cols, [["C", "grey", 9, 6]], (60, y+80))
            builder.connect(second, node)
        if tool == "Join":
            second = builder.add_text_input(["OtherKey" if "OtherKey" in xml else "Key", "Color"],
                                            [["B", "red"], ["B", "blue"], ["C", "gold"]], (60, y+80))
            builder.connect(second, node, target_anchor="Right")
    sinks = {}
    for i, anchor in enumerate(_PORTS.get(tool, ("Output",))):
        sink = builder.add_csv_output(f"result_{node}_{i}.csv", (500, y+i*84))
        builder.connect(node, sink, source_anchor=anchor)
        sinks[str(sink)] = anchor
    return {"node": str(node), "sinks": sinks, "id": p["id"], "tool": tool}


def canvas(patterns, engine):
    builder = WorkflowBuilder()
    cases = []
    for p in patterns:
        case = _branch(builder, p, len(cases)*280+90)
        if case:
            if context := p.get("_context"):
                add_neighbors(builder, int(case["node"]), context, len(cases)*280+90)
            cases.append(case)
    root = ET.fromstring(builder.render())
    for case in cases:
        if case["tool"] == "Join":
            root.find(f"Nodes/Node[@ToolID='{case['node']}']/Properties/Configuration").set("joinByRecordPos", "False")
    # AMP uses named connections to distinguish repeated inputs to the same anchor.
    unions = {case["node"]: 0 for case in cases if case["tool"] == "Union"}
    for edge in root.findall("Connections/Connection"):
        destination = edge.find("Destination").get("ToolID")
        if destination in unions:
            unions[destination] += 1
            edge.set("name", f"#{unions[destination]}")
    ET.SubElement(root.find("Properties"), "RunWithE2", value=str(engine == "amp"))
    for p, case in zip(patterns, cases):
        if context := p.get("_context"):
            wrap_containers(root, builder, case["node"], len(context["containers"]))
    nodes = {x["id"]: x for x in extract_patterns(root)}
    for p, case in zip(patterns, cases):
        node = nodes[case["node"]]
        case["exact"] = not node["unknown_paths"] and pattern_id(node["pattern"]) == case["id"]
        case["topology"] = pattern_id(node["topology"])
        if p.get("_context") and case["topology"] != pattern_id(p["_context"]):
            raise ValueError("Local topology changed during batching")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), cases


def write_canvas(folder, patterns, engine):
    folder.mkdir(parents=True, exist_ok=False)
    xml, cases = canvas(patterns, engine)
    if len(cases) != len(patterns) or not all(c["exact"] for c in cases):
        raise ValueError("Synthetic configuration changed during batching")
    if any(c["tool"] == "DbFileInput" for c in cases):
        from openpyxl import Workbook

        book = Workbook()
        book.active.title = "Data"
        book.active.append(_FIELDS)
        for row in _ROWS:
            book.active.append(row)
        book.save(folder / "seed.xlsx")
    source = folder / "probe.yxmd"
    source.write_bytes(xml)
    return source, cases


def reproducible(p):
    if p["tool"] not in _SUPPORTED or len(p["settings"]) > 64 or p["engine"] not in ("classic", "amp"):
        return False
    if any(k.startswith("unknown_") for k, _ in p["settings"]):
        return False
    _, cases = canvas([p], p["engine"])
    return bool(cases and cases[0]["exact"])
