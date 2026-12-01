"""Inventory tools from the selected Designer installation's static registrations."""

from __future__ import annotations

from collections import Counter
from configparser import ConfigParser
from pathlib import Path, PureWindowsPath
import re
import shutil
from struct import unpack
import subprocess
from typing import Any
import xml.etree.ElementTree as ET

from alteryx2python.parser.tool_catalog import catalog_entry_for_plugin
from alteryx2python.parser.xml_parser import _normalize_macro_tool_type, _normalize_tool_type

from .runner import file_hash

_BUILTINS = frozenset(
    f"AlteryxGuiToolkit.{name}.{name}"
    for name in ("TextBox", "HtmlBox", "ToolContainer", "ControlContainer")
)
_MANAGED_DECLARATION = re.compile(
    r"(?m)^(?P<indent>\t*)(?:namespace (?P<namespace>[\w.]+)[;\n]"
    r"|(?P<modifiers>(?:(?:public|internal|protected|private|abstract|sealed|partial|static|unsafe|new) )*)"
    r"(?P<kind>class|interface) (?P<name>\w+)(?:<[^\n>]+>)?(?: : (?P<bases>[^\n]+))?)"
)
_ENGINE_ENTRY = re.compile(r'new EntryPoint\("([^"\n]+)",\s*"([^"\n]+)"\)')


def _is_managed_dll(path: Path) -> bool:
    """An ECMA-335 image has a nonempty CLR directory in its PE header."""
    with path.open("rb") as stream:
        if stream.read(2) != b"MZ":
            return False
        stream.seek(60)
        offset = stream.read(4)
        if len(offset) != 4:
            return False
        stream.seek(unpack("<I", offset)[0])
        header = stream.read(26)
        if not header.startswith(b"PE\0\0") or len(header) != 26:
            return False
        optional_magic = unpack("<H", header[24:])[0]
        directory_offset = {0x10B: 96, 0x20B: 112}.get(optional_magic)
        if directory_offset is None:
            return False
        stream.seek(directory_offset - 2 + 14 * 8, 1)
        directory = stream.read(8)
        return len(directory) == 8 and all(unpack("<II", directory))


def _managed_types(source: str, assembly: Path) -> dict[str, dict[str, Any]]:
    declarations = list(_MANAGED_DECLARATION.finditer(source))
    boundaries = [len(source)] * len(declarations)
    scope_stack: list[int] = []
    for index, declaration in enumerate(declarations):
        indent = len(declaration["indent"])
        while scope_stack and len(declarations[scope_stack[-1]]["indent"]) >= indent:
            boundaries[scope_stack.pop()] = declaration.start()
        scope_stack.append(index)

    types = {}
    namespace = ""
    namespace_indent = 0
    for index, declaration in enumerate(declarations):
        indent = len(declaration["indent"])
        if declaration["namespace"]:
            namespace = declaration["namespace"]
            namespace_indent = indent + (source[declaration.end() - 1] != ";")
            continue
        if indent != namespace_indent:
            continue
        full_name = ".".join(filter(None, (namespace, declaration["name"])))
        types[full_name] = {
            "bases": [base.strip() for base in (declaration["bases"] or "").split(",")],
            "concrete": declaration["kind"] == "class" and not (
                {"abstract", "static"} & set(declaration["modifiers"].split())
            ),
            "bindings": _ENGINE_ENTRY.findall(source, declaration.end(), boundaries[index]),
            "assembly": assembly,
        }
    return types


