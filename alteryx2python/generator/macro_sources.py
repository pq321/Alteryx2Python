"""Snapshot local macro configuration dependencies for generated Python."""

from __future__ import annotations

import hashlib
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PureWindowsPath
import re
from xml.etree import ElementTree as ET


_SCAN_MACRO_ROOTS = ContextVar("scan_macro_roots", default=None)
_EXPLICIT_MACRO_ROOTS = ContextVar("explicit_macro_roots", default=())
_LOCAL_MACRO_SOURCES = ContextVar("local_macro_sources", default=None)
_PACKAGE_MACRO_ROOTS = ContextVar("package_macro_roots", default=None)
_MACRO_LOOKUP_PATHS = ContextVar("macro_lookup_paths", default=None)
MACRO_SUFFIXES = frozenset({".yxmc", ".yxmcbatch"})


class MacroResolutionError(ValueError):
    code = "ambiguous_macro"

    def __init__(self, reference, candidates):
        self.reference = reference
        self.candidates = tuple(candidates)
        details = ", ".join(str(candidate) for candidate in candidates)
        super().__init__(f"Ambiguous macro reference {reference!r} matches multiple definitions: {details}")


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
def package_macro_roots(roots):
    token = _PACKAGE_MACRO_ROOTS.set((tuple(Path(root).resolve() for root in roots), {}))
    try:
        yield
    finally:
        _PACKAGE_MACRO_ROOTS.reset(token)


@contextmanager
def track_macro_lookups():
    paths = set()
    token = _MACRO_LOOKUP_PATHS.set(paths)
    try:
        yield paths
    finally:
        _MACRO_LOOKUP_PATHS.reset(token)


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


def _package_owner(base):
    package = _PACKAGE_MACRO_ROOTS.get()
    if package is None or not package[0]:
        return None
    directory = Path(base).resolve()
    return next((root for root in package[0] if directory.is_relative_to(root)), None)


def _package_macro_candidates(name, owner):
    _, indexes = _PACKAGE_MACRO_ROOTS.get()
    if owner not in indexes:
        index = {}
        for item in sorted(owner.rglob("*")):
            if item.suffix.casefold() in MACRO_SUFFIXES and item.is_file():
                index.setdefault(item.name.casefold(), []).append(item)
        indexes[owner] = index
    return indexes[owner].get(name.casefold(), ())


def _parent_independent_bindings(root):
    file_names = {"file", "filename", "inputfile", "outputfile", "filepath",
                  "attachment", "attachmentfile", "attachmentpath", "outputfilename", "inputfilename",
                  "inputpath", "outputpath", "sourcefile", "destinationfile", "templatefile",
                  "programname", "cmdprogramname"}
    directory_names = {"workingdir", "workingdirectory", "cmdworkingdir", "directory", "folder", "path", "basedir"}
    path_names = file_names | directory_names
    working_dirs = {"workingdir", "workingdirectory", "cmdworkingdir"}

    def key(name):
        return name.casefold().replace("_", "").replace("-", "")

    def absolute(value, *, selector=False):
        if selector:
            value = value.split("|||", 1)[0]
        value = value.strip()
        return (not re.search(r'[%$*?{}\[\]]', value)
                and (PureWindowsPath(value).is_absolute() or Path(value).is_absolute()))

    def has_working_dir(element):
        return any(key(child.tag) in working_dirs and (
            (child.text or "").strip() or any(value.strip() for value in child.attrib.values())
        ) for child in element.iter()) or any(
            key(attribute) in working_dirs and value.strip()
            for child in element.iter() for attribute, value in child.attrib.items()
        )

    pending = [(root, "")]
    while pending:
        element, inherited = pending.pop()
        tag = key(element.tag)
        named_binding = key(element.get("name", "")) if tag == "value" else ""
        kind = tag if tag in path_names else named_binding if named_binding in path_names else inherited
        if tag in {"multifile", "dynamicfilename"} and element.get("value", element.text or "").strip().casefold() not in {
                "", "false", "0"}:
            return False
        if tag in {"node", "event"}:
            plugin = element.find("GuiSettings")
            if ((plugin is not None and "runcommand" in plugin.get("Plugin", "").casefold())
                    or any(key(child.tag) == "cmdprogramname" for child in element)):
                if not has_working_dir(element):
                    return False
        if kind and (value := (element.text or "").strip()) and not absolute(value, selector=kind in file_names):
            return False
        for attribute, value in element.attrib.items():
            name = key(attribute)
            if name == "name" and named_binding in path_names:
                continue
            if kind and name in {"dynamic", "field", "isfield", "usedatafield", "expression", "binding", "parameter"} and value:
                if value.casefold() not in {"false", "0"}:
                    return False
            if kind and name in {"value", "name"}:
                name = kind
            if name in path_names and value and not absolute(value, selector=name in file_names):
                return False
        pending.extend((child, kind if key(child.tag) in {"value", "settings", "attachment"} else "")
                       for child in element)
    # A dynamic filename or a workflow action can replace an otherwise absolute
    # binding after the definition has been loaded.
    if any(key(item.tag) in {"dynamicinput", "dynamicoutput", "actions", "dynamicfilename"}
           and (len(item) or (item.text or "").strip() or item.attrib)
           for item in root.iter()):
        return False
    return True


