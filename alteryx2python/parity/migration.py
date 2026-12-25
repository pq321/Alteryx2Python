"""Prepare and resume a local Designer migration using one recorded case."""

from dataclasses import asdict
from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path
import shutil
from stat import S_ISDIR
import subprocess
import sys
from xml.etree import ElementTree as ET

from alteryx2python.expressions.errors import ExpressionError
from alteryx2python.generator.macro_sources import resolve_macro_path
from alteryx2python.generator.python_generator import PythonGenerator
from alteryx2python.generator.readable import read_phase_one
from alteryx2python.input_bindings import STAGEABLE_INPUT_SUFFIXES
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.runtime.app_config import _typed, bind_answers, compile_workflow, configure_workflow, prepare_workflow, question_manifest
from alteryx2python.runtime.context import WorkflowContext
from alteryx2python.runtime.executor import _target_ancestor_node_ids, _topological_order, run_workflow_graph
from alteryx2python.runtime.scheduling import container_guards, detour_exclusions
from alteryx2python.runtime.variables import TOKEN, resolve_variable_tokens, workflow_variables
from alteryx2python.tools.blobinput import blob_input_options
from alteryx2python.tools.dynamicinput import dynamic_source_reference, read_list_options
from alteryx2python.tools.table_files import logical_file_key
from alteryx2python.workflow_audit import audit_workflow
from alteryx2python.workflow_events import bind_logging_events, workflow_events

from .delivery import verify_delivery, write_phase_two_candidate
from .local_adapters import field_reference, formula_text, insert_input_formula
from .manual import attest_native
from .path_access import PathAccessError, record_path_issue
from .runner import (
    OFFICE_CONTENT_SUFFIXES,
    _dynamic_local_tools,
    content_stable_hash,
    file_handoff_order,
    file_hash,
    fixed_file_writers,
    prepare,
    verify_manifest,
    write_json,
)
from .target_delivery import TARGET_WORKFLOW_FILE, save_target_workflow


def prompt_answers(questions, read=None, display=None):
    read = read or input
    display = display or (lambda message: print(message, file=sys.stderr))
    display("Analytic App answers. Enter accepts the shown default.")
    answers = {}
    for question in questions:
        hint = "YYYY-MM-DD" if question.kind == "Date" else question.kind
        label = question.description or question.name
        if question.choices:
            display("  Choices: " + ", ".join(question.choices))
        while True:
            try:
                raw = read(f"{label} ({hint}) [{question.default}]: ")
                value = raw if raw else question.default
                if question.kind == "Date":
                    if not value or date.fromisoformat(str(value)).isoformat() != value:
                        raise ValueError("Use YYYY-MM-DD")
                answers[question.name] = _typed(question, value)
                break
            except ValueError as error:
                display(str(error))
    return answers


def _stage_input(root, source_dir, value, entries, allow_missing, *, consumer, folder="inputs",
                 recursive=False, target_path=None):
    raw, separator, selection = value.partition("|||")
    source = source_dir / raw
    operation = "Resolve input path"
    path = source
    try:
        source = source.parent.resolve() / source.name if any(char in source.name for char in "*?") else source.resolve()
        if (source.suffix.lower() not in STAGEABLE_INPUT_SUFFIXES and consumer["tool"] != "Blob Input") or "://" in raw:
            raise ValueError(f"Expected a local input file for {consumer['tool']} (Tool ID {consumer['node_id']}): {raw}")
        if any(char in source.name for char in "*?"):
            from alteryx2python.tools.table_files import wildcard_files

            pattern_root = root / folder / consumer["node_id"]
            for match in wildcard_files(source, recursive):
                target = pattern_root / match.relative_to(source.parent)
                _stage_input(root, source_dir, str(match), entries, False, consumer=consumer, target_path=target)
            return (pattern_root / source.name).relative_to(root).as_posix() + separator + selection
        entry_key = (str(source), str(target_path)) if target_path is not None else str(source)
        entry = entries.get(entry_key)
        if entry is None:
            operation, path = "Read source input", source
            target = target_path or root / folder / f"file-{len(entries) + 1}" / source.name
            try:
                digest = file_hash(source)
            except FileNotFoundError:
                if not allow_missing:
                    raise
                digest = None
            content_digest = None
            if digest is not None:
                operation, path = "Create input snapshot directory", target.parent
                target.parent.mkdir(parents=True, exist_ok=True)
                operation, path = "Copy input snapshot", target
                shutil.copyfile(source, target)
                operation = "Verify input snapshot"
                target_digest = file_hash(target)
                if source.suffix.lower() in OFFICE_CONTENT_SUFFIXES:
                    content_digest = content_stable_hash(target)
                if target_digest != digest:
                    if source.suffix.lower() in OFFICE_CONTENT_SUFFIXES and content_stable_hash(source) == content_digest:
                        digest = target_digest
                    else:
                        raise OSError("Input changed while being copied")
            entry = entries[entry_key] = {
                "source": str(source), "snapshot": str(target), "sha256": digest,
                **({"content_sha256": content_digest} if content_digest is not None else {}),
                "consumers": [],
            }
    except OSError as error:
        issue = PathAccessError(operation, getattr(error, "filename", None) or path, error,
                                consumers=[consumer], source=source)
        record_path_issue(root, issue.issue)
        raise issue from error
    if consumer not in entry["consumers"]:
        entry["consumers"].append(consumer)
        if entry["sha256"] is None:
            warning = PathAccessError("Read source input", source, "File is missing; this input allows missing files",
                                      consumers=[consumer])
            record_path_issue(root, {**warning.issue, "severity": "warning"})
    return Path(entry["snapshot"]).relative_to(root).as_posix() + separator + selection


