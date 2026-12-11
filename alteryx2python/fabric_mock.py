"""Compare a generated CLI and its emitted Fabric notebook on local file snapshots."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import shutil
import subprocess
import sys
from datetime import datetime
from fnmatch import fnmatchcase
from itertools import zip_longest
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from alteryx2python.comparison.workbook import first_workbook_difference
from alteryx2python.platform_onboard import (
    _apply_case_config, _file_parameter_keys, _flat_filename, _json_object, _source_config, _write_json, onboard_package,
)
from alteryx2python.tools.table_files import source_path_key


def _inventory(root: Path) -> dict[str, str]:
    hashes = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Replace symbolic links with regular files or directories: {path.relative_to(root)}")
        if path.is_file():
            with path.open("rb") as stream:
                hashes[path.relative_to(root).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
    return hashes


def _source_path(reference: str, root: Path, *, directory=False) -> Path:
    """Find a source in the supplied tree, retaining the longest directory suffix."""
    key = source_path_key(reference)
    if key == ".":
        return root
    candidates = [root, *root.rglob("*")] if directory else root.rglob("*")
    scored = []
    for path in candidates:
        if directory != path.is_dir():
            continue
        relative = source_path_key(path.relative_to(root).as_posix())
        absolute = source_path_key(path.as_posix())
        if key in (absolute, relative):
            return path
        a, b = key.split("/"), relative.split("/")
        score = 0
        for left, right in zip(reversed(a), reversed(b)):
            if left != right:
                break
            score += 1
        if score:
            scored.append((score, path))
    if scored:
        best = max(score for score, _ in scored)
        matches = [path for score, path in scored if score == best]
        if len(matches) == 1:
            return matches[0]
        raise ValueError(f"Multiple supplied inputs match {reference!r}. Keep their source folder names.")
    if directory and key.rsplit("/", 1)[-1] == root.name.casefold():
        return root
    raise FileNotFoundError(f"Required source input is missing: {reference!r}")


def _stage_mount(source, mounted, hashes, input_map):
    targets = {}
    directories = {}
    for origin, destination in input_map.get("directories", {}).items():
        location = _source_path(origin, source, directory=True)
        directories[location] = destination
        (mounted / destination).mkdir(parents=True, exist_ok=True)
    explicit = {}
    patterns = []
    for origin, destination in input_map.get("files", {}).items():
        if any(char in PurePosixPath(origin).name for char in "*?"):
            parent = origin.rpartition("/")[0] or "."
            patterns.append((_source_path(parent, source, directory=True), PurePosixPath(origin).name,
                             PurePosixPath(destination).parent))
            continue
        location = _source_path(origin, source)
        assigned = str(PurePosixPath(destination).with_name(location.name))
        if location in explicit and explicit[location] != assigned:
            raise ValueError(f"One source input maps to multiple mount paths: {origin!r}")
        explicit[location] = assigned
    for name in hashes:
        location = source / name
        target = explicit.get(location)
        if target is None:
            parent = next((p for p in location.parents if p in directories), None)
            if parent is not None:
                target = (Path(directories[parent]) / location.relative_to(parent)).as_posix()
            else:
                target = next(
                    ((parent / location.relative_to(root)).as_posix() for root, pattern, parent in patterns
                     if location.is_relative_to(root) and fnmatchcase(location.name.casefold(), pattern)), name,
                )
        identity = target.casefold()
        if identity in targets:
            raise ValueError(f"Supplied inputs collide at the mounted path {target!r}")
        targets[identity] = (target, name)
        path = mounted / target
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(location, path)
    return {name: target for target, name in targets.values()}


def _standalone_overrides(config, source, local, mounted_config, report, input_names):
    def relocate(value, *, directory=False):
        raw, separator, selector = value.partition("|||")
        if not directory and any(char in PurePosixPath(raw.replace(chr(92), "/")).name for char in "*?"):
            path = PurePosixPath(raw.replace(chr(92), "/"))
            location = _source_path(str(path.parent), source, directory=True) / path.name
        else:
            location = _source_path(raw, source, directory=directory)
        return str(local / location.relative_to(source)) + separator + selector

    parameters = config.get("parameters", {})
    for entry in config.get("inputs", {}).values():
        if entry.get("generated_from_output"):
            continue
        parameter = entry.get("parameter")
        if parameters.get(parameter):
            parameters[parameter] = relocate(parameters[parameter])
        else:
            entry["path"] = relocate(entry["path"])
        # The relocated path is already absolute and points at the snapshot.
        entry["external_path"] = False
    for key, entry in config.get("outputs", {}).items():
        if not entry.get("initial_workbook") and mounted_config.get("outputs", {}).get(key, {}).get("initial_workbook"):
            for item in report.get("required_inputs", []):
                if key in item.get("output_keys", []):
                    seed = mounted_config["outputs"][key]["initial_workbook"]
                    entry["initial_workbook"] = next(
                        (value for value in item["source_paths"] if _flat_filename(value, preserve_selector=True)
                         == _flat_filename(seed, preserve_selector=True)), item["source_paths"][0],
                    )
                    break
        if seed := entry.get("initial_workbook"):
            entry["initial_workbook"] = relocate(seed)
    for key, entry in config.get("operations", {}).items():
        if key.startswith("directory_"):
            entry["directory"] = relocate(entry["directory"], directory=True)
        elif key.startswith("dynamic_input_"):
            parameter = entry.get("parameter")
            if parameters.get(parameter):
                parameters[parameter] = relocate(parameters[parameter])
            else:
                entry["template"] = relocate(entry["template"])
            entry["path_aliases"] = {
                str((source / name).resolve()): str(local / name) for name in input_names
            }
        elif key.startswith("blob_input_"):
            if (options := entry.get("options")) and options[0]:
                options[0] = relocate(options[0])
            if (blob := entry.get("blob_config")) and blob.get("file_name"):
                blob["file_name"] = relocate(blob["file_name"])
    config["profile"] = {"adapter": "local_fs"}
    config.setdefault("runtime", {})["use_workflow_output_paths"] = False
    config["runtime"]["allowed_commands"] = []
    config["logging"] = {**config.get("logging", {}), "enabled": False, "file": ""}


_PROTECT_SOURCE = """
from pathlib import Path
import sys

