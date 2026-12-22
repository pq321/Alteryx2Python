from __future__ import annotations

import hashlib
import json
import locale
import os
import platform
import re
import subprocess
import sys
import time
import tempfile
from shutil import copyfile
from dataclasses import replace
from pathlib import Path, PureWindowsPath
from typing import Any
from xml.etree import ElementTree as ET

import pandas as pd

from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import _target_ancestor_node_ids, run_workflow_graph
from alteryx2python.runtime.scheduling import container_guards, detour_exclusions, scheduling_dependencies
from alteryx2python.runtime.variables import resolve_variable_tokens, workflow_variables
from alteryx2python.tools.blobinput import blob_input_options, blob_modified_path, resolve_blob_path
from alteryx2python.tools.bloboutput import blob_output_options
from alteryx2python.tools.delivery import XLSX_PROFILE, command_delay_seconds, xlsx_render_options
from alteryx2python.input_bindings import STAGEABLE_INPUT_SUFFIXES
from alteryx2python.tools.table_files import EXCEL_SUFFIXES, logical_file_key, wildcard_files
from alteryx2python.tools.registry import TOOL_REGISTRY

from .local_adapters import (
    add_blob_output_receipt, bind_blob_path, bind_formula_clock, blob_path_formula, drop_path_field,
    dynamic_output_issue, isolate_excel_output,
    field_reference, formula_text, insert_input_formula, isolated_workbook_name, project_report_snapshot,
    report_projection_nodes, workbook_artifacts, workbook_digest,
)
from .snapshot import encode_value, frame_snapshot, compare_snapshots
from .checkpoints import anchor_stem

# Automated runs only support local, side-effect-free data processing here.
LOCAL_TOOLS = {
    "DbFileInput",
    "DbFileOutput",
    "TextInput",
    "Select",
    "Filter",
    "Formula",
    "Sort",
    "Sample",
    "Unique",
    "Join",
    "Union",
    "Summarize",
    "Transpose",
    "CrossTab",
    "RecordID",
    "RegEx",
    "TextToColumns",
    "DateTime",
    "AppendFields",
    "FieldInfo",
    "RunningTotal",
    "MultiRowFormula",
    "MultiFieldFormula",
    "GenerateRows",
    "AutoField",
    "BrowseV2",
    "CountRecords",
    "SelectRecords",
    "RandomRecords",
    "WeightedAvg",
    "Imputation",
    "Base64Encoder",
}

# Tools whose Python side deliberately executes external code, commands, or
# network traffic: excluded from automatic batch parity (the native side would
# run them too, but silent mass execution of arbitrary side effects is unsafe).
SIDE_EFFECT_TOOLS = {
    "RunCommand",
    "JupyterCode",
    "Download",
    "APIOutput",
    "DynamicInput",
    "BlobInput",
    "BlobOutput",
    "PortfolioComposerRender",
    "Email",
}
ISOLATED_BLOB_TOOLS = {"BlobInput", "BlobOutput"}


def _dynamic_local_tools() -> set[str]:
    """Whitelist = curated base + every registry tool with a real (non-baseline)
    Python implementation, minus side-effect tools."""
    real = {
        tool_type
        for tool_type in TOOL_REGISTRY.list_tool_types()
        if TOOL_REGISTRY.get(tool_type).maturity.startswith("L2")
    }
    return (LOCAL_TOOLS | real) - SIDE_EFFECT_TOOLS


def write_json(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )


OFFICE_CONTENT_SUFFIXES = frozenset({".xlsx", ".xlsm"})


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sink_digest(path: Path) -> str:
    return workbook_digest(path) if path.suffix.lower() in EXCEL_SUFFIXES else file_hash(path)


def content_stable_hash(path: Path) -> str:
    """Hash logical file content, ignoring Office sensitivity-label/ZIP metadata churn."""
    suffix = path.suffix.lower()
    if suffix not in OFFICE_CONTENT_SUFFIXES:
        return file_hash(path)
    cell_digest = workbook_digest(path)
    if suffix != ".xlsm":
        return cell_digest
    from zipfile import ZipFile

    vba_hash = ""
    with ZipFile(path) as archive:
        if "xl/vbaProject.bin" in archive.namelist():
            vba_hash = hashlib.sha256(archive.read("xl/vbaProject.bin")).hexdigest()
    return hashlib.sha256(f"{cell_digest}:{vba_hash}".encode("utf-8")).hexdigest()


def check_artifact_integrity(
    path: Path,
    expected_raw: str | None,
    expected_content: str | None = None,
) -> tuple[bool, bool, str | None]:
    """Verify a file matches its recorded digest; tolerate Office sensitivity-label metadata edits.

    Returns ``(ok, metadata_only_changed, detail)``.
    """
    if not path.is_file():
        return False, False, f"{path.name}: file is missing"
    actual_raw = file_hash(path)
    if actual_raw == expected_raw:
        return True, False, None
    size = path.stat().st_size
    if path.suffix.lower() in OFFICE_CONTENT_SUFFIXES and expected_content is not None:
        try:
            actual_content = content_stable_hash(path)
        except Exception as error:
            return False, False, f"{path.name}: unreadable workbook after byte change ({error}; size={size})"
        if actual_content == expected_content:
            return (
                True,
                True,
                f"{path.name}: container bytes changed (e.g. sensitivity label) while workbook content matched",
            )
        return (
            False,
            False,
            f"{path.name}: workbook content changed (expected={expected_content[:12]}, actual={actual_content[:12]}, size={size})",
        )
    expected_tag = str(expected_raw)[:12] if expected_raw else "none"
    return (
        False,
        False,
        f"{path.name}: sha256 changed (expected={expected_tag}, actual={actual_raw[:12]}, size={size})",
    )


def verify_sink_artifacts(
    directory: Path,
    manifest: dict,
    expected_raw: dict[str, str],
    expected_content: dict[str, str] | None = None,
) -> tuple[bool, list[str], list[str]]:
    """Verify recorded sink files, tolerating Office sensitivity-label metadata edits.

    Returns ``(ok, notes, failures)``.
    """
    expected_content = expected_content or {}
    sink_files = manifest.get("sink_files", {})
    folders = manifest.get("blob_output_folders", {})
    present_nodes = {node_id for node_id, filename in sink_files.items() if (directory / filename).is_file()}
    if set(expected_raw) != present_nodes:
        missing = sorted(set(expected_raw) - present_nodes)
        extra = sorted(present_nodes - set(expected_raw))
        parts = []
        if missing:
            parts.append("missing=" + ",".join(f"{n}({sink_files.get(n)})" for n in missing))
        if extra:
            parts.append("unexpected=" + ",".join(f"{n}({sink_files.get(n)})" for n in extra))
        return False, [], ["; ".join(parts) or "sink membership changed"]
    notes: list[str] = []
    failures: list[str] = []
    for node_id, expected_digest in sorted(expected_raw.items()):
        filename = sink_files.get(node_id)
        if not filename:
            failures.append(f"node {node_id}: missing filename in manifest")
            continue
        if node_id in folders:
            if node_id in expected_content and file_hash(directory / filename) != expected_content[node_id]:
                failures.append(f"{filename}: Blob Output path receipt changed")
            if file_artifacts(directory / folders[node_id]) != expected_digest:
                failures.append(f"{filename}: Blob Output file names or contents changed")
            continue
        ok, metadata_only, detail = check_artifact_integrity(
            directory / filename, expected_digest, expected_content.get(node_id)
        )
        if not ok:
            failures.append(detail or f"{filename}: changed")
        elif metadata_only and detail:
            notes.append(detail)
    return not failures, notes, failures


def native_sink_content_artifacts(directory: Path, manifest: dict) -> dict[str, str]:
    result: dict[str, str] = {}
    blob_nodes = {node["node_id"] for node in manifest.get("nodes", ()) if node["tool_type"] == "BlobOutput"}
    for node_id, filename in manifest.get("sink_files", {}).items():
        path = directory / filename
        if node_id in manifest.get("blob_output_folders", {}) and path.is_file():
            result[node_id] = file_hash(path)
        elif node_id not in blob_nodes and path.is_file() and path.suffix.lower() in OFFICE_CONTENT_SUFFIXES:
            result[node_id] = content_stable_hash(path)
    return result


def comparable_artifact(path: Path) -> str:
    """Hash workbook cell contents or the bytes of other output formats."""
    if path.suffix.lower() not in {".xlsx", ".xlsm"}:
        return file_hash(path)
    from alteryx2python.comparison.workbook import trim_workbook_padding, workbook_snapshot

    sheets = [
        [name, [[[dtype, encode_value(value)] for dtype, value in row] for row in rows]]
        for name, rows in trim_workbook_padding(workbook_snapshot(path)).items()
    ]
    return hashlib.sha256(json.dumps(sheets, ensure_ascii=False).encode("utf-8")).hexdigest()


def file_artifacts(directory: Path) -> dict:
    return {
        path.relative_to(directory).as_posix(): file_hash(path)
        for path in sorted(directory.rglob("*")) if path.is_file()
    }


def native_sink_artifacts(directory: Path, manifest: dict) -> dict:
    artifacts = {}
    folders = manifest.get("blob_output_folders", {})
    for node_id, filename in manifest.get("sink_files", {}).items():
        path = directory / filename
        if not path.is_file():
            continue
        if node_id in folders:
            artifacts[node_id] = file_artifacts(directory / folders[node_id])
        else:
            artifacts[node_id] = file_hash(path)
    return artifacts


