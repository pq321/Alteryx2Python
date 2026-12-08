import json
import smtplib
from xml.etree import ElementTree as ET

import pytest

from alteryx2python.cli import main
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.portfolio import scan_portfolio
from alteryx2python.workflow_audit import audit_workflow
from alteryx2python.workflow_generator import WorkflowBuilder


def _save(directory, name, builder):
    path = directory / name
    path.write_text(builder.render() if isinstance(builder, WorkflowBuilder) else builder, encoding="utf-8")
    return path


@pytest.mark.parametrize(("anchor", "write", "blocker", "conditional"), [
    ("Output1", "Alteryx.write(df, 1)", None, False),
    ("Output", "Alteryx.write(df, 1)", None, False),
    ("Output2", "Alteryx.write(df, 1)", "does not write connected output anchor: Output2", False),
    ("Output1", 'if df.loc[0, "value"]:\n    Alteryx.write(df, 1)', None, True),
    ("Output1", 'Alteryx.write(df, df.loc[0, "value"])', "dynamic output port", False),
])
def test_scan_uses_canonical_python_ports(tmp_path, anchor, write, blocker, conditional):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["value"], [[1]])
    script = f'from ayx import Alteryx\ndf = Alteryx.read("#1")\n{write}'
    python = builder._node("JupyterCode", f"<productionModeScript><![CDATA[{script}]]></productionModeScript>", (0, 0))
    builder.connect(source, python)
    builder.connect(python, builder.add_csv_output("out.csv"), source_anchor=anchor)
    rows, _ = scan_portfolio([_save(tmp_path, "python.yxmd", builder)], jobs=1)
    row, = rows
    port_blockers = [item["message"] for item in row["blockers"] if item["category"] == "python_tool"]
    if blocker:
        assert any(blocker in message for message in port_blockers)
        assert row["wave"] == 3
    else:
        assert not row["blockers"]
    reviews = [item for item in row["findings"] if item["code"] == "python_output_conditional"]
    assert bool(reviews) is conditional
    if conditional:
        assert reviews[0]["category"] is None and anchor in reviews[0]["message"]


NATIVE_EMAIL = """
<From>sender</From><FromIsField value="True"/>
<To>recipient</To><ToIsField value="True"/>
<Cc>copies</Cc><CcIsField value="True"/>
<Bcc>private</Bcc><BccIsField value="True"/>
<Subject>subject</Subject><SubjectIsField value="True"/>
<Body>body</Body><BodyIsField value="True"/>
<SMTPServerName>smtp.example.test</SMTPServerName><Port>587</Port>
<Encryption>STARTTLS</Encryption><SMTPAuth value="True"/><UserName>saved-user</UserName>
<Password>supersecret</Password>
"""


def _email_workflow():
    builder = WorkflowBuilder()
    source = builder.add_text_input(
        ["sender", "recipient", "copies", "private", "subject", "body"],
        [["from@example.test", "to@example.test", "cc@example.test", "bcc@example.test", "Subject", "Body"]],
    )
    email = builder._node("Email", NATIVE_EMAIL, (100, 0))
    builder.connect(source, email)
    return builder, source, email


def test_delivery_policy_does_not_hide_real_primary_blocker(tmp_path):
    builder, source, email = _email_workflow()
    output = builder._node(
        "DbFileOutput", '<File FileFormat="56">out.xlsm|||Sheet1</File>'
        '<FormatSpecificOptions><PreSQL>SELECT 1</PreSQL></FormatSpecificOptions>', (100, 100),
    )
    builder.connect(source, output)
    rows, _ = scan_portfolio([_save(tmp_path, "both.yxmd", builder)], jobs=1)
    row, = rows
    primary, = [item for item in row["blockers"] if item.get("primary")]
    assert row["wave"] == 3 and primary["category"] == "io_format_or_connector"
    assert "PreSQL" in primary["message"] and primary["code"] == "compiler_blocked"
    policy, = [item for item in row["findings"] if item["category"] == "delivery_policy"]
    assert policy["node_id"] == str(email) and policy["code"] == "delivery_profile_required"
    assert policy not in row["blockers"] and not policy.get("primary")


