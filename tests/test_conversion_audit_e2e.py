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


def test_scan_reports_independent_errors_on_the_same_excel_output(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["id"], [[1]])
    sink = builder._node("DbFileOutput", """
        <File FileFormat="56">output.xlsx|||Data</File>
        <FormatSpecificOptions>
          <OutputOption>unrecognized</OutputOption>
          <PreSQL>SELECT 1</PreSQL>
          <AppendMap mode="unrecognized"/>
          <UNCLocal>True</UNCLocal>
          <SkipFieldNames>invalid</SkipFieldNames>
          <MipSensitivity />
        </FormatSpecificOptions>
    """, (200, 0))
    builder.connect(source, sink)

    row, output = _scan(tmp_path, builder)
    assert row["compilation"]["status"] == "blocked"
    assert row["inventory_status"] == "complete"
    issues = {item["code"]: item for item in row["findings"] if item["origin"] == "inventory"}
    assert {
        "file_extension_mismatch", "unsupported_excel_sql", "unsupported_excel_output_mode",
        "unsupported_excel_append_map",
    } <= issues.keys()
    assert issues["unsupported_excel_append_map"]["node_id"] == str(sink)
    assert not any("MipSensitivity" in str(item.get("field")) for item in issues.values())
    details = (output / "blocker-details.md").read_text(encoding="utf-8")
    assert "AppendMap" in details and "PreSQL" in details
    assert "UNCLocal" in details and "SkipFieldNames" in details


def test_scan_reports_wildcard_and_row_bound_blob_evidence(tmp_path):
    builder = WorkflowBuilder()
    wildcard = builder._node("DbFileInput", '<File FileFormat="0">incoming/*.csv</File>', (80, 0))
    invalid = builder._node("DbFileInput", '<File FileFormat="0">team-*/input.csv</File>', (80, 100))
    builder.connect(wildcard, builder.add_csv_output("wildcard.csv"))
    builder.connect(invalid, builder.add_csv_output("invalid.csv"))
    source = builder.add_text_input(["FullName"], [["actual.bin"]])
    blob = builder._node("BlobInput", """
        <FileName>saved-but-replaced.bin</FileName>
        <ModifyMethod>ReplacePath</ModifyMethod><ModifyFilename_Field>FullName</ModifyFilename_Field>
    """, (180, 0))
    builder.connect(source, blob)

    row, output = _scan(tmp_path, builder)
    assert any(item["code"] == "invalid_wildcard_input" and item["node_id"] == str(invalid)
               for item in row["blockers"])
    runtime_checks = {(item["node_id"], item["code"]) for item in row["runtime_checks"]}
    assert runtime_checks == {(str(wildcard), "wildcard_input_matches"), (str(blob), "blob_row_path")}
    assert not runtime_checks.intersection((item.get("node_id"), item["code"]) for item in row["blockers"])
    evidence, = [item for item in row["file_paths"] if item["node_id"] == str(blob)]
    assert evidence["effective_origin"] == "row_field"
    assert evidence["effective_path"] is None
    assert evidence["path_field"] == "FullName"
    assert evidence["saved_path"] == "saved-but-replaced.bin"
    assert "Checks requiring execution" in (output / "blocker-summary.md").read_text(encoding="utf-8")


def test_scan_checks_dynamic_input_fields_even_with_a_database_template(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["path"], [["unused.csv"]])
    dynamic = builder._node("DynamicInput", """
        <InputConfiguration><Configuration><File>odbc:synthetic</File></Configuration></InputConfiguration>
        <Mode>ReadList</Mode><ReadList_Type>Path</ReadList_Type><ErrorBehaviour>invalid</ErrorBehaviour>
    """, (180, 0))
    builder.connect(source, dynamic)
    builder.connect(dynamic, builder.add_csv_output("output.csv"))
    row, _ = _scan(tmp_path, builder)
    issues = [item for item in row["findings"] if item.get("node_id") == str(dynamic)]
    assert any(item["code"] == "database_connection_binding" for item in issues)
    assert {"Configuration/ReadList_Field", "Configuration/ErrorBehaviour"} <= {
        item.get("field") for item in issues if item["code"] == "dynamic_input_configuration"
    }


def test_empty_email_mip_metadata_is_inert():
    from alteryx2python.parser.tool_parsers.email_parser import parse_email_config

    empty = parse_email_config({"MipSensitivity": {}, "MipTenantId": {"attributes": {"value": ""}}})
    active = parse_email_config({"MipSensitivity": {"text": "sample-label"}})
    assert empty.normalized_config["unsupported_options"] == []
    assert active.normalized_config["unsupported_options"] == ["MipSensitivity"]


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
      <Settings Config="{&quot;access_token&quot;:&quot;synthetic-entity-secret&quot;,&quot;mode&quot;:&quot;test&quot;}"/>
      <Cmd>DSN=abc;PWD="synthetic-odbc-secret with spaces";other=ok</Cmd>
    </Event>""".strip()))

    xml = ET.tostring(root, encoding="unicode").replace(
        '"synthetic-odbc-secret with spaces"', "&quot;synthetic-odbc-secret with spaces&quot;",
    )
    row, output = _scan(tmp_path, xml)
    policy, = [item for item in row["findings"] if item["category"] == "delivery_policy"]
    assert not row["blockers"]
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
    assert summary["email_delivery_requirements"] == {"workflow_event": 1}
    assert "Workflow Email event" in (output / "blocker-summary.md").read_text(encoding="utf-8")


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


def test_scan_defers_dynamic_excel_bytes_and_ignores_inactive_append_map(tmp_path):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Path"], [["some-source.xls|Chosen$"]])
    dynamic = builder._node("DynamicInput", """
        <InputConfiguration><Configuration><File FileFormat="25">template.xlsx|Saved$</File></Configuration></InputConfiguration>
        <Mode>ReadList</Mode><ReadList_Type>Path</ReadList_Type><ReadList_Field>Path</ReadList_Field>
    """, (100, 0))
    sink = builder._node("DbFileOutput", """
        <File FileFormat="25">checked.xlsx|Result</File>
        <FormatSpecificOptions><OutputOption>Overwrite</OutputOption><AppendMap mode="inactive-invalid"/></FormatSpecificOptions>
    """, (200, 0))
    builder.connect(source, dynamic)
    builder.connect(dynamic, sink)
    row, _ = _scan(tmp_path, builder)
    assert row["compilation"]["status"] == "compiled"
    assert not any(item["code"] == "unsupported_excel_append_map" for item in row["findings"])
    runtime_codes = {item["code"] for item in row["runtime_checks"]}
    assert {"dynamic_input_row_reference", "excel_input_payload"} <= runtime_codes
    path, = [item for item in row["file_paths"] if item["node_id"] == str(dynamic)]
    assert path["saved_path"] == path["path_template"] == "template.xlsx|Saved$"
    assert (path["effective_origin"], path["effective_path"], path["path_field"]) == ("row_field", None, "Path")
    assert not (tmp_path / "checked.xlsx").exists()
