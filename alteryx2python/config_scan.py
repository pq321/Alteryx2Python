"""Source scheduling, progress and restart support for configuration discovery."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import partial
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import monotonic
from zipfile import ZipFile

from . import portfolio
from ._source_checkpoint import SourceCheckpoint, atomic_json
from .generator.macro_sources import MACRO_SUFFIXES, explicit_macro_roots, track_macro_lookups


class ScanProgress:
    """Keep a heartbeat even while listing a remote root or waiting on a single worker."""

    def __init__(self, args):
        self.path = args.output_dir / "progress.json"
        self.mode = "profile" if args.profile else "audit" if args.audit else "xml"
        self.started = monotonic()
        self.last_update = self.started
        self.last_completion = self.started
        self.stopped = Event()
        self.lock = Lock()
        self.thread = Thread(target=self._heartbeat, daemon=True)
        self.state = dict(mode=self.mode, status="running", stage="discovering", total_sources=None,
                          completed_sources=0, reused_sources=0, failed_sources=0, definitions=0, nodes_read=0)

    def __enter__(self):
        self.update(stage="reviewing" if self.mode == "profile" else "discovering")
        self.thread.start()
        return self

    def __exit__(self, kind, error, tb):
        self.stopped.set()
        self.thread.join()
        if kind:
            self.update(status="interrupted" if kind is KeyboardInterrupt else "failed")

    def _heartbeat(self):
        while not self.stopped.wait(5):
            self.update()

    def update(self, *, rows=None, reused=False, **changes):
        with self.lock:
            now = monotonic()
            state = self.state
            state.update(changes)
            if rows is not None:
                state["completed_sources"] += 1
                state["reused_sources"] += int(reused)
                state["failed_sources"] += int(any(row["kind"] == "scan_error" for row in rows))
                state["definitions"] += sum(row["kind"] in {"workflow", "macro"} for row in rows)
                state["nodes_read"] += sum(len(row.get("nodes", ())) for row in rows)
                self.last_completion = now
            done, total = state["completed_sources"], state["total_sources"]
            if not changes and now - self.last_update < (1 if rows is not None else 5) and done not in (1, total):
                return
            self.last_update = now
            state.update(elapsed_seconds=round(now - self.started, 1),
                         seconds_since_completion=round(now - self.last_completion, 1))
            portfolio._retry_cache_publish(lambda path: atomic_json(path, state), self.path)
            counts = "" if total is None else (
                f" {done}/{total} sources, {state['definitions']} definitions,"
                f" {state['reused_sources']} reused, {state['failed_sources']} failed"
            )
            label = state["stage"] if state["status"] == "running" else state["status"]
            print(f"[discover-configs] {self.mode} {label}{counts} ({state['elapsed_seconds']}s)",
                  file=sys.stderr, flush=True)


def _archive_stamp(path):
    # Inspect only the directory of the ZIP, without streaming unrelated business files over UNC.
    info = path.stat()
    portfolio._check_size("Archive", path.name, info.st_size, portfolio.MAX_PACKAGE_BYTES, "package size")
    with ZipFile(path) as archive:
        entries = [(entry.filename, entry.CRC, entry.file_size, entry.compress_size, entry.external_attr)
                   for entry in archive.infolist()]
    return hashlib.sha256(json.dumps([info.st_size, info.st_mtime_ns, entries]).encode()).hexdigest()


def _reusable(record, stamp, audit):
    if not record or record.get("stamp") != stamp or any(
        row["kind"] == "scan_error" or row.get("error") for row in record["rows"]
    ):
        return False
    if audit:
        lookups = record["dependencies"]
        return lookups == portfolio._checkpoint_dependencies(map(Path, lookups))
    return True


def _read_source(job, *, roots, inspect, settings, cache, previous, verbose):
    source, root = job
    if verbose:
        print(f"[discover-configs] Reading {source}", file=sys.stderr, flush=True)
    archive = source.suffix.lower() in portfolio.PACKAGES
    try:
        if archive:
            stamp = _archive_stamp(source)
        else:
            data = portfolio._read_definition(source, None)
            stamp = hashlib.sha256(data).hexdigest()
        if _reusable(previous, stamp, settings["audit"]):
            return previous, "resume"
        if cache:
            key = json.dumps([settings, str(source), str(root)], sort_keys=True)
            path = cache / (hashlib.sha256(key.encode()).hexdigest() + ".json")
            if path.is_file():
                try:
                    record = json.loads(path.read_bytes())
                    if _reusable(record, stamp, settings["audit"]):
                        return record, "cache"
                except (KeyError, ValueError, OSError, TypeError):
                    pass  # A missing or damaged cache is only a miss.
        with explicit_macro_roots(roots), track_macro_lookups() as lookups:
            if archive:
                budget = portfolio.PackageBudget(include_zip=settings["include_zip"] or source.suffix.lower() == ".zip")
                with TemporaryDirectory(prefix="a2p-config-") as temp:
                    rows = portfolio._scan_package(source, source, (), Path(temp) / "definitions", budget,
                                                   roots, None, inspect_definition=inspect)
            else:
                rows = [inspect(source, source, (), (root, *roots), (), data=data)]
        dependencies = portfolio._checkpoint_dependencies(lookups) if settings["audit"] else {}
    except portfolio.ARCHIVE_ERRORS as exc:
        return {"rows": [{"kind": "scan_error", "source": str(source), "members": [],
                           "error": type(exc).__name__}], "stamp": None, "dependencies": {}}, "error"
    record = {"rows": rows, "stamp": stamp, "dependencies": dependencies}
    if cache and not any(row["kind"] == "scan_error" for row in rows):
        atomic_json(path, record)
    return record, "new"


def scan_definitions(args, progress, inspect):
    roots = tuple(path.resolve(strict=True) for path in args.macro_root)
    settings = {"version": 1, "audit": args.audit, "include_zip": args.include_zip, "max_xml_mb": args.max_xml_mb,
                "macro_roots": [str(root) for root in roots]}
    checkpoint = SourceCheckpoint(args.output_dir / "internal", resume=args.resume,
                                  compatibility={**settings, "sources": sorted(str(p.absolute()) for p in args.sources)})
    cache = args.cache_dir / "config-discovery" if args.cache_dir else None
    if cache:
        cache.mkdir(parents=True, exist_ok=True)
    suffixes = portfolio.DEFINITIONS if args.include_zip else portfolio.DEFINITIONS - {".zip"}
    # Explicit ZIP files are always intentional. Avoid finding unrelated ZIP files during directory walks.
    sources, explicit_zip = [], []
    for path in args.sources:
        (explicit_zip if path.suffix.lower() == ".zip" and not path.is_dir() else sources).append(path)
    jobs, errors = portfolio._discover(sources, suffixes=suffixes)
    archives, invalid = portfolio._discover(explicit_zip)
    shared, missing = portfolio._discover(roots, suffixes=MACRO_SUFFIXES)
    jobs = sorted(dict(shared + archives + jobs).items())
    progress.update(stage="scanning", total_sources=len(jobs))
    yield from errors + invalid + missing
    work = partial(_read_source, roots=roots, inspect=partial(inspect, audit_enabled=args.audit),
                   settings=settings, cache=cache, verbose=args.verbose)
    with portfolio.batch_xml_limit(args.max_xml_mb * 1024**2), ThreadPoolExecutor(args.jobs) as pool:
        futures = {pool.submit(work, job, previous=checkpoint.records.get(str(job[0]))): str(job[0]) for job in jobs}
        try:
            for future in as_completed(futures):
                source = futures.pop(future)
                record, origin = future.result()
                if origin != "resume":
                    checkpoint.append(source, **record)
                progress.update(rows=record["rows"], reused=origin in ("resume", "cache"))
        finally:
            for future in futures:
                future.cancel()
    # Assign private aliases in source order, independent of completion order and resume boundaries.
    progress.update(stage="aggregating")
    for path, _ in jobs:
        yield from checkpoint.records[str(path)]["rows"]