def workbook_folders(manifest: dict) -> dict[str, str]:
    """Workbook outputs discovered after the run, grouped by original tool."""
    return {**manifest.get("render_folders", {}), **manifest.get("multi_file_folders", {})}


def native_render_artifacts(directory: Path, manifest: dict, *, captured_paths: set[Path] | None = None) -> dict:
    if captured_paths is not None:
        return {
            folder: {path.relative_to(directory / folder).as_posix(): file_hash(path)
                     for path in sorted((directory / folder).glob("*.xlsx"))
                     if path.is_file() and path.resolve() in captured_paths}
            for folder in workbook_folders(manifest).values()
        }
    return {
        name: file_artifacts(directory / name)
        for name in workbook_folders(manifest).values()
    }


def runtime_hash() -> str:
    package = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for path in sorted(p for p in package.rglob("*") if p.suffix in {".py", ".json"}):
        digest.update(path.relative_to(package).as_posix().encode("utf-8") + b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


class CaptureContext(WorkflowContext):
    def __init__(self, runtime_config: dict[str, Any] | None = None) -> None:
        super().__init__(runtime_config=runtime_config)
        self.nodes: dict[str, Any] = {}
        self.macro_invocations: dict[str, dict[str, Any]] = {}
        self._warning_cursor = 0
        self._error_cursor = 0

    def macro_context(
        self, runtime_config: dict[str, Any], caller_id: str, invocation: int
    ) -> CaptureContext:
        child = CaptureContext(runtime_config)
        self.macro_invocations.setdefault(caller_id, {})[str(invocation)] = {
            "nodes": child.nodes,
            "macro_invocations": child.macro_invocations,
        }
        return child

    def record_node(self, **kwargs: Any) -> None:
        inactive_anchor = None
        if kwargs["tool_type"] == "Detour" and kwargs["status"] == "success":
            inactive_anchor = "Left" if kwargs["config"].get("detour_right") else "Right"
        super().record_node(**kwargs)
        self.nodes[str(kwargs["node_id"])] = {
            "tool_type": kwargs["tool_type"],
            "status": kwargs["status"],
            "inputs": {
                anchor: frame_snapshot(frame)
                for anchor, frame in kwargs["inputs"].items()
            },
            "outputs": {
                anchor: frame_snapshot(frame)
                for anchor, frame in kwargs["outputs"].items()
                if anchor != inactive_anchor
            },
            "baseline": bool(kwargs["config"].get("baseline_semantics")),
            "warnings": self.warnings[self._warning_cursor :],
            "errors": self.errors[self._error_cursor :],
        }
        if kwargs["status"] == "skipped":
            self.nodes[str(kwargs["node_id"])].update(
                skip_reason=kwargs["config"].get("reason"), inputs={}, outputs={}
            )
        self._warning_cursor = len(self.warnings)
        self._error_cursor = len(self.errors)


def capture_python(
    workflow_path: Path, *, output_directory: Path | None = None, answers: dict | None = None,
    event_commands: tuple[str, ...] = (), generated_entry=None, log_event_ids=(), render_folders=None, as_of=None,
    workflow=None, runtime_config=None, evidence_source_sha256=None,
) -> dict:
    workflow = XmlWorkflowParser().parse(workflow_path) if workflow is None else workflow
    options = dict(
        answers=answers, event_commands=event_commands, generated_entry=generated_entry, log_event_ids=log_event_ids,
        render_folders=render_folders, as_of=as_of, runtime_config=runtime_config,
        evidence_source_sha256=workflow.source_hash if evidence_source_sha256 is None else evidence_source_sha256,
    )
    if output_directory is None:
        with tempfile.TemporaryDirectory(prefix="a2p-capture-") as directory:
            return _capture_python(workflow, Path(directory), **options)
    output_directory.mkdir(parents=True, exist_ok=True)
    return _capture_python(workflow, output_directory, **options)


def _capture_python(
    workflow, output_directory: Path, *, answers, event_commands, generated_entry, log_event_ids,
    render_folders, as_of, runtime_config, evidence_source_sha256,
) -> dict:
    runtime = {**(runtime_config or {}), "capture_output_dir": str(output_directory.resolve()), "answers": answers}
    if as_of:
        runtime["as_of"] = as_of
    report_directory = output_directory / "render"
    if render_folders:
        runtime.update(delivery_profile=XLSX_PROFILE, output_dir=report_directory)
    if log_event_ids:
        runtime["log_event_ids"] = log_event_ids
    if event_commands:
        events_dir = output_directory / "events"
        events_dir.mkdir(exist_ok=False)
        runtime.update(allowed_commands=tuple(dict.fromkeys((*runtime.get("allowed_commands", ()), *event_commands))),
                       event_working_dir=events_dir)
    if runtime.get("command_bindings"):
        runtime["command_working_dir"] = output_directory / "commands"
        runtime["execute_commands"] = True
    context = CaptureContext(runtime_config=runtime)
    failure = None
    blocked = False
    try:
        result = (
            run_workflow_graph(workflow, context) if generated_entry is None else generated_entry(context=context)[0]
        )
        # Cover tools that return outputs but do not call record_node.
        for node_id, node in result.node_results.items():
            context.nodes.setdefault(
                node_id,
                {
                    "tool_type": node.tool_type,
                    "status": "success",
                    "inputs": {},
                    "outputs": {
                        anchor: frame_snapshot(frame)
                        for anchor, frame in node.outputs.items()
                    },
                    "baseline": False,
                    "warnings": None,
                    "errors": None,
                },
            )
    except Exception as exc:
        failure = {"type": type(exc).__name__, "message": str(exc)}
        blocked = (
            isinstance(
                exc, (ImportError, NotImplementedError, subprocess.TimeoutExpired)
            )
            or isinstance(exc.__cause__, ImportError)
            or type(exc).__name__ == "SnapshotEncodingError"
        )
    from alteryx2python.runtime.app_config import INTERFACE

    for node in workflow.nodes:
        if node.tool_type in INTERFACE and node.node_id not in context.nodes:
            continue
        context.nodes.setdefault(
            node.node_id,
            {
                "tool_type": node.tool_type,
                "status": "not_run",
                "inputs": {},
                "outputs": {},
                "baseline": False,
            },
        )
        if node.tool_type == "DbFileOutput" or (
            node.tool_type == "RunCommand" and not node.config.get("normalized", {}).get("output_file")
        ):
            # These sinks have no native output port. Compare their inputs and files.
            context.nodes[node.node_id]["outputs"] = {}
    source_identity = hashlib.sha256(workflow.source_file.encode()).hexdigest()[:12]
    sink_artifacts = {}
    for path in output_directory.glob(f"python-sink-{source_identity}-*"):
        if path.is_file():
            node_id = path.stem.rsplit("-", 1)[-1]
            binary = context.nodes.get(node_id, {}).get("tool_type") == "BlobOutput"
            sink_artifacts[node_id] = file_hash(path) if binary else sink_digest(path)
    for node in workflow.nodes:
        if node.tool_type == "BlobOutput" and context.nodes[node.node_id]["status"] == "success":
            _, _, method, _ = blob_output_options(node.config.get("normalized", node.config))
            if method != "none":
                sink_artifacts[node.node_id] = file_artifacts(output_directory / f"blob-{node.node_id}")
    for node_id, owner in runtime.get("output_node_owners", {}).items():
        if owner in sink_artifacts:
            sink_artifacts[node_id] = sink_artifacts[owner]
    if render_folders:
        workbooks = workbook_artifacts(report_directory)
        destinations = {
            name: label for item in context.diagnostics if item.get("kind") == "render_destinations"
            for name, label in item["paths"].items()
        }
        render_digests = {
            isolated_workbook_name(destinations[name]) if destinations.get(name) is not None else name: digest
            for name, digest in workbooks.items()
        }
        render_output_names = {
            isolated_workbook_name(destinations[name]) if destinations.get(name) is not None else name: name
            for name in workbooks
        }
    return {
        "source_sha256": evidence_source_sha256,
        "producer": "python",
        "answers": answers,
        "runtime_sha256": runtime_hash(),
        "status": "blocked" if blocked else "failed" if failure else "success",
        "failure": failure,
        "nodes": context.nodes,
        "macro_invocations": context.macro_invocations,
        "warnings": context.warnings,
        "errors": context.errors,
        "sink_artifacts": sink_artifacts,
        **({"event_artifacts": file_artifacts(events_dir)} if event_commands else {}),
        **({"command_artifacts": file_artifacts(runtime["command_working_dir"])}
           if runtime.get("command_bindings") else {}),
        **({"workbooks": workbooks, "render_digests": render_digests,
            "render_output_names": render_output_names} if render_folders else {}),
        **({"workflow_logs": [item["record"] for item in context.diagnostics if item.get("kind") == "workflow_log"]}
           if log_event_ids else {}),
        "environment": {
            "python": sys.version,
            "pandas": pd.__version__,
            "platform": platform.platform(),
            "locale": locale.setlocale(locale.LC_ALL),
            "timezone": list(time.tzname),
        },
    }


def instrumented_path(directory: Path, manifest: dict) -> Path:
    return directory / manifest.get("instrumented_file", "instrumented.yxmd")


def _blob_path_values(workflow, node_id, field, *, as_of):
    incoming = [edge for edge in workflow.edges
                if edge.target_node_id == node_id and edge.target_anchor == "Input"]
    if len(incoming) != 1:
        return None
    edge = incoming[0]
    predecessors = _target_ancestor_node_ids(workflow, {edge.source_node_id})
    # Only evaluate literal data and its local expressions during preparation.
    if any(node.node_id in predecessors and node.tool_type not in {"TextInput", "Formula", "Select", "Filter"}
           for node in workflow.nodes):
        return None
    try:
        run = run_workflow_graph(
            workflow, WorkflowContext(runtime_config={"_workflow_audit": True, "as_of": as_of}),
            target_node_ids={edge.source_node_id},
        )
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, NotImplementedError):
        return None
    result = run.node_results.get(edge.source_node_id)
    frame = result.outputs.get(edge.source_anchor) if result is not None else None
    if frame is None or field not in frame:
        return None
    return list(dict.fromkeys(str(value) for value in frame[field] if not pd.isna(value)))


