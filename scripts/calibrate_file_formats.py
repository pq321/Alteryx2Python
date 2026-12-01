"""Prepare compact, isolated Classic and AMP file-format calibration workflows."""

import argparse
import json
import shutil
from pathlib import Path
from xml.etree import ElementTree as ET

from openpyxl import Workbook
from openpyxl.styles import Font

from alteryx2python.workflow_generator import WorkflowBuilder, escape


def file_node(builder, tool, reference, code, row, *, options=None, attributes=None):
    attributes_xml = "".join(
        f' {key}="{escape(value)}"' for key, value in (attributes or {}).items()
    )
    options_xml = "".join(
        f"<{key}>{escape(value)}</{key}>" for key, value in (options or {}).items()
    )
    return builder._node(
        tool,
        f'<File FileFormat="{code}"{attributes_xml}>{escape(reference)}</File>'
        f"<FormatSpecificOptions>{options_xml}</FormatSpecificOptions>",
        (100 if tool == "DbFileInput" else 450, row * 70),
    )


def build_group(folder, engine, group, vba_workbook, legacy_workbook, yxdb_input):
    folder.mkdir(parents=True)
    inputs = folder / "inputs"
    inputs.mkdir()
    builder = WorkflowBuilder()
    outputs = {}

    def scan(name, path, code, *, options=None, attributes=None):
        row = len(outputs) + 1
        source = file_node(
            builder, "DbFileInput", path, code, row,
            options=options, attributes=attributes,
        )
        sink(name, source, f"{name}.csv", 0, {"CodePage": "65001"})

    def sink(name, source, path, code, options=None):
        node = file_node(builder, "DbFileOutput", path, code, len(outputs) + 1, options=options)
        builder.connect(source, node)
        outputs[name] = {"node": node, "path": path.split("|||", 1)[0]}

    source = builder.add_text_input(["Code", "Amount"], [["one", "7"], ["two", "9"]], (100, 0))
    if group == "delimited":
        for suffix, delimiter in (("csv", ","), ("tsv", "\t"), ("txt", "|")):
            (inputs / f"basic.{suffix}").write_bytes(f"Name{delimiter}Cost\r\nCafé{delimiter}20\r\n".encode("cp1252"))
            options = {"CodePage": "1252", "Delimeter": "\\t" if delimiter == "\t" else delimiter}
            scan(f"read-{suffix}", f"inputs/basic.{suffix}", 0, options=options)
            sink(f"write-{suffix}", source, f"write-{suffix}.{suffix}", 0, options)
        (inputs / "nested").mkdir()
        for name, amount in (("z.csv", 4), ("a.csv", 1), ("nested/b.csv", 2), ("nested/a.csv", 3)):
            (inputs / name).write_text(f"Amount\n{amount}\n", encoding="ascii")
        for name, recur, mode in (("top", "False", "FileName"), ("recursive", "True", "Path")):
            scan(name, "inputs/?.csv", 0, attributes={"SearchSubDirs": recur, "OutputFileName": mode})

    if group == "excel":
        seeds = folder / "seeds"
        seeds.mkdir()
        for mode in ("Create", "Overwrite", "Append", "RemoveFile"):
            path = folder / f"{mode}.xlsx"
            book = Workbook()
            book.active.title = "Keep"
            book.active.append(["Sentinel"])
            if mode != "Create":
                page = book.create_sheet("Data")
                page.append(["Code", "Amount"])
                page.append(["seed", 1])
                page["A2"].font = Font(bold=True)
            book.save(path)
            book.close()
            normalize_excel_relationships(path)
            shutil.copyfile(path, seeds / path.name)
            sink(mode, source, f"{mode}.xlsx|||Data", 25, {
                "OutputOption": mode, "PreserveFormat": "True", "SkipFieldNames": "True",
            })
        shutil.copyfile(folder / "Overwrite.xlsx", inputs / "data.xlsx")
        scan("read-xlsx", "inputs/data.xlsx|||Data$", 25)
        if legacy_workbook:
            shutil.copyfile(legacy_workbook, inputs / "legacy.xls")
            import pandas as pd

            with pd.ExcelFile(legacy_workbook, engine="xlrd") as book:
                sheet = book.sheet_names[0]
            scan("read-xls", f"inputs/legacy.xls|||{sheet}$", 8)
        if vba_workbook:
            from zipfile import ZipFile

            path = folder / "preserve.xlsm"
            shutil.copyfile(vba_workbook, path)
            with ZipFile(path) as archive:
                if "xl/vbaProject.bin" not in archive.namelist():
                    raise ValueError(f"VBA fixture has no macro project: {vba_workbook}")
            from openpyxl import load_workbook

            book = load_workbook(path, read_only=True)
            sheet = book.sheetnames[0]
            book.close()
            shutil.copyfile(path, inputs / "data.xlsm")
            shutil.copyfile(path, seeds / path.name)
            scan("read-xlsm", f"inputs/data.xlsm|||{sheet}$", 56)
            sink("write-xlsm", source, f"preserve.xlsm|||{sheet}", 56, {
                "OutputOption": "Overwrite", "PreserveFormat": "True",
            })

    if group == "structured":
        (inputs / "data.json").write_text('[{"name":"one","amount":7},{"name":"two","amount":null}]', encoding="utf-8")
        (inputs / "data.xml").write_text(
            "<rows><row><name>one</name><amount>7</amount></row>"
            "<row><name>two</name><amount/></row></rows>", encoding="utf-8",
        )
        scan("read-json", "inputs/data.json", 54)
        scan("read-xml", "inputs/data.xml", 37, options={"XmlElement": "row"})
        if yxdb_input:
            shutil.copyfile(yxdb_input, inputs / "data.yxdb")
            scan("read-yxdb", "inputs/data.yxdb", 19)
        for name, code in (("json", 54), ("xml", 37), ("yxdb", 19)):
            sink(f"write-{name}", source, f"write-{name}.{name}", code)

    if group == "boundaries":
        if legacy_workbook:
            import pandas as pd

            with pd.ExcelFile(legacy_workbook, engine="xlrd") as book:
                sheet = book.sheet_names[0]
            shutil.copyfile(legacy_workbook, inputs / "legacy.xls")
            scan("read-xls", f"inputs/legacy.xls|||{sheet}$", 8)
        (inputs / "fields.json").write_text(
            '[{"text":"abc","num":1,"fraction":2.5,"yes":true,"none":null}]',
            encoding="utf-8",
        )
        for value in ("True", "False"):
            scan(f"json-{value}", "inputs/fields.json", 54,
                 options={"CodePage": "65001", "SingleField": value})
            sink(f"csv-bom-{value}", source, f"csv-bom-{value}.csv", 0,
                 {"CodePage": "65001", "WriteBOM": value})
        sink("csv-default", source, "csv-default.csv", 0)
        sink("workbook-default", source, "workbook-default.xlsx|||Data", 25)
        sink("yxdb-compatible", source, "yxdb-compatible.yxdb", 19, {"WriteCompatibleVersion": "True"})

    sink("completion", source, "completion.csv", 0)
    document = ET.fromstring(builder.render())
    document.set("yxmdVer", "2025.1")
    properties = document.find("Properties")
    ET.SubElement(properties, "RunWithE2", value=str(engine == "amp"))
    ET.SubElement(properties, "CancelOnError", value="False")
    workflow = folder / f"{group}-{engine}.yxmd"
    ET.indent(document)
    ET.ElementTree(document).write(workflow, encoding="utf-8", xml_declaration=True)
    (folder / "cases.json").write_text(json.dumps(outputs, indent=2) + "\n", encoding="utf-8")


def normalize_excel_relationships(path):
    from io import BytesIO
    from zipfile import ZipFile

    scratch = BytesIO()
    with ZipFile(BytesIO(path.read_bytes())) as workbook, ZipFile(scratch, "w") as normalized:
        for member in workbook.infolist():
            data = workbook.read(member)
            if member.filename == "xl/_rels/workbook.xml.rels":
                data = data.replace(b'Target="/xl/worksheets/', b'Target="worksheets/')
            normalized.writestr(member, data)
    path.write_bytes(scratch.getvalue())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--vba-workbook", type=Path)
    parser.add_argument("--legacy-workbook", type=Path)
    parser.add_argument("--yxdb-input", type=Path)
    parser.add_argument("--groups", nargs="+", choices=("delimited", "excel", "structured", "boundaries"),
                        default=("delimited", "excel", "structured"))
    args = parser.parse_args()
    for engine in ("classic", "amp"):
        for group in args.groups:
            build_group(
                args.directory / engine / group, engine, group,
                args.vba_workbook, args.legacy_workbook, args.yxdb_input,
            )


if __name__ == "__main__":
    main()
