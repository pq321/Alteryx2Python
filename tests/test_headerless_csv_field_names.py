"""Verify saved Input Data options and downstream field bindings across both phases."""

import csv
import subprocess
import sys

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.python_generator import PythonGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


def _file_config(reference, options, file_format="0"):
    return (
        f'<File FileFormat="{file_format}">{reference}</File>'
        f"<FormatSpecificOptions>{options}</FormatSpecificOptions>"
    )


def _parse(builder, directory):
    return XmlWorkflowParser().parse_xml(builder.render(), directory / "workflow.yxmd")


def _phase_one(workflow, directory):
    namespace = {}
    exec(PythonGenerator().generate(workflow), namespace)
    result, _ = namespace["run_workflow"](runtime_config={
        "input_dir": directory, "output_dir": directory / "phase_one", "redirect_sinks": True,
    })
    return result.node_results


def _standalone_rows(workflow, directory, level=2):
    destination = directory / f"o{level}"
    package = destination / "package"
    output = destination / "out"
    ModularPackageGenerator().generate(workflow, optimization_level=level).write(package)
    process = subprocess.run(
        [sys.executable, "-I", str(package), "--input-dir", str(directory), "--output-dir", str(output)],
        cwd=destination,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert process.returncode == 0, process.stderr
    with (output / "result.csv").open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.reader(stream))


def _assert_input_result(builder, directory, source, columns, rows):
    builder.connect(source, builder.add_csv_output("result.csv"))
    workflow = _parse(builder, directory)
    frame = _phase_one(workflow, directory)[str(source)].outputs["Output"]
    assert frame.columns.tolist() == columns
    assert frame.values.tolist() == rows
    assert _standalone_rows(workflow, directory) == [columns, *rows]


@pytest.mark.parametrize("header_option", [
    "<HeaderRow>False</HeaderRow>",
    '<HeaderRow value="False"/>',
    "<FirstRowData>True</FirstRowData>",
    '<FirstRowData value="True"/>',
])
def test_headerless_csv_uses_field_names(tmp_path, header_option):
    (tmp_path / "input.csv").write_text("alpha,beta\n", encoding="utf-8")
    builder = WorkflowBuilder()
    source = builder._node("DbFileInput", _file_config("input.csv", header_option), (100, 100))
    _assert_input_result(builder, tmp_path, source, ["Field_1", "Field_2"], [["alpha", "beta"]])


@pytest.mark.parametrize("suffix", ["csv", "txt"])
def test_no_delimiter_keeps_whole_record(tmp_path, suffix):
    reference = f"input.{suffix}"
    (tmp_path / reference).write_text("CRM,with|punctuation\n", encoding="utf-8")
    builder = WorkflowBuilder()
    options = r"<HeaderRow>False</HeaderRow><Delimeter>\0</Delimeter>"
    source = builder._node("DbFileInput", _file_config(reference, options), (100, 100))
    _assert_input_result(builder, tmp_path, source, ["Field_1"], [["CRM,with|punctuation"]])


def test_csv_blank_and_duplicate_headers(tmp_path):
    (tmp_path / "input.csv").write_text(",Label,label,Unnamed: 0\na,b,c,d\n", encoding="utf-8")
    builder = WorkflowBuilder()
    config = _file_config("input.csv", "<HeaderRow>True</HeaderRow>")
    source = builder._node("DbFileInput", config, (100, 100))
    _assert_input_result(
        builder, tmp_path, source, ["Field_1", "Label", "label2", "Unnamed: 0"], [["a", "b", "c", "d"]],
    )


@pytest.mark.parametrize("delimiter", [",", r"\0"])
def test_empty_headerless_csv_has_no_inferred_fields(tmp_path, delimiter):
    (tmp_path / "input.csv").touch()
    builder = WorkflowBuilder()
    options = f"<HeaderRow>False</HeaderRow><Delimeter>{delimiter}</Delimeter>"
    source = builder._node("DbFileInput", _file_config("input.csv", options), (100, 100))
    _assert_input_result(builder, tmp_path, source, [], [])


def test_headerless_excel_keeps_excel_field_names(tmp_path):
    pd.DataFrame([["alpha", "beta"]]).to_excel(tmp_path / "input.xlsx", index=False, header=False)
    builder = WorkflowBuilder()
    config = _file_config("input.xlsx|||Sheet1$", "<FirstRowData>True</FirstRowData>", file_format="25")
    source = builder._node("DbFileInput", config, (100, 100))
    _assert_input_result(builder, tmp_path, source, ["F1", "F2"], [["alpha", "beta"]])


def test_join_crm_to_headerless_field_1(tmp_path):
    (tmp_path / "suppressions.csv").write_text("CRM,match\nCRM,right-only\n", encoding="utf-8")
    builder = WorkflowBuilder()
    left = builder.add_text_input(["CRM"], [["CRM,match"], ["CRM,left-only"]])
    options = r"<HeaderRow>False</HeaderRow><Delimeter>\0</Delimeter>"
    right = builder._node("DbFileInput", _file_config("suppressions.csv", options), (100, 200))
    join = builder.add_join("CRM", "Field_1")
    builder.connect(left, join, target_anchor="Left")
    builder.connect(right, join, target_anchor="Right")
    builder.connect(join, builder.add_csv_output("result.csv"), source_anchor="Join")
    workflow = _parse(builder, tmp_path)

    result = _phase_one(workflow, tmp_path)[str(join)].outputs
    expected = [["CRM", "Field_1"], ["CRM,match", "CRM,match"]]
    assert result["Join"].columns.tolist() == expected[0]
    assert result["Join"].values.tolist() == expected[1:]
    assert result["Left"]["CRM"].tolist() == ["CRM,left-only"]
    assert result["Right"]["Field_1"].tolist() == ["CRM,right-only"]
    for level in (0, 2):
        assert _standalone_rows(workflow, tmp_path, level) == expected


def test_dynamic_input_reads_headerless_csv(tmp_path):
    (tmp_path / "template.csv").write_text("template,with|punctuation\n", encoding="utf-8")
    (tmp_path / "batch.csv").write_text("batch,with|punctuation\n", encoding="utf-8")
    builder = WorkflowBuilder()
    paths = builder.add_text_input(["Path"], [["batch.csv"]])
    options = r'<FirstRowData value="True"/><Delimeter>\0</Delimeter>'
    template = _file_config("template.csv", options)
    source = builder._node(
        "DynamicInput",
        f"<InputConfiguration><Configuration>{template}</Configuration></InputConfiguration>"
        "<Mode>ReadList</Mode><ReadList_Field>Path</ReadList_Field><ReadList_Type>Path</ReadList_Type>",
        (200, 100),
    )
    builder.connect(paths, source)
    _assert_input_result(builder, tmp_path, source, ["Field_1"], [["batch,with|punctuation"]])