def _stage_blob_snapshot(path, folder, node_id, input_hashes, origins):
    snapshot = folder / hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16] / path.name
    if str(snapshot) not in input_hashes:
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        digest = file_hash(path)
        copyfile(path, snapshot)
        if file_hash(snapshot) != digest:
            raise OSError(f"Blob Input changed while being copied: {path}")
        input_hashes[str(snapshot)] = digest
        origins[str(snapshot)] = {
            "source": str(path),
            "consumers": [{"tool": "Blob Input Snapshot", "node_id": node_id}],
        }
    return snapshot


def fixed_file_writers(workflow, base, variables, *, skipped=()):
    writers = {}
    for node in workflow.nodes:
        if node.node_id in skipped:
            continue
        cfg = node.config.get("normalized", node.config)
        if node.tool_type == "DbFileOutput" and not cfg.get("multi_file") and not cfg.get("disabled"):
            reference = cfg.get("file")
        elif node.tool_type == "BlobOutput":
            _, reference, method, _ = blob_output_options(cfg)
            if method != "none":
                continue
        else:
            continue
        if reference and (key := logical_file_key(resolve_variable_tokens(reference, variables), base)):
            writers.setdefault(key, set()).add(node.node_id)
    return writers


def file_handoff_order(workflow):
    # Python can infer same-file order. Native isolation needs an order that
    # follows from the saved data/control graph even after file redirection.
    parents, children = {}, {}
    for before, after in scheduling_dependencies(workflow.nodes, workflow.edges, infer_file_dependencies=False):
        parents.setdefault(after, set()).add(before)
        children.setdefault(before, set()).add(after)

    def reachable(node_id, graph):
        pending, visited = list(graph.get(node_id, ())), set()
        while pending:
            node = pending.pop()
            if node not in visited:
                visited.add(node)
                pending.extend(graph.get(node, ()))
        return visited

    def preceding_writers(node_id, writers):
        before = reachable(node_id, parents)
        after = reachable(node_id, children)
        for key, candidates in writers.items():
            eligible = candidates & before
            if eligible and candidates <= before | after:
                yield key, eligible

    return preceding_writers


