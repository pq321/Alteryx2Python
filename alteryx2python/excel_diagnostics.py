"""Advisory checks. Inspect reads no workbooks, Designer uses frozen copies only."""

from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

from .tools.dbfileinput import excel_selection_options
from .tools.dbfileoutput import excel_output_selection


def configuration_warnings(workflow, spec):
    warnings = []
    creates = []
    destinations = {}
    for node in workflow.nodes:
        tool = node.node_id
        raw = str(node.normalized_config.get("file") or "")
        filename, _, selector = raw.partition("|||")
        source = spec.inputs.get(spec.input_key_by_node.get(tool), {})
        output = spec.outputs.get(spec.output_key_by_node.get(tool), {})
        if source.get("format") == "excel" and selector:
            try:
                expected = excel_selection_options(selector, {})
            except ValueError as exc:
                warnings.append(f"Input Data {tool}: {exc}")
                continue
            for key in ("sheet_name", "defined_name", "usecols", "sheet_list"):
                if key in expected and expected[key] != source.get(key):
                    warnings.append(f"Input Data {tool}: {selector!r} differs from package default "
                                    f"{key}={source.get(key)!r}. Check App Actions.")
        if output.get("format") != "excel" or output.get("disabled"):
            continue
        sheet, bounds = excel_output_selection(selector)
        dynamic = output.get("multi_file_mode") in {"path", "filename"}
        if not dynamic and (sheet, bounds) != (output.get("sheet_name"), output.get("cell_range")):
            warnings.append(f"Output Data {tool}: check package sheet/range against {selector!r}.")
        if output.get("excel_mode") == "create":
            creates.append(tool)
        if filename and not output.get("multi_file_field"):
            dest = (filename.replace("\\", "/").casefold(), sheet.casefold())
            if dest in destinations:
                warnings.append(f"Output Data {destinations[dest]}, {tool} share {filename}|||{sheet}.")
            destinations[dest] = tool
    if creates:
        warnings.append(f"Excel Create (Tool {', '.join(creates)}): an existing sheet can fail in Designer. "
                        "Modern Python numbers conflicting terminal sheets.")
    return warnings


def snapshot_warnings(directory, entries, references):
    """Read only workbook metadata once per staged file, after applying App answers."""
    warnings = []
    for item in entries.values():
        path = Path(item["snapshot"])
        if path.suffix.lower() not in {".xlsx", ".xlsm"} or not path.is_relative_to(directory / "inputs"):
            continue
        consumers = [c["node_id"] for c in item["consumers"] if c["tool"] == "Input Data"]
        if not consumers or not item.get("sha256"):
            continue
        try:
            with ZipFile(path) as archive:
                root = ElementTree.fromstring(archive.read("xl/workbook.xml"))
            sheets = [s.get("name") for s in root.findall("{*}sheets/{*}sheet")]
            names = [n.get("name") for n in root.findall("{*}definedNames/{*}definedName")]
        except Exception as exc:
            warnings.append(f"Input Data {', '.join(consumers)}: cannot inspect {item['source']}: {exc}")
            continue
        for tool in consumers:
            selector = references.get(tool, "").partition("|||")[2]
            if not selector:
                continue
            context = f"Input Data {tool}: {item['source']}|||{selector} (snapshot {path})"
            try:
                options = excel_selection_options(selector, {})
            except ValueError as exc:
                warnings.append(f"{context}: {exc}")
                continue
            if "defined_name" in options and options["defined_name"] not in names:
                warnings.append(f"{context}: named range missing. Available names: {names!r}")
            sheet = options.get("sheet_name")
            if isinstance(sheet, str) and sheet not in sheets:
                match = next((s for s in sheets if s and s.casefold() == sheet.casefold()), None)
                fallback = match or (sheets[0] if len(sheets) == 1 else None)
                hint = f" Modern Python can use {fallback!r}." if fallback else " Check the sheet selection."
                warnings.append(f"{context}: available sheets: {sheets!r}.{hint}")
    return warnings