def _resolve_path(value, variables, location):
    try:
        return resolve_variable_tokens(value, variables)
    except ValueError as error:
        raise ValueError(f"{location}: {error}") from error


def _stage_workflow(workflow, root, document, answers, questions, allow_missing):
    entries = {}
    source_dir = Path(workflow.source_file).parent
    variables = workflow_variables(workflow)
    variables.update({f"Question.{name}": value for name, value in (answers or {}).items()})
    xml_nodes = {node.get("ToolID"): node for node in document.iter("Node")}
    by_id = {node.node_id: node for node in workflow.nodes}
    if any(node.tool_type == "BlobInput" for node in workflow.nodes):
        bound = prepare_workflow(workflow, answers) if answers is not None else workflow
        bound_nodes = {node.node_id: node for node in bound.nodes}
        skipped = {node.node_id for node in bound.nodes if None in container_guards(node, bound_nodes, ())}
        skipped |= detour_exclusions(bound.nodes, bound.edges)[1]
        writers = fixed_file_writers(bound, source_dir, variables, skipped=skipped)
        preceding_writers = file_handoff_order(bound)
    for node in workflow.nodes:
        if answers is None and None in container_guards(node, by_id, ()):
            continue
        element = xml_nodes[node.node_id]
        config = element.find("Properties/Configuration")
        if node.tool_type == "DbFileInput" and config is not None:
            file = config.find("File")
            if file is not None and file.text:
                path = _resolve_path(file.text, variables, f"Input Data {node.node_id}")
                file.text = _stage_input(
                    root, source_dir, path, entries, allow_missing,
                    consumer={"tool": "Input Data", "node_id": node.node_id},
                    recursive=file.get("SearchSubDirs", "False").lower() in {"true", "1"},
                )
        if node.tool_type == "BlobInput" and config is not None:
            name = config.find("FileName")
            _, _, method, stop_on_error, *_ = blob_input_options(node.config["normalized"])
            if name is not None and name.text and method == "none":
                raw = _resolve_path(name.text, variables, f"Blob Input {node.node_id}")
                if logical_file_key(raw, source_dir) in dict(preceding_writers(node.node_id, writers)):
                    continue
                name.text = _stage_input(
                    root, source_dir, raw, entries, allow_missing or not stop_on_error,
                    consumer={"tool": "Blob Input", "node_id": node.node_id},
                )
        if node.tool_type == "Directory" and config is not None:
            folder = config.find("Directory")
            if folder is not None and folder.text:
                path = _resolve_path(folder.text, variables, f"Directory {node.node_id}")
                folder.text = str((source_dir / path).resolve())
        if node.tool_type == "RunCommand" and config is not None:
            program = config.find("ProgramName")
            if program is not None and program.text:
                path = source_dir / program.text
                if path.is_file():
                    program.text = str(path.resolve())
        if node.tool_type == "DbFileOutput" and config is not None:
            from alteryx2python.tools.dbfileoutput import excel_output_mode
            from alteryx2python.tools.table_files import EXCEL_SUFFIXES

            file = config.find("File")
            if file is not None and file.text:
                raw, marker, selector = _resolve_path(file.text, variables, f"Output Data {node.node_id}").partition("|||")
                source = source_dir / raw
                cfg = node.config.get("normalized", node.config)
                if source.suffix.lower() in EXCEL_SUFFIXES and excel_output_mode(cfg) != "replace_file" and source.is_file():
                    raw = str(source.resolve())
                file.text = raw + marker + selector
        if node.tool_type.startswith("Macro_"):
            settings = element.find("EngineSettings")
            if settings is None:
                settings = element.find("Properties/EngineSettings")
            if settings is not None and settings.get("Macro"):
                path = resolve_macro_path(settings.get("Macro"), source_dir)
                if path is not None:
                    settings.set("Macro", str(path))
    if answers is not None:
        for question in questions:
            value = answers[question.name]
            if not value or question.kind not in {"FileBrowse", "QuestionFileBrowse", "FolderBrowse"}:
                continue
            value = _resolve_path(str(value), variables, f"{question.kind} {question.name}")
            consumer = {"tool": "Folder Browse" if question.kind == "FolderBrowse" else "File Browse",
                        "node_id": question.node_id, "question": question.name}
            if question.kind in {"FileBrowse", "QuestionFileBrowse"}:
                staged = _stage_input(root, source_dir, value, entries, allow_missing, consumer=consumer)
                filename, separator, selection = staged.partition("|||")
                answers[question.name] = str(root / filename) + separator + selection
            if question.kind == "FolderBrowse":
                folder = source_dir / value
                try:
                    folder = folder.resolve()
                    if not S_ISDIR(folder.stat().st_mode):
                        raise NotADirectoryError("Expected a directory")
                except OSError as error:
                    issue = PathAccessError("Read input folder", folder, error, consumers=[consumer])
                    record_path_issue(root, issue.issue)
                    raise issue from error
                answers[question.name] = str(folder)
    return entries