def prepare(
    workflow_path: Path, destination: Path, *, answers: dict | None = None,
    event_commands: tuple[str, ...] = (),
    capture_reference: bool = True, allow_missing_inputs: bool = False, isolate_multi_file: bool = False,
    isolate_email: bool = False,
    instrumented_filename: str | None = None, log_event_ids=(),
    dynamic_inputs: dict | None = None, isolate_xlsx_render: bool = False, as_of=None, best_effort=False,
    tool_commands=(), command_base: Path | None = None,
    include_probes: bool = True, probe_targets: tuple[str, ...] = (), blob_source_dir: Path | None = None,
) -> dict:
    workflow_path = workflow_path.resolve()
    workflow = XmlWorkflowParser().parse(workflow_path)
    is_app = workflow_path.suffix.lower() == ".yxwz"
    extension = ".yxwz" if is_app else ".yxmd"
    instrumented_name = Path(instrumented_filename or ("instrumented" + extension))
    if instrumented_name.parent != Path(".") or instrumented_name.suffix.lower() != extension:
        raise ValueError(f"Instrumented filename must be a local {extension} filename")
    if answers is not None and not is_app:
        raise ValueError("Explicit Designer answers require an analytic app (.yxwz)")
    from alteryx2python.runtime.app_config import INTERFACE
    from alteryx2python.workflow_events import bind_logging_events, workflow_events

    events = bind_logging_events(workflow_events(workflow.source_xml), log_event_ids)
    logging_ids = [event["id"] for event in events if event.get("kind") == "logging"]
    excluded_events = [str(event["id"]) for event in events if isolate_email and event.get("kind") == "email"]
    events = [event for event in events if event.get("kind") != "logging" and str(event["id"]) not in excluded_events]
    if events and not event_commands:
        raise ValueError("Automatic capture needs an isolated workflow event test case")
    programs = {}
    if events:
        allowed = {Path(command).resolve(strict=True) for command in event_commands}
        for event in events:
            if event.get("kind") == "email":
                raise ValueError("Email events need a test delivery adapter")
            program = (workflow_path.parent / event["program"]).resolve()
            if program not in allowed or not program.is_file():
                raise ValueError(f"Event executable is not allowed: {program}")
            programs[int(event["id"])] = program
    guard_workflow = workflow if not is_app else None
    if is_app and best_effort and answers is not None:
        from alteryx2python.runtime.app_config import prepare_workflow

        try:
            guard_workflow = prepare_workflow(workflow, answers)
        except (ValueError, KeyError, NotImplementedError):
            # Retain the probes if App actions cannot be resolved up front.
            pass
    if is_app:
        workflow.nodes = [node for node in workflow.nodes if node.tool_type not in INTERFACE]
    # Canvas annotation tools (catalog gui_only entries) carry no data flow;
    # they document the canvas and must not block data parity capture.
    from alteryx2python.parser.tool_catalog import CATALOG as _CATALOG

    _gui_only = {entry.tool_type for entry in _CATALOG if entry.gui_only}
    _local_tools = _dynamic_local_tools() | ISOLATED_BLOB_TOOLS
    # Staging a Designer copy leaves Python Tools in place for the native run.
    # Automatic reference capture would execute their code during preparation.
    if not capture_reference:
        _local_tools.add("JupyterCode")
    excluded_email = {node.node_id for node in workflow.nodes if isolate_email and node.tool_type == "Email"}
    if excluded_email:
        _local_tools.add("Email")
    by_id = {node.node_id: node for node in workflow.nodes}
    static_skips, inactive_detours, detour_skips = set(), set(), set()
    if guard_workflow is not None:
        guard_nodes = {node.node_id: node for node in guard_workflow.nodes}
        static_skips = {
            node_id for node_id, node in guard_nodes.items() if None in container_guards(node, guard_nodes, ())
        }
        inactive_detours, detour_skips = detour_exclusions(guard_workflow.nodes, guard_workflow.edges)
    skip_reasons = {node_id: "container_disabled" for node_id in static_skips}
    skip_reasons.update({node_id: "detour_inactive" for node_id in detour_skips})
    static_skips = set(skip_reasons)
    dynamic_inputs = dynamic_inputs or {}
    renders = {
        node.node_id: xlsx_render_options(node.config["normalized"])
        for node in workflow.nodes if isolate_xlsx_render and node.tool_type == "PortfolioComposerRender"
        and node.node_id not in static_skips
    }
    if len(renders) > 1:
        raise ValueError("Automatic XLSX capture supports one Render tool per case")
    projected_nodes = report_projection_nodes(workflow, static_skips) if renders else set()
    command_paths = {}
    command_bindings = {}
    allowed_tools = None if tool_commands is None else {Path(path).resolve(strict=True) for path in tool_commands}
    prepared_nodes = {node.node_id: node for node in (guard_workflow or workflow).nodes}
    for node_id, node in prepared_nodes.items():
        if node_id in static_skips:
            continue
        cfg = node.config.get("normalized", node.config)
        if node.tool_type == "RunCommand":
            if is_app:
                raise ValueError(f"Run Command {node_id} requires a workflow with a fixed executable for Designer capture")
            cfg = resolve_variable_tokens(cfg, workflow_variables(workflow))
            saved_program = cfg.get("program_name", "")
            delay = command_delay_seconds(saved_program, cfg.get("arguments", ""))
            if delay is not None and not cfg.get("output_file"):
                system_root = os.environ.get("SystemRoot")
                program = Path(system_root) / "System32" / "cmd.exe" if system_root else None
                if program is None or not program.is_file():
                    raise ValueError(f"Run Command {node_id} needs Windows cmd.exe for Designer capture")
                binding = {"program_name": "cmd", "arguments": cfg["arguments"]}
            else:
                from shutil import which

                local_program = (command_base or workflow_path.parent) / saved_program
                program = (local_program if local_program.is_file()
                           else Path(which(saved_program) or local_program)).resolve()
                if not program.is_file():
                    raise ValueError(f"Run Command {node_id} executable was not found: {program}")
                if allowed_tools is not None and program not in allowed_tools:
                    raise ValueError(f"Run Command {node_id} executable is outside the configured list: {program}")
                binding = {"program_name": str(program), "arguments": cfg.get("arguments", "")}
                delay = None
            for key in ("input_file", "output_file"):
                raw, marker, selector = cfg.get(key, "").partition("|||")
                path = PureWindowsPath(raw)
                if not raw:
                    continue
                if delay is not None and key == "input_file":
                    if not path.name or path.name in {".", ".."}:
                        raise ValueError(f"Run Command {node_id} Write Source requires a filename")
                    path = PureWindowsPath(f"node-{node_id}", path.name)
                elif path.anchor or ".." in path.parts or "%" in raw:
                    raise ValueError(f"Run Command {node_id} requires case-relative {key} for Designer capture")
                binding[key] = path.as_posix() + marker + selector
            command_paths[node_id] = program
            command_bindings[node_id] = binding
    unsupported = sorted(
        {
            node.tool_type
            for node in workflow.nodes
            if node.node_id not in static_skips
            and node.node_id not in dynamic_inputs and node.node_id not in renders
            and node.node_id not in command_paths
            and node.tool_type not in _local_tools
            and node.tool_type not in _gui_only
            and not node.tool_type.startswith("Macro_")
        }
    )
    skipped_probes = {node.node_id: {"tool_type": node.tool_type, "reason": "No local probe adapter"}
                      for node in workflow.nodes if best_effort and node.tool_type in unsupported}
    if unsupported and not best_effort:
        raise ValueError(
            "Automatic node capture has no local adapter for: " + ", ".join(unsupported)
        )
    for node in workflow.nodes:
        if node.tool_type == "DbFileInput" and node.node_id not in static_skips:
            path_value = str(node.config.get("normalized", {}).get("file", ""))
            raw_path = path_value.split("|||", 1)[0]
            path = Path(raw_path)
            if not path.is_absolute():
                path = workflow_path.parent / path
            config = node.config.get("normalized", {})
            recursive = str(config.get("file_attributes", {}).get("SearchSubDirs", "False")).lower() in {"true", "1"}
            files = wildcard_files(path, recursive)
            if (
                "://" in raw_path
                or path.suffix.lower() not in STAGEABLE_INPUT_SUFFIXES
                or any(not file.is_file() and (file.exists() or not allow_missing_inputs) for file in files)
            ):
                raise ValueError(
                    "Automatic capture supports existing local file inputs only"
                )
    # A new directory prevents accidentally reusing old native outputs.
    destination.mkdir(parents=True, exist_ok=False)
    destination = destination.resolve()
    tree = ET.parse(workflow_path)
    root = tree.getroot()
    if as_of:
        bind_formula_clock(root, as_of)
    if programs or logging_ids or excluded_events:
        native_events = destination / "native-events"
        if programs:
            native_events.mkdir()
        saved_events = root.find("./Properties/Events")
        for index, event in enumerate(saved_events.findall("Event")):
            if str(index) in logging_ids or str(index) in excluded_events:
                saved_events.remove(event)
                continue
            if index not in programs:
                continue
            for names, value in (
                (("cmd_Program", "Command", "ProgramName"), programs[index]),
                (("cmd_WorkingDir", "WorkingDir", "WorkingDirectory"), native_events),
            ):
                for name in names:
                    event.attrib.pop(name, None)
                    for element in event.findall(name):
                        event.remove(element)
                ET.SubElement(event, names[0]).text = str(value)
    nodes = root.find("Nodes")
    if nodes is None:
        raise ValueError("Workflow has no Nodes element")
    connections = root.find("Connections")
    if connections is None:
        connections = ET.SubElement(root, "Connections")
    next_id = max((int(node.attrib["ToolID"]) for node in root.iter("Node")), default=0) + 1
    placement = {
        child.attrib["ToolID"]: (parent, child)
        for parent in root.iter()
        if parent.tag in {"Nodes", "ChildNodes"}
        for child in parent.findall("Node")
    }
    selected_targets = set(probe_targets)
    if any(not node or not sep or not anchor for node, sep, anchor in
           (target.partition(":") for target in selected_targets)):
        raise ValueError("Probe targets must use ID:ANCHOR format")
    captured_targets = set()
    emit_probes = include_probes or bool(selected_targets)
    probes = []
    input_hashes = {}
    blob_origins = {}
    blob_outputs = {}
    blob_input_adapters = {}
    from alteryx2python.runtime.executor import cancels_on_error
    from alteryx2python.tools.dbfileoutput import output_policy, _format_option
    from .local_adapters import add_output_count

    sink_files = {}
    sink_specs = {}
    multi_file_folders = {}
    sink_seeds = {}
    excel_sinks = {}
    sink_owners = {}
    input_patterns = {}
    render_folders = {}
    from alteryx2python.generator.macro_sources import collect_macro_sources, resolve_macro_path
    from alteryx2python.parser.file_references import resolve_file_references

    blob_source_dir = blob_source_dir or workflow_path.parent
    blob_variables = {}
    if any(node.tool_type in ISOLATED_BLOB_TOOLS for node in workflow.nodes):
        blob_variables = workflow_variables(guard_workflow or workflow)
        blob_variables["Engine.WorkflowDirectory"] = str(blob_source_dir)
        blob_variables.update({f"Question.{name}": value for name, value in (answers or {}).items()})
    # Plan physical sinks and workbook seeds before instrumenting any readers.
    ignored = static_skips | skipped_probes.keys()
    for node in workflow.nodes:
        if node.node_id in ignored:
            continue
        _, original_node = placement[node.node_id]
        if node.tool_type == "BlobOutput":
            _, raw, method, _ = blob_output_options(prepared_nodes[node.node_id].config["normalized"])
            if method == "none":
                raw = resolve_variable_tokens(raw, blob_variables)
                sink_files[node.node_id] = f"native-sink-{node.node_id}{PureWindowsPath(raw).suffix}"
        if node.tool_type == "DbFileOutput":
            cfg = node.config["normalized"]
            policy = sink_specs[node.node_id] = output_policy(cfg)
            if policy["disabled"]:
                # Keep a local fixed CSV in the native copy so an ignored Disable
                # flag is visible. Never leave a dynamic business destination live.
                if not policy["multi_file"] and str(cfg.get("file", "")).lower().endswith(".csv"):
                    policy["disabled_probe"] = f"disabled-{node.node_id}.csv"
                continue
            file_node = original_node.find("Properties/Configuration/File")
            if file_node is None or not file_node.text:
                raise ValueError(f"Output Data {node.node_id} is missing a file path")
            policy["allow_zero_bytes"] = (file_node.get("FileFormat") == "0"
                                          and _format_option(cfg, "HeaderRow", "True").lower() in {"false", "0"})
            if isolate_multi_file and policy["omit_when_empty"]:
                policy["count_file"] = f"output-count-{node.node_id}.csv"
            if cfg.get("multi_file"):
                issue = dynamic_output_issue(cfg)
                if issue:
                    raise ValueError(f"Output Data {node.node_id}: {issue}")
                if not isolate_multi_file:
                    raise ValueError(f"Output Data {node.node_id}: dynamic XLSX capture requires demo designer "
                                     "in default target mode (omit --legacy and --probes).")
                multi_file_folders[node.node_id] = f"xlsx-{node.node_id}"
                continue
            raw, marker, sheet = file_node.text.partition("|||")
            filename = f"native-sink-{node.node_id}{PureWindowsPath(raw).suffix}"
            if PureWindowsPath(raw).suffix.lower() in EXCEL_SUFFIXES:
                from alteryx2python.tools.dbfileoutput import excel_output_mode, excel_output_selection

                resolved = resolve_variable_tokens(raw, blob_variables) if blob_variables else raw
                original_path = resolve_blob_path(resolved, workflow_path.parent)
                logical_path = logical_file_key(resolved, blob_source_dir)
                cfg = node.config.get("normalized", node.config)
                mode = excel_output_mode(cfg)
                tab = excel_output_selection(sheet)[0].casefold()
                if logical_path in excel_sinks:
                    owner, filename, first_mode, tabs = excel_sinks[logical_path]
                    if "replace_file" in (mode, first_mode) or tab in tabs:
                        raise ValueError(f"Shared Excel output needs distinct sheets and sheet-level modes: {original_path.name}")
                    tabs.add(tab)
                    sink_owners[node.node_id] = owner
                else:
                    excel_sinks[logical_path] = node.node_id, filename, mode, {tab}
                    if mode != "replace_file" and original_path.is_file():
                        seed = destination / "sink-seeds" / filename
                        seed.parent.mkdir(exist_ok=True)
                        copyfile(original_path, seed)
                        sink_seeds[node.node_id] = seed.relative_to(destination).as_posix()
                        input_hashes[str(seed)] = file_hash(seed)
                        copyfile(seed, destination / filename)
            sink_files[node.node_id] = filename
    if blob_variables:
        writers = fixed_file_writers(guard_workflow or workflow, blob_source_dir, blob_variables, skipped=ignored)
        preceding_writers = file_handoff_order(guard_workflow or workflow)

    for node in workflow.nodes:
        from alteryx2python.runtime.executor import _metadata_for_node

        siblings, original_node = placement[node.node_id]
        macro = node.config.get("normalized", {}).get("macro_path")
        if macro:
            resolved = resolve_macro_path(macro, workflow_path.parent)
            if resolved is None and node.node_id not in static_skips:
                raise ValueError(
                    f"Macro dependency is unavailable for native capture for {node.tool_type} "
                    f"(Tool ID {node.node_id}): {workflow_path.parent / macro}"
                )
            if resolved is not None:
                settings = original_node.find("EngineSettings")
                if settings is None:
                    settings = original_node.find("Properties/EngineSettings")
                if settings is None:
                    raise ValueError("Macro node has no native EngineSettings")
                settings.set("Macro", str(resolved))
        if node.tool_type in _gui_only or node.node_id in static_skips or node.node_id in skipped_probes:
            continue
        metadata = _metadata_for_node(node, WorkflowContext())
        if node.tool_type == "Directory":
            resolve_file_references(original_node, workflow_path)
        if node.tool_type == "DbFileInput":
            file_node = original_node.find("Properties/Configuration/File")
            raw, marker, sheet = file_node.text.partition("|||")
            path = Path(raw)
            if not path.is_absolute():
                path = workflow_path.parent / path
            is_pattern = any(char in path.name for char in "*?")
            path = path.parent.resolve() / path.name if is_pattern else path.resolve()
            recursive = file_node.get("SearchSubDirs", "False").lower() in {"true", "1"}
            files = wildcard_files(path, recursive)
            if is_pattern:
                input_patterns[node.node_id] = {"path": str(path), "recursive": recursive, "files": list(map(str, files))}
            for file in files:
                input_hashes[str(file)] = file_hash(file) if file.is_file() else None
            file_node.text = str(path) + marker + sheet
        if node.tool_type == "BlobInput":
            config = original_node.find("Properties/Configuration")
            cfg = prepared_nodes[node.node_id].config["normalized"]
            filename, field, method, stop_on_error, *_ = blob_input_options(cfg)
            connected = any(edge.target_node_id == node.node_id and edge.target_anchor == "Input"
                            for edge in workflow.edges)
            filename = resolve_variable_tokens(filename, blob_variables)
            completed_paths = {}
            for logical_path, eligible in preceding_writers(node.node_id, writers):
                targets = {sink_files[writer] for writer in eligible if writer in sink_files}
                if len(targets) == 1 and eligible <= sink_files.keys():
                    completed_paths[logical_path] = destination / next(iter(targets))
            folder = destination / "blob-inputs" / node.node_id
            if method == "none" or not connected:
                if not filename:
                    raise ValueError(f"Blob Input {node.node_id} requires a filename or an input path field")
                binary = completed_paths.get(logical_file_key(filename, blob_source_dir))
                if binary is None:
                    binary = resolve_blob_path(filename, workflow_path.parent)
                    if binary.is_file():
                        binary = _stage_blob_snapshot(binary, folder, node.node_id, input_hashes, blob_origins)
                    else:
                        input_hashes[str(binary)] = None
                        if stop_on_error and not allow_missing_inputs:
                            raise FileNotFoundError(binary)
                bind_blob_path(config, binary)
            else:
                if filename:
                    base = resolve_blob_path(filename, blob_source_dir)
                    if base.is_file():
                        _stage_blob_snapshot(base, folder, node.node_id, input_hashes, blob_origins)
                snapshots = {}
                for value in _blob_path_values(guard_workflow or workflow, node.node_id, field, as_of=as_of) or ():
                    try:
                        original = blob_modified_path(filename, value, method or "path")
                    except ValueError:
                        continue  # The instrumented workflow will handle the invalid row.
                    if original:
                        binary = resolve_blob_path(original, blob_source_dir)
                        if binary.is_file():
                            snapshots[value] = _stage_blob_snapshot(binary, folder, node.node_id, input_hashes, blob_origins)
                path_field = f"__capture_blob_path_{node.node_id}"
                expression = blob_path_formula(filename, field, method, folder=blob_source_dir,
                                               snapshots=snapshots, completed_paths=completed_paths)
                insert_input_formula(root, node.node_id, next_id, path_field, expression)
                bind_blob_path(config, folder / "input.bin", path_field)
                next_id += 1
                drop_path_field(root, siblings, node.node_id, next_id, path_field)
                blob_input_adapters[node.node_id] = str(next_id)
                next_id += 1
        if node.tool_type == "BlobOutput":
            _, filename, method, field = blob_output_options(prepared_nodes[node.node_id].config["normalized"])
            filename = resolve_variable_tokens(filename, blob_variables)
            path_field = f"__capture_blob_path_{node.node_id}"
            if method == "none":
                location = sink_files[node.node_id]
                target = destination / location
                expression = formula_text(target.as_posix())
            else:
                location = f"native-blob-paths-{node.node_id}.yxdb"
                folder = destination / f"blob-output-{node.node_id}"
                folder.mkdir()
                blob_outputs[node.node_id] = folder.name
                target = folder / "output.bin"
                expression = blob_path_formula(filename, field, method, folder=folder, output=True)
            sink_files[node.node_id] = location
            insert_input_formula(root, node.node_id, next_id, path_field, expression)
            bind_blob_path(original_node.find("Properties/Configuration"), target, path_field)
            next_id += 1
            if method != "none":
                add_blob_output_receipt(root, siblings, next_id - 1, next_id, path_field, destination / location)
                next_id += 2
        if node.node_id in command_paths:
            config = original_node.find("Properties/Configuration")
            config.find("ProgramName").text = str(command_paths[node.node_id])
            work = destination / "commands"
            work.mkdir(exist_ok=True)
            working = config.find("WorkingDir")
            if working is None:
                working = ET.SubElement(config, "WorkingDir")
            working.text = str(work)
            binding = command_bindings[node.node_id]
            argument = config.find("Arguments")
            if argument is None:
                argument = ET.SubElement(config, "Arguments")
            argument.text = binding["arguments"]
            for key, xpath in (("input_file", "OutputConfiguration/Configuration/File"),
                               ("output_file", "InputConfiguration/Configuration/File")):
                if value := binding.get(key):
                    filename, marker, selector = value.partition("|||")
                    target = work / filename
                    target.parent.mkdir(parents=True, exist_ok=True)
                    config.find(xpath).text = str(target) + marker + selector
        if node.tool_type == "DbFileOutput":
            policy = sink_specs[node.node_id]
            if probe := policy.get("disabled_probe"):
                original_node.find("Properties/Configuration/File").text = str(destination / probe)
                continue
            if policy["disabled"]:
                siblings.remove(original_node)
                for edge in connections.findall("Connection"):
                    if edge.find("Destination").get("ToolID") == node.node_id:
                        connections.remove(edge)
                continue
            if count_file := policy.get("count_file"):
                next_id = add_output_count(connections, siblings, node.node_id, next_id, destination / count_file)
            file_node = original_node.find("Properties/Configuration/File")
            _, marker, sheet = file_node.text.partition("|||")
            if node.node_id in multi_file_folders:
                folder = destination / multi_file_folders[node.node_id]
                folder.mkdir()
                next_id = isolate_excel_output(
                    root, siblings, node.node_id, next_id, original_node.find("Properties/Configuration"), folder,
                )
            else:
                file_node.text = str(destination / sink_files[node.node_id]) + marker + sheet
        if node.node_id in renders:
            filename, _, group, _ = renders[node.node_id]
            folder = destination / f"render-{node.node_id}"
            folder.mkdir()
            render_folders[node.node_id] = folder.name
            config = original_node.find("Properties/Configuration")
            output = config.find("OutputFile")
            if output is None:
                output = ET.SubElement(config, "OutputFile")
            output.text = str(folder / filename)
            temp_type = config.find("TempFileType")
            if temp_type is not None:
                temp_type.text = None
            if group:
                path_field = f"__a2p_render_path_{node.node_id}"
                prefix = formula_text(folder.as_posix() + "/report-")
                expression = f'{prefix} + MD5_UTF8({field_reference(group)}) + ".xlsx"'
                insert_input_formula(root, node.node_id, next_id, path_field, expression)
                next_id += 1
                config.find("GroupField").text = path_field
                config.find("FilenameModifier").text = "ReplacePath"
        # Include disconnected anchors as well as those present in graph edges.
        anchors = set(metadata.output_anchors) | {
            anchor.name for anchor in node.output_anchors
        }
        if not emit_probes or node.tool_type in {"DbFileOutput", "BlobOutput"} or node.node_id in renders or (
            node.tool_type == "RunCommand" and not node.config.get("normalized", {}).get("output_file")
        ):
            anchors = set()
        for anchor_number, anchor in enumerate(sorted(anchors), 1):
            if (node.node_id, anchor) in inactive_detours:
                continue
            target = f"{node.node_id}:{anchor}"
            if selected_targets and target not in selected_targets:
                continue
            captured_targets.add(target)
            filename = f"{anchor_stem(node.node_id, anchor_number)}.yxdb"
            output_path = destination / filename
            probe_node = ET.SubElement(siblings, "Node", ToolID=str(next_id))
            gui = ET.SubElement(
                probe_node,
                "GuiSettings",
                Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput",
            )
            ET.SubElement(gui, "Position", x=str(150 + len(probes) * 60), y="600")
            properties = ET.SubElement(probe_node, "Properties")
            config = ET.SubElement(properties, "Configuration")
            ET.SubElement(config, "File", FileFormat="19", MaxRecords="").text = str(
                output_path
            )
            ET.SubElement(config, "Passwords")
            ET.SubElement(config, "FormatSpecificOptions")
            ET.SubElement(config, "MultiFile", value="False")
            ET.SubElement(
                probe_node,
                "EngineSettings",
                EngineDll="AlteryxBasePluginsEngine.dll",
                EngineDllEntryPoint="AlteryxDbFileOutput",
            )
            connection = ET.SubElement(connections, "Connection")
            origin_id = blob_input_adapters.get(node.node_id, node.node_id) if anchor == "Output" else node.node_id
            ET.SubElement(connection, "Origin", ToolID=origin_id, Connection=anchor)
            ET.SubElement(
                connection, "Destination", ToolID=str(next_id), Connection="Input"
            )
            probes.append(
                {
                    "node_id": node.node_id,
                    "anchor": anchor,
                    "anchor_number": anchor_number,
                    "file": filename,
                    "probe_id": str(next_id),
                }
            )
            next_id += 1
    if unmatched_targets := selected_targets - captured_targets:
        raise ValueError(f"No capturable output anchor for: {', '.join(sorted(unmatched_targets))}")
    properties = root.find("Properties")
    if properties is None:
        properties = ET.SubElement(root, "Properties")
    runtime = properties.find("RuntimeProperties")
    if runtime is None:
        runtime = ET.SubElement(properties, "RuntimeProperties")
    module_type = runtime.find("ModuleType")
    if not is_app and module_type is not None and module_type.text == "Standard":
        runtime.remove(module_type)
    e2 = runtime.find("EnableEngine2")
    if e2 is None:
        e2 = ET.SubElement(runtime, "EnableEngine2")
    amp = properties.find("RunWithE2")
    if amp is None:
        amp = ET.SubElement(properties, "RunWithE2")
    use_amp = any(
        flag.get("value", flag.text or "").lower() in {"true", "1"} for flag in (amp, e2)
    ) or any(node.tool_type == "ControlContainer" and node.node_id not in static_skips for node in workflow.nodes)
    for flag in (amp, e2):
        flag.set("value", str(use_amp))
    instrumented = destination / instrumented_name
    if best_effort and sink_files:
        attachment_paths = {
            str(node.config["normalized"]["file"]).partition("|||")[0]: str(destination / sink_files[node.node_id])
            for node in workflow.nodes if node.tool_type == "DbFileOutput" and node.node_id in sink_files
        }
        for node in workflow.nodes:
            if node.tool_type != "Email":
                continue
            for value in placement[node.node_id][1].findall("./Properties/Configuration/Attachments/Attachment/Value"):
                if value.text in attachment_paths:
                    value.text = attachment_paths[value.text]
    # Email is a terminal side effect. Remove it from the isolated native
    # copy, including incoming wires, so no real SMTP server is contacted.
    if excluded_email:
        for node_id in excluded_email:
            parent, element = placement[node_id]
            parent.remove(element)
        for connection in connections.findall("Connection"):
            origin = connection.find("Origin")
            target = connection.find("Destination")
            if origin is not None and origin.get("ToolID") in excluded_email:
                raise ValueError(f"Cannot isolate non-terminal Email tool {origin.get('ToolID')}")
            if target is not None and target.get("ToolID") in excluded_email:
                connections.remove(connection)
    tree.write(instrumented, encoding="utf-8", xml_declaration=True)
    manifest = {
        "source": str(workflow_path),
        "source_sha256": file_hash(workflow_path),
        "instrumented_sha256": file_hash(instrumented),
        **({"excluded_email": {"tools": sorted(excluded_email), "events": excluded_events}}
           if excluded_email or excluded_events else {}),
        "instrumented_file": instrumented.name,
        "answers": answers,
        **({"as_of": as_of} if as_of else {}),
        "event_commands_sha256": {str(path): file_hash(path) for path in programs.values()},
        **({"tool_commands": {key: str(path) for key, path in command_paths.items()},
            "command_bindings": command_bindings,
            "tool_commands_sha256": {str(path): file_hash(path) for path in command_paths.values()}} if command_paths else {}),
        **({"log_event_ids": logging_ids} if logging_ids else {}),
        "inputs_sha256": input_hashes,
        **({"input_origins": blob_origins} if blob_origins else {}),
        **({"input_patterns": input_patterns} if input_patterns else {}),
        "sink_files": sink_files,
        "sink_specs": sink_specs,
        "cancel_on_error": cancels_on_error(workflow.source_xml),
        **({"multi_file_folders": multi_file_folders} if multi_file_folders else {}),
        **({"blob_output_folders": blob_outputs} if blob_outputs else {}),
        **({"sink_owners": sink_owners} if sink_owners else {}),
        **({"sink_seeds": sink_seeds} if sink_seeds else {}),
        **({"dynamic_inputs": dynamic_inputs} if dynamic_inputs else {}),
        **({"render_folders": render_folders, "report_projection_nodes": sorted(projected_nodes)} if render_folders else {}),
        "engine_mode": "amp" if use_amp else "original",
        "probe_mode": "targeted" if selected_targets else "full" if emit_probes else "outputs_only",
        "macro_dependencies_sha256": {},
        "probes": probes,
        "skipped_probes": skipped_probes,
        "nodes": [
            {
                "node_id": node.node_id,
                "tool_type": node.tool_type,
                **({"skip_reason": skip_reasons[node.node_id]} if node.node_id in static_skips else {}),
                **({"may_skip": True} if node.config.get("container_id") else {}),
                **({"no_data_output": True} if node.tool_type in _gui_only or node.tool_type in {"BrowseV2", "DbFileOutput", "BlobOutput"} or node.node_id in renders or
                   (node.tool_type == "RunCommand" and not node.config.get("normalized", {}).get("output_file")) else {}),
            }
            for node in workflow.nodes
        ],
        "edges": [
            {
                "source": edge.source_node_id,
                "output": edge.source_anchor,
                "target": edge.target_node_id,
                "input": edge.target_anchor,
            }
            for edge in workflow.edges
            if edge.source_node_id in by_id and edge.target_node_id in by_id
            and edge.source_node_id not in detour_skips
            and (edge.source_node_id, edge.source_anchor) not in inactive_detours
        ],
    }
    enabled_nodes = [node for node in workflow.nodes if node.node_id not in static_skips]
    sources, missing_macros = collect_macro_sources(replace(workflow, nodes=enabled_nodes))
    if missing_macros:
        raise ValueError(f"Macro dependencies unavailable: {missing_macros}")
    for path, xml in sources.items():
        if workflow_events(xml):
            raise ValueError(f"Automatic capture needs an isolated workflow event test case: {path}")
        nested = XmlWorkflowParser().parse_xml(xml, Path(path))
        external = {node.tool_type for node in nested.nodes} & SIDE_EFFECT_TOOLS
        if not capture_reference:
            external.discard("JupyterCode")
        if external:
            raise ValueError(f"Automatic capture has no isolated macro adapter for: {', '.join(sorted(external))}")
    manifest["macro_dependencies_sha256"] = {
        path: file_hash(Path(path)) for path in sources
    }
    write_json(destination / "manifest.json", manifest)
    if capture_reference:
        write_json(
            destination / "python.json",
            capture_python(
                workflow_path, output_directory=destination / "python-outputs", answers=answers,
                event_commands=tuple(manifest["event_commands_sha256"]),
                log_event_ids=logging_ids,
                render_folders=render_folders,
                as_of=as_of,
                runtime_config={
                    "input_path_aliases": {origin["source"]: snapshot for snapshot, origin in blob_origins.items()},
                    "output_node_owners": sink_owners,
                    "output_node_seeds": {owner: destination / seed for owner, seed in sink_seeds.items()},
                },
            ),
        )
    return manifest


