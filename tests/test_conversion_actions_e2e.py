from email import policy
from email.parser import BytesParser
from importlib import import_module
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.python_generator import PythonGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder


def _app(builder, tmp_path, questions, updates, *, amp=False):
    root = ET.fromstring(builder.render())
    props = root.find("Properties")
    ET.SubElement(props, "RunWithE2", value=str(amp))
    runtime = props.find("RuntimeProperties")
    question_list = runtime.find("Questions")
    for name, kind, default in questions:
        question = ET.SubElement(question_list, "Question")
        for tag, value in (("Type", kind), ("Name", name), ("Default", default)):
            ET.SubElement(question, tag).text = str(value)

    actions = ET.SubElement(ET.SubElement(runtime.find("Actions"), "NoCondition"), "True")
    for name, dest, mode in updates:
        action = ET.SubElement(actions, "Action")
        ET.SubElement(action, "Type").text = mode
        ET.SubElement(action, "Destination").text = dest
        ET.SubElement(action, "Expression" if mode == "UpdateRawXml" else "Variable").text = (
            f"[{name}]" if mode == "UpdateRawXml" else name
        )
    return XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), tmp_path / "source.yxwz")


def _execute(tmp_path, monkeypatch, workflow, name, *, trace=True, delivery_profile=None):
    phase_one = {}
    exec(PythonGenerator().generate(workflow, include_main=False), phase_one)
    monkeypatch.syspath_prepend(str(tmp_path))

    def compile_package(package_name, optimization_level):
        ModularPackageGenerator().generate(
            workflow, optimization_level=optimization_level, delivery_profile=delivery_profile,
        ).write(tmp_path / package_name)
        return import_module(f"{package_name}.runner"), import_module(f"{package_name}.io_utils").load_config

    runner, loader = compile_package(name, 2)
    if trace:
        trace_runner, trace_loader = compile_package(f"{name}_trace", 0)

    def run(case, answers):
        phase_one_dir = tmp_path / f"{case}-phase-one"
        generated_dir = tmp_path / f"{case}-generated"
        expected, _ = phase_one["run_workflow"]({
            "answers": answers,
            "output_dir": phase_one_dir,
            "input_dir": tmp_path,
            "delivery_profile": delivery_profile,
        })
        config = loader(overrides={"parameters": answers}, input_dir=tmp_path, output_dir=generated_dir)
        runner.run_pipeline(config)
        if not trace:
            return phase_one_dir, generated_dir

        trace_dir = tmp_path / f"{case}-trace"
        config = trace_loader(overrides={"parameters": answers}, input_dir=tmp_path, output_dir=trace_dir)
        traces = {}
        trace_runner.run_pipeline(config, trace_hook=lambda node, anchor, frame: traces.setdefault((node, anchor), frame))
        assert set(traces) == {
            (node, anchor) for node, result in expected.node_results.items() for anchor in result.outputs
        }
        for (node, anchor), frame in traces.items():
            original = expected.node_results[node].outputs[anchor]
            pd.testing.assert_frame_equal(frame, original)
            assert frame.attrs.get("alteryx_schema") == original.attrs.get("alteryx_schema")
        assert {path.name: path.read_bytes() for path in generated_dir.glob("*.csv")} == {
            path.name: path.read_bytes() for path in trace_dir.glob("*.csv")
        }
        return traces

    return run


@pytest.mark.parametrize("wired_field", ["result", "second"])
def test_wired_action_destination_matches_designer_2025_1(tmp_path, monkeypatch, wired_field):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["x"], [[2], [5]])
    result = builder.add_formula([("result", "Int64", "8", "100")])
    second = builder.add_formula([("second", "Int64", "8", "200")])
    builder.connect(source, result)
    builder.connect(result, second)
    builder.connect(second, builder.add_csv_output("result.csv"))
    action_id = 90
    wired, saved = (result, second) if wired_field == "result" else (second, result)
    builder.connect(action_id, wired, source_anchor="Action", target_anchor="Action")
    workflow = _app(builder, tmp_path, [("value", "NumericUpDown", 777)], [
        ("value", f"{saved}/FormulaFields/FormulaField/@expression", "UpdateValue"),
    ])
    root = ET.fromstring(workflow.source_xml)
    action = root.find(".//Actions/NoCondition/True/Action")
    ET.SubElement(action, "ToolId", value=str(action_id))
    action.find("Type").text = "UpdateValueFormula"
    ET.SubElement(action, "Mode").text = "Expression"
    ET.SubElement(action, "Expression").text = "[value]"
    workflow = XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), tmp_path / "wired.yxwz")
    run = _execute(tmp_path, monkeypatch, workflow, f"wired_{wired_field}")
    for case, answers, value in [("designer", {}, 777), ("override", {"value": 42}, 42)]:
        final = run(case, answers)[str(second), "Output"]
        assert final["x"].tolist() == [2, 5]
        assert final["result"].tolist() == [value if wired_field == "result" else 100] * 2
        assert final["second"].tolist() == [value if wired_field == "second" else 200] * 2