def _target_path_snapshot(workflow, predecessors, edge, as_of, answers=None):
    from .browse_everywhere import _capture_debug_package

    # The slice shares the staged file bindings but cannot run workflow lifecycle events.
    source = Path(workflow.source_file)
    root = ET.fromstring(workflow.source_xml)
    question_vars = {}
    if answers is not None:
        bound_workflow = XmlWorkflowParser().parse_xml(workflow.source_xml, source)
        root, bound_values = compile_workflow(root, answers)
        bound_workflow.metadata["answers"] = bound_values
        question_vars = {
            key: value for key, value in workflow_variables(bound_workflow).items()
            if key.startswith("Question.")
        }
    events = root.find("Properties/Events")
    if events is not None:
        root.find("Properties").remove(events)
    keep = set(predecessors)
    for node in root.iter("Node"):
        if any(child.get("ToolID") in predecessors for child in node.iter("Node")):
            keep.add(node.get("ToolID"))
    for parent in root.iter():
        for node in list(parent.findall("Node")):
            if node.get("ToolID") not in keep:
                parent.remove(node)
    connections = root.find("Connections")
    if connections is not None:
        for connection in list(connections.findall("Connection")):
            if any(connection.find(tag).get("ToolID") not in keep for tag in ("Origin", "Destination")):
                connections.remove(connection)
    if question_vars:
        def _replace_question(match):
            key = match.group(1).title() + "." + match.group(2)
            return str(question_vars[key]) if key in question_vars else match.group(0)

        for node in root.iter("Node"):
            config = node.find("Properties/Configuration")
            if config is None:
                continue
            for elem in config.iter():
                if elem.text and "%" in elem.text:
                    elem.text = TOKEN.sub(_replace_question, elem.text)
                for attr_key, attr_val in list(elem.attrib.items()):
                    if "%" in attr_val:
                        elem.attrib[attr_key] = TOKEN.sub(_replace_question, attr_val)
    sliced = XmlWorkflowParser().parse_xml(ET.tostring(root, encoding="unicode"), source)
    checkpoint = {"node_id": edge.source_node_id, "anchor": edge.source_anchor}
    result = _capture_debug_package(source, sliced, [checkpoint], as_of=as_of)
    return result["nodes"].get(edge.source_node_id, {}).get("outputs", {}).get(edge.source_anchor)