def _package_definition_key(path, owner, tree=()):
    """Compare copies inside their owner without collapsing distinct relative bindings."""
    if path in tree or not path.is_relative_to(owner):
        return None
    data = path.read_bytes()
    root = ET.fromstring(data)
    dependencies = []
    for settings in root.iter("EngineSettings"):
        raw = settings.get("Macro")
        if not raw:
            continue
        relative = Path(raw.replace("\\", "/"))
        if PureWindowsPath(raw).anchor or relative.is_absolute() or re.search(r'[%$*?{}\[\]]', raw):
            return None
        candidates = ((base / relative).resolve() for base in (path.parent, owner))
        child = next((candidate for candidate in candidates if candidate.is_relative_to(owner)
                      and candidate.is_file()), None)
        if child is None or (identity := _package_definition_key(child, owner, (*tree, path))) is None:
            return None
        dependencies.append(identity)
    if not _parent_independent_bindings(root):
        dependencies.append(str(path.parent))
    return hashlib.sha256(data).hexdigest(), tuple(dependencies)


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
        package = _PACKAGE_MACRO_ROOTS.get()
        if (lookups := _MACRO_LOOKUP_PATHS.get()) is not None and not (
            package and any(selected.is_relative_to(root) for root in package[0])
        ):
            lookups.add(selected)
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
    absolute = path.is_absolute() or foreign_absolute
    direct_path = path if path.is_absolute() else Path(base) / path
    owner = _package_owner(base)
    if owner is not None:
        if not foreign_absolute and Path(os.path.abspath(direct_path)).is_relative_to(owner):
            if (direct := locate(direct_path)) and direct.is_relative_to(owner):
                return direct
        if not absolute and (owned_path := Path(os.path.abspath(owner / path))).is_relative_to(owner):
            if (owned_exact := locate(owned_path)) and owned_exact.is_relative_to(owner):
                return owned_exact
        candidates = _package_macro_candidates(windows.name, owner) if absolute or path.name == str(path) else ()
        owned = tuple(dict.fromkeys(match for candidate in candidates
                                    if (match := locate(candidate)) is not None and match.is_relative_to(owner)))
        if owned:
            if len(owned) > 1:
                try:
                    keys = {_package_definition_key(candidate, owner) for candidate in owned}
                except (OSError, ET.ParseError):
                    keys = {None}
                if len(keys) != 1 or None in keys:
                    raise MacroResolutionError(raw, owned)
            return owned[0]

    direct = None if foreign_absolute else locate(direct_path)
    if direct is not None:
        return direct
    if absolute:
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