def test_action_changes_one_select_field_type_and_schema(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["id", "label"], [[12, "left"], [34, "right"]])
    select = builder._node(
        "Select",
        '<OrderChanged value="True"/><SelectFields>'
        '<SelectField field="id" type="V_WString" selected="True"/>'
        '<SelectField field="label" selected="True"/></SelectFields>',
        (250, 150),
    )
    builder.connect(source, select)
    builder.connect(select, builder.add_csv_output("result.csv"))
    workflow = _app(builder, tmp_path, [("id_type", "TextBox", "V_WString")], [
        ("id_type", f"{select}/SelectFields/SelectField[@field='id']/@type", "UpdateValue"),
    ])
    run = _execute(tmp_path, monkeypatch, workflow, "select_type_action")
    default = run("text", {})[str(select), "Output"]
    changed = run("integer", {"id_type": "int16"})[str(select), "Output"]
    assert default["id"].tolist() == ["12", "34"]
    assert changed["id"].tolist() == [12, 34]
    assert changed["label"].tolist() == ["left", "right"]
    assert str(changed["id"].dtype) == "Int16"
    assert default.attrs["alteryx_schema"][0] == {"name": "id", "type": "V_WString", "size": 65535}
    assert changed.attrs["alteryx_schema"][0] == {"name": "id", "type": "Int16", "size": 2}


@pytest.mark.parametrize("amp", [False, True])
def test_actions_bind_datetime_filter_sample_and_blob_scalar_values(tmp_path, monkeypatch, amp):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["id", "stamp", "label", "group"], [
        [1, "2026-12-01", 'a"b\'c', "x"],
        [2, "2026-12-02", "other", "x"],
        [2, "2026-12-03", "same", "y"],
        [3, "2026-12-04", "last", "y"],
    ])
    dates = builder._node("DateTime", '<IsFrom value="True"/><InputFieldName>stamp</InputFieldName>'
                         '<OutputFieldName>formatted</OutputFieldName><Format>%Y</Format><CustomFormat>%d/%m</CustomFormat>',
                         (100, 100))
    operands = "<Operands><Operand>1</Operand></Operands>"
    simple = f"<Simple><Field>id</Field><Operator>&gt;=</Operator>{operands if amp else ''}</Simple>"
    filter_tool = builder._node("Filter", "<Mode>Simple</Mode>" + simple + ("" if amp else operands), (300, 100))
    sample = builder._node("Sample", '<Mode>First</Mode><N>1</N><GroupFields><Field name="group"/></GroupFields>', (500, 100))
    blob = builder._node("BlobConvert", '<ToBlob value="True"/><to_Field>label</to_Field><to_Mode>TEXT</to_Mode>'
                         '<to_textCodePage>65001</to_textCodePage>', (700, 100))
    builder.connect(source, dates)
    builder.connect(dates, filter_tool)
    builder.connect(filter_tool, sample, "True")
    builder.connect(sample, blob)
    builder.connect(filter_tool, builder.add_csv_output("rejected.csv"), "False")
    builder.connect(blob, builder.add_csv_output("matched.csv"))
    workflow = _app(builder, tmp_path, [
        ("date_format", "TextBox", "%Y"), ("threshold", "NumericUpDown", 1),
        ("mode", "TextBox", "First"), ("count", "NumericUpDown", 1),
        ("encoding", "TextBox", "65001"),
    ], [
        ("date_format", f"{dates}/Format", "UpdateValue"),
        ("threshold", f"{filter_tool}/" + ("Simple/" if amp else "") + "Operands/Operand", "UpdateValue"),
        ("mode", f"{sample}/Mode", "UpdateValue"),
        ("count", f"{sample}/N", "UpdateValue"),
        ("encoding", f"{blob}/to_textCodePage", "UpdateValue"),
    ], amp=amp)

    if not amp:
        # Compile the older saved Phase 1 shape, with original XML and raw
        # configuration available but no newly normalized Action slot keys.
        for node in workflow.nodes:
            config = node.config["normalized"]
            for key in ("format_choice", "custom_format", "simple_operand_path", "simple_field", "simple_operator"):
                config.pop(key, None)
    run = _execute(tmp_path, monkeypatch, workflow, "amp_actions" if amp else "classic_actions")
    default = run("default", {})
    alternate = run("alternate", {
        "date_format": "Custom", "threshold": 2, "mode": "Last", "count": 2, "encoding": "1200",
    })
    assert default[str(dates), "Output"]["formatted"].tolist() == ["2026"] * 4
    assert alternate[str(dates), "Output"]["formatted"].tolist() == ["01/12", "02/12", "03/12", "04/12"]
    assert default[str(blob), "Output"]["label"].tolist() == [b'a"b\'c', b"same"]
    assert alternate[str(blob), "Output"]["label"].tolist() == [
        value.encode("utf-16-le") for value in ("other", "same", "last")
    ]
    assert alternate[str(filter_tool), "False"]["id"].tolist() == [1]