def _stage_dynamic_inputs(staged, source_dir, document, answers, entries, templates, allow_missing, as_of, *,
                          target_backend=False):
    """Freeze the file list for this case before opening Designer."""
    workflow = XmlWorkflowParser().parse(staged)
    nodes = {node.node_id: node for node in workflow.nodes}
    _, detour_skips = detour_exclusions(workflow.nodes, workflow.edges) if answers is None else (set(), set())
    selected = {
        node.node_id for node in workflow.nodes if node.tool_type == "DynamicInput"
        and node.node_id not in detour_skips
        and not (answers is None and None in container_guards(node, nodes, ()))
    }
    if not selected:
        return {}
    configured, _ = configure_workflow(document, answers) if answers is not None else (document, {})
    configured_nodes = {node.get("ToolID"): node for node in configured.iter("Node")}
    elements = {node.get("ToolID"): node for node in document.iter("Node")}
    variables = workflow_variables(workflow)
    variables.update({f"Question.{name}": value for name, value in (answers or {}).items()})
    local_tools = _dynamic_local_tools() - {"DbFileOutput"}
    next_id = max(map(int, elements)) + 1
    adapters = {}
    for node_id in _topological_order(workflow.nodes, workflow.edges):
        if node_id not in selected:
            continue
        node = nodes[node_id]
        config = elements[node_id].find("Properties/Configuration")
        actual = configured_nodes[node_id].find("Properties/Configuration")
        if ET.tostring(config) != ET.tostring(actual):
            raise ValueError(f"App Action changes Dynamic Input {node_id}'s configuration; its file list cannot be frozen")
        field, reference, behaviour, _ = read_list_options(node.config["normalized"])
        action = node.config["normalized"]["read_list_type"]
        incoming = [edge for edge in workflow.edges if edge.target_node_id == node_id and edge.target_anchor == "Input"]
        if len(incoming) != 1:
            raise ValueError(f"Dynamic Input {node_id} requires one upstream file list")
        edge = incoming[0]
        targets = {edge.source_node_id}
        current = XmlWorkflowParser().parse(staged)
        predecessors = _target_ancestor_node_ids(current, targets)
        unsupported = {
            item.tool_type for item in current.nodes
            if item.node_id in predecessors and item.tool_type not in local_tools and item.node_id not in adapters
        }
        if unsupported:
            raise ValueError(f"Dynamic Input {node_id} file-list preflight has no adapter for: {', '.join(sorted(unsupported))}")
        if target_backend:
            snapshot = _target_path_snapshot(current, predecessors, edge, as_of, answers=answers)
            columns = snapshot["columns"] if snapshot else []
            if field not in columns:
                raise ValueError(f"Dynamic Input {node_id} preflight could not read path field {field!r}")
            index = columns.index(field)
            values = [row[index]["value"] for row in snapshot["rows"] if row[index]["kind"] == "string"]
        else:
            context = WorkflowContext(runtime_config={
                "answers": answers, "_workflow_audit": True, "execute_commands": False, "as_of": as_of,
            })
            run = run_workflow_graph(current, context, target_node_ids=targets)
            result = run.node_results.get(edge.source_node_id)
            frame = result.outputs.get(edge.source_anchor) if result is not None else None
            if frame is None or field not in frame:
                raise ValueError(f"Dynamic Input {node_id} preflight could not read path field {field!r}")
            columns, values = frame.columns, frame[field]
        frozen = {}
        consumer = {"tool": "Dynamic Input", "node_id": node_id, "field": field}
        configured_template = reference
        reference = _resolve_path(reference, variables, f"Dynamic Input {node_id} template")
        for value in sorted({value for value in values if isinstance(value, str) and value.strip()}):
            name = _resolve_path(value, variables, f"Dynamic Input {node_id}")
            try:
                path = dynamic_source_reference(name, reference, action)
            except ValueError as error:
                raise ValueError(f"Dynamic Input {node_id} could not apply {action} to {name!r}") from error
            snapshot = _stage_input(staged.parent, source_dir, path, entries, allow_missing or behaviour == "warning",
                                    consumer=consumer)
            frozen[value] = (staged.parent / snapshot).as_posix()
        raw, _, sheet = reference.partition("|||")
        template_consumer = {**consumer, "field": "Input Data Source Template"}
        source = source_dir / raw
        template_error = None
        try:
            source = source.resolve()
            has_template = source.is_file()
            if has_template:
                with source.open("rb"):
                    pass
        except OSError as error:
            has_template = False
            template_error = error
        if has_template:
            if str(source) in entries:
                template = _stage_input(staged.parent, source_dir, reference, entries, False, consumer=template_consumer)
            else:
                template = _stage_input(staged.parent, source_dir, reference, templates, False,
                                        consumer=template_consumer, folder="templates")
            template_origin = str(source)
        else:
            available = next((path for path in frozen.values() if Path(path.partition("|||")[0]).is_file()), None)
            if template_error is not None and (available is None or action != "Path"):
                issue = PathAccessError("Read Dynamic Input template", source, template_error, consumers=[template_consumer])
                record_path_issue(staged.parent, issue.issue)
                raise issue from template_error
            if available is None:
                issue = PathAccessError("Read Dynamic Input template", source, "No accessible template or runtime source file",
                                        consumers=[template_consumer])
                record_path_issue(staged.parent, issue.issue)
                raise issue
            filename, _, available_sheet = available.partition("|||")
            selector = available_sheet or sheet
            template = filename + ("|||" + selector if selector else "")
            template_origin = next(item["source"] for item in entries.values() if Path(item["snapshot"]) == Path(filename))
        template_path = (staged.parent / template).as_posix()
        config.find("InputConfiguration/Configuration/File").text = template_path
        copy_field = f"__a2p_path_{node_id}"
        if copy_field in columns:
            raise ValueError(f"Dynamic Input {node_id} has a conflicting isolation field {copy_field!r}")
        missing = (staged.parent / "inputs" / f"unbound-{node_id}{Path(raw).suffix}").as_posix()
        branches = [f"{field_reference(field)} == {formula_text(value)} THEN {formula_text(path)}"
                    for value, path in frozen.items()]
        expression = "IF " + " ELSEIF ".join(branches) + f" ELSE {formula_text(missing)} ENDIF" if branches else formula_text(missing)
        insert_input_formula(document, node_id, next_id, copy_field, expression)
        config.find("ReadList_Field").text = copy_field
        config.find("ReadList_Type").text = "Path"
        adapters[node_id] = {
            "path_field": field, "isolation_tool": str(next_id), "file_count": len(frozen),
            "template": {"configured": configured_template, "source": template_origin, "snapshot": template_path},
        }
        next_id += 1
        ET.ElementTree(document).write(staged, encoding="utf-8", xml_declaration=True)
    return adapters


