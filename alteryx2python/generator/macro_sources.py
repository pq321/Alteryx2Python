"""Snapshot local macro configuration dependencies for generated Python."""

from __future__ import annotations

import hashlib
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PureWindowsPath
from xml.etree import ElementTree as ET


_SCAN_MACRO_ROOTS = ContextVar("scan_macro_roots", default=None)
_EXPLICIT_MACRO_ROOTS = ContextVar("explicit_macro_roots", default=())
_LOCAL_MACRO_SOURCES = ContextVar("local_macro_sources", default=None)
MACRO_SUFFIXES = frozenset({".yxmc", ".yxmcbatch"})


class MacroResolutionError(ValueError):
    code = "ambiguous_macro"

    def __init__(self, reference, candidates):
        self.reference = reference
        self.candidates = tuple(candidates)
        details = ", ".join(str(candidate) for candidate in candidates)
        super().__init__(f"Ambiguous macro reference {reference!r} matches multiple external files: {details}")


@contextmanager
def local_macro_sources(directory, stage_source):
    """Keep UNC macro XML local and retain the original base for relative calls."""
    token = _LOCAL_MACRO_SOURCES.set((directory, stage_source, {}, {}))
    try:
        yield
    finally:
        _LOCAL_MACRO_SOURCES.reset(token)


@contextmanager
def portfolio_macro_roots(roots):
    installed = [path for path in _installed_macro_roots() if not str(path).startswith(("\\\\", "//"))]
    token = _SCAN_MACRO_ROOTS.set(tuple(dict.fromkeys(Path(os.path.abspath(path)) for path in (*roots, *installed))))
    try:
        yield
    finally:
        _SCAN_MACRO_ROOTS.reset(token)


@contextmanager
def explicit_macro_roots(roots):
    token = _EXPLICIT_MACRO_ROOTS.set(tuple(roots))
    try:
        yield
    finally:
        _EXPLICIT_MACRO_ROOTS.reset(token)


def _installed_macro_roots():
    if parent := os.environ.get("PROGRAMDATA"):
        macros = Path(parent) / "Alteryx" / "DataProducts" / "AddOnData" / "Macros"
        yield macros
        yield macros / "CREW Macros" / "Macros"
        for folder in sorted(macros.glob("*")):
            if folder.is_dir() and any(path.suffix.casefold() in MACRO_SUFFIXES for path in folder.glob("*")):
                yield folder
    if parent := os.environ.get("APPDATA"):
        yield Path(parent) / "Alteryx" / "Macros"
    bins = []
    if directory := os.environ.get("ALTERYX_INSTALL_DIR"):
        install = Path(os.path.expandvars(directory.strip().strip('"')))
        bins.extend((install, install / "bin"))
    for name in ("APPDATA", "PROGRAMDATA", "LOCALAPPDATA"):
        if parent := os.environ.get(name):
            engine = Path(parent) / "Alteryx" / "Engine"
            for info in sorted(engine.glob("*/InstallInfo.xml"), reverse=True):
                try:
                    settings = ET.parse(info).getroot()
                except (OSError, ET.ParseError):
                    continue
                if directory := (settings.findtext("./InstallDir64") or "").strip():
                    install = Path(os.path.expandvars(directory.strip('"')))
                    bins.extend((install, install / "bin"))
    for name in ("ProgramFiles", "LOCALAPPDATA"):
        if parent := os.environ.get(name):
            bins.append(Path(parent) / "Alteryx" / "bin")
    bins.append(Path("D:/Alteryx/bin"))
    for folder in dict.fromkeys(bins):
        yield folder / "RuntimeData" / "Macros"
        yield folder / "HtmlPlugins"


def _binding_base(base):
    return os.path.normcase(os.path.abspath(base))