def read_yxdb(path: Path) -> dict:
    from alteryx2python.yxdb_amp import is_amp_yxdb, read_amp_yxdb
    from alteryx2python.yxdb_file import read_yxdb_records

    if is_amp_yxdb(path):
        schema, rows = read_amp_yxdb(path)
        time_columns = [index for index, field in enumerate(schema) if field["type"] == "Time"]
        for index in time_columns:
            for row in rows:
                if row[index] is not None:
                    row[index] = row[index].isoformat()
        schema = [{key: field.get(key) for key in ("name", "type", "size", "scale")} for field in schema]
    else:
        schema, rows = read_yxdb_records(path)
    return {
        "columns": [field["name"] for field in schema],
        "schema": schema,
        "rows": [[encode_value(value) for value in row] for row in rows],
    }


def read_native_probe(path: Path) -> tuple[Path, dict]:
    from alteryx2python.yxdb_amp import UnsupportedAmpFeature
    from .amp_export import native_probe_path

    try:
        return path, read_yxdb(path)
    except UnsupportedAmpFeature as error:
        try:
            converted = native_probe_path(path)
        except ValueError as export_error:
            raise ValueError(f"{error}. {export_error}") from error
        return converted, read_yxdb(converted)


def verify_manifest(directory: Path) -> dict:
    from .path_access import PathAccessError

    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if file_hash(Path(manifest["source"])) != manifest["source_sha256"]:
        raise ValueError("Source workflow changed after preparation")
    if file_hash(instrumented_path(directory, manifest)) != manifest["instrumented_sha256"]:
        raise ValueError("Instrumented workflow changed after preparation")
    for path, digest in manifest.get("macro_dependencies_sha256", {}).items():
        if not Path(path).is_file() or file_hash(Path(path)) != digest:
            raise ValueError(f"Macro dependency changed after preparation: {path}")
    for path, digest in {**manifest.get("event_commands_sha256", {}), **manifest.get("tool_commands_sha256", {})}.items():
        if not Path(path).is_file() or file_hash(Path(path)) != digest:
            raise ValueError(f"Command executable changed after preparation: {path}")
    inputs_content = manifest.get("inputs_content_sha256", {})
    for path, digest in manifest.get("inputs_sha256", {}).items():
        origin = manifest.get("input_origins", {}).get(path, {})
        snapshot = Path(path)
        try:
            if digest is None and not snapshot.exists():
                continue
            actual = file_hash(snapshot)
        except OSError as error:
            raise PathAccessError("Read input snapshot", snapshot, error,
                                  consumers=origin.get("consumers", []), source=origin.get("source")) from error
        if actual != digest:
            ok, _, detail = check_artifact_integrity(snapshot, digest, inputs_content.get(path))
            if not ok:
                raise ValueError(f"Input file changed after preparation: {path} ({detail})")
    for node_id, pattern in manifest.get("input_patterns", {}).items():
        current = wildcard_files(Path(pattern["path"]), pattern["recursive"])
        if list(map(str, current)) != pattern["files"]:
            raise ValueError(f"Input wildcard membership changed after preparation for tool {node_id}: {pattern['path']}")
    return manifest