def prepare_migration(source, directory, *, supplied=None, interactive=False, allow_missing=False, event_commands=(),
                      instrumented_filename=None, log_event_ids=(), include_probes=True, tool_commands=None,
                      target_backend=False, trace_order=False):
    log_event_ids = tuple(log_event_ids)
    source, directory = source.resolve(), directory.resolve()
    workflow = XmlWorkflowParser().parse(source)
    document = ET.fromstring(workflow.source_xml)
    questions = question_manifest(document)
    is_app = source.suffix.lower() == ".yxwz"
    if source.suffix.lower() not in {".yxmd", ".yxwz"}:
        raise ValueError("Provide a workflow or analytic app. Test macros through a calling workflow.")
    if (supplied is not None or interactive) and not is_app:
        raise ValueError("Question answers require an analytic app (.yxwz)")
    if target_backend and include_probes:
        raise ValueError("Direct target preparation requires outputs-only capture")
    if trace_order and not target_backend:
        raise ValueError("Order tracing requires direct target preparation")
    directory.mkdir(parents=True, exist_ok=False)
    if target_backend:
        frozen_path = directory / TARGET_WORKFLOW_FILE
        receipt = {"target_workflow_sha256": save_target_workflow(frozen_path, workflow)}
    else:
        phase_one = directory / "phase_one.py"
        phase_one.write_text(PythonGenerator().generate(workflow), encoding="utf-8", newline="")
        receipt = {"phase_one_file": "phase_one.py", "phase_one_sha256": file_hash(phase_one)}
    candidate = directory / "phase-two-candidate"
    result = {"source": str(source), "source_sha256": workflow.source_hash}
    validation_error = None
    try:
        result.update(_prepare_validation(
            source, directory, workflow, document, questions, receipt,
            supplied=supplied, interactive=interactive, allow_missing=allow_missing,
            event_commands=event_commands, instrumented_filename=instrumented_filename,
            log_event_ids=log_event_ids, include_probes=include_probes, tool_commands=tool_commands,
            trace_order=trace_order,
        ))
    except (ValueError, OSError, RuntimeError, KeyError, EOFError, subprocess.TimeoutExpired) as error:
        validation_error = error
        result.update(status="incomplete", failure={"type": type(error).__name__, "message": str(error)})

    staged_inputs = result.pop("_staged_input_nodes", {})
    patterns = {node_id: value for node_id, value in staged_inputs.items()
                if any(char in value.partition("|||")[0] for char in "*?")}
    try:
        write_phase_two_candidate(
            workflow if target_backend else read_phase_one(phase_one), candidate,
            **{key: value for key, value in receipt.items() if key.endswith("_sha256")},
            log_event_ids=log_event_ids, input_bindings=patterns,
        )
    except (ValueError, OSError, RuntimeError, KeyError, SyntaxError, ExpressionError) as error:
        result.update(phase_two_generation="failed", phase_two_failure={
            "type": type(error).__name__, "message": str(error),
        })
    else:
        result.update(phase_two_generation="generated", phase_two_package=str(candidate))

    write_json(directory / "migration.json", result)
    if validation_error is not None:
        if result.get("phase_two_package"):
            validation_error.add_note(f"Phase 2 candidate (unverified): {candidate}")
        raise validation_error
    return result