def test_native_email_draft_preflight_and_report_redaction(tmp_path, monkeypatch, capsys):
    def unexpected_smtp(*args, **kwargs):
        pytest.fail("Portfolio scan must not connect to SMTP")

    monkeypatch.setattr(smtplib, "SMTP", unexpected_smtp)
    monkeypatch.setattr(smtplib, "SMTP_SSL", unexpected_smtp)
    builder, _, email = _email_workflow()
    xml = builder.render().replace("<Password>supersecret", "<Password Password='anothersecret'>supersecret")
    xml = xml.replace("<From>sender", '<From annotation="literal Password=\'placeholder\'">sender')
    source = _save(tmp_path, "email.yxmd", xml)

    for profile, directory in [(None, tmp_path / "review"), ("html-draft-v1", tmp_path / "draft")]:
        options = ["--delivery-profile", profile] if profile else []
        assert main(["scan-portfolio", str(source), "--output-dir", str(directory), *options]) == 0
        row, = json.loads((directory / "local-details.json").read_bytes())["rows"]
        assert row["wave"] == 2
        assert not [item for item in row["blockers"] if item["category"] != "delivery_policy"]
        assert not any(item.get("primary") for item in row["blockers"])
        pattern, = row["patterns"]["email_and_render"]
        assert pattern["node_id"] == str(email)
        assert all(pattern["features"][key] for key in ("Cc", "Bcc", "FromIsField", "SMTPAuth"))
        assert not row["blockers"]
        pending = [item for item in row["findings"] if item["category"] == "delivery_policy"]
        assert len(pending) == (1 if profile is None else 0)
        for filename in ("checkpoint.jsonl", "local-details.json", "blocker-details.md", "pattern-inventory.md"):
            report = (directory / filename).read_text(encoding="utf-8")
            assert "supersecret" not in report and "anothersecret" not in report
        details = (directory / "blocker-details.md").read_text(encoding="utf-8")
        assert "No blockers detected." in details
        summary = (directory / "blocker-summary.md").read_text(encoding="utf-8")
        assert ("## Email delivery setup" in summary) == (profile is None)
        assert "Email requires a delivery profile" not in summary + details
        if profile is None:
            snippet = pending[0]["xml_snippet"]
            assert "<Password Password='[REDACTED]'>[REDACTED]</Password>" in snippet
            assert "<SMTPServerName>smtp.example.test</SMTPServerName>" in snippet
            assert 'annotation="literal Password=\'placeholder\'"' in snippet
        assert not list(directory.glob("*.eml"))
    output = capsys.readouterr()
    assert "supersecret" not in output.out + output.err and "anothersecret" not in output.out + output.err


def test_workflow_email_event_projects_policy_and_validates_selected_profile(tmp_path):
    builder = WorkflowBuilder()
    builder.connect(builder.add_text_input(["key"], [[1]]), builder.add_csv_output("out.csv"))
    root = ET.fromstring(builder.render())
    events = ET.SubElement(root.find("Properties"), "Events")
    events.append(ET.fromstring(
        '<Event EventType="Email" When="AfterRun"><email_From>from@example.test</email_From>'
        '<email_To>to@example.test</email_To><email_Password>event-secret</email_Password></Event>',
    ))
    source = _save(tmp_path, "event.yxmd", ET.tostring(root, encoding="unicode"))
    rows, _ = scan_portfolio([source], jobs=1)
    row, = rows
    policy, = [item for item in row["findings"] if item["category"] == "delivery_policy"]
    assert row["wave"] == 2 and policy["event_id"] == "0" and not row["blockers"]
    assert "<email_Password>[REDACTED]</email_Password>" in policy["xml_snippet"]
    rows, _ = scan_portfolio([source], jobs=1, delivery_profile="html-draft-v1")
    assert rows[0]["wave"] == 2 and not rows[0]["blockers"]


def _macro_call(builder, reference, config=""):
    tool_id = builder.next_tool_id
    builder.next_tool_id += 1
    builder.nodes_xml.append(
        f'<Node ToolID="{tool_id}"><GuiSettings Plugin=""/><Properties><Configuration>{config}</Configuration></Properties>'
        f'<EngineSettings Macro="{reference}"/></Node>',
    )
    return tool_id


