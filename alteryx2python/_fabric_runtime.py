"""Fabric notebook support copied into each deployed workflow package."""

import builtins
from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
import hashlib
import importlib.util
from importlib import resources
import json
import logging
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sys
import warnings


_PROFILE_PARAMETERS = {
    "FILES_ROOT": "files_root", "TABLES_ROOT": "tables_root", "INPUT_SUBDIR": "input_subdir",
    "OUTPUT_SUBDIR": "output_subdir", "STORAGE_MODE": "default_format",
}


def _normalize_mount_subdir(subdir, storage_root):
    subdir = subdir.replace("\\", "/")
    windows_root = PureWindowsPath(storage_root)
    root = windows_root if windows_root.is_absolute() else PurePosixPath(storage_root)
    candidate = type(root)(subdir)
    if root.is_absolute() and candidate.is_relative_to(root):
        return "/".join(candidate.relative_to(root).parts)
    return subdir.strip("/").removeprefix("./").removeprefix(f"{root.name}/")


def _resolve_clock_parameter(manifest, config):
    clock = manifest.get("clock_parameter") or config.get("clock_parameter")
    defaults = config.get("parameters", {})
    if not clock and "as_of" in defaults and not defaults["as_of"]:
        return "as_of"
    return clock


def _optional_module(package_module, sibling):
    name = f"{package_module.__name__}.{sibling}"
    return importlib.import_module(name) if importlib.util.find_spec(name) else None


def load_config(package_module, *, config_filename, config_path, parameters, profile_defaults=None, parameter_defaults=None,
                adapter_override, run_params_json, as_of) -> tuple[dict, dict]:
    """Load deployment config and return a separate receipt for the source bytes."""
    package_files = resources.files(package_module.__name__)
    deployed_config = package_files.joinpath(config_filename)
    source = Path(config_path) if config_path else deployed_config
    config_bytes = source.read_bytes()
    settings = _optional_module(package_module, "settings")
    config = (settings.parse_settings(config_bytes, source.name) if hasattr(settings, "parse_settings")
              else json.loads(config_bytes.decode("utf-8-sig")))
    receipt = {
        "filename": config_filename, "source": "explicit" if config_path else "package",
        "build_digest": config.get("build_digest"), "sha256": hashlib.sha256(config_bytes).hexdigest(),
    }

    manifest_path = package_files.joinpath("manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig")) if manifest_path.is_file() else {}
    clock_config = config
    if config_path and not manifest.get("clock_parameter"):
        clock_config = json.loads(deployed_config.read_text(encoding="utf-8-sig"))
    clock_parameter = _resolve_clock_parameter(manifest, clock_config)

    profile = config.setdefault("profile", {})
    profile["adapter"] = adapter_override or profile.get("adapter", "fabric_onelake")
    options = profile.setdefault("options", {})
    # Older notebooks send all defaults explicitly. New notebooks use None for inheritance.
    defaults = profile_defaults if profile_defaults is not None else parameter_defaults
    overridden = set()
    for name, key in _PROFILE_PARAMETERS.items():
        value = parameters.get(name)
        if value is not None and (profile_defaults is not None or value != defaults[name]):
            options[key] = value
            overridden.add(name)
        else:
            options.setdefault(key, defaults[name])

    runtime = config.setdefault("runtime", {})
    files_root = options["files_root"]
    root_changed = "FILES_ROOT" in overridden
    for direction in ("input", "output"):
        subdir_key = f"{direction}_subdir"
        subdir_name = subdir_key.upper()
        runtime_key = f"{direction}_dir"
        subdir = _normalize_mount_subdir(options[subdir_key], files_root)
        options[subdir_key] = subdir
        directory = str(Path(files_root) / subdir)
        if profile["adapter"] != "local_fs" or root_changed or subdir_name in overridden:
            runtime[runtime_key] = directory
        else:
            runtime.setdefault(runtime_key, directory)

    overrides = json.loads(run_params_json)
    if not isinstance(overrides, dict):
        raise ValueError("RUN_PARAMS_JSON must be a JSON object")
    declared = config.get("parameters", {})
    unknown = overrides.keys() - declared.keys()
    if unknown:
        raise ValueError(f"Unknown RUN_PARAMS_JSON parameter(s): {', '.join(sorted(unknown))}")
    values = {**declared, **overrides}
    if as_of:
        runtime["as_of"] = as_of
        if clock_parameter:
            values[clock_parameter] = as_of
    elif clock_parameter and values.get(clock_parameter):
        runtime["as_of"] = values[clock_parameter]
    validate = getattr(settings or _optional_module(package_module, "cli"), "validate_parameters", None)
    config["parameters"] = validate(values, defaults=declared) if validate is not None else values
    return config, receipt