def _prepare_validation(source, directory, workflow, document, questions, frozen_receipt, *,
                        supplied, interactive, allow_missing, event_commands, instrumented_filename, log_event_ids,
                        include_probes=True, tool_commands=(), trace_order=False):
    is_app = source.suffix.lower() == ".yxwz"
    write_json(directory / "nodes.json", [
        {"id": node.node_id, "tool": node.tool_type, "configuration": node.config.get("normalized", {})}
        for node in workflow.nodes
    ])
    write_json(directory / "questions.json", [asdict(question) for question in questions])
    try:
        events = workflow_events(workflow.source_xml)
    except (ValueError, NotImplementedError) as error:
        write_json(directory / "events.json", {"events": [], "error": str(error)})
    else:
        selected = bind_logging_events(events, log_event_ids)
        logging_ids = {event["id"] for event in selected if event.get("kind") == "logging"}
        for event in events:
            if event["id"] in logging_ids:
                event["migration"] = {"designer": "excluded", "python": "logging"}
        write_json(directory / "events.json", {"events": events})
    write_json(directory / "source-audit.json", audit_workflow(
        workflow, answers=supplied, parameter_mode="specialized", log_event_ids=log_event_ids,
        staged_input_preflight=True,
    ))
    if interactive:
        supplied = prompt_answers(questions)
    answers = bind_answers(document, supplied)[1] if is_app else None
    if answers is not None:
        for question in questions:
            if question.kind == "Date":
                if not answers[question.name]:
                    raise ValueError(f"Date question {question.name!r} has no saved default. Supply YYYY-MM-DD with --interactive or --answers.")
                answers[question.name] = date.fromisoformat(str(answers[question.name])).isoformat()
    entries = _stage_workflow(workflow, directory, document, answers, questions, allow_missing)
    input_ids = {node.node_id for node in workflow.nodes if node.tool_type == "DbFileInput"}
    staged_input_nodes = {
        node.get("ToolID"): node.findtext("Properties/Configuration/File", "")
        for node in document.iter("Node") if node.get("ToolID") in input_ids
    }
    write_json(directory / "inputs.json", list(entries.values()))
    effective_inputs = staged_input_nodes.copy()
    if answers is not None:
        write_json(directory / "answers.json", answers)
        configured, _ = configure_workflow(document, answers)
        frozen = {Path(item["snapshot"]) for item in entries.values()}
        for node in configured.iter("Node"):
            if node.get("ToolID") in input_ids:
                effective_inputs[node.get("ToolID")] = node.findtext("Properties/Configuration/File", "")
                target = effective_inputs[node.get("ToolID")].partition("|||")[0]
                original = staged_input_nodes[node.get("ToolID")].partition("|||")[0]
                if target != original and (directory / target).resolve() not in frozen:
                    raise ValueError(f"App Action resolves Input Data {node.get('ToolID')} outside the staged inputs: {directory / target}")
        document, _ = configure_workflow(document, answers, apply=False)
    if event_commands:
        _resolve_event_commands(document, source.parent, log_event_ids)
    staged = directory / source.name
    ET.ElementTree(document).write(staged, encoding="utf-8", xml_declaration=True)
    as_of = datetime.now().isoformat(sep=" ", timespec="seconds")
    templates = {}
    dynamic_inputs = _stage_dynamic_inputs(
        staged, source.parent, document, answers, entries, templates, allow_missing, as_of,
        target_backend="target_workflow_sha256" in frozen_receipt,
    )
    write_json(directory / "inputs.json", list(entries.values()))
    staged_workflow = XmlWorkflowParser().parse(staged)
    has_render = any(node.tool_type == "PortfolioComposerRender" for node in staged_workflow.nodes)
    write_json(directory / "audit.json", audit_workflow(
        staged_workflow, answers=answers, parameter_mode="specialized", log_event_ids=log_event_ids,
    ))
    native = directory / "native"
    if instrumented_filename is None:
        case_id = sha256(str(directory).encode("utf-8")).hexdigest()[:12]
        instrumented_filename = f"instrumented-{case_id}{source.suffix.lower()}"
    targets = ()
    if trace_order:
        from .order_trace import probe_targets

        targets = probe_targets(prepare_workflow(staged_workflow, answers))
    manifest = prepare(staged, native, answers=answers, event_commands=event_commands, probe_targets=targets,
                       capture_reference=False, allow_missing_inputs=allow_missing,
                       instrumented_filename=instrumented_filename, log_event_ids=log_event_ids,
                       dynamic_inputs=dynamic_inputs, isolate_xlsx_render=True,
                       isolate_multi_file="target_workflow_sha256" in frozen_receipt,
                       isolate_email="target_workflow_sha256" in frozen_receipt,
                       as_of=as_of if dynamic_inputs or has_render or "target_workflow_sha256" in frozen_receipt else None,
                       include_probes=include_probes, tool_commands=tool_commands, command_base=source.parent,
                       blob_source_dir=source.parent)
    if answers is not None:
        instrumented = native / manifest["instrumented_file"]
        configured, _ = configure_workflow(instrumented, answers)
        isolated_configs = {
            node.get("ToolID"): ET.tostring(node.find("Properties/Configuration"))
            for node in ET.parse(instrumented).iter("Node")
            if node.get("ToolID") in manifest.get("render_folders", {})
            or node.get("ToolID") in manifest.get("multi_file_folders", {})
            or node.findtext("Properties/Configuration/ModifyFilename_Field", "").startswith("__capture_blob_path_")
            or any(field.get("field", "").startswith(("__capture_blob_path_", "__capture_xlsx_path_"))
                   for field in node.findall("Properties/Configuration/FormulaFields/FormulaField"))
        }
        for node in configured.iter("Node"):
            expected = isolated_configs.get(node.get("ToolID"))
            if expected is not None and ET.tostring(node.find("Properties/Configuration")) != expected:
                raise ValueError(f"App Action changes the isolated file configuration for tool {node.get('ToolID')}")
            filename = manifest["sink_files"].get(node.get("ToolID"))
            if filename is None:
                continue
            if expected is not None:
                continue
            config = node.find("Properties/Configuration")
            actual = config.findtext("File", "").partition("|||")[0]
            multi_file = config.find("MultiFile")
            if Path(actual).resolve() != native / filename or (
                multi_file is not None and multi_file.get("value", "").lower() in {"true", "1"}
            ):
                raise ValueError(f"App Action overrides the isolated output for tool {node.get('ToolID')}")
    # Verify all snapshots, including design-time templates and paths selected by app answers.
    inputs_content_sha256 = {}
    for snapshots in (entries, templates):
        manifest["inputs_sha256"].update({item["snapshot"]: item["sha256"] for item in snapshots.values()})
        for item in snapshots.values():
            if item.get("content_sha256") is not None:
                inputs_content_sha256[item["snapshot"]] = item["content_sha256"]
    if inputs_content_sha256:
        manifest["inputs_content_sha256"] = inputs_content_sha256
    manifest.setdefault("input_origins", {}).update({
        item["snapshot"]: {"source": item["source"], "consumers": item["consumers"]}
        for snapshots in (entries, templates) for item in snapshots.values()
    })
    manifest.update(frozen_receipt)
    if trace_order:
        manifest["trace_order"] = True
    manifest["original_source"] = str(source)
    manifest["original_source_sha256"] = workflow.source_hash
    manifest["staged_input_nodes"] = staged_input_nodes
    from ..excel_diagnostics import snapshot_warnings
    if warnings := snapshot_warnings(directory, entries, effective_inputs):
        manifest["excel_input_warnings"] = warnings
    write_json(native / "manifest.json", manifest)
    plan = directory / "designer-plan.json"
    write_json(plan, [{"status": "ready", "workflow": str(staged), "run_dir": str(native)}])
    return {
        "status": "awaiting_designer",
        "_staged_input_nodes": staged_input_nodes,
        "runtime_input_dependencies": [
            node.node_id for node in workflow.nodes
            if node.tool_type in {"DynamicInput", "Directory"} or node.tool_type.startswith("Macro_")
            or (node.tool_type == "BlobInput" and blob_input_options(node.config["normalized"])[2] != "none")
        ],
        "designer_plan": str(plan), "native_workflow": str(native / manifest["instrumented_file"]),
        "answers": str(directory / "answers.json") if is_app else None,
        **({"log_event_ids": manifest["log_event_ids"]} if manifest.get("log_event_ids") else {}),
    }