def resolve_macro_path(raw, base, embedded=(), *, bindings=None):
    if bindings:
        if selected := bindings.get(_binding_base(base), {}).get(raw):
            if selected not in embedded:
                raise ValueError(f"Embedded macro resolution for {raw!r} is missing its snapshot")
            return Path(selected)
    roots = _SCAN_MACRO_ROOTS.get()
    local = _LOCAL_MACRO_SOURCES.get()
    if local is not None:
        directory, stage_source, staged, original_dirs = local
        base = original_dirs.get(Path(base), base)
    path = Path(raw.replace("\\", "/"))
    windows = PureWindowsPath(raw)
    if roots is not None and path.suffix.lower() not in MACRO_SUFFIXES:
        return None

    def locate(candidate):
        if roots is not None and not any(Path(os.path.abspath(candidate)).is_relative_to(root) for root in roots):
            return None
        if local is not None and candidate in staged:
            return staged[candidate]
        selected = candidate.resolve()
        if roots is not None and not any(selected.is_relative_to(root) for root in roots):
            return None
        if str(selected) in embedded:
            return selected
        if selected.is_file():
            if local is not None and str(selected).startswith(("\\\\", "//")):
                if selected not in staged:
                    key = hashlib.sha256(os.fsencode(selected.parent)).hexdigest()
                    staged[selected] = stage_source(selected, directory / key)
                    original_dirs[staged[selected].parent] = selected.parent
                staged[candidate] = staged[selected]
                return staged[selected]
            return selected

    foreign_absolute = bool(windows.drive and not path.is_absolute())
    direct = None if foreign_absolute else locate(path if path.is_absolute() else Path(base) / path)
    if direct is not None:
        return direct
    if path.is_absolute() or foreign_absolute:
        matches = tuple(dict.fromkeys(match for root in _EXPLICIT_MACRO_ROOTS.get()
                                     if (match := locate(root / windows.name)) is not None))
        if len(matches) > 1:
            raise MacroResolutionError(raw, matches)
        return matches[0] if matches else None
    if roots is None:
        return next((match for root in _installed_macro_roots() if (match := locate(root / path)) is not None), None)
    matches = tuple(dict.fromkeys(
        match for root in roots if (match := locate(root / path)) is not None
    ))
    if len(matches) > 1:
        raise MacroResolutionError(raw, matches)
    if matches:
        return matches[0]
    return None


def ordered_macro_outputs(root):
    """Accept an explicit contract or an independently inspected macro fingerprint."""
    import hashlib
    canonical = ET.canonicalize(ET.tostring(root, encoding='unicode'), strip_text=True)
    known = {'d7b8752d20427d7280203de7c8591a2f3aeb9d5f18c5581f8c5ae7c88e80183d'}
    if root.findtext('Properties/MetaInfo/MigrationContract') != 'ordered-outputs-v1' and hashlib.sha256(canonical.encode()).hexdigest() not in known:
        return []
    return [node.findtext('Properties/Configuration/Name', 'Output') for node in root.iter('Node')
            if node.find('GuiSettings') is not None and 'MacroOutput' in node.find('GuiSettings').get('Plugin', '')]


def attach_macro_ordering(workflow, embedded, *, bindings=None, tolerate_unreadable=False):
    for node in workflow.nodes:
        if not node.tool_type.startswith('Macro_'):
            continue
        cfg = node.config.get('normalized', node.config)
        path = resolve_macro_path(cfg.get('macro_path', ''), cfg.get('base_dir', '.'), embedded, bindings=bindings)
        if path is not None:
            try:
                root = ET.fromstring(embedded[str(path)]) if str(path) in embedded else ET.parse(path).getroot()
            except (OSError, ET.ParseError):
                if tolerate_unreadable:
                    continue
                raise
            outputs = ordered_macro_outputs(root)
            if outputs:
                node.metadata['ordered_macro_outputs'] = outputs


def collect_macro_sources(workflow, *, snapshot_bindings=None):
    from alteryx2python.tools.crew_macros import crew_macro_type

    sources, missing = {}, []
    embedded = workflow.metadata.get("embedded_macros", {})
    bindings = workflow.metadata.get("embedded_macro_bindings", {})

    def visit(raw, base):
        if crew_macro_type(raw):
            return
        selected = resolve_macro_path(raw, base, embedded, bindings=bindings)
        if selected is None:
            missing.append(str(base / raw))
            return
        key = str(selected)
        if snapshot_bindings is not None:
            snapshot_bindings.setdefault(_binding_base(base), {})[raw] = key
        if key in sources:
            return
        root = ET.fromstring(embedded[key]) if key in embedded else ET.parse(selected).getroot()
        sources[key] = ET.tostring(root, encoding="unicode")
        for settings in root.iter("EngineSettings"):
            if settings.get("Macro"):
                visit(settings.get("Macro"), selected.parent)

    for node in workflow.nodes:
        config = node.config.get("normalized", {})
        if config.get("macro_path"):
            visit(
                str(config["macro_path"]),
                Path(str(config.get("base_dir", Path(workflow.source_file).parent))),
            )
    return sources, missing


def fingerprint_macro_sources(workflow):
    """Compare package and loose definitions by the contents of resolved dependencies."""
    import hashlib

    try:
        sources, missing = collect_macro_sources(workflow)
    except (OSError, ValueError, ET.ParseError):
        return None
    if missing:
        return None
    return tuple(hashlib.sha256(source.encode("utf-8")).hexdigest() for source in sources.values())