def _start_lifecycle(package_module, run_config, stack):
    hooks = run_config.get("events", {}).get("hooks", [])
    if not hooks:
        return ()

    io_utils = _optional_module(package_module, "io_utils")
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
    run_config["events"]["hooks"] = runnable_hooks
    run_config["runtime"]["non_blocking_events"] = True
    if not runnable_hooks:
        return ()

    logger_levels = {io_utils.__name__ + ".events": logging.WARNING}
    if any(hook.get("kind") == "logging" for hook in runnable_hooks):
        logger_levels["workflow.audit"] = logging.INFO
    handler = logging.StreamHandler()
    stack.callback(handler.close)
    for name, level in logger_levels.items():
        logger = logging.getLogger(name)
        stack.callback(setattr, logger, "handlers", logger.handlers)
        stack.callback(setattr, logger, "propagate", logger.propagate)
        stack.callback(logger.setLevel, logger.level)
        logger.handlers = [handler]
        logger.propagate = False
        logger.setLevel(level)
    emitted = stack.enter_context(lifecycle(run_config))
    return emitted if emitted is not None else ()


def _output_label(output, output_root):
    if output is None:
        return None
    path = Path(output)
    relative = path.relative_to(output_root) if path.is_relative_to(output_root) else None
    if not path.is_absolute() and relative is None:
        return "<output>"
    try:
        resolved_root = output_root.resolve()
        resolved_path = path.resolve()
        if resolved_path.is_relative_to(resolved_root):
            if relative is not None and ".." not in relative.parts:
                return relative.as_posix()
            return resolved_path.relative_to(resolved_root).as_posix()
    except (OSError, RuntimeError):
        pass
    return "<output>"


def _describe_outputs(records, output_root):
    groups = {}
    for record in records:
        destination = record["destination"]
        delta = record["kind"] == "delta"
        identity = destination
        display = "<output>"
        if not delta and "://" not in destination:
            path = Path(destination)
            try:
                identity = path.resolve()
            except (OSError, RuntimeError):
                identity = path.absolute()
            relative = _output_label(destination, output_root)
            if relative != "<output>":
                display = (output_root / relative).as_posix()
                if PurePosixPath(display).is_relative_to("/synfs"):
                    display = relative
        if delta:
            table = record.get("table")
            display = table if table and not any(char in table for char in "/\\") else "delta_table"
        _, entries = groups.setdefault((delta, identity), (display, []))
        entries.append(record)

    file_count = sum(not delta for delta, _ in groups)
    table_count = len(groups) - file_count
    totals = f"{file_count} {'file' if file_count == 1 else 'files'}"
    if table_count:
        totals += f", {table_count} Delta {'table' if table_count == 1 else 'tables'}"
    print(f"Written outputs ({totals})", file=sys.stderr)
    allowed_formats = {"csv", "json", "parquet", "yxdb", "excel", "blob", "email_draft",
                       "render_html", "render_xlsx", "render_pdf", "delta"}

    def order(item):
        (delta, _), (_, entries) = item
        return any(record["consumed"] for record in entries), delta

    for item in sorted(groups.items(), key=order):
        _, (display, entries) = item
        status = "handoff" if order(item)[0] else "final"
        formats = dict.fromkeys(record["format"] for record in entries if record["format"] in allowed_formats)
        tags = " ".join(f"[{fmt}]" for fmt in formats)
        print(f"  [{status}] {display} {tags}".rstrip(), file=sys.stderr)
        for record in entries:
            if "rows" in record:
                details = f'{record["rows"]} rows x {record["cols"]} cols'
                if sheet := record.get("sheet_name"):
                    details = f"{sheet!r}: {details} written"
                print(f"    {details}", file=sys.stderr)