def _resolve_event_commands(document, source_dir, log_event_ids):
    elements = document.findall("./Properties/Events/Event")
    events = bind_logging_events(workflow_events(ET.tostring(document, encoding="unicode")), log_event_ids)
    for event in events:
        if "program" not in event:
            continue
        element = elements[int(event["id"])]
        for key in ("cmd_Program", "Command", "ProgramName"):
            element.attrib.pop(key, None)
            for child in element.findall(key):
                element.remove(child)
        ET.SubElement(element, "cmd_Program").text = str((source_dir / event["program"]).resolve())


def resume_migration(directory, *, native_outcome=None, failed_nodes=(), skipped_nodes=(), table_selection=None,
                     _verified_manifest=None, skip_amp_probes=False, overwrite=False):
    directory = directory.resolve()
    native = directory / "native"
    manifest = verify_manifest(native) if _verified_manifest is None else _verified_manifest
    if native_outcome:
        attest_native(native, native_outcome, failed_nodes=failed_nodes, skipped_nodes=skipped_nodes,
                      _verified_manifest=manifest, skip_amp_probes=skip_amp_probes)
    destination = directory / "delivery"
    if overwrite:
        if destination.exists():
            shutil.rmtree(destination)
    else:
        attempt = 1
        while destination.exists():
            attempt += 1
            destination = directory / f"delivery-{attempt}"
    result = verify_delivery(native, destination, observable=True, table_selection=table_selection,
                             _verified_manifest=manifest, skip_amp_probes=skip_amp_probes)
    result["report"] = str(destination / "acceptance.json")
    return result