def test_actions_bind_text_rows_select_schema_and_unique_keys(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["id", "label"], [[1, "alpha"], [2, "beta"]])
    select = builder._node("Select", '<OrderChanged value="True"/><SelectFields>'
                           '<SelectField field="id" selected="True"/><SelectField field="label" selected="True"/>'
                           '</SelectFields>', (250, 150))
    unique = builder._node("Unique", '<UniqueFields><Field field="id"/></UniqueFields>', (475, 150))
    builder.connect(source, select)
    builder.connect(select, unique)
    builder.connect(unique, builder.add_csv_output("unique.csv"), "Unique")
    builder.connect(unique, builder.add_csv_output("duplicates.csv"), "Duplicates")
    workflow = _app(builder, tmp_path, [
        ("rows", "TextBox", "<r><c>1</c><c>alpha</c></r><r><c>2</c><c>beta</c></r>"),
        ("projection", "TextBox", '<SelectField field="id"/><SelectField field="label"/>'),
        ("keys", "TextBox", '<Field field="id"/>'),
    ], [
        ("rows", f"{source}/Data", "UpdateRawXml"),
        ("projection", f"{select}/SelectFields", "UpdateRawXml"),
        ("keys", f"{unique}/UniqueFields", "UpdateRawXml"),
    ])
    run = _execute(tmp_path, monkeypatch, workflow, "schema_actions")
    default = run("default", {})
    alternate = run("alternate", {
        "rows": "<r><c>3</c><c>beta</c></r><r><c>2</c><c>beta</c></r><r><c>2</c><c/></r>",
        "projection": '<SelectField field="label" rename="category" type="V_WString" size="3"/>'
                      '<SelectField field="id" type="Int16" size="2"/>',
        "keys": '<Field field="category"/>',
    })
    assert default[str(unique), "Duplicates"].empty
    distinct = alternate[str(unique), "Unique"]
    assert list(distinct) == ["category", "id"]
    assert str(distinct["id"].dtype) == "Int16"
    assert distinct["category"].tolist()[1:] == ["bet"]
    assert alternate[str(unique), "Duplicates"]["id"].tolist() == [2]