def test_app_provider_resolves_native_select_and_conditional_targets(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["key"], [[1]])
    select = builder.add_select([("key", "True")])
    builder.connect(source, select)
    builder.connect(select, builder.add_csv_output("out.csv"))
    container = builder.next_tool_id
    builder.nodes_xml.append(
        f'<Node ToolID="{container}"><GuiSettings Plugin="AlteryxGuiToolkit.ToolContainer.ToolContainer"/>'
        '<Properties><Configuration><Disabled value="False"/></Configuration></Properties></Node>',
    )
    builder.nodes_xml.append(
        '<Node ToolID="90"><GuiSettings Plugin="AlteryxGuiToolkit.Action.Action"/>'
        '<Properties><Configuration/></Properties></Node>',
    )
    builder.connect(90, select, source_anchor="Action", target_anchor="Action")
    xml = builder.render().replace("<Actions /><Questions />", f"""
        <Questions>
          <Question><Type>ListBox</Type><Name>fields</Name><Default>key=True</Default></Question>
          <Question><Type>CheckBox</Type><Name>enabled</Name><Default>False</Default></Question>
        </Questions>
        <Actions>
          <Action ToolId="90"><Type>UpdateSelect</Type><Variable>fields</Variable>
            <SelectTool value="-1"/><Destination>-1/SelectFields</Destination></Action>
          <Condition><Expression>[enabled]</Expression>
            <True><Action><Type>UpdateValueFormula</Type><Destination>{container}/Disabled/@value</Destination>
              <Expression>"True"</Expression></Action></True>
          </Condition>
        </Actions>
    """)
    path = _save(tmp_path, "app.yxwz", xml)
    row, = scan_portfolio([path], jobs=1)[0]
    assert not [item for item in row["blockers"] if item["category"] == "app_action_or_question"]
    assert not [item for item in row["findings"] if item["code"] == "unused_question"]


def test_question_with_unsupported_consumer_is_not_reported_as_unused(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["key"], [[1]])
    output = builder.add_csv_output("out.csv")
    builder.connect(source, output)
    builder.nodes_xml.append(
        '<Node ToolID="90"><GuiSettings Plugin="AlteryxGuiToolkit.TextBox.TextBox"/>'
        '<Properties><Configuration/></Properties></Node>',
    )
    builder.connect(90, output, source_anchor="Question", target_anchor="Question")
    xml = builder.render().replace("<Questions />", """
        <Questions><Question><Type>TextBox</Type><ToolId value="90"/><Name>scope</Name>
        <Default>value</Default></Question></Questions>
    """)
    row, = scan_portfolio([_save(tmp_path, "consumer.yxwz", xml)], jobs=1)[0]
    blocker, = row["blockers"]
    assert blocker["code"] == "unsupported_question_consumer" and blocker["node_id"] == str(output)
    assert not {"unbound_question", "unused_question"} & {item["code"] for item in row["findings"]}


def test_unused_named_wire_to_formula_is_not_a_consumer_blocker(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["key"], [[1]])
    formula = builder.add_formula([("result", "Int64", "8", "[key] + 1")])
    builder.connect(source, formula)
    builder.connect(formula, builder.add_csv_output("out.csv"))
    builder.nodes_xml.append(
        '<Node ToolID="90"><GuiSettings Plugin="AlteryxGuiToolkit.TextBox.TextBox"/>'
        '<Properties><Configuration/></Properties></Node>',
    )
    xml = builder.render().replace("</Connections>", f"""
        <Connection name="#1" Wireless="True"><Origin ToolID="90" Connection="Question"/>
        <Destination ToolID="{formula}" Connection="Question"/></Connection>
        </Connections>
    """).replace("<Questions />", """
        <Questions><Question><Type>TextBox</Type><ToolId value="90"/><Name>scope</Name>
        <Default>unused</Default></Question></Questions>
    """)
    row, = scan_portfolio([_save(tmp_path, "unused_wire.yxwz", xml)], jobs=1)[0]
    assert not row["blockers"]
    unused, = [item for item in row["findings"] if item["code"] == "unused_question"]
    assert unused["node_id"] == "90"


