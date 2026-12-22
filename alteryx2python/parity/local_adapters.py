"""Isolated file adapters for Designer migration cases."""

from collections import deque
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
from xml.etree import ElementTree as ET

from alteryx2python.workflow_generator import WorkflowBuilder

from .snapshot import encode_value


def formula_text(value):
    return '"' + str(value).replace('"', r'\"') + '"'


def field_reference(name):
    if not name or any(char in name for char in "[]\r\n"):
        raise ValueError(f"Cannot reference field in an isolation formula: {name!r}")
    return f"[{name}]"


_FORMULA_CLOCK = re.compile(
    r'''(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\[[^\]]*\]|/\*.*?\*/|//[^\n]*|(?<![\w.])(?P<clock>DateTimeNow|DateTimeToday|DateTimeStart)\s*\(\s*\))''',
    re.IGNORECASE | re.DOTALL,
)


def bind_formula_clock(root, as_of):
    for field in root.findall(".//FormulaFields/FormulaField"):
        expression = field.get("expression")
        if not expression:
            continue

        def replace(match):
            clock = match.group("clock")
            if clock is None:
                return match.group()
            if clock.lower() == "datetimetoday":
                return f'DateTimeParse("{as_of[:10]}", "%Y-%m-%d")'
            return f'DateTimeParse("{as_of}", "%Y-%m-%d %H:%M:%S")'

        field.set("expression", _FORMULA_CLOCK.sub(replace, expression))


def insert_input_formula(root, target_id, new_id, field, expression):
    connections = root.find("Connections")
    inputs = [
        connection for connection in connections.findall("Connection")
        if connection.find("Destination").get("ToolID") == target_id
        and connection.find("Destination").get("Connection") == "Input"
    ]
    if len(inputs) != 1:
        raise ValueError(f"Tool {target_id} requires one Input connection for isolation")
    parent = next(
        parent for parent in root.iter()
        if parent.tag in {"Nodes", "ChildNodes"}
        and any(node.get("ToolID") == target_id for node in parent.findall("Node"))
    )
    builder = WorkflowBuilder(next_tool_id=new_id)
    builder.add_formula([(field, "V_WString", "65536", expression)])
    parent.append(ET.fromstring(builder.nodes_xml[-1]))
    inputs[0].find("Destination").set("ToolID", str(new_id))
    edge = ET.SubElement(connections, "Connection")
    ET.SubElement(edge, "Origin", ToolID=str(new_id), Connection="Output")
    ET.SubElement(edge, "Destination", ToolID=target_id, Connection="Input")


def add_output_count(connections, parent, target_id, new_id, path):
    """Tap the original incoming stream without changing the writer's data or schema."""
    origins = [edge.find("Origin") for edge in connections.findall("Connection")
               if edge.find("Destination").get("ToolID") == target_id
               and edge.find("Destination").get("Connection") == "Input"]
    if len(origins) != 1:
        raise ValueError(f"Output Data {target_id} needs one input to verify empty output")
    counter = ET.SubElement(parent, "Node", ToolID=str(new_id))
    gui = ET.SubElement(counter, "GuiSettings", Plugin="")
    ET.SubElement(gui, "Position", x="850", y=str(new_id * 10))
    ET.SubElement(ET.SubElement(counter, "Properties"), "Configuration")
    ET.SubElement(counter, "EngineSettings", Macro="CountRecords.yxmc")
    builder = WorkflowBuilder(next_tool_id=new_id + 1)
    builder.add_csv_output(str(path))
    parent.append(ET.fromstring(builder.nodes_xml[-1]))
    incoming = ET.SubElement(connections, "Connection")
    ET.SubElement(incoming, "Origin", **origins[0].attrib)
    ET.SubElement(incoming, "Destination", ToolID=str(new_id), Connection="Input8")
    output = ET.SubElement(connections, "Connection")
    ET.SubElement(output, "Origin", ToolID=str(new_id), Connection="Output9")
    ET.SubElement(output, "Destination", ToolID=str(new_id + 1), Connection="Input")
    return new_id + 2


def dynamic_output_issue(cfg):
    """Check the saved Output Data settings shared by inspect and Designer preparation."""
    if cfg.get("multi_file_type", "").casefold() != "path":
        return f"unsupported MultiFile mode {cfg.get('multi_file_type')!r}. Use a fixed output or XLSX Path mode."
    filename = cfg.get("file", "").partition("|||")[0]
    if PureWindowsPath(filename).suffix.lower() != ".xlsx" or cfg.get("file_attributes", {}).get("FileFormat") != "25":
        return "dynamic Path capture requires an XLSX template (FileFormat 25)."
    try:
        field_reference(cfg.get("multi_file_field"))
    except ValueError as error:
        return str(error)
    return None


