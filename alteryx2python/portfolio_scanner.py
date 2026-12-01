"""Offline batch inventory of Alteryx workflows, apps and macro definitions."""
from __future__ import annotations

import os
import posixpath
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PureWindowsPath

from alteryx2python._portfolio_analysis import Gap, Observation, scan_error, scan_xml, support_for, system_macro
from alteryx2python._portfolio_assets import ARCHIVE_TYPES, Asset, discover, filesystem_path, scan_asset

DEFAULT_WORKERS = min(8, (os.cpu_count() or 1) + 2)
MIGRATION_TYPES = frozenset({".yxmd", ".yxwz"})


@dataclass(frozen=True)
class Portfolio:
    observations: list[Observation]
    archives: list[Asset]
    blockers: dict[Asset, dict[Gap, bool]]
    macro_reach: dict[Asset, set[Asset]]

    @property
    def unique(self):
        return [record for record in self.observations if record.duplicate_of is None]

    @property
    def workflows(self):
        return [record for record in self.unique if record.asset.kind in MIGRATION_TYPES]

    def wave(self, record: Observation) -> int:
        blockers = self.blockers[record.asset]
        if not blockers:
            return 1
        implementation_gaps = sum(gap.category != "environment" for gap in blockers)
        return 3 if any(blockers.values()) or implementation_gaps > 3 else 2


def _archive_key(asset):
    return (asset.path, asset.member.casefold())


def _mark_duplicates(records):
    packaged = defaultdict(list)
    for record in records:
        asset = record.asset
        if asset.member and not record.error:
            packaged[asset.path.parent, asset.path.stem.casefold()].append(record)

    for record in records:
        asset = record.asset
        if asset.member or record.error:
            continue
        siblings = packaged.get((asset.path.parent, asset.path.stem.casefold()), ())
        candidates = [entry for entry in siblings if entry.asset.kind == asset.kind]
        for directory in asset.path.parents:
            bundle = packaged.get((directory.parent, directory.name.casefold()), ())
            relative = asset.path.relative_to(directory).as_posix().casefold()
            candidates.extend(entry for entry in bundle if (
                entry.asset.member.casefold() == relative
                or entry.asset.member.casefold().endswith("/" + relative)
            ))
        matches = [entry for entry in candidates if entry.fingerprint == record.fingerprint]
        if matches:
            # Prefer the YXZP provenance over a generic ZIP when both are supplied.
            record.duplicate_of = min(matches, key=lambda entry: (
                entry.asset.source != "yxzp", entry.asset.label
            )).asset


class _MacroIndex:
    def __init__(self, records):
        self.records = {record.asset: record for record in records}
        self.raw = {}
        self.members = {}
        self.packaged_names = defaultdict(list)
        for asset in self.records:
            if asset.kind != ".yxmc" or asset.occurrence > 1:
                continue
            if asset.member:
                if _archive_key(asset) in self.members:
                    continue
                self.members[_archive_key(asset)] = asset
                parts = asset.member.casefold().split("/")
                if "_externals" in parts[:-1]:
                    self.packaged_names[asset.path, parts[-1]].append(asset)
            else:
                self.raw[self._raw_key(asset.path)] = asset

    @staticmethod
    def _raw_key(path):
        return os.path.normcase(os.path.abspath(path))

    def find(self, caller, reference):
        target = None
        path = PureWindowsPath(reference)
        if caller.member:
            if not path.anchor:
                joined = posixpath.normpath(posixpath.join(posixpath.dirname(caller.member), path.as_posix()))
                target = self.members.get((caller.path, joined.casefold()))
            if target is None:
                packed = self.packaged_names.get((caller.path, path.name.casefold()), ())
                if len(packed) == 1:
                    target = packed[0]
                elif packed:
                    return None, "ambiguous_packaged"
        elif not path.anchor or path.is_absolute() or Path(reference).is_absolute():
            native = reference.replace("\\", os.sep)
            target = self.raw.get(self._raw_key(caller.path.parent / native))
        if target is None:
            return None, "external_missing"
        if not target.member:
            location = "raw"
        elif "_externals" in target.member.casefold().split("/")[:-1]:
            location = "packaged_externals"
        else:
            location = "packaged"
        return target, location

    def resolve_calls(self, result):
        for call in result.macro_calls:
            reference = call["reference"]
            target, location = self.find(result.asset, reference)
            official = None if target else system_macro(reference)
            name = reference.replace("\\", "/")
            if official:
                call.update(category="system", name=official, location="system")
                if not all(support_for(official)[1:]):
                    result.block("tool", official)
                continue

            if target:
                definition = self.records[target]
                canonical = definition.duplicate_of or target
                result.macro_links.add(canonical)
                call["target"] = canonical.label
                if canonical.member:
                    # Coalesce copies of one shared packaged definition across archives.
                    fingerprint = self.records[canonical].fingerprint
                    key = f"{PureWindowsPath(name).name.casefold()} [{fingerprint[:16]}]" if fingerprint else canonical.label
                else:
                    key = canonical.label
            else:
                key = posixpath.normpath(name).casefold()
                result.block("macro", key, complex=location == "ambiguous_packaged")
            call.update(category="custom", name=key, location=location)