def _managed_registrations(bin_dir: Path, issues: list[dict]) -> list[tuple]:
    toolkit = bin_dir / "AlteryxGuiToolkit.dll"
    assemblies = [*sorted((bin_dir / "Plugins").glob("*.dll"))]
    if toolkit.is_file():
        assemblies.append(toolkit)
    assemblies = [path for path in assemblies if _is_managed_dll(path)]
    inspector = shutil.which("ilspycmd")
    if not inspector:
        if assemblies:
            issues.append({"kind": "managed", "error": "ilspycmd is unavailable"})
        return []

    types = {}
    for assembly in assemblies:
        try:
            decompiled = subprocess.run(
                [inspector, "--disable-updatecheck", "-r", str(bin_dir),
                 "-r", str(bin_dir / "Plugins"), str(assembly)],
                text=True, encoding="utf-8", errors="replace",
                capture_output=True, check=True, timeout=90,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            issues.append({
                "kind": "managed",
                "path": assembly.relative_to(bin_dir.parent).as_posix(),
                "error": type(exc).__name__,
            })
            continue
        types.update(_managed_types(decompiled.stdout, assembly))

    roots = {"AlteryxGuiToolkit.Plugins.IPlugin", "AlteryxGuiToolkit.Plugins.IPlugin_AnalyticApp"}
    derived = roots | _BUILTINS
    by_short_name: dict[str, list[str]] = {}
    for name in types.keys() | roots:
        by_short_name.setdefault(name.rsplit(".", 1)[-1], []).append(name)
    # Resolve bases within their namespace first. Use an unqualified global
    # name only when the inspected assemblies identify it unambiguously.
    ancestors = {}
    for name, info in types.items():
        namespace = name.rpartition(".")[0]
        bases = []
        for base in info["bases"]:
            candidates = by_short_name.get(base, [])
            qualified = f"{namespace}.{base}"
            if base in types or base in roots:
                bases.append(base)
            elif qualified in types:
                bases.append(qualified)
            elif len(candidates) == 1:
                bases.append(candidates[0])
        ancestors[name] = bases

    def inherits(name: str, targets: set[str], visited: set[str]) -> bool:
        if name in targets:
            return True
        if name in visited:
            return False
        visited.add(name)
        return any(inherits(base, targets, visited) for base in ancestors.get(name, ()))

    registered = []
    for name, info in types.items():
        if not info["concrete"]:
            continue
        assembly = info["assembly"]
        if assembly == toolkit:
            if name not in _BUILTINS and not inherits(
                name, {"AlteryxGuiToolkit.Plugins.IPlugin_AnalyticApp"}, set(),
            ):
                continue
            kind = "builtin"
        else:
            if not inherits(name, derived, set()):
                continue
            kind = "managed"
        bindings = info["bindings"]
        if not bindings:
            bindings = [
                binding for base in ancestors[name] if base in types
                for binding in types[base]["bindings"]
            ]
        registered.append((name, assembly, kind, bindings))
    return registered


def installed_inventory(alteryx_root: Path) -> dict[str, Any]:
    """Collect the installed raw plugin IDs and preserve their evidence sources."""
    install = Path(alteryx_root).resolve()
    if install.name.casefold() == "bin":
        install = install.parent
    bin_dir = install / "bin"
    if not bin_dir.is_dir():
        raise ValueError(f"Alteryx installation bin directory is missing: {bin_dir}")

    tools: dict[str, dict[str, Any]] = {}
    sources: dict[Path, str] = {}
    issues: list[dict] = []

    def add(plugin_id: str, path: Path, kind: str, *, name="", category="", feature="") -> dict:
        key = plugin_id.casefold()
        if key not in tools:
            if plugin_id.lower().endswith(".yxmc"):
                tool_type = _normalize_macro_tool_type(PureWindowsPath(plugin_id).name)
            else:
                tool_type = _normalize_tool_type(plugin_id)
            tools[key] = {
                "plugin_id": plugin_id, "tool_type": tool_type,
                "name": "", "category": "", "registration": "unconfirmed",
                "engine_bindings": [], "sources": [],
                "deprecated": False, "suppressed": False, "feature": "",
            }
        row = tools[key]
        if kind != "palette":
            row["registration"] = kind
        if name:
            row["name"] = name
        if category:
            row["category"] = category
        if feature:
            row["feature"] = feature
        if path not in sources:
            sources[path] = file_hash(path)
        reference = {
            "kind": kind,
            "path": path.relative_to(install).as_posix(),
            "sha256": sources[path],
        }
        if reference not in row["sources"]:
            row["sources"].append(reference)
        return row

    def read_xml(path: Path) -> ET.Element | None:
        try:
            return ET.parse(path).getroot()
        except (OSError, ET.ParseError) as exc:
            issues.append({
                "kind": "xml",
                "path": path.relative_to(install).as_posix(),
                "error": type(exc).__name__,
            })
            return None

    settings = bin_dir / "RuntimeData" / "DefaultSettings.xml"
    palette = read_xml(settings)
    if palette is not None:
        for node in palette.findall("./ToolBox/NodesV5/Node[@MergeId]"):
            add(node.attrib["MergeId"], settings, "palette",
                name=node.get("Description", ""), category=node.findtext("Group", ""))
        for node in palette.findall("./ToolBox/DeprecatedNodes/Node[@MergeId]"):
            row = add(node.attrib["MergeId"], settings, "palette")
            row["deprecated"] = node.get("IsDeprecated", "").casefold() == "true"
            row["suppressed"] = node.get("IsSuppressed", "").casefold() == "true"

    html_plugins = bin_dir / "HtmlPlugins"
    for manifest in sorted(html_plugins.glob("*/*.xml")):
        root = read_xml(manifest)
        if root is None or root.tag != "AlteryxJavaScriptPlugin":
            continue
        row = add(
            manifest.parent.name, manifest, "html",
            name=root.findtext("./Properties/MetaInfo/Name", ""),
            category=root.findtext("./Properties/MetaInfo/CategoryName", ""),
            feature=root.get("Feature", ""),
        )
        engine = root.find("EngineSettings")
        if engine is not None:
            _add_binding(row, engine.get("EngineDll"), engine.get("EngineDllEntryPoint"))

    for macro_root in (bin_dir / "RuntimeData" / "Macros", html_plugins):
        for macro in sorted(macro_root.rglob("*.yxmc")):
            relative = macro.relative_to(macro_root)
            if any(part.casefold() == "supporting_macros" for part in relative.parts[:-1]):
                continue
            root = read_xml(macro)
            if root is None or root.tag != "AlteryxDocument":
                continue
            metadata = root.find("./Properties/MetaInfo")
            if metadata is None:
                continue
            add(
                str(PureWindowsPath(relative)), macro, "macro",
                name=metadata.findtext("Name", ""),
                category=metadata.findtext("CategoryName", ""),
            )

    for plugin_id, assembly, kind, bindings in _managed_registrations(bin_dir, issues):
        row = add(plugin_id, assembly, kind)
        for dll, entry in bindings:
            _add_binding(row, dll, entry)

    rows = sorted(tools.values(), key=lambda row: row["plugin_id"].casefold())
    for row in rows:
        catalog = catalog_entry_for_plugin(row["plugin_id"])
        if not row["name"]:
            row["name"] = catalog.display_name if catalog else row["tool_type"]
            row["name_source"] = "catalog" if catalog else "normalized_tool_type"
        if not row["category"] and catalog:
            row["category"] = catalog.category
            row["category_source"] = "catalog"

    registrations = Counter(row["registration"] for row in rows)
    confirmed = [row for row in rows if row["registration"] != "unconfirmed"]
    info_path = install / "Settings" / "InstallInfo.ini"
    version_info = ConfigParser(interpolation=None)
    version_info.read(info_path, encoding="utf-8-sig")
    return {
        "alteryx_root": str(install),
        "scope": "static_installation",
        "installer_name": version_info.get("Settings", "InstallerName", fallback=None),
        "patch_version": version_info.get("Settings", "PatchVersion", fallback=None),
        "version_evidence": (
            {"path": info_path.relative_to(install).as_posix(), "sha256": file_hash(info_path)}
            if info_path.is_file() else None
        ),
        "registration_counts": dict(sorted(registrations.items())),
        "installed_plugin_ids": len(confirmed),
        "installed_tool_types": len({row["tool_type"] for row in confirmed}),
        "issues": issues,
        "tools": rows,
    }


def _add_binding(row: dict, dll: str | None, entry: str | None) -> None:
    if dll and entry:
        binding = {"engine_dll": dll, "entry_point": entry}
        if binding not in row["engine_bindings"]:
            row["engine_bindings"].append(binding)