def test_sink_only_macro_nested_effect_and_supported_file_options(tmp_path):
    sink = WorkflowBuilder()
    source = sink._node(
        "DbFileInput",
        '<File FileFormat="21">source.asc</File><FormatSpecificOptions><FlatFileXML>'
        '<flatfile version="1"><file path="source.asc" eoltype="none"/>'
        '<fields><field name="Code" type="String" length="4"/></fields></flatfile>'
        '</FlatFileXML></FormatSpecificOptions>',
        (0, 0),
    )
    output = sink._node(
        "DbFileOutput", '<File FileFormat="56">out.xlsm|||Sheet1</File><FormatSpecificOptions>'
        '<AppendMap/><PreSQL/><PostSQL/><OutputOption>Delete</OutputOption></FormatSpecificOptions>', (100, 0),
    )
    sink.connect(source, output)
    _save(tmp_path, "sink.yxmc", sink)
    nested = WorkflowBuilder()
    _macro_call(nested, "sink.yxmc")
    _save(tmp_path, "nested.yxmc", nested)
    caller = WorkflowBuilder()
    _macro_call(caller, "nested.yxmc")
    xml = caller.render().replace(
        "<Questions />", "<Questions><Question><Type>TextBox</Type><Name>Unused</Name></Question></Questions>",
    )
    path = _save(tmp_path, "caller.yxwz", xml)
    workflow = XmlWorkflowParser().parse_xml(xml, path)
    inventory = audit_workflow(workflow, delivery_scan=True)["inventory"]
    assert not [item for item in inventory if item["active"] and item["category"]]
    assert {"effect_only_macro", "unused_question"} <= {item["code"] for item in inventory}
    rows, _ = scan_portfolio([path], jobs=1)
    row, = rows
    assert row["wave"] == 2 and not row["blockers"]

    # Finding a real sink must not stop inspection of its configuration.
    _save(tmp_path, "sink.yxmc", sink.render().replace("<PreSQL/>", "<PreSQL>SELECT 1</PreSQL>"))
    rows, _ = scan_portfolio([path], jobs=1)
    row, = rows
    assert row["wave"] == 3
    assert any("PreSQL" in item["message"] and item["macro_chain"] == ["nested.yxmc", "sink.yxmc"]
               for item in row["blockers"])


def test_macro_input_field_map_is_not_an_unknown_question(tmp_path):
    macro = WorkflowBuilder()
    source = macro._node("MacroInput", "<Name>Input</Name>", (0, 0))
    target = macro._node("MacroOutput", "<Name>Output</Name>", (100, 0))
    macro.connect(source, target)
    _save(tmp_path, "mapping.yxmc", macro)

    caller = WorkflowBuilder()
    source = caller.add_text_input(["original"], [[1]])
    mapping = _macro_call(caller, "mapping.yxmc", '<Value name="Input.Input">mapped=original</Value>')
    caller.connect(source, mapping)
    caller.connect(mapping, caller.add_csv_output("out.csv"))
    path = _save(tmp_path, "mapping.yxmd", caller)
    row, = scan_portfolio([path], jobs=1)[0]
    assert not row["blockers"]

    _save(tmp_path, "mapping.yxmd", caller.render().replace("mapped=original", "malformed"))
    row, = scan_portfolio([path], jobs=1)[0]
    assert row["wave"] == 3
    assert any(item["code"] == "macro_caller_configuration" and "Invalid" in item["message"]
               for item in row["blockers"])


def test_resume_rejects_different_delivery_profile(tmp_path, capsys):
    builder, _, _ = _email_workflow()
    source = _save(tmp_path, "resume.yxmd", builder)
    output = tmp_path / "reports"
    args = ["scan-portfolio", str(source), "--output-dir", str(output)]
    assert main([*args, "--delivery-profile", "html-draft-v1"]) == 0
    checkpoint = output / "checkpoint.jsonl"
    original = checkpoint.read_bytes()
    assert main([*args, "--resume", "--delivery-profile", "html-draft-v1"]) == 0
    assert main([*args, "--resume", "--delivery-profile", "html-smtp-v1"]) != 0
    assert "Checkpoint delivery_profile mismatch" in capsys.readouterr().err
    assert checkpoint.read_bytes() == original