def protect_source(path):
    root = Path(path).resolve()

    def guard(event, args):
        if event == "open" and isinstance(args[0], str) and Path(args[0]).resolve().is_relative_to(root):
            raise RuntimeError("Read the staged input copy instead of the original source tree")

    sys.addaudithook(guard)
"""


_CLI_SCRIPT = _PROTECT_SOURCE + """
import runpy

original_input, script, *args = sys.argv[1:]
protect_source(original_input)
sys.path.insert(0, str(Path(script).parent))
sys.argv = [script, *args]
runpy.run_path(script, run_name="__main__")
"""


_NOTEBOOK_SCRIPT = _PROTECT_SOURCE + """
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
protect_source(request["original_input"])
notebookutils = ModuleType("notebookutils")
notebookutils.runtime = SimpleNamespace(context={"isForPipeline": True})
exits = []
notebookutils.notebook = SimpleNamespace(exit=exits.append)

def ls(directory):
    return [
        SimpleNamespace(name=path.name, path=path.as_posix(), isDir=path.is_dir(), size=path.stat().st_size)
        for path in Path(directory).iterdir()
    ]

notebookutils.fs = SimpleNamespace(ls=ls)
sys.modules["notebookutils"] = notebookutils
namespace = {}
cells = json.loads(Path(request["notebook"]).read_text(encoding="utf-8"))["cells"]
for cell in cells:
    if cell["cell_type"] != "code":
        continue
    source = cell["source"]
    exec(compile("".join(source), f"<Fabric {cell['id']}>", "exec"), namespace)
    if cell["id"] == "parameters":
        namespace.update(request["parameters"])
    if cell["id"] == "load":
        module = sys.modules[namespace["import_name"]]
        builds = {
            "deployment": request["build_digest"],
            "package": getattr(module, "__deployment_build__", None),
            "config": namespace["config"].get("build_digest"),
        }
        if "expected_build" in namespace:
            builds["notebook"] = namespace["expected_build"]
        if not builds["deployment"] or any(build != builds["deployment"] for build in builds.values()):
            raise RuntimeError(f"Fabric deployment build mismatch: {builds}")
        if not Path(module.__file__).parents[1].samefile(request["wheel"]):
            raise RuntimeError("Fabric loaded a package outside the deployment wheel")
        if namespace["config"]["profile"]["adapter"] != "fabric_onelake":
            raise RuntimeError("Fabric file adapter was not selected")
