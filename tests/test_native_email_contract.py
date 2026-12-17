from email import policy
from email.parser import BytesParser
import importlib
import json
import os
from pathlib import Path
import smtplib
import subprocess
import sys
from xml.etree import ElementTree as ET

import pandas as pd
import pytest

from alteryx2python.generator.config_extractor import validate_delivery_config
from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.tools.delivery import PROFILE, SMTP_PROFILE, deliver_native_email
from alteryx2python.workflow_generator import WorkflowBuilder


NATIVE_EMAIL = """
<Enabled value="True"/><BodyEnabled value="True"/>
<From>sender</From><FromIsField value="True"/>
<To>recipient</To><ToIsField value="True"/>
<Cc>copies</Cc><CcIsField value="True"/>
<Bcc>private</Bcc><BccIsField value="True"/>
<Subject>subject</Subject><SubjectIsField value="True"/>
<Body>html</Body><BodyIsField value="True"/><BodyMode>Html</BodyMode>
<Attachments><Attachment><Value>attachment</Value><ValueIsField value="True"/></Attachment>
<Attachment>literal.txt</Attachment></Attachments>
<SMTPServerName>smtp.example.test:587</SMTPServerName><Port>587</Port>
<Encryption>STARTTLS</Encryption><SMTPAuth value="True"/><UserName>ignored-user</UserName>
<SMTPUsernameEnv>MAIL_USER</SMTPUsernameEnv><SMTPPasswordEnv>MAIL_SECRET</SMTPPasswordEnv>
<Password value="never-serialize-imported-password"/>
"""


def make_workflow(tmp_path, *, rows=2, enabled=True, failure=False, encryption="STARTTLS", events=False):
    builder = WorkflowBuilder()
    source = builder.add_text_input(
        ["sender", "recipient", "copies", "private", "subject", "html", "attachment"],
        [[f"S{i} <sender{i}@example.test>", f"to{i}@example.test", f"cc{i}@example.test",
          f"private{i}@example.test", f"Subject {i}", f"<b>Row {i}</b>", f"row{i}.csv"] for i in range(rows)],
    )
    email = builder._node("Email", NATIVE_EMAIL.replace("STARTTLS", encryption).replace(
        '<Enabled value="True"/>', f'<Enabled value="{enabled}"/>'), (1, 0))
    builder.connect(source, email)
    if failure:
        missing = builder._node("DbFileInput", '<File FileFormat="0">late-missing.csv</File>', (2, 0))
        builder.connect(missing, builder.add_csv_output("late.csv"))
    root = ET.fromstring(builder.render())
    if events:
        properties = root.find("Properties")
        if (previous := properties.find("Events")) is not None:
            properties.remove(previous)
        ET.SubElement(properties, "Events").append(ET.fromstring(
            '<Event><When>AfterError</When><SendMail>True</SendMail><email_From>system@example.test</email_From>'
            '<email_To>operator@example.test</email_To><email_Subject>Workflow failed</email_Subject>'
            '<email_Body>Investigate the run.</email_Body></Event>',
        ))
    for i in range(rows):
        (tmp_path / f"row{i}.csv").write_text(f"Row,{i}\n", encoding="utf-8")
    (tmp_path / "literal.txt").write_text("literal", encoding="utf-8")
    workflow = XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), tmp_path / "mail.yxmd")
    return workflow, email


def draft_package(workflow, tmp_path):
    artifact = ModularPackageGenerator().generate(workflow, delivery_profile=PROFILE)
    artifact.write(tmp_path / "target")
    result = subprocess.run([sys.executable, "-m", "target", "--input-dir", ".", "--output-dir", "generated"],
                            cwd=tmp_path, env={**os.environ, "PYTHONPATH": ""}, capture_output=True, text=True, timeout=30)
    return result


