import json

from alteryx2python.parity.installed_contracts import summarize_installed_contracts


def test_installed_contract_report_keeps_unknown_tools_and_shared_schema_aliases(tmp_path):
    schemas = tmp_path / "schemas"
    schemas.mkdir()
    (schemas / "Sample.json").write_text(json.dumps({
        "axes": {"Configuration/Mode": {"observed": ["First"]}},
        "domains": {"Configuration/Mode": {"kind": "enum"}},
        "unresolved": ["Other options require inspection"],
        "unresolved_paths": ["Configuration/N"],
        "sources": ["sample.html"],
    }), encoding="utf-8")
    inventory = {"version": "2025.1.2", "tools": [
        {"plugin_id": "Installed.Sample", "tool_type": "Sample", "category": "Preparation"},
        {"plugin_id": "Installed.OldSample", "tool_type": "Sample", "category": "Preparation"},
        {"plugin_id": "Installed.Unknown", "tool_type": "Unknown", "category": "Custom"},
    ]}

    summary = summarize_installed_contracts(inventory, schemas, tool_types={"Sample"})

    assert summary["installed_records"] == 3
    assert summary["installed_tool_types"] == 2
    assert summary["extracted_tool_types"] == 1
    assert summary["unresolved_configuration_paths"] == 1
    report = json.loads((tmp_path / "installed-contracts.json").read_text(encoding="utf-8"))
    assert report["tools"][2]["unresolved"] == ["No schema extracted"]
    assert report["tools"][2]["runtime_profile"] is None