def isolate_excel_output(root, parent, node_id, new_id, config, folder):
    """Route this branch through a wide, disposable path field in the Designer copy."""
    field = config.findtext("MultiFileField")
    keep = config.find("KeepField")
    if keep is None:
        keep = ET.SubElement(config, "KeepField")
    preserve = keep.get("value", "").casefold() in {"true", "1"}
    temp = f"__capture_xlsx_path_{node_id}"
    if field.casefold() == temp.casefold():
        raise ValueError(f"Output Data {node_id} has a conflicting isolation field {field!r}")

    # Only a basename and optional worksheet/range can follow the fixed directory.
    # Never pass through a drive, UNC prefix, subdirectory or alternate data stream.
    value = f'Replace(Trim({field_reference(field)}), CharFromInt(92), "/")'
    leaf = f'REGEX_Replace({value}, "^.*/", "")'
    valid = f'Regex_Match({leaf}, "^[^<>:/|?*]+[.]xlsx([|]{{3}}[^<>/|?*]+)?$")'
    valid += f' AND !Contains({leaf}, CharFromInt(34))'
    valid += f' AND !Regex_Match({leaf}, "^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])([.].*)?$")'
    prefix = formula_text(folder.as_posix() + "/")
    expression = f"IF {valid} THEN {prefix} + {leaf} ELSE Null() ENDIF"
    insert_input_formula(root, node_id, new_id, temp, expression)
    if not preserve:
        drop_path_field(root, parent, str(new_id), new_id + 1, field)
    config.find("MultiFileField").text = temp
    keep.set("value", "False")
    template = config.find("File")
    _, marker, sheet = template.text.partition("|||")
    template.text = str(folder / "template.xlsx") + marker + sheet
    return new_id + (1 if preserve else 2)


def drop_path_field(root, parent, node_id, new_id, field):
    builder = WorkflowBuilder(next_tool_id=new_id)
    builder.add_select([(field, "False")])
    parent.append(ET.fromstring(builder.nodes_xml[-1]))
    connections = root.find("Connections")
    for edge in connections.findall("Connection"):
        origin = edge.find("Origin")
        if origin.get("ToolID") == node_id and origin.get("Connection") == "Output":
            origin.set("ToolID", str(new_id))
    edge = ET.SubElement(connections, "Connection")
    ET.SubElement(edge, "Origin", ToolID=node_id, Connection="Output")
    ET.SubElement(edge, "Destination", ToolID=str(new_id), Connection="Input")


def bind_blob_path(config, filename, field=None):
    values = {
        "FileName": str(filename),
        "ModifyMethod": "Path" if field else "None",
        "ModifyFilename_Field": field or "",
    }
    for tag, value in values.items():
        element = config.find(tag)
        if element is None:
            element = ET.SubElement(config, tag)
        element.text = value


def add_blob_output_receipt(root, parent, formula_id, new_id, field, filename):
    builder = WorkflowBuilder(next_tool_id=new_id)
    select_id = builder.add_select([(field, "True")], include_unknown=False)
    output_id = builder._node(
        "DbFileOutput",
        '<File FileFormat="19" MaxRecords="" /><Passwords /><FormatSpecificOptions /><MultiFile value="False" />',
        (250, 250),
    )
    select, output = map(ET.fromstring, builder.nodes_xml)
    output.find("Properties/Configuration/File").text = str(filename)
    parent.extend((select, output))
    connections = root.find("Connections")
    for source, target in ((formula_id, select_id), (select_id, output_id)):
        edge = ET.SubElement(connections, "Connection")
        ET.SubElement(edge, "Origin", ToolID=str(source), Connection="Output")
        ET.SubElement(edge, "Destination", ToolID=str(target), Connection="Input")


