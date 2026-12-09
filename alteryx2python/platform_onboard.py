"""Deploy existing generated packages through thin platform notebooks."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
import shutil
from pathlib import Path, PurePosixPath, PureWindowsPath
from textwrap import dedent
from typing import Any
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from alteryx2python.tools.delivery import command_delay_seconds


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


def _clean_platform_paths(config: dict[str, Any], platform: str) -> list[str]:
    warnings = []
    inputs = config.get("inputs", {})
    outputs = config.get("outputs", {})
    operations = config.get("operations", {})
    for entry in inputs.values():
        entry["path"] = _flat_filename(entry["path"])
        entry.pop("external_path", None)
    for entry in outputs.values():
        if path := entry.get("path"):
            entry["path"] = _flat_filename(path) or entry.get("filename", "")
        if seed := entry.get("initial_workbook"):
            entry["initial_workbook"] = _flat_filename(seed)
    for key, entry in operations.items():
        if key.startswith("dynamic_input_") and (template := entry.get("template")):
            entry["template"] = _flat_filename(template, preserve_selector=True)
        elif key.startswith("directory_") and (directory := entry.get("directory")):
            if PureWindowsPath(directory).is_absolute() or PurePosixPath(directory).is_absolute():
                entry["directory"] = "."
                warnings.append(f"Directory {key} used `{directory}`. It now scans the INPUT_SUBDIR root.")
        elif key.startswith("blob_input_"):
            options = entry.get("options")
            if isinstance(options, list) and options and isinstance(options[0], str) and options[0]:
                options[0] = _flat_filename(options[0])
        elif key.startswith("command_"):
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
    parameters = config.get("parameters", {})
    for key, value in parameters.items():
        if not isinstance(value, str) or not value:
            continue
        if key in bound_parameters:
            raw = value.partition("|||")[0]
            if "/" in raw or "\\" in raw or PureWindowsPath(raw).drive:
                parameters[key] = _flat_filename(value, preserve_selector=True)
        elif _WINDOWS_PATH.match(value):
            warnings.append(f"Unbound parameter {key!r} keeps its Windows path `{value}`. Review its use in the workflow.")
    return warnings


def _reference_path_warnings(references: list[Path]) -> list[str]:
    warnings = []
    for path in references:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream)
            columns = next(reader, [])
            hits: dict[int, tuple[int, int, str]] = {}
            for row_number, row in enumerate(reader, start=1):
                for index, value in enumerate(row):
                    if _WINDOWS_PATH.match(value):
                        count, sample_row, sample = hits.get(index, (0, row_number, value))
                        hits[index] = (count + 1, sample_row, sample)
            for index, (count, sample_row, sample) in hits.items():
                column = columns[index] if index < len(columns) else f"#{index + 1}"
                warnings.append(
                    f"{path.name}, column {column!r}, has Windows paths in {count} data row(s) "
                    f"(row {sample_row}: `{sample}`). DynamicInput and BlobInput fall back to "
                    "`INPUT_SUBDIR / <basename>` when the original path is unavailable."
                )
    return warnings


def _write_required_inputs(
    staging: Path, package: Path, config: dict[str, Any], references: list[Path], warnings: list[str],
    *, platform: str,
) -> list[dict[str, Any]]:
    required: dict[str, dict[str, Any]] = {}
    handoffs = []
    parameters = config.get("parameters", {})
    for key, entry in config.get("inputs", {}).items():
        filename = entry["path"]
        if producer := entry.get("generated_from_output"):
            handoffs.append(f"- `{filename}` for `{key}` is generated at runtime by `{producer}`. Do not upload.")
            continue
        if (answer := parameters.get(entry.get("parameter"))) and isinstance(answer, str):
            filename = _flat_filename(answer)
        item = required.setdefault(filename, {
            "filename": filename, "formats": [], "sheet_names": [], "wildcard": any(c in filename for c in "*?"),
            "input_keys": [],
        })
        if (file_format := entry.get("format")) and file_format not in item["formats"]:
            item["formats"].append(file_format)
        sheet_name = entry.get("sheet_name")
        if sheet_name is not None and sheet_name not in item["sheet_names"]:
            item["sheet_names"].append(sheet_name)
        item["input_keys"].append(key)

    for key, entry in config.get("outputs", {}).items():
        if not (filename := entry.get("initial_workbook")):
            continue
        item = required.setdefault(filename, {
            "filename": filename, "formats": [], "sheet_names": [], "wildcard": False, "input_keys": [],
        })
        if "excel" not in item["formats"]:
            item["formats"].append("excel")
        item.setdefault("output_keys", []).append(key)

    uploads = []
    for item in required.values():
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

    operations = []
    has_delay_commands = False
    for key, entry in config.get("operations", {}).items():
        if key.startswith("dynamic_input_"):
            operations.append(f"- `{key}` (DynamicInput) uses template `{entry.get('template', '')}`.")
        elif key.startswith("directory_"):
            operations.append(f"- `{key}` (Directory) scans `{entry['directory']}` for `{entry['file_spec']}`.")
        elif key.startswith("blob_input_"):
            filename = (entry.get("options") or [""])[0]
            source = f"uses `{filename}`" if filename else "takes its filename from incoming rows"
            operations.append(f"- `{key}` (BlobInput) {source}.")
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
    return list(required.values())


def _workflow_name(package_dir: Path) -> str:
    manifest_path = package_dir / "manifest.json"
    manifest = _json_object(manifest_path) if manifest_path.is_file() else {}
    fallback = package_dir.parent.name if package_dir.name in {"o0", "o2"} else package_dir.name
    return str(manifest.get("workflow_name") or manifest.get("workflow_id") or fallback)


def _import_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return f"ayx_{slug or 'workflow'}"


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

            for path in sorted(package_dir.rglob("*")):
                relative = path.relative_to(package_dir)
                if not path.is_file() or "__pycache__" in relative.parts:
                    continue
                if path.suffix.lower() in {".py", ".yaml", ".toml", ".json"} or relative.parts[0] in {"references", "adapters"}:
                    write(f"{import_name}/{relative.as_posix()}", path.read_bytes())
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


def _notebook_cells(
    platform: str, *, workflow_name: str, import_name: str, config_filename: str,
    wheel_filename: str | None, options: dict[str, Any],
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
        comments["INPUT_SUBDIR"] = "  # Relative to FILES_ROOT. Do not prefix with Files/."
        comments["OUTPUT_SUBDIR"] = (
            "  # Relative to FILES_ROOT. Omit Files/ and use a writable sibling for a read-only Shortcut."
        )
    parameters = "\n".join(
        f"{name} = {json.dumps(value, ensure_ascii=False)}{comments.get(name, '')}"
        for name, value in defaults.items()
    )
    if platform == "fabric":
        instructions = (
            "Attach a default Lakehouse and upload the wheel or package folder to `Files/packages/`, "
            "or add the wheel to the Fabric Environment. Use the parameters cell to pass values from a Data Pipeline."
        )
        bridge = ""
        exit_code = dedent('''
            try:
                import notebookutils
            except ImportError:
                notebookutils = None
            if notebookutils is not None and getattr(notebookutils, "runtime", None) is not None:
                if notebookutils.runtime.context.get("isForPipeline", False):
                    notebookutils.notebook.exit(summary_json)
        ''').lstrip()
    else:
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
        import importlib.util
        import json
        import sys
        from importlib import resources
        from pathlib import Path

        parameter_defaults = {defaults!r}
    ''').lstrip() + bridge + dedent(f'''
        import_name = {import_name!r}
        config_filename = {config_filename!r}
        wheel_filename = {wheel_filename!r}
        search_dir = Path(PACKAGE_SEARCH_DIR)
        if importlib.util.find_spec(import_name) is None:
            wheel_path = search_dir / wheel_filename if wheel_filename else None
            if wheel_path is not None and wheel_path.is_file():
                sys.path.insert(0, str(wheel_path.resolve()))
            elif (search_dir / import_name / "__init__.py").is_file():
                sys.path.insert(0, str(search_dir.resolve()))
            else:
                raise ModuleNotFoundError(f"Upload {{import_name}} to {{search_dir}} or install its wheel in the notebook environment")

        from {import_name} import run_pipeline

        package_files = resources.files(import_name)
        config_path = Path(CONFIG_PATH or config_filename)
        if not CONFIG_PATH and not config_path.is_file():
            config_path = package_files.joinpath(config_filename)
        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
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
            subdir = profile_options[subdir_key].replace("\\\\", "/").strip("/").removeprefix("./")
            if storage_root.name:
                subdir = subdir.removeprefix(f"{{storage_root.name}}/")
            profile_options[subdir_key] = subdir
            directory = str(storage_root / subdir)
            if root_changed or globals()[subdir_name] != parameter_defaults[subdir_name]:
                runtime[runtime_key] = directory
            else:
                runtime.setdefault(runtime_key, directory)
        run_parameters = json.loads(RUN_PARAMS_JSON)
        if not isinstance(run_parameters, dict):
            raise ValueError("RUN_PARAMS_JSON must be a JSON object")
        config.setdefault("parameters", {{}}).update(run_parameters)
        if AS_OF:
            runtime["as_of"] = AS_OF
            config["parameters"]["as_of"] = AS_OF
    ''').lstrip()
    execute = dedent('''
        # Execute and audit
        from contextlib import ExitStack

        with ExitStack() as reference_files:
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
            result = run_pipeline(run_config)

        summary = {
            "stages": sum(event.get("kind") == "transform" for event in result.get("audit", [])),
            "outputs": result.get("outputs", {}),
        }
        summary_json = json.dumps(summary, default=str)
        print(summary_json)
    ''').lstrip() + "\n" + exit_code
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
) -> dict[str, Any]:
    return _ipynb(_notebook_cells("fabric", workflow_name=workflow_name, import_name=import_name,
                                  config_filename=config_filename, wheel_filename=wheel_filename, options=options))


def render_databricks_notebook(
    *, workflow_name: str, import_name: str, config_filename: str,
    wheel_filename: str | None, options: dict[str, Any],
) -> dict[str, Any]:
    return _ipynb(_notebook_cells("databricks", workflow_name=workflow_name, import_name=import_name,
                                  config_filename=config_filename, wheel_filename=wheel_filename, options=options))


def render_databricks_py(
    *, workflow_name: str, import_name: str, config_filename: str,
    wheel_filename: str | None, options: dict[str, Any],
) -> str:
    markdown, *code = _notebook_cells("databricks", workflow_name=workflow_name, import_name=import_name,
                                      config_filename=config_filename, wheel_filename=wheel_filename, options=options)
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
    config = _json_object(package_dir / "config.yaml")
    config["profile"] = {"adapter": _ADAPTERS[platform], "options": options}
    if any(key.startswith("command_") and _operation_delay(entry) is not None
           for key, entry in config.get("operations", {}).items()):
        config.setdefault("runtime", {}).setdefault("skip_delay_commands", True)
    path_warnings = _clean_platform_paths(config, platform)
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
        required_inputs = _write_required_inputs(staging, package, config, references, path_warnings, platform=platform)
        init_path = staging / package / "__init__.py"
        if not init_path.is_file():
            init_path.write_text(_PACKAGE_INIT, encoding="utf-8")
        _write_json(staging / config_path, config)
        shutil.copyfile(staging / config_path, staging / package / config_path.name)
        wheel = None
        if build_wheel:
            wheel = _write_wheel(staging / package, staging / "wheels", import_name, "0.1.0").relative_to(staging)
        notebook_options = {
            "workflow_name": workflow_name, "import_name": import_name, "config_filename": config_path.name,
            "wheel_filename": wheel.name if wheel else None, "options": options,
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
