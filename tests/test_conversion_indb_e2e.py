import json
import os
import sqlite3
import subprocess
import sys

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.generator.readable import ReadablePythonGenerator
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import run_workflow_graph
from alteryx2python.workflow_audit import collect_workflow_inventory
from alteryx2python.workflow_generator import WorkflowBuilder


def _workflow(tmp_path, connection):
    builder = WorkflowBuilder()
    source = builder._node("LockInInput", connection + "<Query>SELECT id FROM records ORDER BY id</Query>", (100, 100))
    builder.connect(source, builder.add_csv_output("results.csv"))
    return XmlWorkflowParser().parse_xml(builder.render(), tmp_path / "external.yxmd"), str(source)


def test_file_connection_uses_an_external_readonly_sqlite_mapping(tmp_path, monkeypatch):
    descriptor = "File:example.indbc"
    workflow, node = _workflow(tmp_path, '<Connection type="File" file="example.indbc"/>')
    sqlite_db = tmp_path / "approved.sqlite"
    with sqlite3.connect(sqlite_db) as db:
        db.executescript("CREATE TABLE records (id INTEGER); INSERT INTO records VALUES (4), (2);")
    before = sqlite_db.read_bytes()
    connections = {descriptor: {"provider": "sqlite", "database": str(sqlite_db)}}
    monkeypatch.delenv("A2P_INDB_CONNECTIONS", raising=False)
    findings, _ = collect_workflow_inventory(workflow, delivery_scan=True)
    requirement, = [finding for finding in findings if finding["code"] == "indb_mapping_required"]
    assert requirement["node_id"] == node and requirement["field"] == "Configuration/Connection"

    for settings, failure in [
        ({}, LookupError),
        ({descriptor: {"provider": "postgres", "database": "unapproved"}}, NotImplementedError),
    ]:
        context = WorkflowContext({"indb_connections": settings, "output_dir": tmp_path / "rejected", "redirect_sinks": True})
        with pytest.raises(failure, match="approved A2P_INDB_CONNECTIONS|SQLite provider"):
            run_workflow_graph(workflow, context)
        assert context.traces[-1].node_id == node
    output_dir = tmp_path / "phase-one"
    context = WorkflowContext({"indb_connections": connections, "output_dir": output_dir, "redirect_sinks": True})
    run_workflow_graph(workflow, context)
    assert pd.read_csv(output_dir / "results.csv")["id"].tolist() == [2, 4]

    package = tmp_path / "package"
    script = tmp_path / "readable.py"
    ModularPackageGenerator().generate(workflow).write(package)
    ReadablePythonGenerator().generate(workflow).write(script)
    for directory, executable in (("package-output", package / "cli.py"), ("script-output", script)):
        destination = tmp_path / directory
        args = [sys.executable, "-I", str(executable), "--output-dir", str(destination)]
        rejected = subprocess.run(args, cwd=tmp_path, capture_output=True, text=True, timeout=30)
        assert rejected.returncode and "approved A2P_INDB_CONNECTIONS" in rejected.stderr
        result = subprocess.run(args, cwd=tmp_path, capture_output=True, text=True, timeout=30,
                                env={**os.environ, "A2P_INDB_CONNECTIONS": json.dumps(connections)})
        assert result.returncode == 0, result.stderr
        assert pd.read_csv(destination / "results.csv")["id"].tolist() == [2, 4]
    assert sqlite_db.read_bytes() == before
    assert not (tmp_path / "example.indbc").exists()
    assert sqlite_db.name not in script.read_text(encoding="utf-8")
    assert all(sqlite_db.name not in path.read_text(encoding="utf-8") for path in package.rglob("*.py"))


def test_file_connection_provider_requirement_is_locatable(tmp_path):
    workflow, node = _workflow(tmp_path, '<Connection type="File" file="example.indbc" provider="SQLServer"/>')
    findings, _ = collect_workflow_inventory(workflow, delivery_scan=True)
    issue, = [finding for finding in findings if finding.get("reason_code") == "unsupported_indb_provider"]
    assert issue["tool_type"] == "LockInInput" and issue["node_id"] == node
    assert issue["field"] == "Configuration/Connection"
    with pytest.raises(NotImplementedError, match="SQLite provider"):
        run_workflow_graph(workflow, WorkflowContext())


def test_declared_remote_provider_cannot_fall_back_to_local_sqlite(tmp_path):
    database = tmp_path / "would-be-valid.sqlite"
    with sqlite3.connect(database) as connection:
        connection.executescript("CREATE TABLE records (id INTEGER); INSERT INTO records VALUES (7);")
    workflow, node = _workflow(
        tmp_path, f'<Connection provider="SQLServer" dialect="TSQL" authentication="Integrated">{database}</Connection>',
    )
    findings, _ = collect_workflow_inventory(workflow, delivery_scan=True)
    assert any(item.get("reason_code") == "unsupported_indb_provider" and item["node_id"] == node for item in findings)
    with pytest.raises(NotImplementedError, match="SQLite provider"):
        run_workflow_graph(workflow, WorkflowContext())
    for generator in (ModularPackageGenerator(), ReadablePythonGenerator()):
        with pytest.raises(UnsupportedLowering, match="SQLite provider"):
            generator.generate(workflow)
