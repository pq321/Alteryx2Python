"""Scan workflow portfolios without executing the workflows or their dependencies."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import csv
import hashlib
from io import StringIO
import json
import os
from pathlib import Path, PureWindowsPath
import re
from shutil import copyfileobj, rmtree
import stat
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from time import sleep
from uuid import uuid4
from zipfile import BadZipFile, ZipFile
from zlib import error as ZipDecompressionError

from ._source_checkpoint import SourceCheckpoint, atomic_json, atomic_text
from .diagnostics import (
    attach_blocker_xml, blocker_details_markdown, blocker_summary, blocker_summary_markdown,
    compiler_blocker, deduplicate_blockers, markdown_cell, missing_macro_references, redact_report_values,
    without_missing_macro_duplicates, workflow_identity, workflow_label,
)
from .generator.macro_sources import (
    MACRO_SUFFIXES, MacroResolutionError, explicit_macro_roots, fingerprint_macro_sources, local_macro_sources,
    package_macro_roots, portfolio_macro_roots, track_macro_lookups,
)
from .ir.validators import validate_workflow_ir
from .parser.xml_parser import XmlWorkflowParser
from .tools.registry import TOOL_REGISTRY
from .workflow_audit import (
    OPERATIONAL_PATTERN_SECTIONS, audit_workflow, collect_operational_patterns, collect_workflow_inventory,
    recover_inventory_workflow,
)


ANALYSIS_CONTRACT_VERSION = 4
WORKFLOWS = {".yxmd", ".yxwz"}
PACKAGES = {".yxzp", ".zip"}
SOURCES = WORKFLOWS | PACKAGES
DEFINITIONS = SOURCES | MACRO_SUFFIXES
MAX_XML_BYTES = 128 * 1024**2
_SCAN_XML_BYTES = ContextVar("scan_xml_bytes", default=None)
_BATCH_XML_BYTES = None
_BATCH_XML_LOCK = Lock()
MAX_PACKAGE_BYTES = 512 * 1024**2
MAX_PACKAGE_ENTRIES = 10_000
MAX_DEPTH = 16
ARCHIVE_ERRORS = (OSError, ValueError, BadZipFile, RuntimeError, NotImplementedError, ZipDecompressionError)
PUBLIC_FINDINGS = {
    "action_replacement_target", "ambiguous_macro", "app_configuration_failed", "app_dynamic_input_preflight",
    "archive_no_workflow", "archive_unreadable", "audit_failed", "compiler_blocked",
    "compiler_preflight_deferred", "contract_audit_unavailable", "database_connection_binding", "delivery_configuration",
    "delivery_profile_required", "email_draft_default", "dynamic_input_configuration", "effect_only_macro", "event_not_run",
    "expression_contract_boundary", "expression_engine_difference", "expression_needs_review",
    "inferred_scheduling_conflict",
    "external_path_binding", "input_unreadable", "invalid_workflow", "macro_caller_configuration", "macro_workflow_event",
    "macro_output_configuration", "missing_file_configuration", "no_final_file_output",
    "python_output_conditional", "python_tool", "recursive_macro", "saved_metadata_placeholder", "side_effect_delivery",
    "target_contract_boundary", "unimplemented_format_option", "unreadable_macro",
    "unbound_question", "unregistered_expression_functions", "unresolved_macro", "unsupported_action_destination",
    "unsupported_action_mode", "unsupported_datetime_format", "unsupported_filter_operator",
    "unsupported_configuration_value", "unsupported_engine_configuration", "unsupported_file_format",
    "unsupported_format_option_value", "unsupported_runtime_setting", "unsupported_source",
    "unsupported_question_consumer", "unsupported_tool", "unsupported_workflow_event", "unused_question",
    "unverified_configuration_path",
}


@dataclass
class PackageBudget:
    entries: int = 0
    bytes: int = 0


def _error(source, code, error, members=(), *, stage):
    blocker = compiler_blocker(error, stage)
    finding = {**blocker, "code": code, "detail": blocker["message"], "primary": True}
    return {"source": str(source), "members": list(members), **workflow_identity(source, members),
            "kind": "scan_error",
            "compilation": {"status": "not_attempted"}, "inventory_status": "unavailable",
            "native_evidence": "not_evaluated",
            "findings": [finding], "blockers": [finding]}


def _check_size(label, name, size, limit, kind):
    if size > limit:
        subject = f"{label} {name!r}" if name is not None else label
        raise ValueError(
            f"{subject} is {size:,} bytes, exceeding the "
            f"{limit:,}-byte ({limit // 1024**2} MiB) {kind} limit"
        )


def _remote(path: Path) -> bool:
    return str(path).startswith(("\\\\", "//"))


def stage_remote_source(path: Path, work_dir: Path) -> Path:
    """Copy a UNC definition once before passing it to the local readers."""
    suffix = path.suffix.lower()
    if not _remote(path) or suffix not in DEFINITIONS:
        return path
    archive = suffix in PACKAGES
    limit = MAX_PACKAGE_BYTES if archive else _xml_limit()
    label = "Archive" if archive else "Workflow definition"
    kind = "package size" if archive else "workflow definition"
    size = path.stat().st_size
    _check_size(label, path.name, size, limit, kind)
    work_dir.mkdir(parents=True, exist_ok=True)
    staged = work_dir / path.name
    with path.open("rb") as source, staged.open("xb") as output:
        # Bound the copy even if the file grows after the initial stat.
        copyfileobj(_BoundedSource(source, limit, label, path.name, kind), output, length=1024**2)
    return staged


class _BoundedSource:
    def __init__(self, stream, limit, label, name, kind):
        self.stream = stream
        self.limit = limit
        self.label = label
        self.name = name
        self.kind = kind
        self.size = 0

    def read(self, length):
        data = self.stream.read(length)
        self.size += len(data)
        if self.size > self.limit:
            _check_size(self.label, self.name, max(self.size, os.fstat(self.stream.fileno()).st_size),
                        self.limit, self.kind)
        return data


def _xml_limit():
    return _SCAN_XML_BYTES.get() or _BATCH_XML_BYTES or MAX_XML_BYTES


@contextmanager
def batch_xml_limit(max_xml_bytes):
    """Supply the shared readers with the batch CLI limit while its workers run."""
    global _BATCH_XML_BYTES
    with _BATCH_XML_LOCK:
        _BATCH_XML_BYTES = max_xml_bytes
        try:
            yield
        finally:
            _BATCH_XML_BYTES = None


def _read_definition(path, name):
    limit = _xml_limit()
    size = path.stat().st_size
    label = "Archive member" if name else "Workflow definition"
    _check_size(label, name or path.name, size, limit, "workflow definition")
    with path.open("rb") as stream:
        data = stream.read(size + 1)
        if size < len(data) <= limit:
            data += stream.read(limit + 1 - len(data))
        if len(data) > limit:
            _check_size(label, name or path.name, max(len(data), os.fstat(stream.fileno()).st_size),
                        limit, "workflow definition")
    return data


def _member_path(name):
    # Apply Windows path rules even when the company portfolio is scanned on Linux.
    parts = name.replace("\\", "/").rstrip("/").split("/")
    if any(
        part in {"", ".", ".."} or part.rstrip(" .") != part or PureWindowsPath(part).is_reserved()
        or any(char in '<>:"|?*' or ord(char) < 32 for char in part)
        for part in parts
    ):
        raise ValueError(f"Invalid archive member path: {name!r}")
    return Path(*parts)


def _extract_definitions(source, root, budget):
    definitions = []
    limit = _xml_limit()
    with ZipFile(source) as archive:
        entries = archive.infolist()
        budget.entries += len(entries)
        if budget.entries > MAX_PACKAGE_ENTRIES:
            raise ValueError("Archive tree exceeds the member limit")
        seen = set()
        for entry in entries:
            member = _member_path(entry.filename)
            key = member.as_posix().casefold()
            if key in seen or stat.S_ISLNK(entry.external_attr >> 16):
                raise ValueError(f"Duplicate or linked archive member: {entry.filename!r}")
            seen.add(key)
            suffix = member.suffix.lower()
            if entry.is_dir() or entry.filename.endswith("\\") or suffix not in DEFINITIONS:
                continue
            budget.bytes += entry.file_size
            if suffix in PACKAGES:
                _check_size("Archive member", entry.filename, entry.file_size, MAX_PACKAGE_BYTES, "package size")
            else:
                _check_size("Archive member", entry.filename, entry.file_size, limit, "workflow definition")
            _check_size(f"Archive tree size after member {entry.filename!r} (member size {entry.file_size:,} bytes)",
                        None, budget.bytes, MAX_PACKAGE_BYTES, "package size")
            definitions.append((member, entry))
        for member, entry in definitions:
            path = root / member
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as packed, path.open("xb") as output:
                copyfileobj(packed, output, length=1024**2)
    return sorted(member for member, _ in definitions)


def _archive_definitions(path, members, work_dir, budget):
    if len(members) >= MAX_DEPTH:
        raise ValueError("Archive tree exceeds the nesting limit")
    _check_size("Archive member" if members else "Archive", members[-1] if members else path.name,
                path.stat().st_size, MAX_PACKAGE_BYTES, "package size")
    work_dir.mkdir(exist_ok=False)
    return _extract_definitions(path, work_dir, budget)


@contextmanager
def _cache_file_lock(path, *, blocking=True):
    """The OS releases this lock even when a writer is interrupted."""
    with path.open("a+b") as stream:
        if os.name == "nt":
            import errno
            import msvcrt

            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in {errno.EACCES, errno.EDEADLK}:
                        raise
                    if not blocking:
                        raise BlockingIOError("A portfolio scan is already writing to this output directory") from error
        else:
            import fcntl

            try:
                fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError as error:
                raise BlockingIOError("A portfolio scan is already writing to this output directory") from error
        yield


def _cache_key(path):
    return os.path.normcase(os.path.abspath(path))


def _content_hash(path):
    try:
        with Path(path).open("rb") as stream:
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
            return digest.hexdigest()
    except OSError:
        return None


def _definition_manifest(directory):
    return {path.relative_to(directory).as_posix(): _content_hash(path)
            for path in sorted(directory.rglob("*"))
            if path.suffix.casefold() in DEFINITIONS and path.is_file()}


def _cache_members_match(entry):
    saved = entry.get("definitions")
    return saved is not None and _definition_manifest(Path(entry["local_dir"])) == saved


def _cache_stem(stem):
    safe = re.sub(r'[^\w.-]+', '_', stem).strip(' .')[:72].rstrip(' .')
    return safe if safe and not PureWindowsPath(safe).is_reserved() else f'archive_{safe}'


def _publish_cache_file(path, contents):
    sibling = path.with_name(f'.{path.name}.{uuid4().hex}.tmp')
    try:
        sibling.write_text(contents, encoding='utf-8', newline='')
        _retry_cache_publish(sibling.replace, path)
    finally:
        sibling.unlink(missing_ok=True)


def _retry_cache_publish(publish, target):
    for attempt in range(1, 6):
        try:
            publish(target)
            return
        except PermissionError:
            if attempt == 5:
                raise
            sleep(0.15 * attempt)


def _cache_archive(path, source, members, directory, budget, inherited=()):
    try:
        entries = _archive_definitions(path, members, directory, budget)
    except ARCHIVE_ERRORS as error:
        return [], [_error(source, "archive_unreadable", error, members, stage="archive_extract")]
    roots = (directory, *inherited)
    workflows, errors = [], []
    for index, member in enumerate(entries):
        suffix = member.suffix.lower()
        location = (*members, member.as_posix())
        if suffix in PACKAGES:
            nested, failures = _cache_archive(directory / member, source, location,
                                              directory.with_name(f'{directory.name}-{index}'), budget, roots)
            workflows.extend(nested)
            errors.extend(failures)
        elif suffix in WORKFLOWS:
            workflows.append((directory / member, location, roots))
    if not workflows and not any(row['kind'] == 'scan_error' for row in errors):
        if members and all(member.suffix.lower() in PACKAGES for member in entries):
            errors.append({'source': str(source), 'members': list(members), 'kind': 'skipped_asset',
                           'reason': 'Nested archive contains no workflow definitions'})
        else:
            errors.append(_error(source, 'archive_no_workflow', ValueError('No workflow or app found in archive'),
                                 members, stage='archive_extract'))
    return workflows, errors


class _ExtractionCache:
    def __init__(self, directory):
        self.directory = directory.resolve()
        self.extracted = self.directory / 'extracted'
        self.extracted.mkdir(parents=True, exist_ok=True)
        self.index = self.directory / 'cache-index.json'
        self.lock = Lock()
        self.version = None
        self.entries = {}
        with _cache_file_lock(self.directory / 'cache.lock'):
            self._load()
            catalog = self.directory / 'catalog.csv'
            if (self.version is None or not catalog.exists()
                    or catalog.stat().st_mtime_ns < self.version.st_mtime_ns):
                self._publish(self.entries)

    def _load(self):
        if self.index.exists():
            version = self.index.stat()
            if self.version is None or (version.st_mtime_ns, version.st_size, version.st_ino) != (
                self.version.st_mtime_ns, self.version.st_size, self.version.st_ino
            ):
                self.entries = json.loads(self.index.read_bytes())['sources']
                self.version = version

    def _publish(self, entries):
        catalog = StringIO(newline='')
        writer = csv.writer(catalog)
        columns = ('source_path', 'archive_name', 'archive_stem', 'source_size', 'source_mtime_ns', 'local_dir')
        writer.writerow((*columns, 'member', 'workflow_name', 'local_cached_path'))
        for entry in entries.values():
            for workflow in entry['workflows'] or [{}]:
                writer.writerow((*(entry[column] for column in columns), workflow.get('member'),
                                 workflow.get('workflow_name'), workflow.get('local_path')))
        _publish_cache_file(self.index, json.dumps({'schema_version': 1, 'sources': entries}, ensure_ascii=False) + '\n')
        self.entries = entries
        self.version = self.index.stat()
        _publish_cache_file(self.directory / 'catalog.csv', catalog.getvalue())

    def get(self, source):
        key = _cache_key(source)
        archive = source.suffix.lower() in PACKAGES
        with self.lock, _cache_file_lock(self.directory / 'cache.lock'):
            # Reload after taking the interprocess lock so an already published entry wins.
            info = source.stat()
            self._load()
            entry = self.entries.get(key)
            source_hash = _content_hash(source)
            previous_limit = entry.get('max_xml_bytes', 32 * 1024**2) if entry else 0
            if (entry and entry['source_size'] == info.st_size and entry['source_mtime_ns'] == info.st_mtime_ns
                    and (previous_limit == _xml_limit() or previous_limit < _xml_limit() and not entry['errors'])
                    and entry.get('source_hash') == source_hash
                    and Path(entry['local_dir']).is_dir() and _cache_members_match(entry)):
                return entry

            parent = self.extracted if archive else self.extracted / 'standalone'
            parent.mkdir(exist_ok=True)
            build = parent / f'.{uuid4().hex}.tmp'
            build.mkdir()
            try:
                return self._build(source, key, info, source_hash, archive, parent, build)
            finally:
                if build.exists():
                    rmtree(build, ignore_errors=True)

    def _build(self, source, key, info, source_hash, archive, parent, build):
        if archive:
            staged = stage_remote_source(source, self.directory / 'downloads' / uuid4().hex)
            definitions, errors = _cache_archive(staged, source, (), build / 'definitions', PackageBudget())
            # Transient archive read/extraction failures should be retried on the next scan.
            if any(not row['members'] and row['kind'] == 'scan_error'
                   and row['findings'][0]['code'] == 'archive_unreadable' for row in errors):
                return {'workflows': [], 'errors': errors}
        else:
            staged = stage_remote_source(source, build)
            definitions, errors = [(staged, (), (build,))], []
        after = source.stat()
        if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
            raise ValueError(f'Source changed during extraction: {source}')

        stem = _cache_stem(source.stem)
        target = parent / (f'{stem}__{_cache_stem(definitions[0][0].stem)}' if archive and definitions else stem)
        if target.exists():
            target = parent / stem
        if target.exists():
            target = parent / f'{stem}__{uuid4().hex}'
        _retry_cache_publish(build.rename, target)
        entry = {
            'source_path': str(source), 'archive_name': source.name if archive else None,
            'archive_stem': source.stem if archive else None, 'source_size': info.st_size,
            'source_mtime_ns': info.st_mtime_ns, 'source_hash': source_hash, 'max_xml_bytes': _xml_limit(),
            'definitions': _definition_manifest(target),
            'local_dir': str(target), 'errors': errors,
            'workflows': [
                {'member': ' / '.join(members) or path.name, 'members': list(members), 'workflow_name': path.name,
                 'local_path': str(target / path.relative_to(build)),
                 'macro_roots': [str(target / root.relative_to(build)) for root in roots]}
                for path, members, roots in definitions
            ],
        }
        self._publish({**self.entries, key: entry})
        return entry


def _cached_definitions(entry):
    for item in entry['workflows']:
        yield Path(item['local_path']), tuple(item['members']), tuple(map(Path, item['macro_roots']))


def _cached_input(path):
    for directory in (path, *path.parents):
        if directory.name.casefold() == 'extracted':
            index = directory.parent / 'cache-index.json'
            if index.is_file():
                return directory, json.loads(index.read_bytes())['sources'].values()
    return None


def _project_macro_patterns(patterns, findings):
    sink_only = {item["node_id"] for item in findings
                 if item["code"] == "effect_only_macro" and not item["macro_call_path"]}
    for macro in patterns.get("macros", ()):
        macro["sink_only"] = macro["node_id"] in sink_only


def _scan_workflow(path, source, members, roots, delivery_profile, *, cached=False, owners=()):
    with package_macro_roots(owners):
        return _audit_workflow_file(path, source, members, roots, delivery_profile, cached=cached)


def _email_advisory(finding):
    return finding.get("code") in {"email_draft_default", "delivery_profile_required"} and (
        finding.get("tool_type") == "Email" or finding.get("event_kind") == "email"
        or finding["message"].lower().startswith("email ")
    )


def _audit_workflow_file(path, source, members, roots, delivery_profile, *, cached):
    stage = "parse"
    workflow = None
    data = None
    definition_path = path if members or cached else source
    patterns = {}
    try:
        data = _read_definition(path, members[-1] if members else None)
        workflow = XmlWorkflowParser().parse_xml(data, definition_path)
        stage = "validate_ir"
        errors = validate_workflow_ir(workflow)
        if errors or not workflow.nodes:
            raise ValueError("; ".join(errors) or "Workflow has no tools")
    except Exception as error:
        row = _error(source, "invalid_workflow", error, members, stage=stage)
        recovered = []
        if workflow is None:
            workflow, recovered = recover_inventory_workflow(data, definition_path, error)
        if recovered:
            primary = {**recovered.pop(0), 'primary': True}
            row['findings'][0] = row['blockers'][0] = primary
            attach_blocker_xml([primary, *recovered], data)
            row['findings'].extend(recovered)
            row['blockers'].extend(recovered)
        if workflow is not None:
            try:
                with portfolio_macro_roots(roots):
                    row["patterns"] = collect_operational_patterns(workflow)
                    inventory, _ = collect_workflow_inventory(
                        workflow, delivery_scan=True, delivery_profile=delivery_profile, prepare=False,
                    )
            except Exception as inventory_error:
                blocker = compiler_blocker(inventory_error, "inventory", workflow=workflow)
                inventory = [{**blocker, "code": "audit_failed", "detail": blocker["message"], "active": True}]
            active = [item for item in inventory if item["active"]]
            row["runtime_checks"] = [item for item in active if item.get("verification") == "runtime_required"]
            findings = without_missing_macro_duplicates([
                item for item in active if item.get("verification") != "runtime_required"
            ])
            _project_macro_patterns(row.get("patterns", {}), inventory)
            attach_blocker_xml(findings, data, source=workflow.source_file)
            row["findings"].extend(findings)
            row["blockers"] = deduplicate_blockers([
                *row["blockers"], *(item for item in findings if not _email_advisory(item)),
            ])
            row["missing_macros"] = missing_macro_references(findings)
            row["inventory_status"] = "partial"
        return row

    dependencies = None
    try:
        with portfolio_macro_roots(roots):
            patterns = collect_operational_patterns(workflow)
            audit = audit_workflow(workflow, staged_input_preflight=True, delivery_scan=True,
                                   delivery_profile=delivery_profile)
            try:
                dependencies = fingerprint_macro_sources(workflow)
            except MacroResolutionError:
                # The inventory and compiler already report the ambiguous call site.
                pass
            except Exception as error:
                blocker = compiler_blocker(error, "macro_resolve", workflow=workflow)
                audit["inventory"].append({**blocker, "code": "audit_failed", "detail": blocker["message"],
                                           "active": True})
    except Exception as error:
        return {**_error(source, "audit_failed", error, members, stage="inventory"), "patterns": patterns}

    _project_macro_patterns(patterns, audit["inventory"])
    projection = project_workflow_audit(workflow, audit, data)
    wave = projection["wave"]
    return {"source": str(source), "members": list(members), "kind": "workflow",
            "tools": sorted({node.tool_type for node in workflow.nodes}),
            "native_evidence": "not_evaluated", "file_paths": audit["file_paths"],
            "patterns": patterns, **projection,
            "_identity": (path.name.casefold(), hashlib.sha256(data).hexdigest(), dependencies, wave)
            if dependencies is not None else None}


def project_workflow_audit(workflow, audit, saved_xml):
    """Project compiler and inventory diagnostics into the same scan report contract."""
    runtime_checks = [item for item in audit["inventory"] if item["active"] and item.get("verification") == "runtime_required"]
    findings = [{**item, "origin": "inventory"} for item in audit["inventory"]
                if item["active"] and item.get("verification") != "runtime_required"]
    saved_findings = [{**item, "origin": "inventory"} for item in audit["inventory"] if item.get("saved_only")]
    inventory_status = "partial" if any(item["code"] in {"audit_failed", "contract_audit_unavailable"}
                                       for item in findings) else "complete"
    phase_two = audit["phase_two"]
    compile_findings = []
    for issue in phase_two.get("issues", ()):
        if issue.get("reason_code") in {"ambiguous_macro", "inferred_scheduling_conflict"}:
            code = issue["reason_code"]
        elif issue["category"] == "missing_macro" and issue.get("reference"):
            code = "unresolved_macro"
        elif issue["category"] == "delivery_policy":
            code = "delivery_profile_required"
        else:
            code = ("action_replacement_target" if "Action replacement token is empty or absent"
                    in issue.get("reason", "") else "compiler_blocked")
        compile_findings.append({**issue, "code": code, "detail": issue["message"], "origin": "compiler"})
    findings = without_missing_macro_duplicates([*compile_findings, *findings])
    candidates = [item for item in findings if item.get("category") and not _email_advisory(item)]
    if reason := phase_two.get("deferred_reason"):
        findings.append({"code": "compiler_preflight_deferred", "detail": reason})
    if phase_two.get("file_outputs") == 0:
        findings.append({"code": "no_final_file_output"})
    primary = next((item for item in candidates if item["category"] != "delivery_policy"), None)
    if primary is not None:
        primary["primary"] = True
    wave = 3 if primary is not None else 2 if any(item.get("impact") != "observation" for item in findings) else 1
    attach_blocker_xml([*findings, *saved_findings], saved_xml, source=workflow.source_file)
    blockers = deduplicate_blockers(candidates)
    findings = [item for item in findings if item["code"] != "unresolved_macro"]
    findings.extend(item for item in blockers if item["code"] == "unresolved_macro")
    return {"wave": wave, "findings": findings,
            "saved_findings": saved_findings, "compilation": {key: value for key, value in phase_two.items()
                                                            if key != "issues"},
            "inventory_status": inventory_status, "runtime_checks": runtime_checks,
            "blockers": blockers, "missing_macros": missing_macro_references(findings)}


def _scan_package(path, source, members, work_dir, budget, macro_roots, delivery_profile, *, inspect_definition=None):
    try:
        entries = _archive_definitions(path, members, work_dir, budget)
    except (OSError, ValueError, BadZipFile, RuntimeError, NotImplementedError, ZipDecompressionError) as error:
        return [_error(source, "archive_unreadable", error, members, stage="archive_extract")]
    roots = (work_dir, *macro_roots)
    rows = []
    for index, member in enumerate(entries):
        suffix = member.suffix.lower()
        location = (*members, member.as_posix())
        if suffix in PACKAGES:
            rows.extend(_scan_package(work_dir / member, source, location, work_dir.with_name(
                f"{work_dir.name}-{index}"
            ), budget, roots, delivery_profile, inspect_definition=inspect_definition))
        elif inspect_definition is not None:
            rows.append(inspect_definition(work_dir / member, source, location, roots, (work_dir,)))
        elif suffix in WORKFLOWS:
            rows.append(_scan_workflow(work_dir / member, source, location, roots, delivery_profile, owners=(work_dir,)))
    if not any(row["kind"] != "skipped_asset" for row in rows):
        if members and all(member.suffix.lower() in PACKAGES for member in entries):
            rows.append({"source": str(source), "members": list(members), "kind": "skipped_asset",
                         "reason": "Nested archive contains no workflow definitions"})
        else:
            rows.append(_error(source, "archive_no_workflow", ValueError("No workflow or app found in archive"),
                               members, stage="archive_extract"))
    return rows


def _linked(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _discover(inputs, *, completed=(), macro_dirs=None, macro_roots=(), cached_paths=None, cache_directory=None,
              suffixes=SOURCES):
    jobs, errors = {}, []
    directories = set()
    completed_parents = {}
    walked = set()
    completed = {os.path.normcase(source) for source in completed}

    def on_error(error):
        errors.append(_error(error.filename or "", "input_unreadable", error, stage="discover"))

    def add_cached(path, cached):
        directory, entries = cached
        for entry in entries:
            for local, members, roots in _cached_definitions(entry):
                if (local == path or local.is_relative_to(path)) and _cache_key(local) not in completed:
                    jobs.setdefault(local, directory)
                    cached_paths[local] = (Path(entry['source_path']), members, roots)

    for source in inputs:
        absolute = Path(os.path.abspath(source))
        if os.path.normcase(absolute) in completed:
            completed_parents.setdefault(absolute.parent, None)
            continue
        try:
            path = source.resolve(strict=True)
            if os.path.normcase(path) in completed:
                completed_parents.setdefault(path.parent, None)
                continue
            cached = _cached_input(path) if cached_paths is not None else None
            if cached:
                add_cached(path, cached)
            elif path.is_file() and path.suffix.lower() in suffixes:
                jobs.setdefault(path, path.parent)
            elif path.is_dir():
                directories.add(path)
            else:
                error = ValueError("Expected a directory, .yxmd, .yxwz, .yxzp, or .zip")
                errors.append(_error(source, "unsupported_source", error, stage="discover"))
        except OSError as error:
            on_error(error)

    def walk(root, *, collect_sources):
        if root in walked:
            return
        if macro_dirs is not None:
            macro_dirs.setdefault(root, None)
        for folder, children, files in os.walk(root, onerror=on_error):
            base = Path(folder)
            if base in walked:
                children.clear()
                continue
            walked.add(base)
            if base == cache_directory or (base / 'cache-index.json').is_file() and (base / 'extracted').is_dir():
                children.clear()
                continue
            if base.name.casefold() == 'extracted' and cached_paths is not None and (cached := _cached_input(base)):
                if collect_sources:
                    add_cached(base, cached)
                children.clear()
                continue
            # A junction could leave the selected portfolio or create a loop.
            children[:] = sorted(name for name in children if base / name not in walked and not _linked(base / name))
            for name in files:
                candidate = base / name
                suffix = candidate.suffix.lower()
                if macro_dirs is not None and suffix in MACRO_SUFFIXES:
                    macro_dirs.setdefault(base, None)
                if (collect_sources and suffix in suffixes and os.path.normcase(candidate) not in completed
                        and not _linked(candidate)):
                    jobs[candidate] = root

    for directory in sorted(directories):
        try:
            walk(directory, collect_sources=True)
        except OSError as error:
            on_error(error)
    if macro_dirs is not None and jobs:
        for root in dict.fromkeys([*jobs.values(), *completed_parents, *macro_roots]):
            macro_dirs.setdefault(root, None)
            try:
                walk(root, collect_sources=False)
            except OSError as error:
                on_error(error)
    return sorted(jobs.items()), errors


def _scan(job, macro_roots, delivery_profile, *, inspect_definition=None):
    path, root = job
    archive = path.suffix.lower() in PACKAGES
    if not archive and not any(_remote(candidate) for candidate in (path, root, *macro_roots)):
        if inspect_definition is not None:
            return [inspect_definition(path, path, (), (root, *macro_roots), ())]
        return [_scan_workflow(path, path, (), (root, *macro_roots), delivery_profile)]
    with TemporaryDirectory(prefix="a2p-portfolio-") as work:
        work_dir = Path(work).resolve()
        try:
            staged = stage_remote_source(path, work_dir / "source")
        except (OSError, ValueError) as error:
            return [_error(path, "archive_unreadable" if archive else "invalid_workflow", error,
                           stage="archive_extract" if archive else "parse")]
        with local_macro_sources(work_dir / "macros", stage_remote_source):
            if archive:
                return _scan_package(staged, path, (), work_dir / "package", PackageBudget(), macro_roots,
                                     delivery_profile, inspect_definition=inspect_definition)
            if inspect_definition is not None:
                return [inspect_definition(staged, path, (), (root, *macro_roots), ())]
            return [_scan_workflow(staged, path, (), (root, *macro_roots), delivery_profile)]


def _scan_cached(job, macro_roots, cache, cached_path, delivery_profile):
    path, root = job
    if cached_path is not None:
        source, members, roots = cached_path
        definitions, errors = [(path, members, roots)], []
    else:
        source = path
        if cache is None or (path.suffix.lower() not in PACKAGES and not _remote(path)):
            return _scan(job, macro_roots, delivery_profile)
        try:
            entry = cache.get(source)
        except ARCHIVE_ERRORS as error:
            if source.suffix.lower() in PACKAGES:
                return [_error(source, 'archive_unreadable', error, stage='archive_extract')]
            return [_error(source, 'invalid_workflow', error, stage='parse')]
        definitions, errors = _cached_definitions(entry), entry['errors']
        if path.suffix.lower() not in PACKAGES:
            macro_roots = (root, *macro_roots)
    rows = list(errors)
    for local, members, roots in definitions:
        row = _scan_workflow(local, source, members, (*roots, *macro_roots), delivery_profile,
                             cached=True, owners=roots[:1] if members else ())
        rows.append({**row, **workflow_identity(source, members, local)})
    return rows


def _unlock_curve(blocked, ready):
    """Greedily select the gap with greatest progress across the remaining workflows."""
    pending = [set(gaps) for gaps in blocked if gaps]
    curve = []
    while pending:
        scores = Counter()
        completions = Counter()
        for gaps in pending:
            for gap in gaps:
                scores[gap] += 1 / len(gaps)
                completions[gap] += len(gaps) == 1
        gap = min(scores, key=lambda key: (-completions[key], -scores[key], key))
        for gaps in pending:
            gaps.discard(gap)
        pending = [gaps for gaps in pending if gaps]
        ready += completions[gap]
        curve.append({"gap": gap, "additional_candidates": completions[gap], "cumulative_candidates": ready})
    return curve


def _aggregate(rows, source_count):
    known_tools = set(TOOL_REGISTRY.list_tool_types())
    waves, gaps, tools = Counter(), Counter(), Counter()
    blocked = []
    for row in rows:
        if row["kind"] != "workflow":
            continue
        waves[f"wave_{row['wave']}"] += 1
        tools.update({tool if tool in known_tools else "UnknownOrCustom" for tool in row.get("tools", ())})
        keys = set()
        findings = [finding for finding in row["findings"] if finding.get("category") is None
                    and finding.get("impact") != "observation"]
        for finding in (*findings, *row.get("blockers", ())):
            code = finding["code"] if finding["code"] in PUBLIC_FINDINGS else "other_review"
            if tool := finding.get("tool_type"):
                code += "/" + (tool if tool in known_tools else "UnknownOrCustom")
            keys.add(code)
        gaps.update(keys)
        if keys:
            blocked.append(keys)
    return {"schema_version": 1, "source_count": source_count,
            "skipped_asset_count": sum(row["kind"] == "skipped_asset" for row in rows),
            "workflow_count": sum(row["kind"] == "workflow" for row in rows),
            "scan_errors": sum(row["kind"] == "scan_error" for row in rows),
            "waves": {f"wave_{index}": waves[f"wave_{index}"] for index in (1, 2, 3)},
            "workflows_by_tool": dict(sorted(tools.items())),
            "affected_by_gap": dict(sorted(gaps.items(), key=lambda item: (-item[1], item[0]))),
            "unlock_curve": _unlock_curve(blocked, waves["wave_1"])}


def _pattern_items(section, record):
    if section == 'python_tool_apis':
        for method in record['methods'] or [None]:
            yield {'method': method}, {'node_id': record['node_id'], 'method': method}
        return
    keys = {
        'run_commands': ('pattern_class', 'source'),
        'app_actions': ('action_type', 'destination_pattern'),
        'io_formats': ('tool_type', 'file_format', 'suffix', 'encoding', 'code_page', 'options'),
        'email_and_render': ('tool_type', 'features'),
        'macros': ('basename', 'kind', 'resolved', 'sink_only'),
    }
    yield {key: record[key] for key in keys[section]}, record


def _pattern_inventory(rows):
    sections = {section: {} for section in OPERATIONAL_PATTERN_SECTIONS}
    workflow_count = 0
    for row in rows:
        if not row.get('patterns'):
            continue
        workflow_count += 1
        occurrences = row['occurrences']
        example = workflow_label(next((item for item in occurrences if item['archive_name']), row))
        for section, records in row['patterns'].items():
            seen = set()
            for record in records:
                for pattern, details in _pattern_items(section, record):
                    key = json.dumps(pattern, sort_keys=True, ensure_ascii=False)
                    bucket = sections[section].setdefault(key, {
                        'pattern': pattern, 'workflow_count': 0, 'occurrences': 0, 'examples': [],
                    })
                    bucket['occurrences'] += len(occurrences)
                    if key not in seen:
                        seen.add(key)
                        bucket['workflow_count'] += 1
                        if len(bucket['examples']) < 3:
                            bucket['examples'].append({'workflow': example, **details})
    return {
        'schema_version': 1, 'workflow_count': workflow_count,
        **{section: [buckets[key] for key in sorted(
            buckets, key=lambda key: (-buckets[key]['workflow_count'], -buckets[key]['occurrences'], key)
        )] for section, buckets in sections.items()},
    }


def _portfolio_summary(rows, source_count):
    unique = []
    by_identity = {}
    for original in sorted(rows, key=lambda row: (row["source"], row["members"])):
        row = original.copy()
        for key, value in workflow_identity(row['source'], row['members']).items():
            row.setdefault(key, value)
        identity = row.pop("_identity", None)
        if identity is not None:
            name, digest, dependencies, wave = identity
            identity = (name, digest, tuple(dependencies), wave)
        source = {"source": row["source"], "members": row["members"],
                  "kind": "archive" if row["members"] else "unpacked"}
        source.update({key: row[key] for key in ('archive_name', 'workflow_name', 'local_cached_path')})
        if identity is not None and identity in by_identity:
            by_identity[identity]["occurrences"].append(source)
            continue
        if "blockers" in row:
            row["blockers"] = deduplicate_blockers(row["blockers"])
        row["occurrences"] = [source]
        unique.append(row)
        if identity is not None:
            by_identity[identity] = row
    summary = _aggregate(unique, source_count)
    scanned = [row for row in unique if row["kind"] in {"workflow", "scan_error"}]
    summary["coverage"] = {
        "compilation": dict(sorted(Counter(row.get("compilation", {}).get("status", "unavailable")
                                           for row in scanned).items())),
        "inventory": dict(sorted(Counter(row.get("inventory_status", "unavailable") for row in scanned).items())),
        "native_evidence": dict(sorted(Counter(row.get("native_evidence", "not_evaluated") for row in scanned).items())),
    }
    summary["runtime_checks"] = dict(sorted(Counter(
        item["code"] for row in scanned for item in row.get("runtime_checks", ())
    ).items()))
    summary["blocker_summary"] = blocker_summary(unique)
    summary["email_delivery_requirements"] = dict(sorted(Counter(
        (item.get("source_kind") or "unlocated") for row in scanned
        for item in deduplicate_blockers([finding for finding in row.get("findings", ())
                                         if _email_advisory(finding)])
    ).items()))
    summary["pattern_inventory"] = _pattern_inventory(unique)
    macro_counts = Counter(reference for row in unique for reference in row.get("missing_macros", ()))
    summary["missing_macros"] = dict(sorted(macro_counts.items(), key=lambda item: (-item[1], item[0].casefold(), item[0])))
    return unique, summary


def _scan_with_limit(scan, args, max_xml_bytes, macro_roots=()):
    token = _SCAN_XML_BYTES.set(max_xml_bytes)
    try:
        with explicit_macro_roots(macro_roots):
            return redact_report_values(scan(*args))
    finally:
        _SCAN_XML_BYTES.reset(token)


_SCAN_REPORT_FILES = (
    "blocker-summary.md", "blocker-details.md", "pattern-inventory.json", "pattern-inventory.md",
    "summary.json", "progress.json", "local-details.json", "portfolio-scan.json", "portfolio-scan.md",
    "shareable-summary.json", "portfolio-aggregate-summary.json", "portfolio-aggregate-summary.md", "workflows.csv",
    "checkpoint.jsonl", "checkpoint-metadata.json",
)


def _archive_scan_reports(output_dir):
    reports = [output_dir / name for name in _SCAN_REPORT_FILES if (output_dir / name).exists()]
    if not reports:
        return False
    if not (output_dir / "checkpoint.jsonl").is_file() or not any(
        (output_dir / marker).is_file() for marker in
        ("checkpoint-metadata.json", "blocker-summary.md", "portfolio-scan.json")
    ):
        raise ValueError("--rescan requires a previous portfolio scan in this output directory")
    if any(not path.is_file() for path in reports):
        raise ValueError("Portfolio report paths must be files")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    history = output_dir / "previous-scans"
    if history.exists() and _linked(history):
        raise ValueError("Portfolio report history must be inside the output directory")
    backup = history / f"{timestamp}-{uuid4().hex[:8]}"
    backup.mkdir(parents=True)
    moved = []
    try:
        for report in reports:
            destination = backup / report.name
            report.rename(destination)
            moved.append((destination, report))
    except BaseException:
        for destination, report in reversed(moved):
            destination.rename(report)
        backup.rmdir()
        raise
    print(f"[scan-portfolio] Previous reports archived in {backup}", file=sys.stderr, flush=True)
    return True


def scan_portfolio(inputs, *, jobs, macro_roots=(), output_dir: Path | None = None,
                   resume: bool = False, rescan: bool = False, verbose: bool = False, refresh_every: int = 10,
                   cache_dir: Path | None = None, max_xml_bytes: int = MAX_XML_BYTES,
                   delivery_profile: str | None = None):
    if jobs < 1 or refresh_every < 1 or max_xml_bytes < 1:
        raise ValueError("jobs, refresh_every and max_xml_bytes must be at least 1")
    if resume and rescan:
        raise ValueError("Choose either --resume or --rescan")
    if rescan and output_dir is None:
        raise ValueError("--rescan requires --output-dir")
    macro_roots = tuple(path.resolve(strict=True) for path in macro_roots)
    if any(not path.is_dir() for path in macro_roots):
        raise ValueError("Every macro root must be a directory")
    lock = nullcontext()
    if output_dir is not None:
        output_dir = output_dir.resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        lock = _cache_file_lock(output_dir / ".scan.lock", blocking=False)
    with lock:
        return _run_portfolio_scan(inputs, jobs, macro_roots, output_dir, resume, rescan, verbose,
                                   refresh_every, cache_dir, max_xml_bytes, delivery_profile)


def _checkpoint_dependencies(paths):
    return {str(path): _content_hash(path) for path in sorted(paths)}


def _scan_result(scan, args, max_xml_bytes, macro_roots, *, save_checkpoint):
    if not save_checkpoint:
        return _scan_with_limit(scan, args, max_xml_bytes, macro_roots), None, {}
    source = args[0][0]
    source_hash = _content_hash(source)
    with track_macro_lookups() as lookups:
        rows = _scan_with_limit(scan, args, max_xml_bytes, macro_roots)
    return rows, source_hash, _checkpoint_dependencies(lookups)


def _checkpoint_matches(record, source, root, cache, cached_path):
    if (not record or record.get("discovery_root") != str(root)
            or not record.get("source_hash") or record["source_hash"] != _content_hash(source)):
        return False
    lookups = record.get("macro_lookups")
    if lookups is None or _checkpoint_dependencies(map(Path, lookups)) != lookups:
        return False
    if cached_path is not None:
        return record.get("extracted_definitions") == _definition_manifest(cached_path[2][0])
    if cache is not None and (source.suffix.casefold() in PACKAGES or _remote(source)):
        entry = cache.entries.get(_cache_key(source))
        return bool(entry and entry.get("source_hash") == record["source_hash"] and _cache_members_match(entry))
    return True


def _run_portfolio_scan(inputs, jobs, macro_roots, output_dir, resume, rescan, verbose, refresh_every,
                        cache_dir, max_xml_bytes, delivery_profile):
    checkpoint = None
    if output_dir is not None:
        if (output_dir / "batch-report.json").is_file():
            raise ValueError("Choose a portfolio report directory instead of a batch-convert output directory")
        archived = rescan and _archive_scan_reports(output_dir)
        if not (resume or archived) and any(path.name != ".scan.lock" for path in output_dir.iterdir()):
            raise FileExistsError(output_dir)
        checkpoint = SourceCheckpoint(output_dir, resume=resume, compatibility={
            "analysis_contract": ANALYSIS_CONTRACT_VERSION,
            "delivery_profile": delivery_profile,
            "max_xml_bytes": max_xml_bytes,
            "macro_roots": [str(path) for path in macro_roots],
        }, allow_existing=True)
    in_memory_completed = set()
    completed = checkpoint.records.keys() if checkpoint is not None else in_memory_completed
    reused = len(completed)
    rows = []
    total = reused

    def refresh(status):
        all_rows = rows if checkpoint is None else [
            *rows, *(row for record in checkpoint.records.values() for row in record["rows"]),
        ]
        unique, summary = _portfolio_summary(all_rows, total)
        if output_dir is not None:
            if status == "completed":
                write_portfolio(output_dir, unique, summary, exist_ok=True)
            else:
                _write_live_summary(output_dir, summary)
            atomic_json(output_dir / "progress.json", {
                "completed_sources": len(completed), "total_sources": total, "reused_sources": reused,
                "scanned_sources": len(completed) - reused, "pending_sources": total - len(completed),
                "workflows": summary["workflow_count"], "skipped_assets": summary["skipped_asset_count"],
                "scan_errors": summary["scan_errors"], "status": status,
            })
        return unique, summary

    def record(job, result):
        path, root = job
        source = str(path)
        result, source_hash, lookups = result
        if checkpoint is not None:
            cached = cached_paths.get(Path(source))
            checkpoint.append(source, result, source_hash=source_hash, discovery_root=str(root), macro_lookups=lookups,
                              extracted_definitions=_definition_manifest(cached[2][0]) if cached else None)
        else:
            rows.extend(result)
            in_memory_completed.add(source)
        count = len(completed)
        if verbose or (checkpoint is not None and count % refresh_every == 0):
            print(f"[scan-portfolio] {count}/{total} sources completed "
                  f"({reused} reused, {count - reused} scanned this run, {total - count} remaining)"
                  + (f" {source}" if verbose else ""), file=sys.stderr, flush=True)

    try:
        if checkpoint is not None or verbose:
            print(f"[scan-portfolio] Discovering sources ({len(completed)} checkpointed)", file=sys.stderr, flush=True)
        cached_paths = {}
        cache = _ExtractionCache(cache_dir) if cache_dir is not None else None
        offline = {}
        if checkpoint is not None:
            for supplied in inputs:
                absolute = Path(os.path.abspath(supplied))
                saved = checkpoint.records.get(str(absolute))
                if (saved and absolute.suffix.casefold() in WORKFLOWS and not _remote(absolute)
                        and saved.get("extracted_definitions") is None
                        and saved.get("discovery_root") == str(absolute.parent)
                        and saved.get("source_hash") and not absolute.exists()
                        and saved.get("macro_lookups") == _checkpoint_dependencies(
                            map(Path, saved.get("macro_lookups", ()))
                        )):
                    offline[str(absolute)] = saved
            if offline:
                print(f"[scan-portfolio] Reusing {len(offline)} offline sources explicitly listed on resume",
                      file=sys.stderr, flush=True)
        work, errors = _discover(inputs, completed=offline, cached_paths=cached_paths,
                                 cache_directory=cache.directory if cache is not None else None)
        rows.extend(errors)
        total = len(work) + len(offline)
        if checkpoint is not None and completed:
            verified = {
                str(source): saved for source, root in work
                if _checkpoint_matches(saved := checkpoint.records.get(str(source)), source, root, cache,
                                       cached_paths.get(source))
            }
            checkpoint.records = {**offline, **verified}
            completed = checkpoint.records.keys()
            work = [job for job in work if str(job[0]) not in completed]
            reused = len(completed)
        if checkpoint is not None or verbose:
            print(f"[scan-portfolio] {total} total sources, {reused} analyses reused, {len(work)} to scan",
                  file=sys.stderr, flush=True)
        if checkpoint is not None:
            refresh("running")
        with ThreadPoolExecutor(max_workers=jobs) as executor:
            futures = {}
            try:
                for job in work:
                    if cache is not None or job[0] in cached_paths:
                        future = executor.submit(_scan_result, _scan_cached,
                                                 (job, macro_roots, cache, cached_paths.get(job[0]), delivery_profile),
                                                 max_xml_bytes, macro_roots, save_checkpoint=checkpoint is not None)
                    else:
                        future = executor.submit(_scan_result, _scan, (job, macro_roots, delivery_profile),
                                                 max_xml_bytes, macro_roots, save_checkpoint=checkpoint is not None)
                    futures[future] = job
                for index, future in enumerate(as_completed(futures), 1):
                    record(futures[future], future.result())
                    if checkpoint is not None and index % refresh_every == 0:
                        refresh("running")
            except KeyboardInterrupt:
                for future in futures:
                    future.cancel()
                if checkpoint is not None:
                    refresh("interrupted")
                # Keep any in-flight work that finishes while the executor shuts down.
                for future in as_completed(futures):
                    job = futures[future]
                    if future.cancelled() or str(job[0]) in completed:
                        continue
                    if future.exception() is None:
                        record(job, future.result())
                raise
        return refresh("completed")
    except KeyboardInterrupt:
        if checkpoint is not None:
            refresh("interrupted")
        raise


def _write_summary_markdown(path, summary):
    lines = ["# Portfolio aggregate summary", "",
             f"- Workflows {summary['workflow_count']}",
             f"- Scan errors {summary['scan_errors']}", "",
             "| Wave | Count |", "| --- | ---: |"]
    lines.extend(f"| {wave} | {count} |" for wave, count in summary["waves"].items())
    lines.extend(["", "| Coverage | Status | Count |", "| --- | --- | ---: |"])
    lines.extend(f"| {area} | {status} | {count} |" for area, statuses in summary.get("coverage", {}).items()
                 for status, count in statuses.items())
    lines.extend(["", "| Gap | Additional candidates | Cumulative candidates |", "| --- | ---: | ---: |"])
    lines.extend(
        f"| {entry['gap']} | {entry['additional_candidates']} | {entry['cumulative_candidates']} |"
        for entry in summary["unlock_curve"]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_live_summary(output, summary):
    blocker_lines = ["# Portfolio blocker summary", "", *blocker_summary_markdown(summary["blocker_summary"])]
    if requirements := summary.get("email_delivery_requirements"):
        blocker_lines.extend([
            "", "## Email delivery setup", "",
            "Email defaults to local drafts. Set `mode = \"smtp\"` in the package configuration to send.",
            "See `local-details.json` for the Email node or workflow event.",
            "", "| Source | Occurrences |", "| --- | ---: |",
        ])
        labels = {"canvas_tool": "Email tool", "workflow_event": "Workflow Email event", "unlocated": "Email"}
        blocker_lines.extend(f"| {labels.get(source, 'Email')} | {count} |"
                             for source, count in requirements.items())
    if checks := summary.get("runtime_checks"):
        blocker_lines.extend(["", "## Checks requiring execution", "", "| Check | Tool occurrences |", "| --- | ---: |"])
        blocker_lines.extend(f"| {markdown_cell(code)} | {count} |" for code, count in checks.items())
    if summary["missing_macros"]:
        blocker_lines.extend(["", "## Missing macros", "", "| Reference | Workflows |", "| --- | ---: |"])
        blocker_lines.extend(f"| {markdown_cell(name)} | {count} |" for name, count in summary["missing_macros"].items())
    atomic_text(output / "blocker-summary.md", "\n".join(blocker_lines) + "\n")
    details = ["# Portfolio blocker details", "", *blocker_details_markdown(summary['blocker_summary'])]
    atomic_text(output / "blocker-details.md", "\n".join(details) + "\n")
    inventory = summary["pattern_inventory"]
    atomic_json(output / "pattern-inventory.json", inventory)
    atomic_text(output / "pattern-inventory.md", _pattern_inventory_markdown(inventory))
    atomic_json(output / "summary.json", {key: value for key, value in summary.items() if key != "pattern_inventory"})


def _pattern_inventory_markdown(inventory):
    def describe(values):
        return ', '.join(f'{key}={value}' for key, value in values.items() if value is not None and value != '')

    lines = ["# Operational pattern inventory", "", f"Parsed workflows {inventory['workflow_count']}", ""]
    for section, title in OPERATIONAL_PATTERN_SECTIONS.items():
        lines.extend([f"## {title}", "", "| Pattern | Workflows | Occurrences | Examples |",
                      "| --- | ---: | ---: | --- |"])
        for bucket in inventory[section]:
            pattern = describe(bucket['pattern']) or 'No observed API calls'
            examples = '<br>'.join(
                markdown_cell(f"{example['workflow']} — {describe({key: value for key, value in example.items() if key != 'workflow'})}")
                for example in bucket['examples']
            )
            lines.append(f"| {markdown_cell(pattern)} | {bucket['workflow_count']} | {bucket['occurrences']} | {examples} |")
        lines.append("")
    return '\n'.join(lines)


def write_portfolio(output, rows, summary, *, exist_ok=False):
    output.mkdir(parents=True, exist_ok=exist_ok)
    details = {"schema_version": 1, "rows": rows}
    shareable = shareable_summary(summary)
    for filename, payload in (
        ("local-details.json", details),
        ("portfolio-scan.json", details),
        ("shareable-summary.json", shareable),
        ("portfolio-aggregate-summary.json", shareable),
    ):
        atomic_json(output / filename, payload)
    _write_summary_markdown(output / "portfolio-aggregate-summary.md", summary)
    _write_live_summary(output, summary)
    lines = ["# Portfolio scan", "", "| Source | Archive member | Wave | Compilation | Inventory | Findings |",
             "| --- | --- | ---: | --- | --- | --- |"]
    with (output / "workflows.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("source", "members", "source_kind", "wave", "kind", "findings",
                         "archive_name", "workflow_name", "local_cached_path", "workflow"))
        for row in rows:
            codes = ", ".join(sorted({finding["code"] for finding in row.get("findings", ())}))
            wave = row["wave"] if row["kind"] == "workflow" else ""
            if row["kind"] == "skipped_asset":
                codes = "skipped_asset"
            for occurrence in row["occurrences"]:
                member = " / ".join(occurrence["members"])
                source = occurrence["source"]
                writer.writerow((source, member, occurrence["kind"], wave, row["kind"], codes,
                                 occurrence['archive_name'], occurrence['workflow_name'],
                                 occurrence['local_cached_path'], workflow_label(occurrence)))
                cells = (source, member, str(wave), row.get("compilation", {}).get("status", "—"),
                         row.get("inventory_status", "—"), codes)
                lines.append("| " + " | ".join(cell.replace("|", r"\|").replace("\n", " ") for cell in cells) + " |")
    (output / "portfolio-scan.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def shareable_summary(summary):
    public = {
        "schema_version", "source_count", "skipped_asset_count", "workflow_count", "scan_errors", "waves",
        "workflows_by_tool", "affected_by_gap", "unlock_curve", "coverage",
    }
    return {key: value for key, value in summary.items() if key in public}