def execute_native(directory: Path, engine: Path, timeout: float = 120) -> dict:
    manifest = verify_manifest(directory)
    if instrumented_path(directory, manifest).suffix.lower() == ".yxwz":
        raise ValueError("Run the analytic app in Designer with the recorded answers")
    probe_paths = [directory / probe["file"] for probe in manifest["probes"]]
    if (directory / "native-run.json").exists() or any(path.exists() for path in probe_paths):
        raise ValueError("Native artifacts already exist; prepare a new run directory")
    command = [str(engine.resolve()), str(instrumented_path(directory, manifest).resolve())]
    try:
        completed = subprocess.run(
            command, capture_output=True, timeout=timeout, check=False
        )
        raw = completed.stdout + completed.stderr
        result = {
            "status": "success" if completed.returncode in (0, 1) else "failed",
            "returncode": completed.returncode,
        }
    except subprocess.TimeoutExpired as exc:
        raw = (exc.stdout or b"") + (exc.stderr or b"")
        result = {"status": "blocked", "reason": "engine_timeout", "returncode": None}
    except OSError as exc:
        raw = str(exc).encode("utf-8")
        result = {"status": "blocked", "reason": str(exc), "returncode": None}
    (directory / "native-console.bin").write_bytes(raw)
    console = raw.decode("utf-8-sig", errors="replace")
    if re.search(
        r"not licensed|license.*(?:expired|unavailable)|no valid license", console, re.I
    ):
        result.update(status="blocked", reason="engine_license_unavailable")
    (directory / "native-console.txt").write_text(console, encoding="utf-8")
    result.update(
        {
            "command": command,
            "source_sha256": manifest["source_sha256"],
            "instrumented_sha256": manifest["instrumented_sha256"],
            "answers": manifest.get("answers"),
            "engine_sha256": file_hash(engine) if engine.is_file() else None,
            "console_sha256": hashlib.sha256(raw).hexdigest(),
            "output_sha256": {
                path.name: file_hash(path) for path in probe_paths if path.is_file()
            },
            **({"event_artifacts": file_artifacts(directory / "native-events")} if manifest.get("event_commands_sha256") else {}),
            **({"command_artifacts": file_artifacts(directory / "commands")} if manifest.get("command_bindings") else {}),
            **({"sink_artifacts": native_sink_artifacts(directory, manifest)} if manifest.get("sink_files") else {}),
            **({"sink_content_artifacts": native_sink_content_artifacts(directory, manifest)}
               if manifest.get("blob_output_folders") else {}),
            **({"render_artifacts": native_render_artifacts(directory, manifest)} if manifest.get("render_folders") else {}),
        }
    )
    write_json(directory / "native-run.json", result)
    return result