def _macro_closure(asset, index):
    visited = set()
    visiting = set()
    cycle = False
    # Keeping iterators on the stack supports heavily nested portfolios.
    stack = [(asset, iter(index.records[asset].macro_links))]
    visiting.add(asset)
    while stack:
        current, children = stack[-1]
        child = next(children, None)
        if child is None:
            visiting.remove(current)
            visited.add(current)
            stack.pop()
        elif child in visiting:
            cycle = True
        elif child not in visited:
            visiting.add(child)
            stack.append((child, iter(index.records[child].macro_links)))
    return visited - {asset}, cycle


def _finalize(records, archives):
    _mark_duplicates(records)
    index = _MacroIndex(records)
    for record in records:
        index.resolve_calls(record)
    blockers, reachable = {}, {}
    for record in records:
        asset = record.asset
        content = record.duplicate_of or asset
        closure, cycle = _macro_closure(content, index)
        reachable[asset] = closure
        gaps = {}
        for member in (*closure, content):
            for gap, complex_gap in index.records[member].blockers.items():
                gaps[gap] = gaps.get(gap, False) or complex_gap
        if cycle:
            gaps[Gap("macro_structure", "cycle")] = True
        blockers[asset] = gaps
    return Portfolio(records, archives, blockers, reachable)


def scan_portfolio(paths, *, workers=DEFAULT_WORKERS, keep_extracted=None, zip_encoding=None,
                   progress=None, exclude=()) -> Portfolio:
    """Scan paths and resolve custom macros using only workflow assets in scope."""
    if workers < 1:
        raise ValueError("workers must be at least 1")
    if keep_extracted is not None:
        keep_extracted = Path(os.path.abspath(keep_extracted))
        exclude = (*exclude, keep_extracted)

    candidates, errors = discover(paths, exclude=exclude)
    archives = [Asset(path) for path in candidates if path.suffix.lower() in ARCHIVE_TYPES]
    if keep_extracted is not None and archives:
        keep_extracted = filesystem_path(keep_extracted)
        keep_extracted.mkdir(parents=True, exist_ok=True)

    records = [scan_error(asset, error) for asset, error in errors]
    inspect_asset = partial(scan_asset, keep_extracted=keep_extracted, scan_xml=scan_xml,
                            scan_error=scan_error, encoding=zip_encoding)
    if progress:
        progress(0, len(candidates))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        tasks = [executor.submit(inspect_asset, path) for path in candidates]
        for done, task in enumerate(as_completed(tasks), 1):
            records.extend(task.result())
            if progress:
                progress(done, len(candidates))
    records.sort(key=lambda row: (row.asset.label.casefold(), row.asset.label))
    return _finalize(records, archives)