if len(exits) != 1:
    raise RuntimeError("Fabric pipeline exit payload was not emitted exactly once")
"""


def _run_isolated(label, cwd, script, *args):
    result = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-c", script, *map(str, args)],
        cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=300,
    )
    if result.returncode:
        raise RuntimeError(f"{label} failed (exit {result.returncode}).\n{result.stderr.strip()}")


def _csv_difference(expected, actual):
    left, right = expected.read_bytes(), actual.read_bytes()
    if left == right:
        return None
    try:
        rows = [csv.reader(io.StringIO(data.decode("utf-8-sig"), newline="")) for data in (left, right)]
        for row, (one, two) in enumerate(zip_longest(*rows, fillvalue=[]), 1):
            for col, (before, after) in enumerate(zip_longest(one, two), 1):
                if before != after:
                    return {"dimension": "csv_cell", "row": row, "col": col, "expected": before, "actual": after}
    except (UnicodeDecodeError, csv.Error):
        pass
    index = next((idx for idx, pair in enumerate(zip(left, right)) if pair[0] != pair[1]), min(len(left), len(right)))
    return {"dimension": "csv_bytes", "byte_offset": index}


def compare_fabric_outputs(expected: Path, actual: Path) -> dict:
    differences, compared = [], []
    before, after = _inventory(expected), _inventory(actual)
    for name in sorted(before.keys() | after.keys()):
        left, right = expected / name, actual / name
        if name not in before or name not in after:
            difference = {"dimension": "output_inventory", "missing_from": "standalone" if name not in before else "fabric"}
        elif left.suffix.lower() in {".xlsx", ".xlsm"}:
            compared.append(name)
            difference = first_workbook_difference(left, right)
        elif left.suffix.lower() == ".csv":
            compared.append(name)
            difference = _csv_difference(left, right)
        else:
            difference = {"dimension": "unsupported_output_format", "suffix": left.suffix}
        if difference:
            differences.append({"output": name, **difference})
    if not compared and not differences:
        differences.append({"dimension": "no_outputs"})
    return {"status": "mismatch" if differences else "match", "compared_outputs": compared, "differences": differences}


def verify_fabric_deployment(
    source: Path, input_dir: Path, *, case_config: Path | None = None, answers: dict | Path | None = None,
    as_of: str | None = None, stale_output_dir: Path | None = None,
) -> dict:
    """Execute the CLI and wheel-backed notebook with independent staged inputs."""
    source, input_dir = source.resolve(), input_dir.resolve()
    if not input_dir.is_dir():
        raise ValueError(f"Input directory does not exist: {input_dir}")
    if isinstance(answers, Path):
        answers = _json_object(answers)
    answers = answers or {}
    as_of = as_of or datetime.now().isoformat(timespec="seconds")
    datetime.fromisoformat(as_of)
    hashes = _inventory(input_dir)
    with TemporaryDirectory(prefix="a2p-fabric-") as temp:
        work = Path(temp)
        existing_bundle = (source / "deployment.json").is_file()
        if existing_bundle:
            deployment = source
            report = _json_object(source / "deployment.json")
            package = source / report["package"]
        else:
            package = source
            deployment = work / "deployment"
            report = onboard_package(source, deployment, platform="fabric", case_config=case_config)
        if report["platform"] != "fabric" or not report["wheel"]:
            raise ValueError("Provide a Fabric deployment with its wheel")
        mounted_config = _json_object(deployment / report["config"])
        platform_options = mounted_config["profile"]["options"]
        if platform_options.get("default_format") != "files":
            raise ValueError("Local Fabric verification requires Files storage")
        config = _source_config(package)
        manifest_path = package / "manifest.json"
        manifest = _json_object(manifest_path) if manifest_path.is_file() else {}
        file_keys = _file_parameter_keys(config, manifest)
        declared_mounted = mounted_config.get("parameters", {})
        for key in config.get("parameters", {}).keys() & declared_mounted.keys() - file_keys:
            config["parameters"][key] = declared_mounted[key]
        if case_config is not None:
            _apply_case_config(config, case_config, manifest)
        declared = config.get("parameters", {})
        if unknown := answers.keys() - declared.keys():
            raise ValueError(f"Unknown answers: {', '.join(sorted(unknown))}")
        if (any(entry.get("format") == "email_smtp" for entry in config.get("outputs", {}).values())
                or any(hook.get("kind") == "email_smtp" for hook in config.get("events", {}).get("hooks", []))):
            raise ValueError("Use the email draft profile for local Fabric verification")
        local, fabric = work / "standalone", work / "fabric"
        local_input, mounted_input = local / "input", fabric / "input"
        local_output, mounted_output = local / "output", fabric / "output"
        shutil.copytree(input_dir, local_input)
        mounted_input.mkdir(parents=True)
        mounted_paths = _stage_mount(input_dir, mounted_input, hashes, mounted_config["profile"].get("input_map", {}))
        mounted_hashes = {target: hashes[name] for name, target in mounted_paths.items()}
        if _inventory(local_input) != hashes or _inventory(mounted_input) != mounted_hashes:
            raise RuntimeError("Staged inputs differ from the supplied SHA-256 inventory")
        for output in (local_output, mounted_output):
            if stale_output_dir:
                shutil.copytree(stale_output_dir, output)
            else:
                output.mkdir()

        config["parameters"] = {**declared, **answers}
        _standalone_overrides(config, input_dir, local_input, mounted_config, report, hashes)
        input_file_keys = {
            entry.get("parameter") for section in ("inputs", "operations")
            for entry in mounted_config.get(section, {}).values()
        }
        run_answers = {
            key: value for key, value in {**declared, **answers}.items()
            if key not in input_file_keys and value != declared_mounted.get(key)
        }
        for key in input_file_keys.intersection(answers):
            value = answers[key]
            raw, sep, selector = value.partition("|||")
            file = _source_path(raw, input_dir).relative_to(input_dir).as_posix()
            run_answers[key] = mounted_paths[file] + sep + selector
        config_file = local / "config.json"
        _write_json(config_file, config)
        local_package = local / "package"
        shutil.copytree(package, local_package, ignore=shutil.ignore_patterns("__pycache__"))
        _run_isolated("Standalone CLI", local, _CLI_SCRIPT, input_dir, local_package / "cli.py", "--config", config_file,
                      "--input-dir", local_input, "--output-dir", local_output, "--as-of", as_of)
        if _inventory(local_input) != hashes:
            raise RuntimeError("Standalone CLI changed the staged input inventory or SHA-256 hashes")

        wheel = deployment / report["wheel"]
        if existing_bundle and case_config:
            for key, entry in _json_object(case_config).get("outputs", {}).items():
                if entry.get("initial_workbook") and config.get("outputs", {}).get(key, {}).get("initial_workbook"):
                    seed = config["outputs"][key]["initial_workbook"]
                    raw, sep, selector = seed.partition("|||")
                    relative = Path(raw).relative_to(local_input).as_posix()
                    mounted_config["outputs"][key]["initial_workbook"] = mounted_paths[relative] + sep + selector
        mounted_map = mounted_config["profile"].setdefault("input_map", {}).setdefault("files", {})
        for name, target in mounted_paths.items():
            mounted_map.setdefault(source_path_key(str(input_dir / name)), target)
        notebook_config = fabric / "config.fabric.yaml"
        _write_json(notebook_config, mounted_config)
        request = fabric / "request.json"
        _write_json(request, {
            "notebook": str(deployment / report["notebook"]), "wheel": str(wheel), "original_input": str(input_dir),
            "build_digest": report["build_digest"],
            "parameters": {
                "FILES_ROOT": str(fabric), "INPUT_SUBDIR": "input", "OUTPUT_SUBDIR": "output",
                "PACKAGE_SEARCH_DIR": str(wheel.parent), "ADAPTER_OVERRIDE": "", "AS_OF": as_of,
                "RUN_PARAMS_JSON": json.dumps(run_answers), "CONFIG_PATH": str(notebook_config),
            },
        })
        _run_isolated("Fabric notebook", fabric, _NOTEBOOK_SCRIPT, request)
        if _inventory(mounted_input) != mounted_hashes or _inventory(input_dir) != hashes:
            raise RuntimeError("Fabric verification changed the input inventory or SHA-256 hashes")
        return {**compare_fabric_outputs(local_output, mounted_output), "as_of": as_of,
                "build_digest": report["build_digest"], "source_input_sha256": hashes}