def launch_designer(directory, mode, pid, launcher=None, timeout=600, *, verbose=False):
    verify_manifest(directory / "native")
    return launch_designer_plan(
        directory / "designer-plan.json", directory / "designer-run.json", mode, pid, launcher, timeout=timeout, verbose=verbose,
    )


def launch_designer_plan(plan, report, mode, pid=None, launcher=None, *, log=None, timeout=600, verbose=False):
    runner = Path(__file__).resolve().parents[2] / "scripts" / "designer_click_run.ps1"
    shell = shutil.which("pwsh")
    if shell is None or not runner.is_file():
        raise ValueError("Designer automation requires PowerShell 7 and the repository scripts directory")
    command = [
        shell, "-NoProfile", "-File", str(runner), "-Plan", str(plan),
        "-Report", str(report), "-AppLaunch", mode, "-ManualAppInputs", "-TimeoutSeconds", str(timeout),
    ]
    if pid:
        command.extend(["-DesignerProcessId", str(pid)])
    if launcher:
        command.extend(["-DesignerLauncher", str(launcher.resolve(strict=True))])
    previous = _report_signature(report)
    if log is None:
        if not verbose:
            command.append("-QuietProgress")
        result = subprocess.run(command, stdout=sys.stderr, check=False)
    else:
        with log.open("wb") as stream:
            result = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT, check=False)
    current = _report_signature(report)
    if current is None or current == previous:
        return {"status": "blocked", "returncode": result.returncode, "reason": "designer_report_unavailable",
                "detail": f"Designer did not publish a new run report: {report}"}
    return json.loads(report.read_text(encoding="utf-8-sig"))[0]


def _report_signature(report):
    try:
        stat = report.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size