def _without_probe_messages(snapshot: dict, probe_paths: dict[str, Path]) -> tuple[dict, list]:
    if snapshot["columns"] != ["ToolID", "MessageType", "Message"]:
        return snapshot, []
    kept, removed = [], []
    for row in snapshot["rows"]:
        tool_id, severity, message = row
        path = probe_paths.get(tool_id.get("value")) if tool_id["kind"] == "int" else None
        text = message.get("value", "") if message["kind"] == "string" else ""
        emitted_path, separator, _ = text.partition("|")
        if path and severity == {"kind": "string", "value": "FileOutput"} and separator and Path(emitted_path) == path:
            removed.append(row)
        else:
            kept.append(row)
    return {**snapshot, "rows": kept}, removed


def collect_native(directory: Path, *, manual: bool = False, capture_report_fields: bool = False,
                   _verified_manifest: dict | None = None, skip_amp_probes: bool = False) -> dict:
    from .amp_export import _is_amp

    manifest = verify_manifest(directory) if _verified_manifest is None else _verified_manifest
    run_path = directory / "native-run.json"
    review_path = directory / "manual-review.json"
    automatic_path = directory / "designer-evidence.json"
    review = (
        json.loads(review_path.read_text(encoding="utf-8"))
        if review_path.exists()
        else json.loads(automatic_path.read_text(encoding="utf-8")) if automatic_path.exists() else None
    )
    if review is not None:
        if (
            review["source_sha256"] != manifest["source_sha256"]
            or review["instrumented_sha256"] != manifest["instrumented_sha256"]
            or review.get("answers") != manifest.get("answers")
        ):
            raise ValueError("Designer evidence references another workflow")
        for filename, digest in review["output_sha256"].items():
            if file_hash(directory / filename) != digest:
                raise ValueError("Native output changed after Designer evidence was recorded")
        run = review
    elif run_path.exists():
        run = json.loads(run_path.read_text(encoding="utf-8"))
    elif manual:
        run = {"status": "incomplete", "reason": "manual_run_diagnostics_unavailable"}
    else:
        raise ValueError(
            "Missing native run record; use --manual after running in Designer"
        )
    if "command_artifacts" in run and run["command_artifacts"] != file_artifacts(directory / "commands"):
        raise ValueError("Designer Run Command files changed after capture")
    if manifest.get("event_commands_sha256") and "event_artifacts" in run:
        if run["event_artifacts"] != file_artifacts(directory / "native-events"):
            raise ValueError("Native event artifacts changed after the run")
    if manifest.get("sink_files") and "sink_artifacts" in run:
        ok, _, failures = verify_sink_artifacts(
            directory, manifest, run["sink_artifacts"], run.get("sink_content_artifacts")
        )
        if not ok:
            raise ValueError(f"Native sink artifacts changed after the run ({'; '.join(failures)})")
    if manifest.get("render_folders") and "render_artifacts" in run:
        captured_paths = None
        if run.get("app_outcome") == "failed":
            captured_paths = {(directory / folder / name).resolve()
                              for folder, files in run["render_artifacts"].items() for name in files}
        if run["render_artifacts"] != native_render_artifacts(directory, manifest, captured_paths=captured_paths):
            raise ValueError("Native Render artifacts changed after the run")
    console_path = directory / "native-console.txt"
    console = console_path.read_text(encoding="utf-8") if console_path.exists() else ""
    # Raw console messages do not establish complete per-node diagnostics.
    # Leave those unknown until a versioned structured diagnostic adapter exists.
    nodes = {
        node["node_id"]: {
            "tool_type": node["tool_type"],
            "outputs": {},
            "inputs": {},
            "status": "unknown",
            "errors": None,
            "warnings": None,
        }
        for node in manifest["nodes"]
    }
    missing, unreadable = [], []
    skipped_amp_probes = 0
    skipped_amp_nodes: set[str] = set()
    capture_files = {node_id: {"inputs": {}, "outputs": {}} for node_id in nodes}
    input_sources = {}
    report_snapshots = {}
    probe_paths = {
        str(probe["probe_id"]): (directory / probe["file"]).resolve()
        for probe in manifest["probes"] if probe.get("probe_id") is not None
    }
    attested_skips = set(review.get("skipped_nodes", [])) if review else set()
    for probe in manifest["probes"]:
        path = directory / probe["file"]
        if not path.exists():
            if probe["node_id"] not in attested_skips:
                missing.append(probe)
            continue
        try:
            if review is None and run.get("output_sha256") is not None and run["output_sha256"].get(
                path.name
            ) != file_hash(path):
                raise ValueError("Native output changed after engine run")
            if review is not None and path.name not in review["output_sha256"]:
                raise ValueError("Native output was not recorded in Designer evidence")
            if skip_amp_probes and _is_amp(path):
                skipped_amp_probes += 1
                skipped_amp_nodes.add(probe["node_id"])
                continue
            readable_path, snapshot = read_native_probe(path)
            if review is not None and readable_path != path:
                if readable_path.relative_to(directory).as_posix() not in review["output_sha256"]:
                    raise ValueError("Classic export was not attested with its AMP probe")
            node = nodes[probe["node_id"]]
            if node["tool_type"] == "ControlContainer" and probe["anchor"] == "Log":
                snapshot, removed = _without_probe_messages(snapshot, probe_paths)
                if removed:
                    node["excluded_probe_log_rows"] = removed
            if probe["node_id"] in manifest.get("report_projection_nodes", ()):
                if capture_report_fields:
                    report_snapshots[probe["node_id"], "outputs", probe["anchor"]] = snapshot
                snapshot = project_report_snapshot(snapshot)
            node["outputs"][probe["anchor"]] = snapshot
            capture_files[probe["node_id"]]["outputs"][probe["anchor"]] = readable_path.relative_to(directory).as_posix()
        except Exception as exc:
            unreadable.append({**probe, "error": str(exc)})
    # A node's native input is the upstream output on that exact connection.
    for edge in manifest["edges"]:
        output = nodes[edge["source"]]["outputs"].get(edge["output"])
        if output is not None:
            inputs = nodes[edge["target"]]["inputs"]
            anchor = edge["input"]
            suffix = 2
            while anchor in inputs:
                anchor = f"{edge['input']}_{suffix}"
                suffix += 1
            inputs[anchor] = (
                project_report_snapshot(output) if edge["target"] in manifest.get("report_projection_nodes", ())
                else output
            )
            if capture_report_fields:
                raw = report_snapshots.get((edge["source"], "outputs", edge["output"]), output)
                if raw is not inputs[anchor]:
                    report_snapshots[edge["target"], "inputs", anchor] = raw
            capture_files[edge["target"]]["inputs"][anchor] = capture_files[edge["source"]]["outputs"][edge["output"]]
            input_sources.setdefault(edge["target"], {})[anchor] = {
                "node_id": edge["source"], "anchor": edge["output"],
            }
    # Engine console lines attribute failures to nodes ("ToolId 5: ... Error").
    # Only the fact of failure is used (never the message text) so parity
    # matches behaviour, not wording.
    console_failed_nodes = set()
    for line in console.splitlines():
        match = re.match(r"\s*ToolId (\d+):.*\bError\b", line, re.I)
        if match:
            console_failed_nodes.add(match.group(1))
    workflow_failed = run.get("status") == "failed" or (
        review is not None and review.get("status") == "failed"
    )
    outputs_only = manifest.get("probe_mode") == "outputs_only" or (skip_amp_probes and skipped_amp_probes > 0)
    for definition in manifest["nodes"]:
        node_id = definition["node_id"]
        node = nodes[node_id]
        if node_id in console_failed_nodes:
            node["status"] = "failed"
            node["failure_source"] = "engine_error"
            continue
        if definition.get("skip_reason") or node_id in attested_skips:
            node.update(status="skipped", skip_reason=definition.get("skip_reason", "designer_observed"), inputs={})
            continue
        if review is not None:
            node["status"] = review["node_outcomes"].get(node_id, "unknown")
            if skip_amp_probes and node["status"] == "unknown" and run.get("status") == "success" and node_id in skipped_amp_nodes:
                node["status"] = "success"
        elif run["status"] == "success":
            expected = [
                probe for probe in manifest["probes"] if probe["node_id"] == node_id
            ]
            if (skip_amp_probes and node_id in skipped_amp_nodes) or all(
                probe["anchor"] in node["outputs"] for probe in expected
            ):
                node["status"] = "success"
        # A failed workflow never wrote these probes: the node demonstrably
        # produced no output, which is itself the behaviour to compare.
        if (workflow_failed and not (review and review.get("method") == "designer_automation")
                and node["status"] == "unknown" and not node["outputs"]):
            node["status"] = "failed"
            node["failure_source"] = "no_probe_written"
        if not outputs_only and manifest.get("probe_mode") != "targeted" and not node["outputs"] and node["status"] == "success" and not (
            definition.get("no_data_output") or node["tool_type"] == "DbFileOutput" and node["inputs"]
        ):
            node["status"] = "unknown"
    render_workbooks = {
        node_id: workbook_artifacts(directory / folder)
        for node_id, folder in manifest.get("render_folders", {}).items()
    } if "render_artifacts" in run else None
    if manifest.get("sink_files") and "sink_artifacts" in run:
        sink_artifacts = {}
        for node_id in run["sink_artifacts"]:
            path = directory / manifest["sink_files"][node_id]
            binary = nodes.get(node_id, {}).get("tool_type") == "BlobOutput"
            if node_id in manifest.get("blob_output_folders", {}):
                sink_artifacts[node_id] = run["sink_artifacts"][node_id]
            else:
                sink_artifacts[node_id] = file_hash(path) if binary else sink_digest(path)
    else:
        sink_artifacts = None
    return {
        "producer": "alteryx",
        "engine_mode": manifest["engine_mode"],
        "probe_mode": "outputs_only" if outputs_only else manifest.get("probe_mode", "full"),
        **({"skipped_amp_probes": skipped_amp_probes} if skipped_amp_probes else {}),
        "source_sha256": manifest["source_sha256"],
        "answers": manifest.get("answers"),
        **({"event_artifacts": run.get("event_artifacts")} if manifest.get("event_commands_sha256") else {}),
        **({"command_artifacts": run.get("command_artifacts")} if manifest.get("command_bindings") else {}),
        **({"sink_artifacts": sink_artifacts} if manifest.get("sink_files") else {}),
        **({"render_workbooks": render_workbooks, "render_digests": (
            next(iter(render_workbooks.values())) if render_workbooks else None
        )} if manifest.get("render_folders") else {}),
        "status": run["status"],
        "run": run,
        "nodes": nodes,
        "capture_files": capture_files,
        "input_sources": input_sources,
        **({"report_snapshots": report_snapshots} if capture_report_fields else {}),
        "missing": missing,
        "unreadable": unreadable,
        "errors": [
            line for line in console.splitlines() if re.match(r"\s*Error\b", line, re.I)
        ]
        if console
        else None,
        "warnings": [
            line
            for line in console.splitlines()
            if re.match(r"\s*Warning\b", line, re.I)
        ]
        if console
        else None,
        "raw_designer_messages": (
            (directory / "designer-messages.txt").read_text(encoding="utf-8")
            if (directory / "designer-messages.txt").exists()
            else None
        ),
    }