@pytest.mark.parametrize("rows", [1, 2])
def test_native_email_runtime_and_standalone_drafts_match(tmp_path, rows):
    workflow, email = make_workflow(tmp_path, rows=rows)
    cfg = next(node.config["normalized"] for node in workflow.nodes if node.tool_type == "Email")
    assert cfg["from_is_field"] and cfg["cc_is_field"] and cfg["bcc_is_field"] and cfg["body_is_field"]
    assert not cfg["plain_body"] and cfg["use_auth"] and not cfg["unsupported_options"]
    findings = validate_delivery_config("Email", cfg, None)
    assert findings == {"requires_profile": False, "defects": []}
    defects = validate_delivery_config("Email", {**cfg, "smtp_port": "70000"}, "html-smtp-v1")
    assert not defects["requires_profile"] and defects["defects"][0]["code"] == "invalid_smtp_port"
    baseline = tmp_path / "baseline"
    run_workflow_graph(workflow, WorkflowContext(runtime_config={
        "delivery_profile": PROFILE, "output_dir": str(baseline), "input_dir": str(tmp_path),
    }))
    result = draft_package(workflow, tmp_path)
    assert result.returncode == 0, result.stderr
    names = [f"email-{email}.eml"] if rows == 1 else [f"email-{email}-{i}.eml" for i in range(rows)]
    assert sorted(path.name for path in (tmp_path / "generated").glob("*.eml")) == names
    for i, name in enumerate(names):
        payload = (tmp_path / "generated" / name).read_bytes()
        assert payload == (baseline / name).read_bytes()
        message = BytesParser(policy=policy.default).parsebytes(payload)
        assert message["X-Unsent"] == "1" and message["Subject"] == f"Subject {i}"
        assert message["Cc"] == f"cc{i}@example.test" and message["Bcc"] == f"private{i}@example.test"
        assert message.get_body(("html",)).get_content().strip() == f"<b>Row {i}</b>"
        assert [part.get_filename() for part in message.iter_attachments()] == [f"row{i}.csv", "literal.txt"]


@pytest.mark.parametrize(("rows", "enabled"), [(0, True), (2, False)])
def test_empty_or_disabled_native_tool_delivers_nothing(tmp_path, rows, enabled, monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("Empty/disabled Email attempted SMTP")

    monkeypatch.setattr(smtplib, "SMTP", no_network)
    monkeypatch.setattr(smtplib, "SMTP_SSL", no_network)
    workflow, _ = make_workflow(tmp_path, rows=rows, enabled=enabled)
    run_workflow_graph(workflow, WorkflowContext(runtime_config={"delivery_profile": SMTP_PROFILE}))
    result = draft_package(workflow, tmp_path)
    assert result.returncode == 0, result.stderr
    assert not list((tmp_path / "generated").glob("*.eml"))


@pytest.mark.parametrize("events", [False, True])
def test_late_failure_discards_queued_email_and_keeps_failure_events(tmp_path, events):
    workflow, _ = make_workflow(tmp_path, failure=True, events=events)
    baseline = tmp_path / "baseline"
    with pytest.raises(FileNotFoundError, match="late-missing.csv"):
        run_workflow_graph(workflow, WorkflowContext(runtime_config={
            "delivery_profile": PROFILE, "output_dir": str(baseline), "input_dir": str(tmp_path),
        }))
    result = draft_package(workflow, tmp_path)
    assert result.returncode and "late-missing.csv" in result.stderr
    for directory in [baseline, tmp_path / "generated"]:
        assert not list(directory.glob("email-*.eml"))
        assert (directory / "event-0.eml").is_file() is events
        if events:
            message = BytesParser(policy=policy.default).parsebytes((directory / "event-0.eml").read_bytes())
            assert message["Subject"] == "Workflow failed"


@pytest.mark.parametrize("encryption", ["STARTTLS", "SSL/TLS"])
def test_compiled_smtp_checks_tls_env_auth_and_hides_bcc(tmp_path, encryption, monkeypatch):
    workflow, _ = make_workflow(tmp_path, encryption=encryption)
    name = "smtp_tls_target" if encryption == "STARTTLS" else "smtp_ssl_target"
    artifact = ModularPackageGenerator().generate(workflow, delivery_profile=SMTP_PROFILE)
    paths = artifact.write(tmp_path / name)
    assert all("never-serialize-imported-password" not in path.read_text(encoding="utf-8") for path in paths)
    calls = []

    class FakeSMTP:
        def __init__(self, host, port, *, timeout, context=None):
            calls.append(("connect", host, port, context is not None))
            if context is not None:
                assert context.check_hostname and context.verify_mode

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def starttls(self, *, context):
            assert context.check_hostname and context.verify_mode
            calls.append(("starttls",))

        def login(self, user, password):
            calls.append(("login", user, password))

        def send_message(self, message, *, to_addrs):
            assert message["Bcc"] is None and b"private" not in message.as_bytes()
            assert message["X-Unsent"] is None
            calls.append(("send", str(message["Subject"]), to_addrs))
            return {}

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setenv("MAIL_USER", "bound-user")
    monkeypatch.setenv("MAIL_SECRET", "bound-secret")
    monkeypatch.syspath_prepend(str(tmp_path))
    module = importlib.import_module(name + ".runner")
    configuration = importlib.import_module(name + ".io_utils").load_config()
    configuration["runtime"] = {"input_dir": str(tmp_path), "output_dir": str(tmp_path / "out")}
    module.run_pipeline(configuration)
    assert calls[0] == ("connect", "smtp.example.test", 587, encryption == "SSL/TLS")
    assert calls.count(("starttls",)) == (2 if encryption == "STARTTLS" else 0)
    assert calls.count(("login", "bound-user", "bound-secret")) == 2
    for i in range(2):
        assert ("send", f"Subject {i}", [f"to{i}@example.test", f"cc{i}@example.test", f"private{i}@example.test"]) in calls
    assert all("bound-secret" not in src for src in artifact.files.values())


def test_plain_body_and_output_binding(tmp_path):
    source = tmp_path / "generated.csv"
    source.write_bytes(b"current output\r\n")
    config = {"node_id": "42", "from": "sender@example.test", "to": "to@example.test", "plain_body": True,
              "body": "literal <text>", "attachments": [{"value": "path", "is_field": True}]}
    paths = deliver_native_email(pd.DataFrame({"path": ["output:producer"]}), config, PROFILE, tmp_path,
                                 tmp_path / "drafts", output_paths={"producer": source})
    message = BytesParser(policy=policy.default).parsebytes(Path(paths[0]).read_bytes())
    assert message.get_body(("plain",)).get_content().strip() == "literal <text>"
    assert next(message.iter_attachments()).get_payload(decode=True) == source.read_bytes()


def test_generated_email_attaches_output_written_after_email_node(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["attachment"], [["output:producer"]])
    email = builder._node("Email", '<From>sender@example.test</From><To>to@example.test</To>'
        '<PlainBody value="True"/><Body>literal</Body><Attachments><Attachment><Value>attachment</Value>'
        '<ValueIsField value="True"/></Attachment></Attachments>', (1, 0))
    sink = builder.add_csv_output("producer.csv")
    builder.connect(source, email)
    builder.connect(source, sink)
    workflow = XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "mail.yxmd")
    result = draft_package(workflow, tmp_path)
    assert result.returncode == 0, result.stderr
    report = json.loads((tmp_path / "target/reports/maintainability.json").read_bytes())
    owners = {item["name"]: item["used_by"] for item in report["helpers"]}
    for alias in ("queue_email_delivery", "flush_email_deliveries"):
        assert alias in owners[f"_delivery_{alias}"]
    output = tmp_path / "generated"
    message = BytesParser(policy=policy.default).parsebytes((output / f"email-{email}.eml").read_bytes())
    attached = next(message.iter_attachments())
    assert attached.get_payload(decode=True) == (output / "producer.csv").read_bytes()