def _print_diagnostics(package_module, options, build_digest, receipt, captured):
    archive = getattr(getattr(package_module, "__loader__", None), "archive", None)
    origin = getattr(package_module, "__file__", None)
    if archive:
        kind, basename = "wheel", Path(archive).name
    elif origin:
        kind, basename = "package", Path(origin).parent.name
    else:
        kind, basename = "unknown", ""

    def subdir_label(key):
        value = options[key]
        path = PurePosixPath(value)
        if path.is_absolute() or ":" in value or ".." in path.parts or path.parts[:1] == ("synfs",):
            return "<subdir>"
        return path.as_posix()[:120]

    def digest_label(value):
        return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) else None

    categories = Counter()
    for entry in captured:
        category = getattr(entry, "category", type(entry))
        name = getattr(category, "__name__", "")
        known = isinstance(category, type) and issubclass(category, Warning) and getattr(builtins, name, None) is category
        categories[name if known else "OtherWarning"] += 1
    details = {
        "origin": {"kind": kind, "basename": basename[:120]},
        "files_root": "/lakehouse/default/Files" if options["files_root"] == "/lakehouse/default/Files" else "<files_root>",
        "input_subdir": subdir_label("input_subdir"), "output_subdir": subdir_label("output_subdir"),
        "package_build_digest": digest_label(build_digest), "config_build_digest": digest_label(receipt["build_digest"]),
        "warnings": dict(sorted(categories.items())),
    }
    print(f"Fabric diagnostics: {json.dumps(details)}", file=sys.stderr)


def execute_deployed(package_module, config, *, receipt, diagnostics=False) -> tuple[dict, dict, str]:
    """Execute a deployed workflow and return its compact notebook summary."""
    run_config = deepcopy(config)
    run_config["runtime"]["return_frames"] = False
    with warnings.catch_warnings(record=True) as captured, ExitStack() as stack:
        warnings.simplefilter("always", RuntimeWarning)
        package_files = resources.files(package_module.__name__)
        if not isinstance(package_files, Path):
            # Generated file readers need real paths for references in a ZIP import.
            for entry in run_config.get("references", {}).values():
                path = Path(entry["path"])
                if not path.is_absolute():
                    entry["path"] = str(stack.enter_context(resources.as_file(package_files.joinpath(*path.parts))))
        lifecycle_warnings = _start_lifecycle(package_module, run_config, stack)
        result = package_module.run_pipeline(run_config)

    audit = result.get("audit", [])
    io = {"input": {}, "output": {}}
    for event in audit:
        if event.get("kind") in io and "rows" in event:
            items = io[event["kind"]].setdefault(event["step"], [])
            items.append({
                "rows": event["rows"], "cols": event["cols"],
                "matched": event.get("matched", 1), "skipped": event.get("skipped", 0),
            })
    output_root = Path(config["runtime"]["output_dir"])
    if "output_records" in result:
        _describe_outputs(result["output_records"], output_root)

    build_digest = getattr(package_module, "__deployment_build__", None)
    if isinstance(diagnostics, str):
        diagnostics = diagnostics.strip().casefold() not in {"", "false", "0", "no"}
    if diagnostics:
        _print_diagnostics(package_module, config["profile"]["options"], build_digest, receipt,
                           [*captured, *lifecycle_warnings])
    summary = {
        "stages": sum(event.get("kind") == "transform" for event in audit),
        "outputs": {key: _output_label(path, output_root) for key, path in result.get("outputs", {}).items()},
        "build_digest": build_digest,
        "config": receipt,
        "io": io,
        "matched": {key: sum(item["matched"] for events in entries.values() for item in events)
                    for key, entries in io.items()},
        "skipped": sum(int(event.get("status") == "skipped") + event.get("skipped", 0) for event in audit),
        "warnings": len(captured) + len(lifecycle_warnings),
    }
    return result, summary, json.dumps(summary, default=str)