def blob_path_formula(file_name, field, method, *, folder, output=False, snapshots=None, completed_paths=None):
    def literal(value):
        return formula_text(str(value).replace("\\", "\\\\"))

    use_base_for_null = not method
    method = method or "path"
    path = PureWindowsPath(file_name)
    source = field_reference(field) if method != "none" else None
    value = f"ToString({source})" if source else '""'
    normalized = f'Replace({value}, CharFromInt(92), "/")'
    if method == "path":
        candidate = normalized
    elif method == "directory":
        candidate = f'IF {normalized} == "" THEN {literal(path.name)} ELSE {normalized} + "/" + {literal(path.name)} ENDIF'
    else:
        stem, suffix = literal(path.stem), literal(path.suffix)
        names = {
            "none": literal(path.name),
            "prefix": f"{value} + {stem} + {suffix}",
            "suffix": f"{stem} + {value} + {suffix}",
            "filename": f"{value} + {suffix}",
        }
        candidate = names[method]
        if not output and path.parent != PureWindowsPath("."):
            candidate = f'{literal(path.parent.as_posix() + "/")} + {candidate}'
    prefix = literal(folder.as_posix().rstrip("/") + "/")
    if output:
        basename = f'REGEX_Replace({candidate}, "^.*/", "")' if method == "path" else (
            literal(path.name) if method == "directory" else candidate
        )
        valid = f'Regex_Match({basename}, "^[^<>:/|?*]+$")'
        valid += f' AND !Contains({basename}, CharFromInt(92)) AND !Contains({basename}, CharFromInt(34))'
        valid += f' AND !Regex_Match({basename}, ".*[ .]$")'
        valid += (
            f' AND !Regex_Match({basename}, '
            '"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN[$]|CONOUT[$])([.].*)?$")'
        )
        if source:
            valid += f' AND !IsNull({source}) AND Trim({value}) != ""'
        return f"IF {valid} THEN {prefix} + {basename} ELSE Null() ENDIF"
    absolute = f'Regex_Match({candidate}, "^(/|[A-Za-z]:/).*")'
    fallback = f"IF {absolute} THEN {candidate} ELSE {prefix} + {candidate} ENDIF"
    if source:
        null_value = "Null()"
        if use_base_for_null and file_name:
            base = literal(path.as_posix())
            null_value = base if path.is_absolute() else f"{prefix} + {base}"
        fallback = f"IF IsNull({source}) THEN {null_value} ELSE {fallback} ENDIF"
    if snapshots:
        branches = [f"{value} == {literal(key)} THEN {literal(snapshot.as_posix())}"
                    for key, snapshot in snapshots.items()]
        external = "IF " + " ELSEIF ".join(branches) + f" ELSE {fallback} ENDIF"
    else:
        external = fallback
    if completed_paths:
        normalized = f'LowerCase(Replace(({fallback}), CharFromInt(92), "/"))'
        branches = [f"{normalized} == {literal(key)} THEN {literal(target.as_posix())}"
                    for key, target in completed_paths.items()]
        return "IF " + " ELSEIF ".join(branches) + f" ELSE {external} ENDIF"
    return external


def report_projection_nodes(workflow, skipped):
    pending = deque(
        node.node_id for node in workflow.nodes
        if node.tool_type in {"PortfolioComposerTable", "PortfolioComposerLayout"}
        and node.node_id not in skipped
    )
    downstream = {}
    for edge in workflow.edges:
        downstream.setdefault(edge.source_node_id, []).append(edge.target_node_id)
    found = set()
    while pending:
        node_id = pending.popleft()
        if node_id in found:
            continue
        found.add(node_id)
        pending.extend(downstream.get(node_id, ()))
    return found


def project_report_snapshot(snapshot):
    """Compare tabular fields separately from the engine-specific report fragments."""
    indexes = [index for index, name in enumerate(snapshot["columns"]) if name not in {"Table", "Layout"}]
    projected = {**snapshot, "rows": [[row[index] for index in indexes] for row in snapshot["rows"]]}
    for key in ("columns", "python_dtypes"):
        if isinstance(snapshot.get(key), list):
            projected[key] = [snapshot[key][index] for index in indexes]
    if isinstance(snapshot.get("schema"), list):
        projected["schema"] = [field for field in snapshot["schema"] if field.get("name") in projected["columns"]]
    return projected


def workbook_artifacts(directory):
    return {
        path.name: workbook_digest(path)
        for path in sorted(Path(directory).glob("*.xlsx")) if path.is_file()
    }


def workbook_digest(path):
    target = Path(path)
    if target.suffix.lower() in {".xlsx", ".xlsm"}:
        from alteryx2python.comparison.fast_xlsx import fast_workbook_digest

        return fast_workbook_digest(target)
    from openpyxl import load_workbook

    digest = hashlib.sha256()
    workbook = load_workbook(target, read_only=True, data_only=False)
    try:
        for sheet in workbook.worksheets:
            sheet.reset_dimensions()
            digest.update(json.dumps(["SHEET", sheet.title], ensure_ascii=False).encode("utf-8"))
            digest.update(b"\n")
            pending_empty = 0
            for raw_row in sheet.iter_rows():
                row = [
                    [cell.data_type, encode_value(cell.value)] if cell.value is not None else None
                    for cell in raw_row
                ]
                while row and row[-1] is None:
                    row.pop()
                if not row:
                    pending_empty += 1
                    continue
                if pending_empty:
                    digest.update(f"EMPTY:{pending_empty}\n".encode("utf-8"))
                    pending_empty = 0
                digest.update(json.dumps(row, ensure_ascii=False).encode("utf-8"))
                digest.update(b"\n")
    finally:
        workbook.close()
    return digest.hexdigest()


def isolated_workbook_name(label):
    return f"report-{hashlib.md5(label.encode('utf-8'), usedforsecurity=False).hexdigest()}.xlsx"
