import json
from xml.etree import ElementTree as ET

from alteryx2python.cli import main
from alteryx2python.workflow_generator import WorkflowBuilder


def _scan(directory, builder, *, name="workflow.yxmd"):
    source = directory / name
    source.write_text(builder.render() if isinstance(builder, WorkflowBuilder) else builder, encoding="utf-8")
    output = directory / source.stem
    assert main(["scan-portfolio", str(source), "--output-dir", str(output), "--workers", "1"]) == 0
    row, = json.loads((output / "local-details.json").read_bytes())["rows"]
    return row, output


def test_python_audit_checks_actual_calls_after_missing_output(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["id"], [[1]])
    python = builder._node("JupyterCode", """
<productionModeScript><![CDATA[from ayx import Alteryx as ax
frame = ax.read("#1")
ax.unsupportedApi(frame)
metadata = ax.readMetadata("#1")
incoming = ax.getIncomingConnectionNames()
ax.write(frame, 1)]]></productionModeScript>
""", (100, 0))
    builder.connect(source, python)
    builder.connect(python, builder.add_csv_output("second.csv"), source_anchor="Output2")

    row, output = _scan(tmp_path, builder)
    assert row["compilation"]["status"] == "blocked"
    assert row["inventory_status"] == "complete"
    assert row["native_evidence"] == "not_evaluated"
    findings = {item["reason_code"]: item for item in row["blockers"] if item["category"] == "python_tool"}
    assert findings.keys() == {"missing_output_anchor", "unsupported_api"}
    assert findings["missing_output_anchor"]["origin"] == "inventory"
    assert findings["unsupported_api"]["primary"]
    assert "Output2" in findings["missing_output_anchor"]["message"]
    assert findings["unsupported_api"]["api"] == "Alteryx.unsupportedApi"
    assert "Alteryx.unsupportedApi" in (output / "blocker-details.md").read_text(encoding="utf-8")


def test_aftererror_email_provenance_and_local_report_redaction(tmp_path):
    builder = WorkflowBuilder()
    builder.connect(builder.add_text_input(["id"], [[1]]), builder.add_csv_output("output.csv"))
    root = ET.fromstring(builder.render())
    events = ET.SubElement(root.find("Properties"), "Events")
    events.append(ET.fromstring("""
    <Event EventType="Email" When="AfterError">
      <email_From>sender@example.test</email_From><email_To>recipient@example.test</email_To>
      <email_Password>synthetic-mail-secret</email_Password>
      <Token value="synthetic-token-secret"/>
      <Header name="Cookie" value="session=synthetic-cookie-secret"/>
      <Credential><Value>synthetic-credential-secret</Value></Credential>
      <Endpoint>https://example.test/path?api_key=synthetic-url-secret&amp;page=1</Endpoint>
      <Config>{"nested":{"client_secret":"synthetic-json-secret","mode":"test"},"enabled":true}</Config>
      <Cmd>DSN=abc;PWD="synthetic-odbc-secret with spaces";other=ok</Cmd>
    </Event>""".strip()))

    xml = ET.tostring(root, encoding="unicode").replace(
        '"synthetic-odbc-secret with spaces"', "&quot;synthetic-odbc-secret with spaces&quot;",
    )
    row, output = _scan(tmp_path, xml)
    policy, = row["blockers"]
    assert policy["category"] == "delivery_policy"
    assert policy["source_kind"] == "workflow_event"
    assert policy["node_id"] is None and policy["event_id"] == "0"
    assert policy["when"] == "failure" and not policy.get("primary")
    assert row["compilation"]["preflight_delivery_profile"] == "html-draft-v1"
    assert row["patterns"]["email_and_render"] == []
    assert row["patterns"]["run_commands"][0]["source"] == "Event:AfterError"
    summary = json.loads((output / "summary.json").read_bytes())
    assert summary["coverage"] == {
        "compilation": {"compiled": 1}, "inventory": {"complete": 1}, "native_evidence": {"not_evaluated": 1},
    }
    for report in output.iterdir():
        if report.suffix in {".md", ".json", ".jsonl", ".csv"}:
            assert "-secret" not in report.read_text(encoding="utf-8")
    assert "recipient@example.test" in policy["xml_snippet"]
    assert "page=1" in policy["xml_snippet"]
    assert '"mode":"test"' in policy["xml_snippet"] and '"enabled":true' in policy["xml_snippet"]
    assert 'DSN=abc;PWD=[REDACTED];other=ok' in policy["xml_snippet"]
    assert "workflow_event" in (output / "blocker-details.md").read_text(encoding="utf-8")


def test_scan_uses_selected_filter_and_checks_nonempty_mip(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["count"], [[1], [2]])
    configured = builder._node("Filter", """
    <Mode>Custom</Mode><Expression>[count] &gt; 1</Expression>
    <Simple><Field>count</Field><Operator>InactiveOperator</Operator></Simple>
    """, (100, 0))
    builder.connect(source, configured)
    output = builder.add_csv_output("out.csv")
    builder.connect(configured, output, source_anchor="True")
    root = ET.fromstring(builder.render())
    options = root.find(f"./Nodes/Node[@ToolID='{output}']/Properties/Configuration/FormatSpecificOptions")
    ET.SubElement(options, "MipTenantId", value="")
    ET.SubElement(options, "MipSensitivity").text = "synthetic-label-id"
    row, _ = _scan(tmp_path, ET.tostring(root, encoding="unicode"))
    assert row["compilation"]["status"] == "compiled"
    blocker, = row["blockers"]
    assert blocker["code"] == "unimplemented_format_option"
    assert blocker["field"].endswith("/MipSensitivity")
    assert "InactiveOperator" not in json.dumps(row["findings"])
    assert "MipTenantId" not in {item.get("field", "").rsplit("/", 1)[-1] for item in row["findings"]}


def test_scan_reports_app_prepared_path_and_saved_only_blocker(tmp_path):
    builder = WorkflowBuilder()
    output = builder.add_csv_output("PLACEHOLDER.xlsx")
    builder.connect(builder.add_text_input(["id"], [[1]]), output)
    xml = builder.render().replace("<Actions /><Questions />", f"""
    <Questions><Question><Type>FileBrowse</Type><Name>workbook</Name>
        <Default>selected.csv</Default>
    </Question></Questions>
    <Actions><Action><Type>UpdateValue</Type><Variable>workbook</Variable>
        <Destination>{output}/File</Destination>
    </Action></Actions>""")
    row, _ = _scan(tmp_path, xml, name="app.yxwz")
    file_path, = row["file_paths"]
    assert file_path == {
        "node_id": str(output), "tool_type": "DbFileOutput", "saved_path": "PLACEHOLDER.xlsx",
        "effective_path": "selected.csv", "effective_origin": "prepared",
    }
    assert not any(item.get("code") == "file_extension_mismatch" for item in row["blockers"])
    assert any(item["code"] == "file_extension_mismatch" for item in row["saved_findings"])