def test_event_without_saved_encryption_uses_operator_tls(tmp_path, monkeypatch):
    from alteryx2python.workflow_events import run_events, workflow_events

    xml = """<AlteryxDocument><Properties><Events><Event>
      <When>AfterError</When><SendMail value="True"/>
      <email_SMTPServer>saved.example.test:25</email_SMTPServer>
      <email_From>sender@example.test</email_From><email_To>one@example.test; two@example.test</email_To>
      <email_Subject>%Module% - %NumErrors%</email_Subject>
    </Event></Events></Properties></AlteryxDocument>"""
    calls = []

    class FakeSMTP:
        def __init__(self, host, port, *, timeout):
            calls.append((host, port))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def starttls(self, *, context):
            calls.append("tls")

        def send_message(self, message):
            calls.append((str(message["Subject"]), [address.addr_spec for address in message["To"].addresses]))
            return {}

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setenv("SMTP_HOST", "operator.example.test")
    monkeypatch.setenv("SMTP_SECURITY", "starttls")
    monkeypatch.setenv("SMTP_PORT", "587")
    context = WorkflowContext({"input_dir": tmp_path, "delivery_profile": SMTP_PROFILE})
    run_events(workflow_events(xml), "failure", context, workflow_name="test-workflow", error=ValueError("test"))
    assert calls == [
        ("operator.example.test", 587), "tls",
        ("test-workflow - 1", ["one@example.test", "two@example.test"]),
    ]
