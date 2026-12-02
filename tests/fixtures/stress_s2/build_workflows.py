"""Build the reconciliation and risk fixtures and stage isolated Designer cases."""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
CSV_OPTIONS = (
    "<FormatSpecificOptions><HeaderRow>True</HeaderRow><CodePage>65001</CodePage>"
    "<Delimeter>,</Delimeter><IgnoreQuotes>DoubleQuotes</IgnoreQuotes>"
    "<FieldLen>254</FieldLen></FormatSpecificOptions>"
)
WIDTHS = {"V_WString": "64", "V_String": "64", "Int64": "8", "Double": "8", "Date": "10"}


def xml(tag, content="", **attrs):
    element = ET.Element(tag, {key: str(value) for key, value in attrs.items()})
    if isinstance(content, str):
        element.text = content or None
    else:
        element.extend(content)
    return element


def value(tag, setting):
    return xml(tag, value=setting)


def fields(tag, names, attribute="field"):
    return xml(tag, [xml("Field", **{attribute: name}) for name in names])


def selection(entries, reorder=False):
    return [
        value("OrderChanged", reorder),
        value("CommaDecimal", False),
        xml("SelectFields", [xml("SelectField", **entry) for entry in entries]),
    ]


def embedded_select(entries, reorder=False):
    return xml("SelectConfiguration", [xml("Configuration", selection(entries, reorder),
                                           outputConnection="Output")])


def field(name, **attrs):
    return dict(field=name, selected=True, **attrs)


UNKNOWN = field("*Unknown")


class Workflow:
    def __init__(self, amp):
        self.document = xml("AlteryxDocument", yxmdVer="2025.1")
        self.nodes = ET.SubElement(self.document, "Nodes")
        self.connections = ET.SubElement(self.document, "Connections")
        self.document.append(xml("Properties", [
            xml("RuntimeProperties", [value("EnableEngine2", amp)]),
            value("RunWithE2", amp),
        ]))
        self.outputs = {}
        self.spots = []
        self.row = 0

    def node(self, tool, label, config, *inputs, x=390):
        self.row += 1
        tool_id = str(len(self.nodes) + 1)
        group = "AlteryxSpatialPlugins" if tool == "Summarize" else "AlteryxBasePlugins"
        node = xml("Node", [
            xml("GuiSettings", [xml("Position", x=x, y=self.row * 56)], Plugin=f"{group}Gui.{tool}.{tool}"),
            xml("Properties", [
                ET.fromstring(f"<Configuration>{config}</Configuration>") if isinstance(config, str)
                else xml("Configuration", config),
                xml("Annotation", [xml("Name", label), xml("DefaultAnnotationText", label),
                                   value("Left", False)], DisplayMode="0"),
            ]),
            xml("EngineSettings", EngineDll=f"{group}Engine.dll", EngineDllEntryPoint=f"Alteryx{tool}"),
        ], ToolID=tool_id)
        self.nodes.append(node)
        for wire in inputs:
            if isinstance(wire, str):
                wire = (wire, "Output", "Input")
            upstream, origin, destination, *name = wire
            self.connections.append(xml("Connection", [
                xml("Origin", ToolID=upstream, Connection=origin),
                xml("Destination", ToolID=tool_id, Connection=destination),
            ], **({"name": name[0]} if name else {})))
        return tool_id

    def text(self, label, names, rows, types=None):
        source = self.node("TextInput", label, [
            value("NumRows", len(rows)),
            fields("Fields", names, "name"),
            xml("Data", [xml("r", [xml("c", "" if cell is None else str(cell)) for cell in row]) for row in rows]),
        ], x=80)
        if types:
            source = self.node("AlteryxSelect", f"Set {label} field types", selection([
                field(name, type=dtype, size=WIDTHS[dtype]) for name, dtype in types.items()
            ] + [UNKNOWN]), source, x=215)
        return source

    def formula(self, source, name, expression, dtype="V_WString"):
        return self.node("Formula", name, [xml("FormulaFields", [
            xml("FormulaField", field=name, expression=expression, type=dtype, size=WIDTHS[dtype]),
        ])], source, x=290)

    def blank(self, source, name):
        return self.formula(source, name, f'IF [{name}] = "(blank)" THEN "" ELSE [{name}] ENDIF')

    def empty(self, source):
        tool = self.node("Filter", "No records rejected", "<Mode>Custom</Mode><Expression>1 = 1</Expression>", source)
        return tool, "False"

    def sort(self, source, label, keys, *, locale=0, x=540):
        return self.node("Sort", label, [xml("SortInfo", [
            xml("Field", field=name, order=order) for name, order in keys
        ], locale=locale)], source, x=x)

    def sink(self, source, name):
        node, anchor = source if isinstance(source, tuple) else (source, "Output")
        self.node("DbFileOutput", name, [
            xml("File", f"{name}.csv", FileFormat="0", MaxRecords=""),
            ET.fromstring(CSV_OPTIONS),
            value("MultiFile", False),
        ], (node, anchor, "Input"), x=820)
        self.outputs[f"{name}.csv"] = f"{node}:{anchor}"

    def write(self, path):
        ET.indent(self.document, space="  ")
        ET.ElementTree(self.document).write(path, encoding="utf-8", xml_declaration=True)