def compare_runs(native: dict, python: dict, *, profile: str = "behavioral", align_checkpoints: bool = False,
                 presentation_policy=None) -> dict:
    if profile == "behavioral":
        from .behavior import compare_behavior_runs

        return compare_behavior_runs(native, python, runtime_hash(), align_checkpoints=align_checkpoints,
                                     presentation_policy=presentation_policy)
    if profile != "strict":
        raise ValueError(f"Unknown comparison profile: {profile}")
    issues = []
    incomplete_evidence = []
    if native.get("source_sha256") != python.get("source_sha256"):
        issues.append("source_hash_mismatch")
    if native.get("producer") != "alteryx" or python.get("producer") != "python":
        issues.append("invalid_producer")
    if python.get("runtime_sha256") != runtime_hash():
        issues.append("python_runtime_changed_or_unrecorded")
    for dimension in ("errors", "warnings"):
        if native.get(dimension) is None or python.get(dimension) is None:
            incomplete_evidence.append(f"global_{dimension}_unverified")
        elif native[dimension] != python[dimension]:
            issues.append(f"{dimension}_mismatch")
    comparisons = []
    for node_id in sorted(set(native["nodes"]) | set(python["nodes"])):
        left = native["nodes"].get(node_id)
        right = python["nodes"].get(node_id)
        if left is None or right is None:
            comparisons.append(
                {"node_id": node_id, "status": "incomplete", "reason": "missing_node"}
            )
            continue
        if left["tool_type"] != right["tool_type"]:
            issues.append(f"node_{node_id}_tool_type_mismatch")
        if right.get("baseline"):
            issues.append(f"node_{node_id}_baseline")
        for dimension in ("status", "errors", "warnings"):
            if left.get(dimension) in (None, "unknown") or right.get(dimension) in (
                None,
                "unknown",
            ):
                incomplete_evidence.append(f"node_{node_id}_{dimension}_unverified")
            elif left[dimension] != right[dimension]:
                issues.append(f"node_{node_id}_{dimension}_mismatch")
        for direction in ("inputs", "outputs"):
            for anchor in sorted(set(left[direction]) | set(right[direction])):
                expected = left[direction].get(anchor)
                actual = right[direction].get(anchor)
                diff = (
                    {"status": "incomplete", "reason": "missing_anchor"}
                    if expected is None or actual is None
                    else compare_snapshots(expected, actual, profile="strict")
                )
                comparisons.append(
                    {
                        "node_id": node_id,
                        "direction": direction,
                        "anchor": anchor,
                        **diff,
                    }
                )
    statuses = {item["status"] for item in comparisons}
    if native["status"] == "blocked":
        status = "blocked"
    elif issues or "mismatch" in statuses:
        status = "mismatch"
    elif (
        native["status"] != "success"
        or python["status"] != "success"
        or native.get("missing")
        or native.get("unreadable")
        or incomplete_evidence
        or "incomplete" in statuses
        or not comparisons
    ):
        status = "incomplete"
    else:
        status = "match"
    return {
        "status": status,
        "universal_equivalence_proven": False,
        "native_status": native["status"],
        "python_status": python["status"],
        "issues": issues,
        "incomplete_evidence": incomplete_evidence,
        "comparisons": comparisons,
        "missing_native_outputs": native.get("missing", []),
        "unreadable_native_outputs": native.get("unreadable", []),
    }