def test_actions_bind_email_subject_and_render_filename(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Report"], [["<p>Conversion summary</p>"]])
    render = builder._node(
        "PortfolioComposerRender",
        '<TempFileType/><OutputFile>saved.html</OutputFile><BatchMode value="False"/><DataField>Report</DataField>',
        (200, 100),
    )
    email = builder._node(
        "Email", "<From>report@example.invalid</From><To>review@example.invalid</To>"
        "<Subject>Saved summary</Subject><Body>Report</Body>", (200, 200),
    )
    builder.connect(source, render)
    builder.connect(source, email)
    workflow = _app(builder, tmp_path, [
        ("report_path", "TextBox", "saved.html"), ("subject", "TextBox", "Saved summary"),
    ], [
        ("report_path", f"{render}/OutputFile", "UpdateValue"),
        ("subject", f"{email}/Subject", "UpdateValue"),
    ])
    run = _execute(tmp_path, monkeypatch, workflow, "report_actions", trace=False, delivery_profile="html-draft-v1")
    for case, answers, filename, subject in [
        ("default", {}, "saved.html", "Saved summary"),
        ("alternate", {"report_path": "revised.htm", "subject": "更新后的摘要"}, "revised.htm", "更新后的摘要"),
    ]:
        for output_dir in run(case, answers):
            assert {path.name for path in output_dir.iterdir() if path.is_file()} == {filename, f"email-{email}.eml"}
            assert "<p>Conversion summary</p>" in (output_dir / filename).read_text(encoding="utf-8")
            draft = BytesParser(policy=policy.default).parsebytes((output_dir / f"email-{email}.eml").read_bytes())
            assert draft["Subject"] == subject
            assert "<p>Conversion summary</p>" in draft.get_body().get_content()


def test_actions_bind_blob_read_and_write_paths(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    (tmp_path / "saved.bin").write_bytes(b"saved\x00")
    (tmp_path / "new.bin").write_bytes(b"new\xff")
    source = builder.add_text_input(["suffix"], [["_processed"]])
    blob = builder._node("BlobInput", "<FileName>saved.bin</FileName><ModifyMethod>None</ModifyMethod>"
                         '<SplitBlobs value="False"/><BlobChunkSize>1</BlobChunkSize>', (100, 100))
    output = builder._node("BlobOutput", "<FileName>copied.bin</FileName><BlobField>Blob</BlobField>"
                           "<ModifyMethod>None</ModifyMethod><ModifyFilename_Field>suffix</ModifyFilename_Field>",
                           (250, 100))
    builder.connect(source, blob)
    builder.connect(blob, output)
    workflow = _app(builder, tmp_path, [
        ("source_path", "TextBox", "saved.bin"), ("sink_path", "TextBox", "copied.bin"),
        ("split", "CheckBox", "False"), ("chunk_size", "NumericUpDown", 1),
        ("filename_mode", "TextBox", "None"),
    ], [
        ("source_path", f"{blob}/FileName", "UpdateValue"),
        ("sink_path", f"{output}/FileName", "UpdateValue"),
        ("split", f"{blob}/SplitBlobs/@value", "UpdateValue"),
        ("chunk_size", f"{blob}/BlobChunkSize", "UpdateValue"),
        ("filename_mode", f"{output}/ModifyMethod", "UpdateValue"),
    ])
    run = _execute(tmp_path, monkeypatch, workflow, "blob_io_actions", trace=False)
    for case, answers, filename, payload in [
        ("default", {}, "copied.bin", b"saved\x00"),
        ("alternate", {"source_path": "new.bin", "sink_path": "new-copy.bin", "split": True, "chunk_size": 2,
                       "filename_mode": "Suffix"}, "new-copy_processed.bin", b"new\xff"),
    ]:
        for output_dir in run(case, answers):
            assert sorted(path.name for path in output_dir.glob("*.bin")) == [filename]
            assert (output_dir / filename).read_bytes() == payload


def test_action_changes_join_projection_using_the_same_join_keys(tmp_path, monkeypatch):
    builder = WorkflowBuilder()
    left = builder.add_text_input(["id", "label"], [[1, "alpha"], [2, "other"]])
    right = builder.add_text_input(["id", "label"], [[1, "right"], [3, "other"]])
    default_fields = '<SelectField field="Left_id"/><SelectField field="Left_label"/>'
    join = builder._node(
        "Join",
        '<JoinInfo connection="Left"><Field field="id"/></JoinInfo>'
        '<JoinInfo connection="Right"><Field field="id"/></JoinInfo>'
        '<SelectConfiguration><Configuration outputConnection="Join"><OrderChanged value="True"/>'
        f"<SelectFields>{default_fields}</SelectFields></Configuration></SelectConfiguration>",
        (325, 100),
    )
    builder.connect(left, join, target_anchor="Left")
    builder.connect(right, join, target_anchor="Right")
    for anchor in ("Join", "Left", "Right"):
        builder.connect(join, builder.add_csv_output(f"{anchor}.csv"), anchor)
    workflow = _app(builder, tmp_path, [("projection", "TextBox", default_fields)], [
        ("projection", f"{join}/SelectConfiguration/Configuration/SelectFields", "UpdateRawXml"),
    ])
    run = _execute(tmp_path, monkeypatch, workflow, "join_actions")
    baseline = run("default", {})
    changed_fields = '<SelectField field="Right_label" rename="value" type="V_WString" size="3"/>' \
                     '<SelectField field="Left_id" type="Int16" size="2"/>'
    alternative = run("alternate", {"projection": changed_fields})
    assert list(baseline[str(join), "Join"]) == ["id", "label"]
    projected = alternative[str(join), "Join"]
    assert list(projected) == ["value", "id"]
    assert str(projected["id"].dtype) == "Int16"
    assert projected["value"].tolist() == ["rig"]
    assert alternative[str(join), "Left"]["id"].tolist() == [2]
    assert alternative[str(join), "Right"]["id"].tolist() == [3]

    artifact = ReadablePythonGenerator().generate(workflow)
    namespace = {"__file__": str(tmp_path / "converted.py")}
    exec(artifact.verification_source, namespace)
    checkpoints = {}
    namespace["run_workflow"](output_dir=tmp_path / "single-file", projection=changed_fields, checkpoints=checkpoints)
    for anchor in ("Join", "Left", "Right"):
        pd.testing.assert_frame_equal(checkpoints[str(join)][anchor], alternative[str(join), anchor])

def test_action_uses_per_run_clock_and_answers_in_all_exports(tmp_path, monkeypatch):
    from alteryx2python.workflow_audit import audit_workflow

    builder = WorkflowBuilder()
    source = builder.add_text_input(["value"], [[7]])
    weekday = builder.add_csv_output("active.csv")
    builder.connect(source, weekday)
    workflow = _app(builder, tmp_path, [("label", "TextBox", "default")], [
        ("label", f"{weekday}/File", "UpdateValueFormula"),
    ])
    root = ET.fromstring(workflow.source_xml)
    action = root.find(".//Actions/NoCondition/True/Action")
    ET.SubElement(action, "ToolId", value="90")
    ET.SubElement(action, "Mode").text = "Expression"
    ET.SubElement(action, "Expression").text = (
        'IF DateTimeFormat(DateTimeNow(), "%u") = "6" THEN [label] + "-saturday.csv" '
        'ELSE [label] + "-weekday.csv" ENDIF'
    )
    workflow = XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), tmp_path / "clock.yxwz")
    phase_one, readable = {}, {"__name__": "clock_readable", "__file__": str(tmp_path / "clock_readable.py")}
    exec(PythonGenerator().generate(workflow, include_main=False), phase_one)
    exec(ReadablePythonGenerator().generate(workflow).source, readable)
    monkeypatch.syspath_prepend(str(tmp_path))
    for level in (0, 2):
        ModularPackageGenerator().generate(workflow, optimization_level=level).write(tmp_path / f"clock_{level}")
    assert not audit_workflow(workflow)["phase_two"].get("issues")
    for label, clock, filename in (
        ("north", "2026-12-04T23:59:00-08:00", "north-weekday.csv"),
        ("south", "2026-12-05T00:01:00+08:00", "south-saturday.csv"),
    ):
        one = tmp_path / f"one-{label}"
        phase_one["run_workflow"]({"answers": {"label": label}, "as_of": clock, "output_dir": one, "redirect_sinks": True})
        assert pd.read_csv(one / filename)["value"].tolist() == [7]
        single = tmp_path / f"single-{label}"
        readable["run_workflow"](label=label, as_of=clock, output_dir=single)
        assert pd.read_csv(single / filename)["value"].tolist() == [7]
        for level in (0, 2):
            io = import_module(f"clock_{level}.io_utils")
            runner = import_module(f"clock_{level}.runner")
            out = tmp_path / f"package-{level}-{label}"
            runner.run_pipeline(io.load_config(overrides={"parameters": {"label": label, "as_of": clock}}, output_dir=out))
            assert pd.read_csv(out / filename)["value"].tolist() == [7]