def join(w, left, right, key, label):
    info = [xml("JoinInfo", [xml("Field", field=name) for name in (key, "ExecDate")],
                connection=side) for side in ("Left", "Right")]
    return w.node("Join", label, [
        *info,
        embedded_select([
            field("Right_Notional", input="Right_", rename="BrokerNotional", type="Double", size="8"),
            field("Left_TradeID", input="Left_"),
            UNKNOWN,
            dict(field=f"Right_{key}", input="Right_", selected=False),
            dict(field="Right_ExecDate", input="Right_", selected=False),
        ], True),
    ], (left, "Output", "Left"), (right, "Output", "Right"))


def union(w, label, sources, mode="ByName", order=()):
    config = [
        xml("ByName_ErrorMode", "Ignore"), xml("ByName_OutputMode", "All"),
        xml("Mode", mode), value("SetOutputOrder", bool(order)),
    ]
    if order:
        config.append(xml("OutputOrder", [xml("Connection", number) for number in order]))
    wires = []
    for i, source in enumerate(sources, 1):
        node, anchor = source if isinstance(source, tuple) else (source, "Output")
        wires.append((node, anchor, "Input", f"#{i}"))
    return w.node("Union", label, config, *wires)


def trade_workflow(amp):
    w = Workflow(amp)
    date = "2025-01-03"
    keys = {"TradeID": "V_WString", "ExecDate": "Date", "Notional": "Int64", "Fill": "Int64"}
    columns = ("TradeID", "ExecDate", "Desk", "Notional", "Fill")
    front = w.blank(w.text("Front-office fills", columns, [
        ("TRD-881", date, "FX 10", 120, 1), ("TRD-881", date, "FX 2", 80, 2),
        (None, date, "FX 2", 95, 3), ("(blank)", date, "FX 2", 90, 4),
        ("Fx-cAsE", date, "Equity", 150, 5), ("TRD-WS ", date, "equity", 230, 6),
        ("TRD-SIDE", date, "Equity", None, 7), (None, date, "FX 2", 79, 8),
        ("TRD-SIDE", date, "equity", 71, 9),
    ], keys), "TradeID")
    broker = w.blank(w.text("Broker clearing fills", columns, [
        ("TRD-881", date, "FX 10", 72, 21), ("TRD-881", date, "FX 2", 108, 22),
        ("TRD-881", date, "FX 2", 20, 23), (None, date, "FX 2", 104, 24),
        ("(blank)", date, "FX 2", 76, 25), ("fx-Case", date, "Equity", 150, 26),
        ("TRD-WS", date, "equity", 230, 27), ("TRD-CLR", date, "Z\u00fcrich", 42, 28),
    ], {**keys, "Notional": "Double"}), "TradeID")
    raw = join(w, front, broker, "TradeID", "Observe native matching of raw booking keys")
    w.sink((raw, "Join"), "raw_join_audit")
    w.spots.extend([f"{raw}:Left", f"{raw}:Right"])
    for is_exact, label in [(False, "Reconcile case-insensitively"), (True, "Reconcile exact identifiers")]:
        # Null booking keys are exceptions even on engines that equate two nulls.
        # Hash only trade identifiers so the raw case and whitespace remain visible.
        compare = "[TradeID]" if is_exact else "UpperCase([TradeID])"
        def business_key(source, system):
            expr = f'IF IsNull([TradeID]) THEN "Missing:{system}" ELSE MD5_ASCII({compare}) ENDIF'
            return w.formula(source, "MatchKey", expr)
        result = join(w, business_key(front, "FO"), business_key(broker, "CB"), "MatchKey", label)
        if is_exact:
            w.sink((result, "Join"), "strict_matches")
        else:
            for name, anchor in (("left_breaks", "Left"), ("matched_fills", "Join"), ("broker_breaks", "Right")):
                w.sink((result, anchor), name)

    trades = []
    for label, data in [
        ("OMS daily bookings", [("TRD-881", "FX", 200), ("TRD-MISS", "Rates", 173), ("TRD-222", "FX", 215)]),
        ("Middle-office validations", [("TRD-881", "FX", 201), ("TRD-222", "FX", 212)]),
        ("Clearing snapshots", [("TRD-881", "FX", 150), ("TRD-881", "FX", 50), ("TRD-222", "FX", 215),
                                ("TRD-CLR", "Rates", 43)]),
    ]:
        trades.append(w.text(label, ("TradeID", "Desk", "Notional"), data,
                             {"TradeID": "V_WString", "Desk": "V_WString", "Notional": "Int64"}))
    streams = [(source, "Output", "Input", f"#{i}") for i, source in enumerate(trades, 1)]
    collision_names = [field(f"Input_#{i}_{name}", rename=f"{name}#{i}")
                       for i in (2, 3) for name in ("TradeID", "Desk", "Notional")]
    for position, label in [(False, "three_way_breaks"), (True, "sequence_audit")]:
        config = [value("JoinByRecPos", position), xml("CartesianMode", "Allow"),
                  value("OutputJoinOnly", False), embedded_select([*collision_names, UNKNOWN])]
        if not position:
            config.append(xml("JoinFields", [xml("JoinInfo", [xml("Field", field="TradeID")],
                                                       connection=f"#{i}") for i in (1, 2, 3)]))
        w.sink(w.node("JoinMultiple", label, config, *streams), label)

    adjustments = w.text("Middle-office fractional adjustments", ("Notional", "Desk", "Reason"),
                         [(4.25, "FX", "Accrued fee"), (-1.5, "Rates", "Late cancel")],
                         {"Notional": "Double"})
    clearing_notes = w.text("Clearing amount overrides", ("Desk", "Notional", "ApprovedBy"),
                             [("FX", "Pending", "Operations"), ("FX", "17.02", "Control")],
                             {"Notional": "V_String"})
    w.sink(union(w, "Unify three deployed ledger schemas", [trades[0], adjustments, clearing_notes]), "ledger_rollup")
    w.sink(union(w, "Preserve rejected-clears schema",
                 [trades[0], adjustments, w.empty(clearing_notes)]), "ledger_empty_partition")
    position_sources = [
        w.text("Primary close", ("Batch", "Count"), [("Primary", 9)]),
        w.text("Priority close", ("BatchName", "Rows"), [("Priority", 2)]),
        w.text("Broker close", ("FileName", "Completed"), [("Broker", 8)]),
    ]
    w.sink(union(w, "Ordered reconciliation queue", position_sources, "ByPos", ("#2", "#1", "#3")),
           "ordered_close_queue")

    targets = w.text("Unstandardized booking memo", ("Memo", "Class"), [
        ("FX-SWAP FX SWAP", "Trade"), ("fx-swap", "Trade"), ("FX", "Trade"),
        ("Margin FX-SWAP", "Trade"), (None, "Amendment"),
    ])
    lookup = w.text("Booking code dictionary", ("Alias", "Canonical", "Class"), [
        ("FX", "FOREX", "Currency"), ("FX-SWAP", "FXSW", "Swap"),
        ("FX", "EXCHANGE", "Obsolete"), ("SWAP", "S", "Instrument"),
    ])
    for mode, insensitive, multi, append, label in [
        ("FindAny", True, True, False, "memo_all_matches"),
        ("FindAny", True, False, False, "memo_first_match"),
        ("FindBegin", False, False, False, "memo_prefix_match"),
        ("FindWhole", True, False, True, "memo_classification"),
    ]:
        w.sink(w.node("FindReplace", label, [
            xml("FieldFind", "Memo"), xml("FieldSearch", "Alias"), xml("ReplaceFoundField", "Canonical"),
            xml("FindMode", mode), value("NoCase", insensitive), value("MatchWholeWord", False),
            xml("ReplaceMode", "Append" if append else "Replace"), value("ReplaceMultipleFound", multi),
            fields("ReplaceAppendFields", ["Class"] if append else []),
        ], (targets, "Output", "Targets"), (lookup, "Output", "Source")), label)

    rates = w.text("Eighteen pricing shocks", ("Shock", "RateBps"),
                   [(f"Shock {i:02}", i * 5 - 45) for i in range(1, 19)])
    for mode, source, label in [("Allow", rates, "shock_grid"), ("Warn", rates, "shock_grid_warn"),
                                ("Allow", w.empty(rates), "shock_grid_empty")]:
        stream, anchor = source if isinstance(source, tuple) else (source, "Output")
        w.sink(w.node("AppendFields", label, [xml("CartesianMode", mode), embedded_select([UNKNOWN])],
                      (trades[1], "Output", "Targets"), (stream, anchor, "Source")), label)

    binary = w.sort(front, "Binary descending close order", [
        ("Desk", "Ascending"), ("Notional", "Descending"), ("Fill", "Ascending"),
    ])
    dictionary = w.sort(front, "English dictionary close order", [
        ("Desk", "Ascending"), ("Notional", "Descending"), ("Fill", "Ascending"),
    ], locale=1033)
    w.sink(binary, "binary_sort")
    w.sink(dictionary, "dictionary_sort")
    unique = w.node("Unique", "Deduplicate trade per desk", [fields("UniqueFields", ["TradeID", "Desk"])], binary)
    w.sink((unique, "Unique"), "unique_breaks")
    w.sink((unique, "Duplicates"), "duplicate_breaks")
    for mode, n in [("First", 1), ("Last", 1), ("Skip", 1), ("NPercent", 50)]:
        group = fields("GroupFields", ["Desk"], "name")
        group.set("orderChanged", "False")
        w.sink(w.node("Sample", f"{mode} per desk", [xml("Mode", mode), xml("N", str(n)), group],
                      binary, x=660), f"sample_{mode.lower()}")
    for dtype in ("String", "Int64"):
        type_attrs = {"size": 6} if dtype == "String" else {}
        record = w.node("RecordID", f"{dtype} break number", [
            xml("FieldName", "BreakID"), xml("StartValue", "1001"), xml("FieldType", dtype, **type_attrs),
            xml("FieldSize", "6"), xml("Position", "1"),
        ], dictionary, x=660)
        w.sink(record, f"break_id_{dtype.lower()}")
    return w


