"""Deploy existing generated packages through thin platform notebooks."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import tomllib
from inspect import getsource
from pathlib import Path, PurePosixPath, PureWindowsPath
from textwrap import dedent, indent
from typing import Any
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from alteryx2python.tools.delivery import command_delay_seconds
from alteryx2python.tools.table_files import logical_file_key, output_file_reference, source_path_key


PLATFORMS = ("fabric", "databricks")
FILES_ROOT = "/lakehouse/default/Files"
TABLES_ROOT = "/lakehouse/default/Tables"
VOLUME_ROOT = "/Volumes/main/default/files"
_PACKAGE_FILES = {"pipeline.py", "runner.py", "config.yaml"}
_PACKAGE_INIT = "from .pipeline import transform\nfrom .runner import run_pipeline\n"
_PROFILE_PARAMETERS = {
    "fabric": {"FILES_ROOT": "files_root", "TABLES_ROOT": "tables_root"},
    "databricks": {"VOLUME_ROOT": "volume_root", "CATALOG": "catalog", "SCHEMA": "schema"},
}
_DEFAULT_OPTIONS = {
    "fabric": {"workspace": "", "lakehouse": "", "files_root": FILES_ROOT, "tables_root": TABLES_ROOT,
               "default_format": "files"},
    "databricks": {"catalog": "main", "schema": "default", "volume_root": VOLUME_ROOT,
                   "default_format": "volumes"},
}
_COMMON_OPTIONS = {"input_subdir": "", "output_subdir": "", "write_mode": "overwrite"}
_ADAPTERS = {"fabric": "fabric_onelake", "databricks": "databricks"}
_WINDOWS_PATH = re.compile(r"^[A-Za-z]:[\\/]|^\\\\[^\\]+\\")
_REQUIRED_INPUTS_DOC = "REQUIRED_INPUTS.md"
_VERSION = re.compile(
    r"(?:[1-9][0-9]*!)?(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))*"
    r"(?:(?:a|b|rc)(?:0|[1-9][0-9]*))?(?:\.post(?:0|[1-9][0-9]*))?"
    r"(?:\.dev(?:0|[1-9][0-9]*))?(?:\+[a-z0-9]+(?:\.[a-z0-9]+)*)?"
)


def is_generated_package(path: Path) -> bool:
    return all((path / name).is_file() for name in _PACKAGE_FILES)


def _validate_package(path: Path) -> None:
    if not is_generated_package(path):
        raise ValueError(f"Expected a generated Python package with pipeline.py, runner.py and config.yaml: {path}")


def _validate_platform(platform: str) -> None:
    if platform not in PLATFORMS:
        raise ValueError(f"platform must be 'fabric' or 'databricks': {platform!r}")


def _storage_format(platform: str, storage_mode: str | None) -> str:
    default = _DEFAULT_OPTIONS[platform]["default_format"]
    if storage_mode is not None and storage_mode not in {default, "delta"}:
        raise ValueError(f"{platform} storage_mode must be {default!r} or 'delta'")
    return storage_mode or default


def _json_object(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected a configuration object in {path}")
    return data


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _flat_filename(value: str, *, preserve_selector: bool = False) -> str:
    raw, separator, selector = value.partition("|||")
    filename = PureWindowsPath(raw).name or PurePosixPath(raw).name
    return filename + (separator + selector if preserve_selector else "")


def _operation_delay(entry: dict[str, Any]) -> int | float | None:
    if entry.get("output_file"):
        return None
    return command_delay_seconds(entry.get("program_name", ""), entry.get("arguments", ""))


def _source_config(package: Path) -> dict[str, Any]:
    config = _json_object(package / "config.yaml")
    toml = package / "config.toml"
    if toml.is_file():
        standalone = tomllib.loads(toml.read_text(encoding="utf-8-sig"))
        differences = sorted(
            key for key in (config.keys() | standalone.keys()) - {"profile"}
            if config.get(key, {}) != standalone.get(key, {})
        )
        if differences:
            raise ValueError(f"config.toml and config.yaml disagree in: {', '.join(differences)}")
    return config


def _file_parameter_keys(config: dict[str, Any], manifest: dict[str, Any]) -> set[str]:
    return set(manifest.get("file_parameters", ())) | {
        entry["parameter"] for section in ("inputs", "outputs", "operations")
        for entry in config.get(section, {}).values() if entry.get("parameter")
    }


def _apply_case_config(config: dict[str, Any], case_config: Path, manifest: dict[str, Any]) -> None:
    replay = _json_object(case_config)
    parameters = config.get("parameters", {})
    file_parameters = _file_parameter_keys(config, manifest)
    for key, value in replay.get("parameters", {}).items():
        if key in parameters and key not in file_parameters:
            parameters[key] = value
    for key, entry in replay.get("outputs", {}).items():
        output = config.get("outputs", {}).get(key, {})
        if output.get("format") == "excel" and isinstance(seed := entry.get("initial_workbook"), str) and seed:
            raw, sep, selector = seed.partition("|||")
            if not (Path(raw).is_absolute() or PureWindowsPath(raw).is_absolute()):
                raw = str((case_config.resolve().parent / raw.replace(chr(92), "/")).resolve())
            output["initial_workbook"] = raw + sep + selector


def _blob_has_inventory(entry: dict[str, Any]) -> bool:
    options = entry.get("options") or []
    blob = entry.get("blob_config", {})
    return bool(any(options[1:2]) or blob.get("modify_filename_field") or blob.get("modify_field"))


def _mount_inputs(config: dict[str, Any]) -> tuple[list[dict[str, Any]], set[str]]:
    parameters = config.get("parameters", {})
    bindings = []
    inventory = []

    def bind(container, field, key, kind, *, sheet=None, recursive=False, directory=False, pattern=None):
        if not (value := container.get(field) if isinstance(container, dict) else container[field]):
            return
        raw, sep, selector = value.partition("|||")
        path = posixpath.normpath(raw.replace(chr(92), "/"))
        parent = path if directory else (posixpath.dirname(path) or ".")
        bindings.append((container, field, key, kind, value, path, parent, sep, selector,
                         sheet, recursive, directory, pattern))

    for key, entry in config.get("inputs", {}).items():
        if entry.get("generated_from_output"):
            entry["path"] = _flat_filename(entry["path"])
            continue
        param = entry.get("parameter")
        target, field = (parameters, param) if parameters.get(param) else (entry, "path")
        bind(target, field, key, entry.get("format"), sheet=entry.get("sheet_name"),
             recursive=entry.get("search_subdirs", False))
        if target is parameters:
            entry["path"] = _flat_filename(entry["path"])
        entry.pop("external_path", None)
    for key, entry in config.get("outputs", {}).items():
        bind(entry, "initial_workbook", key, "workbook seed")
    for key, entry in config.get("operations", {}).items():
        if key.startswith("directory_"):
            bind(entry, "directory", key, "Directory", directory=True, pattern=entry.get("file_spec", "*"),
                 recursive=entry.get("include_subdirs", False))
        elif key.startswith("dynamic_input_"):
            param = entry.get("parameter")
            target, field = (parameters, param) if parameters.get(param) else (entry, "template")
            bind(target, field, key, "DynamicInput template")
            if target is parameters:
                entry["template"] = _flat_filename(entry["template"], preserve_selector=True)
            inventory.append(key)
        elif key.startswith("blob_input_"):
            options = entry.get("options") or []
            if options:
                bind(options, 0, key, "BlobInput")
            blob = entry.get("blob_config", {})
            bind(blob, "file_name", key, "BlobInput")
            if _blob_has_inventory(entry):
                inventory.append(key)

    parents = {binding[6].casefold() for binding in bindings}
    names: dict[str, set[str]] = {}
    grouped = set()
    recursive_roots = set()
    for _, _, key, kind, _, path, parent, _, _, _, recursive, directory, _ in bindings:
        identity = parent.casefold()
        name = posixpath.basename(path)
        if not directory:
            names.setdefault(name.casefold(), set()).add(identity)
        if len(parents) > 1 and (directory or any(c in name for c in "*?") or key in inventory):
            grouped.add(identity)
        if recursive:
            recursive_roots.add(identity)
    for owners in names.values():
        if len(owners) > 1:
            grouped.update(owners)

    directories: dict[str, str] = {}
    for parent in sorted(grouped, key=lambda path: (path.count("/"), path)):
        label = re.sub(r"[^a-z0-9_-]+", "-", posixpath.basename(parent)).strip("-") or "source"
        folder = f"{label}-{hashlib.sha256(parent.encode()).hexdigest()[:12]}"
        while folder.casefold() in names:
            folder += "-dir"
        directories[parent] = folder
    # A recursive scan must still see configured files inside its source tree.
    for parent in sorted(parents, key=lambda path: (path.count("/"), path)):
        ancestors = [root for root in recursive_roots if root in directories and parent.startswith(root.rstrip("/") + "/")]
        if ancestors:
            root = min(ancestors, key=len)
            directories[parent] = f"{directories[root]}/{posixpath.relpath(parent, root)}"

    required: dict[str, dict[str, Any]] = {}
    files: dict[str, str] = {}
    for target, field, key, kind, source, path, parent, sep, selector, sheet, recursive, directory, pattern in bindings:
        folder = directories.get(parent.casefold(), ".")
        mounted = folder if directory else posixpath.join(folder, posixpath.basename(path)).removeprefix("./")
        if not directory:
            mounted = files.setdefault(source_path_key(path), mounted)
        target[field] = mounted + sep + selector
        if target[field] != source and kind in {"BlobInput", "DynamicInput template"}:
            operation = config["operations"][key]
            name = "file_name" if kind == "BlobInput" else "template"
            operation[f"logical_{name}"] = source
            operation[f"mounted_{name}"] = target[field]
        filename = posixpath.join(mounted, pattern).removeprefix("./") if directory else mounted
        item = required.setdefault(filename.casefold(), {
            "filename": filename, "formats": [], "sheet_names": [], "input_keys": [],
            "wildcard": directory or any(c in filename for c in "*?"), "source_paths": [],
        })
        if kind == "workbook seed":
            item.setdefault("output_keys", []).append(key)
            kind = "excel"
        elif key not in item["input_keys"]:
            item["input_keys"].append(key)
        if kind and kind not in item["formats"]:
            item["formats"].append(kind)
        if sheet is not None and sheet not in item["sheet_names"]:
            item["sheet_names"].append(sheet)
        if source not in item["source_paths"]:
            item["source_paths"].append(source)
        if recursive:
            item["recursive"] = True
    config["profile"]["input_map"] = {"files": files, "directories": directories}
    return list(required.values()), set(directories.values())


def _clean_platform_paths(config: dict[str, Any], platform: str) -> list[str]:
    warnings = []
    inputs = config.get("inputs", {})
    outputs = config.get("outputs", {})
    operations = config.get("operations", {})
    destinations = {}
    parameters = config.get("parameters", {})
    for key, entry in outputs.items():
        if path := entry.get("path"):
            answer = parameters.get(entry.get("parameter"))
            raw = str(answer or path)
            if answer and "parameter_prefix" in entry:
                raw = entry["parameter_prefix"] + str(answer) + entry["parameter_suffix"]
            name = _flat_filename(raw)
            original = parameters if "logical_parameter_default" not in entry else {
                entry["parameter"]: entry["logical_parameter_default"],
            }
            logical_reference = output_file_reference(entry, original, logical=True)
            identity = logical_file_key(logical_reference, entry.get("logical_base")) or source_path_key(
                logical_reference.partition("|||")[0],
            )
            prior = destinations.setdefault(name.casefold(), (identity, key, name))
            if prior[0] != identity:
                raise ValueError(f"Output basename collision for {name!r}: {prior[1]!r} and {key!r}")
            if answer and "parameter_prefix" not in entry:
                _, sep, selector = str(answer).partition("|||")
                parameters[entry["parameter"]] = prior[2] + sep + selector
            entry["path"] = (_flat_filename(path) if answer else prior[2]) or entry.get("filename", "")
    for key, entry in operations.items():
        if key.startswith("command_"):
            for field in ("input_file", "output_file"):
                if path := entry.get(field):
                    entry[field] = _flat_filename(path)
            if directory := entry.get("working_dir"):
                if PureWindowsPath(directory).is_absolute() or PurePosixPath(directory).is_absolute():
                    entry["working_dir"] = ""
                    warnings.append(f"RunCommand `{key}` used `{directory}` as its working directory. "
                                    "It now uses local scratch space by default.")
            program = entry.get("program_name") or ""
            executable = PureWindowsPath(program.strip('"').casefold())
            windows_only = (
                executable.drive or executable.suffix in {".bat", ".cmd", ".exe", ".ps1", ".vbs"}
                or executable.name in {"cmd", "%comspec%", "powershell", "cscript", "wscript", "mshta"}
            )
            if windows_only and _operation_delay(entry) is None:
                target = "Fabric Linux" if platform == "fabric" else "Databricks Linux"
                alternatives = "Python, a Linux executable, or a Fabric Data Pipeline" if platform == "fabric" else (
                    "Python, a Linux executable, or a Databricks job"
                )
                warnings.append(f"`{key}` invokes Windows-only command `{program}`, which cannot run on {target}. "
                                f"Migrate this operation to {alternatives}.")

    bound_parameters = {
        entry["parameter"] for section in (inputs, outputs, operations)
        for entry in section.values() if entry.get("parameter")
    }
    for key, value in parameters.items():
        if not isinstance(value, str) or not value:
            continue
        if key not in bound_parameters and _WINDOWS_PATH.match(value):
            warnings.append(f"Unbound parameter {key!r} keeps its Windows path `{value}`. Review its use in the workflow.")
    return warnings


def _reference_path_warnings(references: list[Path]) -> list[str]:
    warnings = []
    for path in references:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream)
            columns = next(reader, [])
            hits: dict[int, int] = {}
            for row in reader:
                for index, value in enumerate(row):
                    if _WINDOWS_PATH.match(value):
                        hits[index] = hits.get(index, 0) + 1
            for index, count in hits.items():
                column = columns[index] if index < len(columns) else f"#{index + 1}"
                warnings.append(
                    f"{path.name}, column {column!r}, has Windows paths in {count} data row(s). "
                    "DynamicInput and BlobInput use the source mapping before trying "
                    "`INPUT_SUBDIR / <basename>`."
                )
    return warnings


def _write_required_inputs(
    staging: Path, package: Path, config: dict[str, Any], references: list[Path], warnings: list[str],
    required: list[dict[str, Any]], *, platform: str,
) -> None:
    handoffs = []
    for key, entry in config.get("inputs", {}).items():
        if producer := entry.get("generated_from_output"):
            handoffs.append(f"- `{entry['path']}` for `{key}` is generated at runtime by `{producer}`. Do not upload.")

    uploads = []
    for item in required:
        details = [*item["formats"]]
        if item["sheet_names"]:
            details.append("Excel sheets " + ", ".join(f"`{name}`" for name in item["sheet_names"]))
        if item["wildcard"]:
            details.append("wildcard pattern, upload matching files")
        if item["input_keys"]:
            details.append("inputs " + ", ".join(f"`{key}`" for key in item["input_keys"]))
        if item.get("output_keys"):
            details.append("workbook template for outputs " + ", ".join(f"`{key}`" for key in item["output_keys"]))
        uploads.append(f"- `{item['filename']}` ({', '.join(details)})")
        uploads.append("  Source: " + ", ".join(f"`{path}`" for path in item["source_paths"]))

    operations = []
    has_delay_commands = False
    for key, entry in config.get("operations", {}).items():
        if key.startswith("dynamic_input_"):
            operations.append(f"- `{key}` (DynamicInput) uses template `{entry.get('template', '')}`. "
                              "Supply an inventory of filenames selected by incoming rows.")
        elif key.startswith("directory_"):
            operations.append(f"- `{key}` (Directory) scans `{entry['directory']}` for `{entry['file_spec']}`.")
        elif key.startswith("blob_input_"):
            filename = entry.get("blob_config", {}).get("file_name") or (entry.get("options") or [""])[0]
            source = f"uses `{filename}`" if filename else "takes its filename from incoming rows"
            inventory = " Supply an inventory of row-supplied filenames." if _blob_has_inventory(entry) else ""
            operations.append(f"- `{key}` (BlobInput) {source}.{inventory}")
        elif key.startswith("command_") and (delay := _operation_delay(entry)) is not None:
            operations.append(f"- `{key}` (RunCommand) uses a pure-Python delay of {delay}s.")
            has_delay_commands = True
    if has_delay_commands:
        operations.extend([
            "",
            f"Onboarding defaults to `runtime.skip_delay_commands: true` in `config.{platform}.yaml` "
            "because sequential Python flushes and closes each file before the next step. "
            "An explicit value in the source package takes precedence. "
            "Set `runtime.skip_delay_commands: false` in that config if the workflow needs to wait "
            "for an external asynchronous system.",
        ])

    sections = [
        ("Upload to `input/`", uploads),
        ("Runtime-generated handoffs", handoffs),
        ("Operations", operations),
        ("Bundled TextInput references", [
            f"- `{(package / 'references' / path.name).as_posix()}` is bundled. Do not upload it to `input/`."
            for path in references
        ]),
        ("Path warnings", [f"- {warning}" for warning in warnings]),
    ]
    lines = ["# Required inputs"]
    for heading, items in sections:
        lines.extend(["", f"## {heading}", "", *(items or ["None."])])
    (staging / _REQUIRED_INPUTS_DOC).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _workflow_name(package_dir: Path) -> str:
    manifest_path = package_dir / "manifest.json"
    manifest = _json_object(manifest_path) if manifest_path.is_file() else {}
    fallback = package_dir.parent.name if package_dir.name in {"o0", "o2"} else package_dir.name
    return str(manifest.get("workflow_name") or manifest.get("workflow_id") or fallback)


def _import_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return f"ayx_{slug or 'workflow'}"


def _package_members(package_dir: Path):
    for path in sorted(package_dir.rglob("*")):
        relative = path.relative_to(package_dir)
        if path.is_file() and "__pycache__" not in relative.parts and (
            path.suffix.lower() in {".py", ".yaml", ".toml", ".json"}
            or relative.parts[0] in {"references", "adapters"}
        ):
            yield relative.as_posix(), path


def _build_digest(package: Path, config: dict[str, Any]) -> str:
    digest = hashlib.sha256()
    for name, path in _package_members(package):
        digest.update(name.encode("utf-8") + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    digest.update(json.dumps(config, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return digest.hexdigest()


def _write_wheel(package_dir: Path, wheel_dir: Path, import_name: str, version: str) -> Path:
    if not _VERSION.fullmatch(version):
        raise ValueError(f"Expected a normalized PEP 440 version: {version!r}")
    dist_version = f"{import_name}-{version}"
    dist_info = f"{dist_version}.dist-info"
    wheel_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = wheel_dir / f"{dist_version}-py3-none-any.whl"
    pending = wheel_dir / f".{wheel_path.stem}.{uuid4().hex}.tmp.whl"
    try:
        with ZipFile(pending, "w", compression=ZIP_DEFLATED) as archive:
            record = io.StringIO(newline="")
            rows = csv.writer(record, lineterminator="\n")

            def write(member: str, data: bytes) -> None:
                archive.writestr(member, data)
                digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
                rows.writerow((member, f"sha256={digest}", len(data)))

            for relative, path in _package_members(package_dir):
                write(f"{import_name}/{relative}", path.read_bytes())
            if not (package_dir / "__init__.py").is_file():
                write(f"{import_name}/__init__.py", _PACKAGE_INIT.encode("utf-8"))
            write(f"{dist_info}/METADATA", (
                f"Metadata-Version: 2.1\nName: {import_name.replace('_', '-')}\nVersion: {version}\n"
                "Requires-Python: >=3.11\n\n"
            ).encode("ascii"))
            write(f"{dist_info}/WHEEL", b"Wheel-Version: 1.0\nGenerator: alteryx2python\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            record_name = f"{dist_info}/RECORD"
            rows.writerow((record_name, "", ""))
            archive.writestr(record_name, record.getvalue().encode("utf-8"))
        pending.replace(wheel_path)
    finally:
        pending.unlink(missing_ok=True)
    return wheel_path


def build_pure_wheel(package_dir: Path, wheel_dir: Path, *, package_name: str | None = None, version: str = "0.1.0") -> Path:
    """Build a pure wheel containing the package and its workflow resources."""
    _validate_package(package_dir)
    return _write_wheel(package_dir, wheel_dir, _import_name(package_name or _workflow_name(package_dir)), version)


def _normalize_mount_subdir(subdir, storage_root):
    subdir = subdir.replace("\\", "/")
    windows_root = PureWindowsPath(storage_root)
    root = windows_root if windows_root.is_absolute() else PurePosixPath(storage_root)
    candidate = type(root)(subdir)
    if root.is_absolute() and candidate.is_relative_to(root):
        return "/".join(candidate.relative_to(root).parts)
    return subdir.strip("/").removeprefix("./").removeprefix(f"{root.name}/")


_FABRIC_READABLE_OUTPUTS = dedent('''
    def describe_outputs(records, retained_frames):
        from collections import Counter

        groups = {}
        labels = []
        for index, record in enumerate(records):
            destination = record["destination"]
            delta = record["kind"] == "delta"
            identity = destination
            relative = "<output>"
            if "://" not in destination:
                path = Path(destination)
                try:
                    identity = path.resolve(strict=False)
                except (OSError, RuntimeError):
                    identity = path.absolute()
                if not delta:
                    relative = output_label(destination)
            table = record.get("table")
            if table and any(char in table for char in "/\\\\"):
                table = None
            file_label = (table or "delta_table") if delta else (
                Path(destination).name if relative == "<output>" else relative
            )
            display_path = (output_root / relative).as_posix() if relative != "<output>" else relative
            if display_path.startswith("/synfs/"):
                display_path = relative
            display = file_label if delta else display_path
            _, file_label, entries = groups.setdefault((delta, identity), (display, file_label, []))
            entries.append((record, index))
            sheet = record.get("sheet_name")
            labels.append((file_label, sheet, sheet or file_label))

        available = [
            index for index, record in enumerate(records)
            if record["kind"] in {"file", "delta"} and record.get("frame_key") in retained_frames
        ]
        counts = Counter(labels[index][2] for index in available)
        human_frames = {}
        frame_names = {}
        for index in available:
            file_label, sheet, label = labels[index]
            base = f"{file_label}::{sheet}" if sheet and counts[label] > 1 else label
            name = base
            suffix = 2
            while name in human_frames:
                name = f"{base}#{suffix}"
                suffix += 1
            human_frames[name] = retained_frames[records[index]["frame_key"]]
            frame_names[index] = name

        file_count = sum(not delta for delta, _ in groups)
        table_count = len(groups) - file_count
        totals = f"{file_count} {'file' if file_count == 1 else 'files'}"
        if table_count:
            totals += f", {table_count} Delta {'table' if table_count == 1 else 'tables'}"
        print(f"Written outputs ({totals})", file=sys.stderr)
        allowed_formats = {"csv", "json", "parquet", "yxdb", "excel", "blob", "email_draft",
                           "render_html", "render_xlsx", "render_pdf", "delta"}
        def order(item):
            (delta, _), (_, _, entries) = item
            return any(record["consumed"] for record, _ in entries), delta

        for item in sorted(groups.items(), key=order):
            _, (display, _, entries) = item
            status = "handoff" if order(item)[0] else "final"
            formats = dict.fromkeys(record["format"] for record, _ in entries if record["format"] in allowed_formats)
            tags = " ".join(f"[{fmt}]" for fmt in formats)
            print(f"  [{status}] {display} {tags}".rstrip(), file=sys.stderr)
            for record, index in entries:
                if "rows" not in record:
                    continue
                details = f'{record["rows"]} rows x {record["cols"]} cols'
                if sheet := record.get("sheet_name"):
                    details = f"{sheet!r}: {details} written"
                if index in frame_names:
                    details += f" -> frames[{frame_names[index]!r}]"
                print(f"    {details}", file=sys.stderr)
        return human_frames


    frames = {}
    retained_frames = result.get("frames", {}) if keep_frames else {}
    if "output_records" in result:
        frames = describe_outputs(result["output_records"], retained_frames)
    elif keep_frames:
        print("This wheel does not report individual writes. Regenerate it to expose written tables as frames.",
              file=sys.stderr)
    if not config.get("outputs") and keep_frames:
        frames = retained_frames
''').strip()


def _notebook_cells(
    platform: str, *, workflow_name: str, import_name: str, config_filename: str,
    wheel_filename: str | None, options: dict[str, Any],
    build_digest: str | None = None, clock_parameter: str | None = None,
) -> tuple[str, str, str, str]:
    profile_parameters = {
        **_PROFILE_PARAMETERS[platform],
        "INPUT_SUBDIR": "input_subdir", "OUTPUT_SUBDIR": "output_subdir", "STORAGE_MODE": "default_format",
    }
    effective_options = {**_DEFAULT_OPTIONS[platform], **_COMMON_OPTIONS, **options}
    root_key = "files_root" if platform == "fabric" else "volume_root"
    search_dir = effective_options[root_key].rstrip("/") + "/packages"
    defaults = {name: effective_options[key] for name, key in profile_parameters.items()}
    defaults.update(ADAPTER_OVERRIDE="", PACKAGE_SEARCH_DIR=search_dir, CONFIG_PATH="", RUN_PARAMS_JSON="{}", AS_OF="")
    storage = _DEFAULT_OPTIONS[platform]["default_format"]
    root_parameter = next(iter(_PROFILE_PARAMETERS[platform]))
    comments = {
        "INPUT_SUBDIR": f"  # Relative to {root_parameter}. Omit the root folder prefix.",
        "OUTPUT_SUBDIR": f"  # Relative to {root_parameter}. Omit the root folder prefix.",
        "STORAGE_MODE": f'  # "{storage}" for files or "delta" for tables',
        "ADAPTER_OVERRIDE": f'  # Leave empty for {_ADAPTERS[platform]} or use "local_fs" for a local run',
    }
    if platform == "fabric":
        defaults["WHEEL_OVERRIDE"] = ""
        defaults["RETURN_FRAMES"] = True
        comments["WHEEL_OVERRIDE"] = "  # Optional wheel filename in PACKAGE_SEARCH_DIR or absolute wheel path"
        comments["RETURN_FRAMES"] = "  # Retain written tables in memory for interactive runs"
        comments["INPUT_SUBDIR"] = "  # Relative to FILES_ROOT. Do not prefix with Files/."
        comments["OUTPUT_SUBDIR"] = (
            "  # Relative to FILES_ROOT. Omit Files/ and use a writable sibling for a read-only Shortcut."
        )
    parameters = "\n".join(
        f"{name} = {repr(value) if isinstance(value, bool) else json.dumps(value, ensure_ascii=False)}{comments.get(name, '')}"
        for name, value in defaults.items()
    )
    if platform == "fabric":
        instructions = (
            "Attach a default Lakehouse and upload the wheel or package folder to `Files/packages/`, "
            "or add the wheel to the Fabric Environment. Use WHEEL_OVERRIDE to select a specific uploaded wheel. "
            "Use the parameters cell to pass values from a Data Pipeline."
        )
        wheel_selection = dedent('''
            if loaded is None:
                if WHEEL_OVERRIDE:
                    wheel_path = search_dir / WHEEL_OVERRIDE
                    if not wheel_path.is_file():
                        raise FileNotFoundError(f"WHEEL_OVERRIDE wheel was not found: {wheel_path}")
                elif wheel_path is None or not wheel_path.is_file():
                    replacements = sorted(path for path in search_dir.glob(f"{import_name}-*.whl") if path.is_file())
                    if len(replacements) == 1:
                        wheel_path = replacements[0]
                        warnings.warn(f"Using replacement wheel {wheel_path.name} for {import_name}.")
                    elif len(replacements) > 1:
                        names = ", ".join(path.name for path in replacements)
                        warnings.warn(f"Multiple replacement wheels for {import_name}: {names}. Set WHEEL_OVERRIDE.")
            elif WHEEL_OVERRIDE and loaded_build == expected_build:
                override_path = search_dir / WHEEL_OVERRIDE
                active_archive = getattr(getattr(loaded, "__loader__", None), "archive", None)
                active_file = getattr(loaded, "__file__", None)
                try:
                    override_path = override_path.resolve(strict=False)
                    if active_archive is not None:
                        matches_override = Path(active_archive).resolve(strict=False) == override_path
                    else:
                        matches_override = active_file is not None and (
                            Path(active_file).resolve(strict=False).is_relative_to(override_path)
                        )
                except (OSError, RuntimeError):
                    matches_override = False
                if not matches_override:
                    warnings.warn(f"{import_name} build {loaded_build} is already loaded. "
                                  "Restart the kernel to select WHEEL_OVERRIDE.")
        ''')
        bridge = ""
        execution_setup = dedent('''
            try:
                import notebookutils
            except ImportError:
                notebookutils = None
            notebook_runtime = getattr(notebookutils, "runtime", None)
            is_pipeline_run = notebook_runtime is not None and notebook_runtime.context.get("isForPipeline", False)
            requested_frames = RETURN_FRAMES
            if isinstance(requested_frames, str):
                requested_frames = requested_frames.strip().casefold() not in {"", "false", "0", "no"}
            keep_frames = bool(requested_frames) and not is_pipeline_run
        ''').lstrip()
        configure_frames = '    run_config = {**run_config, "runtime": {**run_config["runtime"], "return_frames": keep_frames}}'
        readable_outputs = _FABRIC_READABLE_OUTPUTS
        exit_code = 'if is_pipeline_run:\n    notebookutils.notebook.exit(summary_json)\n'
    else:
        wheel_selection = ""
        execution_setup = configure_frames = readable_outputs = ""
        instructions = (
            "Upload the wheel or package folder to `PACKAGE_SEARCH_DIR` on the Unity Catalog volume, "
            "or add the wheel as a library on the job or compute. Pass job parameters through the notebook widgets."
        )
        bridge = dedent('''
            if "dbutils" in globals() and hasattr(dbutils, "widgets"):
                widget_values = dbutils.widgets.getAll()
                for name in parameter_defaults:
                    if name in widget_values:
                        globals()[name] = widget_values[name]
                    else:
                        dbutils.widgets.text(name, globals()[name])
        ''').lstrip() + "\n"
        exit_code = 'if "dbutils" in globals() and hasattr(dbutils, "notebook"):\n    dbutils.notebook.exit(summary_json)\n'

    title = " ".join(workflow_name.splitlines())
    artifact = f"wheel `{wheel_filename}` or package folder" if wheel_filename else "package folder"
    overview = (
        f"# {title}\n\nGenerated Python package `{import_name}` · {artifact}.\n\n"
        f"{instructions}\n\nUse the generated package's existing Python runtime dependencies. "
        f"Edit `{config_filename}` or pass `CONFIG_PATH` to customize configuration. "
        "Notebook parameter values that differ from their generated defaults override the config. "
        f'`STORAGE_MODE` accepts `"{storage}"` or `"delta"`. '
        '`ADAPTER_OVERRIDE = "local_fs"` runs against local paths.\n'
    )
    load = dedent(f'''
        # Load package and config
        import hashlib
        import importlib.util
        import json
        import sys
        import warnings
        from importlib import resources
        from pathlib import Path, PurePosixPath, PureWindowsPath

        parameter_defaults = {defaults!r}

        def _report_build_mismatch(message, error_type=RuntimeError):
            {"warnings.warn(message, stacklevel=2)" if platform == "fabric" else "raise error_type(message)"}

    ''').lstrip() + getsource(_normalize_mount_subdir) + "\n\n" + bridge + dedent(f'''
        import_name = {import_name!r}
        config_filename = {config_filename!r}
        expected_build = {build_digest!r}
        clock_parameter = {clock_parameter!r}
        wheel_filename = {wheel_filename!r}
        search_dir = Path(PACKAGE_SEARCH_DIR)
        loaded = sys.modules.get(import_name)
        loaded_build = getattr(loaded, "__deployment_build__", None)
        if loaded is not None and expected_build and loaded_build != expected_build:
            _report_build_mismatch(
                f"{{import_name}} build {{loaded_build!r}} is already loaded (notebook expects {{expected_build!r}}). "
                "Restart the kernel to select the replacement wheel."
            )
        wheel_path = search_dir / wheel_filename if wheel_filename else None
    ''').lstrip() + wheel_selection + dedent(f'''
        if loaded is None:
            if wheel_path is not None and wheel_path.is_file():
                sys.path.insert(0, str(wheel_path.resolve()))
            elif (search_dir / import_name / "__init__.py").is_file():
                sys.path.insert(0, str(search_dir.resolve()))
            elif importlib.util.find_spec(import_name) is None:
                raise ModuleNotFoundError(f"Upload {{import_name}} to {{search_dir}} or install its wheel in the notebook environment")

        package_module = importlib.import_module(import_name)
        loaded_build = getattr(package_module, "__deployment_build__", None)
        if loaded is None and expected_build and loaded_build != expected_build:
            _report_build_mismatch(
                f"Loaded {{import_name}} build {{loaded_build!r}} (notebook expects {{expected_build!r}})."
            )
        run_pipeline = package_module.run_pipeline

        package_files = resources.files(import_name)
        config_path = Path(CONFIG_PATH).resolve() if CONFIG_PATH else package_files.joinpath(config_filename)
        resolved_config_source = str(config_path)
        config_bytes = config_path.read_bytes()
        config_digest = hashlib.sha256(config_bytes).hexdigest()
        config = json.loads(config_bytes.decode("utf-8-sig"))
        config_build = config.get("build_digest")
        if expected_build and config_build != expected_build:
            _report_build_mismatch(
                f"Config build {{config_build!r}} does not match {{import_name}} notebook build {{expected_build!r}}. "
                f"Check {{config_filename}} and its parameters.", ValueError,
            )
        profile = config.setdefault("profile", {{}})
        profile["adapter"] = ADAPTER_OVERRIDE or profile.get("adapter", {_ADAPTERS[platform]!r})
        profile_options = profile.setdefault("options", {{}})
        for name, key in {profile_parameters!r}.items():
            value = globals()[name]
            if value != parameter_defaults[name] or key not in profile_options:
                profile_options[key] = value

        runtime = config.setdefault("runtime", {{}})
        storage_root = Path(profile_options[{root_key!r}])
        root_changed = {root_parameter} != parameter_defaults[{root_parameter!r}]
        for direction in ("input", "output"):
            runtime_key = f"{{direction}}_dir"
            subdir_name = f"{{direction.upper()}}_SUBDIR"
            subdir_key = f"{{direction}}_subdir"
            subdir = _normalize_mount_subdir(profile_options[subdir_key], profile_options[{root_key!r}])
            profile_options[subdir_key] = subdir
            directory = str(storage_root / subdir)
            if profile["adapter"] != "local_fs" or root_changed or globals()[subdir_name] != parameter_defaults[subdir_name]:
                runtime[runtime_key] = directory
            else:
                runtime.setdefault(runtime_key, directory)
        run_parameters = json.loads(RUN_PARAMS_JSON)
        if not isinstance(run_parameters, dict):
            raise ValueError("RUN_PARAMS_JSON must be a JSON object")
        declared = config.get("parameters", {{}})
        unknown = run_parameters.keys() - declared.keys()
        if unknown:
            raise ValueError(f"Unknown RUN_PARAMS_JSON parameter(s): {{', '.join(sorted(unknown))}}")
        parameters = {{**declared, **run_parameters}}
        if AS_OF:
            runtime["as_of"] = AS_OF
            if clock_parameter:
                parameters[clock_parameter] = AS_OF
        elif clock_parameter and parameters.get(clock_parameter):
            runtime["as_of"] = parameters[clock_parameter]
        if importlib.util.find_spec(import_name + ".cli") is not None:
            package_cli = importlib.import_module(import_name + ".cli")
            parameters = package_cli.validate_parameters(parameters, defaults=declared)
        config["parameters"] = parameters
    ''').lstrip()
    if platform == "fabric":
        lifecycle = dedent('''
            hooks = run_config.get("events", {}).get("hooks", [])
            if hooks:
                import logging

                io_name = import_name + ".io_utils"
                io_utils = importlib.import_module(io_name) if importlib.util.find_spec(io_name) else None
                lifecycle = getattr(io_utils, "workflow_lifecycle", None)
                supports_events = callable(lifecycle) and getattr(io_utils, "NON_BLOCKING_WORKFLOW_EVENTS", False)
                configure_log = getattr(io_utils, "configure_workflow_logging", None)
                runnable_hooks = []
                for hook in hooks:
                    if not supports_events or (hook.get("kind") == "logging" and not callable(configure_log)):
                        message = (f"Skipping workflow event {hook.get('id')} ({hook.get('when')}). "
                                   "This package does not support running this hook safely on Fabric. "
                                   "Regenerate the package to enable the hook.")
                        print(message, file=sys.stderr)
                        warnings.warn(message, RuntimeWarning)
                    else:
                        runnable_hooks.append(hook)
                run_config = {
                    **run_config,
                    "events": {**run_config["events"], "hooks": runnable_hooks},
                    "runtime": {**run_config["runtime"], "non_blocking_events": True},
                }
                if runnable_hooks:
                    logger_levels = {io_name + ".events": logging.WARNING}
                    if any(hook.get("kind") == "logging" for hook in runnable_hooks):
                        logger_levels["workflow.audit"] = logging.INFO
                    handler = logging.StreamHandler()
                    reference_files.callback(handler.close)
                    for name, level in logger_levels.items():
                        logger = logging.getLogger(name)
                        reference_files.callback(setattr, logger, "handlers", logger.handlers)
                        reference_files.callback(setattr, logger, "propagate", logger.propagate)
                        reference_files.callback(logger.setLevel, logger.level)
                        logger.handlers = [handler]
                        logger.propagate = False
                        logger.setLevel(level)
                    emitted = reference_files.enter_context(lifecycle(run_config))
                    if emitted is not None:
                        lifecycle_warnings = emitted
        ''')
    else:
        lifecycle = dedent('''
            if run_config.get("events", {}).get("hooks"):
                workflow_lifecycle = importlib.import_module(import_name + ".io_utils").workflow_lifecycle
                emitted = reference_files.enter_context(workflow_lifecycle(run_config))
                if emitted is not None:
                    lifecycle_warnings = emitted
        ''')
    execute = dedent('''
        # Execute and audit
        from contextlib import ExitStack
        import warnings

        __EXECUTION_SETUP__
        lifecycle_warnings = ()
        with warnings.catch_warnings(record=True) as captured, ExitStack() as reference_files:
            warnings.simplefilter("always", RuntimeWarning)
            run_config = config
            references = config.get("references", {})
            if references and not isinstance(package_files, Path):
                # Generated file readers require real paths for references in a ZIP import.
                local_references = {}
                for key, entry in references.items():
                    path = Path(entry["path"])
                    if not path.is_absolute():
                        path = reference_files.enter_context(resources.as_file(package_files.joinpath(*path.parts)))
                    local_references[key] = {**entry, "path": str(path)}
                run_config = {**config, "references": local_references}
        __CONFIGURE_FRAMES__
        __LIFECYCLE__
            result = run_pipeline(run_config)

        audit = result.get("audit", [])
        io = {"input": {}, "output": {}}
        for event in audit:
            if event.get("kind") in io and "rows" in event:
                items = io[event["kind"]].setdefault(event["step"], [])
                items.append({
                    "rows": event["rows"], "cols": event["cols"],
                    "matched": event.get("matched", 1), "skipped": event.get("skipped", 0),
                })
        output_paths = result.get("outputs", {})
        output_root = Path(runtime["output_dir"])
        def output_label(output):
            if output is None:
                return None
            path = Path(output)
            relative = path.relative_to(output_root) if path.is_relative_to(output_root) else None
            if not path.is_absolute():
                if relative is None:
                    return "<output>"
                if isinstance(output, str):
                    return relative.as_posix() if ".." not in relative.parts else "<output>"
            try:
                resolved_root = output_root.resolve(strict=False)
                resolved_path = path.resolve(strict=False)
                if resolved_path.is_relative_to(resolved_root):
                    if relative is not None and ".." not in relative.parts:
                        return relative.as_posix()
                    return resolved_path.relative_to(resolved_root).as_posix()
            except (OSError, RuntimeError):
                pass
            return "<output>"

        __READABLE_OUTPUTS__
        summary = {
            "stages": sum(event.get("kind") == "transform" for event in audit),
            "outputs": {key: output_label(path) for key, path in output_paths.items()},
            "build_digest": loaded_build,
            "expected_build_digest": expected_build,
            "config": {"filename": config_filename, "source": "explicit" if CONFIG_PATH else "package",
                       "build_digest": config_build, "sha256": config_digest},
            "io": io,
            "matched": {key: sum(item["matched"] for events in entries.values() for item in events)
                        for key, entries in io.items()},
            "skipped": sum(int(event.get("status") == "skipped") + event.get("skipped", 0) for event in audit),
            "warnings": len(captured) + len(lifecycle_warnings),
        }
        summary_json = json.dumps(summary, default=str)
        print(summary_json)
    ''').lstrip().replace("__EXECUTION_SETUP__", execution_setup).replace(
        "__CONFIGURE_FRAMES__", configure_frames,
    ).replace("__LIFECYCLE__", indent(lifecycle.strip(), "    ")).replace(
        "__READABLE_OUTPUTS__", readable_outputs,
    ) + "\n" + exit_code
    return overview, parameters, load, execute


def _ipynb(cells: tuple[str, str, str, str]) -> dict[str, Any]:
    overview, *code = cells
    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {"name": "python3", "display_name": "Python 3 (ipykernel)", "language": "python"},
            "language_info": {"name": "python"},
        },
        "cells": [
            {"id": "overview", "cell_type": "markdown", "metadata": {}, "source": overview},
            *[
                {"id": cell_id, "cell_type": "code", "metadata": metadata, "source": source,
                 "execution_count": None, "outputs": []}
                for cell_id, metadata, source in zip(
                    ("parameters", "load", "execute"), ({"tags": ["parameters"]}, {}, {}), code,
                )
            ],
        ],
    }


def render_fabric_notebook(
    *, workflow_name: str, import_name: str, config_filename: str,
    wheel_filename: str | None, options: dict[str, Any],
    build_digest: str | None = None, clock_parameter: str | None = None,
) -> dict[str, Any]:
    return _ipynb(_notebook_cells("fabric", workflow_name=workflow_name, import_name=import_name,
                                  config_filename=config_filename, wheel_filename=wheel_filename, options=options,
                                  build_digest=build_digest, clock_parameter=clock_parameter))


def render_databricks_notebook(
    *, workflow_name: str, import_name: str, config_filename: str,
    wheel_filename: str | None, options: dict[str, Any],
    build_digest: str | None = None, clock_parameter: str | None = None,
) -> dict[str, Any]:
    return _ipynb(_notebook_cells("databricks", workflow_name=workflow_name, import_name=import_name,
                                  config_filename=config_filename, wheel_filename=wheel_filename, options=options,
                                  build_digest=build_digest, clock_parameter=clock_parameter))


def render_databricks_py(
    *, workflow_name: str, import_name: str, config_filename: str,
    wheel_filename: str | None, options: dict[str, Any],
    build_digest: str | None = None, clock_parameter: str | None = None,
) -> str:
    markdown, *code = _notebook_cells("databricks", workflow_name=workflow_name, import_name=import_name,
                                      config_filename=config_filename, wheel_filename=wheel_filename, options=options,
                                      build_digest=build_digest, clock_parameter=clock_parameter)
    overview = "\n".join(["# MAGIC %md", *(f"# MAGIC {line}" if line else "# MAGIC" for line in markdown.splitlines())])
    return "# Databricks notebook source\n" + "\n\n# COMMAND ----------\n\n".join([overview, *code])


def _require_fresh_output(path: Path) -> None:
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise FileExistsError(f"Use a fresh output directory; target already exists: {path}")


def _nested_packages(folder: str, names: list[str]) -> list[str]:
    # Batch conversion can place a workflow beside the files of another workflow
    # when its source folder shares the first workflow's basename.
    root = Path(folder)
    return [name for name in names if is_generated_package(root / name)]


def onboard_package(
    package_dir: Path, output_dir: Path, *, platform: str,
    workspace: str = "", lakehouse: str = "", files_root: str = FILES_ROOT, tables_root: str = TABLES_ROOT,
    catalog: str = "main", schema: str = "default", volume_root: str = VOLUME_ROOT,
    input_subdir: str = "", output_subdir: str = "",
    storage_mode: str | None = None, build_wheel: bool = True, package_name: str | None = None,
    case_config: Path | None = None,
) -> dict[str, Any]:
    """Copy an existing workflow package and produce its platform deployment."""
    _validate_platform(platform)
    _validate_package(package_dir)
    package_dir, output_dir = package_dir.resolve(), output_dir.resolve()
    if output_dir.is_relative_to(package_dir):
        raise ValueError("The deployment output must be outside the generated package")
    platform_options = (
        {"workspace": workspace, "lakehouse": lakehouse, "files_root": files_root, "tables_root": tables_root}
        if platform == "fabric" else {"catalog": catalog, "schema": schema, "volume_root": volume_root}
    )
    options = {
        **platform_options, **_COMMON_OPTIONS, "input_subdir": input_subdir, "output_subdir": output_subdir,
        "default_format": _storage_format(platform, storage_mode),
    }
    config = _source_config(package_dir)
    manifest_path = package_dir / "manifest.json"
    manifest = _json_object(manifest_path) if manifest_path.is_file() else {}
    if case_config is not None:
        _apply_case_config(config, case_config, manifest)
    clock_parameter = manifest.get("clock_parameter") or config.get("clock_parameter")
    if not clock_parameter:
        defaults = config.get("parameters", {})
        if "as_of" in defaults and not defaults["as_of"]:
            clock_parameter = "as_of"
    config["profile"] = {"adapter": _ADAPTERS[platform], "options": options}
    if any(key.startswith("command_") and _operation_delay(entry) is not None
           for key, entry in config.get("operations", {}).items()):
        config.setdefault("runtime", {}).setdefault("skip_delay_commands", True)
    logical_outputs = [
        entry for entry in config.get("outputs", {}).values()
        if entry.get("path") and entry.get("format") in {"blob", "csv", "excel", "json", "parquet", "yxdb"}
    ]
    parameters = config.get("parameters", {})
    for entry in logical_outputs:
        if entry["path"] != _flat_filename(entry["path"]):
            entry.setdefault("logical_path", entry["path"])
        if entry.get("parameter") in parameters:
            entry["logical_parameter_default"] = parameters[entry["parameter"]]
    required_inputs, directories = _mount_inputs(config)
    path_warnings = _clean_platform_paths(config, platform)
    hooks = config.get("events", {}).get("hooks", [])
    if hooks:
        config.setdefault("runtime", {})["non_blocking_events"] = True
    for hook in hooks:
        program = str(hook.get("program", ""))
        if hook.get("kind", "command") == "command" and PureWindowsPath(program).suffix.lower() in {
            ".bat", ".cmd", ".exe", ".ps1", ".vbs",
        }:
            path_warnings.append(
                f"Workflow event {hook.get('id')} ({hook.get('when')}) uses a Windows-only command: {program}. "
                "The hook may be skipped or fail on this platform."
            )
    for entry in logical_outputs:
        if "logical_parameter_default" in entry:
            mounted_answer = parameters[entry["parameter"]]
            if mounted_answer != entry["logical_parameter_default"]:
                entry["mounted_parameter_default"] = mounted_answer
            else:
                entry.pop("logical_parameter_default")
    root = files_root if platform == "fabric" else volume_root
    mount_subdirs = [
        source_path_key(_normalize_mount_subdir(subdir, root))
        for subdir in (input_subdir, output_subdir)
    ]
    if (mount_subdirs[0] == mount_subdirs[1]
            and (any(item["wildcard"] for item in required_inputs)
                 or any(entry.get("format") == "excel" for entry in config.get("outputs", {}).values()))):
        path_warnings.append("Input and output mount to the same folder. Use separate subdirectories for directory reads, wildcards, or Excel outputs.")
    workflow_name = _workflow_name(package_dir)
    import_name = _import_name(package_name or workflow_name)
    package = Path("packages") / import_name
    config_path = Path("configs") / f"config.{platform}.yaml"
    notebook = Path("notebooks") / f"{import_name}.ipynb"
    notebook_py = notebook.with_suffix(".py") if platform == "databricks" else None

    _require_fresh_output(output_dir)
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    # Create sibling staging directory directly in output_dir.parent so Windows preserves folder ACL inheritance.
    staging = output_dir.parent / f".{output_dir.name}.{uuid4().hex}.tmp"
    staging.mkdir()
    try:
        shutil.copytree(package_dir, staging / package, ignore=_nested_packages)
        references = sorted(path for path in (staging / package / "references").glob("*.csv") if path.is_file())
        path_warnings.extend(_reference_path_warnings(references))
        (staging / "input").mkdir()
        for directory in directories:
            (staging / "input" / directory).mkdir(parents=True, exist_ok=True)
        _write_required_inputs(staging, package, config, references, path_warnings, required_inputs, platform=platform)
        init_path = staging / package / "__init__.py"
        if not init_path.is_file():
            init_path.write_text(_PACKAGE_INIT, encoding="utf-8")
        build_digest = _build_digest(staging / package, config)
        config["build_digest"] = build_digest
        with init_path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(f"\n__deployment_build__ = {build_digest!r}\n")
        _write_json(staging / config_path, config)
        shutil.copyfile(staging / config_path, staging / package / config_path.name)
        wheel = None
        if build_wheel:
            wheel = _write_wheel(staging / package, staging / "wheels", import_name,
                                 f"0.1.0+{build_digest[:16]}").relative_to(staging)
        notebook_options = {
            "workflow_name": workflow_name, "import_name": import_name, "config_filename": config_path.name,
            "wheel_filename": wheel.name if wheel else None, "options": options,
            "build_digest": build_digest, "clock_parameter": clock_parameter,
        }
        render = render_fabric_notebook if platform == "fabric" else render_databricks_notebook
        _write_json(staging / notebook, render(**notebook_options))
        if notebook_py:
            (staging / notebook_py).write_text(render_databricks_py(**notebook_options), encoding="utf-8")

        deployment = {
            "status": "onboarded", "platform": platform, "workflow_name": workflow_name, "import_name": import_name,
            "source": str(package_dir), "package": package.as_posix(), "notebook": notebook.as_posix(),
            "notebook_py": notebook_py.as_posix() if notebook_py else None, "wheel": wheel.as_posix() if wheel else None,
            "config": config_path.as_posix(), **{key: config.get(key, {}) for key in ("inputs", "outputs", "parameters")},
            "input_dir": "input", "required_inputs": required_inputs, "required_inputs_doc": _REQUIRED_INPUTS_DOC,
            "path_warnings": path_warnings,
            "build_digest": build_digest, "clock_parameter": clock_parameter,
            "required_input_inventories": [
                key for key, entry in config.get("operations", {}).items()
                if key.startswith("dynamic_input_") or (key.startswith("blob_input_") and _blob_has_inventory(entry))
            ],
        }
        _write_json(staging / "deployment.json", deployment)
        if output_dir.is_dir():
            output_dir.rmdir()  # Remove an empty pre-created target before publishing on Windows.
        staging.rename(output_dir)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return deployment


def _discover_packages(source_dir: Path, output_dir: Path) -> tuple[list[Path], list[dict[str, str]]]:
    packages = []
    skipped = []
    if (source_dir / "batch-report.json").is_file() and (source_dir / "packages").is_dir():
        source_dir /= "packages"

    def record_unreadable(error: OSError) -> None:
        skipped.append({"source": error.filename or str(source_dir), "reason": str(error)})

    for folder, children, files in os.walk(source_dir, onerror=record_unreadable):
        path = Path(folder)
        children[:] = sorted(name for name in children if path / name != output_dir and name != "__pycache__")
        if _PACKAGE_FILES.issubset(files):
            if path != source_dir and path.name == "o0" and is_generated_package(path.with_name("o2")):
                skipped.append({"source": str(path), "reason": "Preferred sibling -O2 package"})
            else:
                packages.append(path)
        elif len(_PACKAGE_FILES.intersection(files)) >= 2:
            skipped.append({"source": str(path), "reason": "Incomplete generated package"})
    return packages, skipped


def onboard_batch(source_dir: Path, output_dir: Path, *, platform: str, **options: Any) -> dict[str, Any]:
    """Onboard generated packages with deterministic, collision-free deployment names."""
    _validate_platform(platform)
    _storage_format(platform, options.get("storage_mode"))
    source_dir, output_dir = source_dir.resolve(), output_dir.resolve()
    if not source_dir.is_dir():
        raise NotADirectoryError(f"Expected a folder of generated Python packages: {source_dir}")
    if source_dir.is_relative_to(output_dir):
        raise ValueError("The deployment output cannot contain the source folder")
    _require_fresh_output(output_dir)
    packages, skipped = _discover_packages(source_dir, output_dir)
    if any(output_dir.is_relative_to(package) for package in packages):
        raise ValueError("The deployment output must be outside the generated packages")
    output_dir.mkdir(parents=True, exist_ok=True)
    used_names = set()
    workflows = []
    failed = []
    package_name = options.pop("package_name", None)
    for package in packages:
        try:
            base = package_name or _workflow_name(package)
            candidate = base
            suffix = 2
            while _import_name(candidate) in used_names:
                candidate = f"{base or 'workflow'}_{suffix}"
                suffix += 1
            name = _import_name(candidate)
            used_names.add(name)
            deployment = onboard_package(package, output_dir / name, platform=platform, package_name=candidate, **options)
        except (OSError, TypeError, ValueError) as error:
            failed.append({"source": str(package), "error": {"type": type(error).__name__, "message": str(error)}})
            continue
        for key in ("package", "notebook", "notebook_py", "wheel", "config", "input_dir", "required_inputs_doc"):
            if deployment[key] is not None:
                deployment[key] = f"{name}/{deployment[key]}"
        workflows.append({**deployment, "deployment": f"{name}/deployment.json"})
    report = {
        "status": "completed" if workflows and not failed else "completed_with_blockers",
        "platform": platform, "source_dir": str(source_dir), "output_dir": str(output_dir),
        "manifest": "deployment_manifest.json", "workflows": workflows, "skipped": skipped, "failed": failed,
        "summary": {"onboarded": len(workflows), "skipped": len(skipped), "failed": len(failed)},
    }
    _write_json(output_dir / report["manifest"], report)
    return report