def risk_workflow(amp):
    w = Workflow(amp)
    amounts = w.blank(w.text("Daily desk exposure snapshots", (
        "Line", "AccountID", "TradeDate", "Desk", "Region", "Bucket", "ExposureCHF",
        "EndingBalance", "DeskMemo",
    ), [
        (1, "AC-01", "2025-01-03", "Macro", "EMEA", "Z\u00fcrich-Desk (EQ)", 40, 101.125, "IRS"),
        (2, "AC-01", "2025-01-04", "Macro", "EMEA", "Z\u00fcrich-Desk (EQ)", 40, None, "FX"),
        (3, "AC-01", None, "Macro", "EMEA", "USD rates", 22, 142, "Cash"),
        (4, "AC-01", "2025-01-06", "Macro", "EMEA", None, None, 143, "Unallocated"),
        (5, "AC-02", "2025-01-03", None, "EMEA", "USD rates", None, 30.125, "Pending"),
        (6, "AC-02", "2025-01-04", None, "EMEA", "CHF Equity", None, None, None),
        (7, "AC-03", "2025-01-03", "(blank)", "AMER", "USD rates", 24, 20, "Bond"),
        (8, "AC-03", "2025-01-05", "(blank)", "AMER", "CHF Equity", 14, None, "Equity"),
        (9, "AC-04", "2025-01-03", "Credit", "AMER", "CHF Equity", 24, 11.0625, "Bond"),
        (10, "AC-05", "2025-01-04", "Credit", "AMER", None, 8, 12.25, "Unallocated"),
        (11, "AC-06", "2025-01-05", "Credit", "AMER", "USD rates", None, 16, "Cash"),
    ], {"Line": "Int64", "TradeDate": "Date", "ExposureCHF": "Double", "EndingBalance": "Double"}), "Desk")
    ordered = w.sort(amounts, "Chronological ledger extract", [("Line", "Ascending")], x=300)
    summary = [
        xml("SummarizeField", field="Desk", action="GroupBy", rename="Desk"),
        *[xml("SummarizeField", field="ExposureCHF", action=action, rename=action) for action in (
            "Sum", "Count", "CountNonNull", "CountNull", "CountDistinct", "CountDistinctNonNull",
            "Min", "Max", "Avg", "Median", "StdDev", "First", "Last",
        )],
        xml("SummarizeField", [xml("Concat_Start"), xml("Separator", r";\s"), xml("Concat_End")],
            field="DeskMemo", action="Concat", rename="Instruments"),
    ]
    w.sink(w.node("Summarize", "Desk exposure statistics", [xml("SummarizeFields", summary)], ordered),
           "desk_risk_statistics")
    empty, anchor = w.empty(ordered)
    w.sink(w.node("Summarize", "Schema of an empty desk snapshot", [xml("SummarizeFields", summary)],
                  (empty, anchor, "Input")), "no_desk_exposures")

    risk_buckets = w.text("Risk matrix position contributions", (
        "RecordID", "Desk", "Bucket", "ExposureCHF", "DeskMemo",
    ), [
        (501, "Macro", "Z\u00fcrich-Desk (EQ)", 40, "ETF"), (501, "Macro", "Z\u00fcrich-Desk (EQ)", 40, "Future"),
        (501, "Macro", "USD rates", 22, "IRS"), (501, "Macro", None, 2, "Internal"),
        (502, "Credit", "USD rates", 24, "Bond"), (502, "Credit", "CHF Equity", 10, "ETF"),
        (502, "Credit", None, None, "Pending"),
    ], {"RecordID": "Int64", "ExposureCHF": "Double"})
    for method, data in [("Sum", "ExposureCHF"), ("Concat", "DeskMemo")]:
        crosstab = w.node("CrossTab", f"Pivot per bucket using {method}", [
            fields("GroupFields", ["RecordID", "Desk"]), xml("HeaderField", field="Bucket"),
            xml("DataField", field=data),
            xml("Methods", [xml("Method", method=method), xml("Separator", ","), value("FieldSize", 2048)]),
        ], risk_buckets, x=460)
        renamed = w.node("DynamicRename", "Normalize dynamic bucket names", [
            xml("RenameMode", "Formula"),
            xml("Fields", [xml("Field", name="*Unknown"), xml("Field", name="RecordID", selected=False),
                           xml("Field", name="Desk", selected=False)], orderChanged=False),
            xml("Expression", 'REGEX_Replace([_CurrentField_], "_+", "_")'),
        ], (crosstab, "Output", "Targets"), x=550)
        w.spots.extend([f"{crosstab}:Output", f"{renamed}:Output", f"{risk_buckets}:Output"])
        long = w.node("Transpose", "Restore long exposures", [
            xml("ErrorWarn", "Warn"), fields("KeyFields", ["RecordID", "Desk"]),
            xml("DataFields", [xml("Field", field=key, selected=enabled) for key, enabled in [
                ("RecordID", False), ("Desk", False), ("Closed_Desk", True), ("*Unknown", True),
            ]]),
        ], renamed, x=645)
        sorted_long = w.sort(long, "Stable bucket order", [("RecordID", "Ascending"), ("Name", "Ascending")], x=735)
        w.sink(sorted_long, f"long_risk_{method.lower()}")

    unlabelled = w.text("Broker export with an embedded header", ("Field1", "Field2", "Field3"), [
        ("AccountID", "Bucket", "ExposureCHF"), ("00123", "Equity", "314.25"), ("00124", "Rates", "280.50"),
    ])
    w.sink(w.node("DynamicRename", "Read headings from the broker sheet", [
        xml("RenameMode", "FirstRow"), fields("Fields", ["*Unknown"], "name"),
        xml("FirstRow", [xml("OnError", "Warn")]),
    ], (unlabelled, "Output", "Targets")), "broker_sheet_headings")
    raw = w.text("Unlabelled allocation feed", ("F1", "F2"), [("AC-01", "115.75"), ("AC-03", "250.50")])
    mapping = w.text("Allocation schema", ("AccountID", "AllocationCHF"), [("AC-99", "1.25")])
    w.sink(w.node("DynamicRename", "Apply right-input metadata", [
        xml("RenameMode", "RightInputMetadata"), fields("Fields", ["*Unknown"], "name"),
        xml("NamesFromMetadata", [xml("OnError", "Warn"), xml("ChangeFields", "False")]),
    ], (raw, "Output", "Targets"), (mapping, "Output", "Source")), "allocation_headings")

    for setting in ("Empty", "NULL", "Nearest"):
        previous = ordered
        for name, dtype, expr in [("PriorBalance", "Double", "[Row-1:EndingBalance]"),
                                  ("NextTradeDate", "V_WString", "[Row+1:TradeDate]")]:
            previous = w.node("MultiRowFormula", f"{setting} boundaries: {name}", [
                value("UpdateField", False), xml("UpdateField_Name"), xml("CreateField_Name", name),
                xml("CreateField_Type", dtype), xml("CreateField_Size", WIDTHS[dtype]), xml("OtherRows", setting),
                value("NumRows", 1), xml("Expression", expr), fields("GroupByFields", ["AccountID"]),
            ], previous, x=440 if name == "PriorBalance" else 550)
        w.sink(previous, f"balance_window_{setting.lower()}")

    for copy, label in [(True, "stress_adjusted_copy"), (False, "stress_adjusted_overwrite")]:
        adjustment = [
            xml("FieldType", "Numeric"),
            xml("Fields", [xml("Field", name=name) for name in ("ExposureCHF", "EndingBalance")], orderChanged=False),
            value("CopyOutput", copy),
            xml("Expression", "[_CurrentField_] * 1.0625"),
            value("ChangeFieldType", True), xml("OutputFieldType", type="FixedDecimal", size=19, scale=4),
        ]
        if copy:
            adjustment.extend([xml("NewFieldAddOn", "Shock_"), xml("NewFieldAddOnPos", "Prefix")])
        w.sink(w.node("MultiFieldFormula", label, adjustment, ordered), label)

    w.sink(w.node("RunningTotal", "Cumulative reported exposure by desk", [
        fields("GroupByFields", ["Desk"]), fields("RunningTotalFields", ["ExposureCHF"]),
    ], ordered), "exposure_running_total")

    allocation = w.text("Allocatable exposures", ("Tranche", "Region", "ExposureCHF"), [
        (1, "EMEA", 12), (2, "EMEA", 16), (3, "EMEA", 16), (4, "EMEA", 80), (5, "EMEA", 125),
        (6, "AMER", 2), (7, "AMER", 20), (8, "AMER", 42), (9, "AMER", 90), (10, "AMER", 90),
    ], {"Tranche": "Int64", "ExposureCHF": "Double"})
    for method, settings in [
        ("EqualRecords", [value("NumTiles", 3)]),
        ("EqualSum", [xml("SumField", "ExposureCHF"), value("NumTiles", 3)]),
        ("SmartTile", [xml("Field", "ExposureCHF"), xml("NameField", "Verbose")]),
        ("Manual", [xml("Cutoffs", "15 40 90"), xml("Field", "ExposureCHF")]),
        ("UniqueValue", [fields("UniqueFields", ["ExposureCHF"]), value("DontSort", False)]),
    ]:
        tile = w.node("Tile", f"{method} allocation", [
            fields("GroupFields", ["Region"], "name"),
            xml("Method", method), xml(method, settings),
        ], allocation, x=470)
        w.sink(w.sort(tile, "Restore tranche sequence", [("Tranche", "Ascending")]), f"tile_{method.lower()}")

    if amp:
        rank = w.node("Rank", "Rank regional exposure with ties and nulls", [
            xml("RankingModes", [value("Mode", mode) for mode in (
                "Standard", "Competition", "Dense", "Ordinal", "Fractional",
            )]),
            xml("SortInfo", [xml("Field", field="ExposureCHF", order="Descending")], locale="0"),
            fields("GroupFields", ["Region"], "name"),
        ], ordered, x=500)
        w.sink(w.sort(rank, "Restore original lot sequence", [("Line", "Ascending")]), "regional_exposure_rank")

    tenor = w.text("Allocation settlement windows", ("Book", "StartDate", "EndDate"), [
        ("Rates", "2025-01-30", "2025-02-02"), ("FX", "2025-02-01", "2025-02-01"),
        ("Cancelled", "2025-02-03", "2025-02-01"),
    ], {"StartDate": "Date", "EndDate": "Date"})
    calendar = w.node("GenerateRows", "Expand inclusive settlement windows", [
        value("UpdateField", False), xml("UpdateField_Name"), xml("CreateField_Name", "Day"),
        xml("CreateField_Type", "Date"), xml("CreateField_Size", "10"),
        xml("Expression_Init", "[StartDate]"), xml("Expression_Cond", "[Day] <= [EndDate]"),
        xml("Expression_Loop", "DateTimeAdd([Day], 1, 'days')"),
    ], tenor)
    w.sink(calendar, "settlement_day_spine")

    imported = w.node("DbFileInput", "Broker CSV with implicit column types", [
        xml("File", "allocation_export.csv", FileFormat=0),
        ET.fromstring(CSV_OPTIONS),
    ], x=80)
    typed = w.node("AutoField", "Profile broker text columns", [
        xml("Fields", [xml("Field", field="*Unknown", selected=True)]),
    ], imported, x=300)
    w.sink(typed, "broker_profiled")
    w.sink(w.node("DynamicSelect", "Numeric measures only", [
        xml("Mode", "FieldTypes"), xml("FieldTypes", "Byte,Int16,Int32,Int64,FixedDecimal,Float,Double"),
    ], typed), "broker_numeric")
    w.sink(w.node("DynamicSelect", "Identifiers and CHF reporting measures", [
        xml("Mode", "Formula"), xml("Expression", "Contains([Name], 'CHF') OR [FieldNumber] <= 2"),
    ], typed), "broker_chf_projection")
    return w


DATA = """AccountID,Lots,ExposureCHF,BookedDate,ExternalNote
00123,12,112.25,2025-01-03,
00124,16,170.75,2025-02-07,
00007,900,28.125,2025-04-02,
"""
SCENARIOS = {
    "trade_ledger_recon_stress": trade_workflow,
    "risk_matrix_timeseries_stress": risk_workflow,
}


def stage(directory):
    directory.mkdir(parents=True, exist_ok=False)
    plan = []
    for name, workflow in SCENARIOS.items():
        for amp in (False, True):
            engine = "amp" if amp else "classic"
            case = directory / f"{name}_{engine}"
            case.mkdir()
            workflow_name = f"{case.name}.yxmd"
            graph = workflow(amp)
            native = case / workflow_name
            graph.write(native)
            shutil.copy2(HERE / "allocation_export.csv", case)
            (case / "manifest.json").write_text(json.dumps({
                "instrumented_file": workflow_name,
                "instrumented_sha256": hashlib.sha256(native.read_bytes()).hexdigest(),
                "macro_dependencies_sha256": {},
                "probes": [],
                "spot_anchors": list(dict.fromkeys(graph.spots)),
                "sink_files": {anchor: filename for filename, anchor in graph.outputs.items()},
                "output_anchors": graph.outputs,
            }, indent=2) + "\n", encoding="utf-8")
            plan.append({"workflow": str(native.resolve()), "run_dir": str(case.resolve()), "status": "ready"})
    (directory / "designer-plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path)
    args = parser.parse_args()
    for name, workflow in SCENARIOS.items():
        workflow(amp=True).write(HERE / f"{name}.yxmd")
    (HERE / "allocation_export.csv").write_text(DATA, encoding="utf-8", newline="")
    if args.stage:
        stage(args.stage)

