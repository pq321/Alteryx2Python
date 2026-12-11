"""Clean, framework-free Python module templates for Phase 2 generated packages."""

from __future__ import annotations

import textwrap
from pprint import pformat
from typing import Any

from alteryx2python.generator.config_extractor import ConfigSpec
from alteryx2python.generator.source_linker import SourceLinker
from alteryx2python.parser.tool_parsers.textinput_parser import normalize_cell_text
from alteryx2python.tools.textinput import _infer_types


def render_init_py() -> str:
    return '"""Generated native Python data pipeline package."""\n\nfrom .pipeline import transform\nfrom .runner import run_pipeline\n\n__all__ = ["transform", "run_pipeline"]\n'


def render_io_adapters() -> dict[str, str]:
    return {
        "adapters/__init__.py": textwrap.dedent('''
            """Runtime I/O adapters for the generated workflow."""

            from .base import IOAdapter
            from .databricks import DatabricksAdapter
            from .fabric_onelake import FabricOneLakeAdapter
            from .local_fs import LocalFilesystemAdapter

            __all__ = ["IOAdapter", "LocalFilesystemAdapter", "FabricOneLakeAdapter", "DatabricksAdapter"]
            ''').lstrip(),
        "adapters/base.py": textwrap.dedent('''
            """I/O contract for workflow inputs, outputs and file operations."""

            from typing import Any, Protocol
            from pandas import DataFrame

            RuntimeConfig = dict[str, Any]


            class IOAdapter(Protocol):
                def read_table(self, section: str, key: str, label: str) -> DataFrame: ...
                def write_table(self, frame: DataFrame, key: str, label: str) -> str: ...
                def list_files(self, key: str) -> DataFrame: ...
                def read_blob(self, key: str, frame: DataFrame | None, **binding) -> DataFrame: ...
                def run_operation(self, key: str, *args, **kwargs): ...
            ''').lstrip(),
        "adapters/local_fs.py": textwrap.dedent('''
            """Local and mounted shared-drive adapter using the package's format handlers."""

            class LocalFilesystemAdapter:
                def __init__(self, read_table, write_table, operations):
                    self.read_table = read_table
                    self.write_table = write_table
                    self.operations = dict(operations)

                def list_files(self, key):
                    return self.run_operation(key)

                def read_blob(self, key, frame, **binding):
                    return self.run_operation(key, frame, **binding)

                def run_operation(self, key, *args, **kwargs):
                    return self.operations[key](*args, **kwargs)
            ''').lstrip(),
        "adapters/_mounted.py": textwrap.dedent(r'''
            """Shared bindings for mounted files and optional Delta Lake I/O."""

            from pathlib import Path

            from pandas import RangeIndex

            if "." in __package__:
                from ..io_utils import record_output_write
            else:
                from io_utils import record_output_write


            def _deltalake():
                try:
                    import deltalake
                except ImportError as exc:
                    raise ImportError("Delta I/O requires deltalake. Install it with `pip install deltalake`.") from exc
                return deltalake


            def _write_delta(path, frame, mode):
                write_deltalake = _deltalake().write_deltalake
                if not hasattr(frame, "__arrow_c_stream__"):
                    # pandas 2.x needs an explicit Arrow export for recent delta-rs versions.
                    from pyarrow import Table

                    frame = Table.from_pandas(frame, preserve_index=False)
                elif not isinstance(frame.index, RangeIndex):
                    # Keep the Delta schema aligned with the workflow's output columns.
                    frame = frame.reset_index(drop=True)
                write_deltalake(path, frame, mode=mode)
                return path


            class _MountedFilesystemAdapter:
                def __init__(self, config, read_local, write_local, operations, root, input_subdir, output_subdir):
                    self.config = config if config is not None else {}
                    self._read_local = read_local
                    self._write_local = write_local
                    self._operations = operations if operations is not None else {}
                    self.input_dir = Path(root) / input_subdir
                    self.output_dir = Path(root) / output_subdir

                def _effective_config(self, section, key):
                    runtime = {**self.config.get("runtime", {}),
                               "input_dir": self.input_dir, "output_dir": self.output_dir,
                               "fallback_to_input_dir": True, "override_external_inputs": True,
                               "use_workflow_output_paths": False,
                               "input_map": self.config.get("profile", {}).get("input_map", {})}
                    return {**self.config, "runtime": runtime}

                def read_table(self, section, key, label):
                    if self._read_local is None:
                        raise NotImplementedError(f"Configure a local reader for {section}/{key}.")
                    if section == "references":
                        return self._read_local(section, key, label)
                    return self._read_local(section, key, label, config_override=self._effective_config(section, key))

                def write_table(self, frame, key, label):
                    if self._write_local is None:
                        raise NotImplementedError(f"Configure a local writer for output {key}.")
                    return self._write_local(frame, key, label, config_override=self._effective_config("outputs", key))

                def _record_delta(self, destination, frame, table):
                    record_output_write(self.config.get("runtime"), destination, "delta",
                                        kind="delta", frame=frame, table=table)
                    return destination

                def list_files(self, key):
                    return self.run_operation(key)

                def read_blob(self, key, frame, **binding):
                    return self.run_operation(key, frame, **binding)

                def run_operation(self, key, *args, **kwargs):
                    operation = self._operations.get(key)
                    if operation is None:
                        raise NotImplementedError(f"Operation {key!r} is unavailable on {type(self).__name__}.")
                    return operation(*args, **kwargs)
            ''').lstrip(),
        "adapters/fabric_onelake.py": textwrap.dedent('''
            """OneLake interface for a Microsoft Fabric Python notebook."""

            from fnmatch import fnmatchcase
            from pathlib import Path

            import pandas as pd

            from ._mounted import _deltalake, _MountedFilesystemAdapter, _write_delta


            class FabricOneLakeAdapter(_MountedFilesystemAdapter):
                def __init__(self, config=None, *, read_local=None, write_local=None, operations=None,
                             workspace=None, lakehouse=None, files_root="/lakehouse/default/Files",
                             tables_root="/lakehouse/default/Tables", input_subdir="", output_subdir="",
                             default_format="files", write_mode="overwrite"):
                    super().__init__(config, read_local, write_local, operations, files_root, input_subdir, output_subdir)
                    self.workspace = workspace
                    self.lakehouse = lakehouse
                    self.files_root = files_root
                    self.tables_root = tables_root
                    self.input_subdir = input_subdir
                    self.default_format = default_format
                    self.write_mode = write_mode

                def _uses_delta(self, entry):
                    return (entry.get("storage") == "delta" or entry.get("delta_table")
                            or (self.default_format == "delta" and entry.get("storage") != "files"))

                def _delta_path(self, entry, key):
                    table = entry.get("delta_table") or entry.get("table") or key
                    return entry.get("delta_path") or str(Path(self.tables_root) / table)

                def read_table(self, section, key, label):
                    entry = self.config.get(section, {}).get(key, {})
                    if section != "references" and self._uses_delta(entry):
                        return _deltalake().DeltaTable(self._delta_path(entry, key)).to_pandas()
                    return super().read_table(section, key, label)

                def write_table(self, frame, key, label):
                    entry = self.config.get("outputs", {}).get(key, {})
                    if self._uses_delta(entry):
                        path = _write_delta(self._delta_path(entry, key), frame, entry.get("write_mode", self.write_mode))
                        return self._record_delta(path, frame, entry.get("delta_table") or entry.get("table"))
                    return super().write_table(frame, key, label)

                def list_files(self, key):
                    root = str(self.files_root)
                    if root.startswith("abfss://"):
                        try:
                            from notebookutils import fs
                        except ImportError:
                            pass
                        else:
                            entry = self.config.get("operations", {}).get(key, {})
                            parts = (root.rstrip("/"), self.input_subdir, entry.get("directory", ""))
                            directory = "/".join(part.strip("/") for part in parts if part not in ("", "."))
                            return _list_onelake_directory(fs, directory, entry)
                    return super().list_files(key)


            def _list_onelake_directory(fs, directory, entry):
                columns = ["FullPath", "Directory", "FileName", "ShortFileName", "CreationTime",
                           "LastAccessTime", "LastWriteTime", "Size"]
                attributes = ["Attribute" + name for name in (
                    "Archive", "Compressed", "Encrypted", "Hidden", "Normal", "Offline", "Readonly",
                    "ReparsePoint", "SparseFile", "System", "Temporary",
                )]
                rows = []
                pending = [directory]
                pattern = (entry.get("file_spec") or "*").casefold()
                while pending:
                    parent = pending.pop()
                    subdirs = []
                    seen = {}
                    for item in sorted(fs.ls(parent), key=lambda item: (item.name.casefold(), item.name)):
                        name = item.name.rstrip("/").casefold()
                        if name in seen:
                            raise ValueError(f"Ambiguous filename casing in {parent}: {seen[name]!r}, {item.name!r}")
                        seen[name] = item.name
                        if item.isDir:
                            if entry.get("include_subdirs"):
                                subdirs.append(item.path)
                        elif fnmatchcase(name, "*" if pattern == "*.*" else pattern):
                            rows.append([item.path, parent.rstrip("/") + "/", item.name, "", None, None, None,
                                         item.size, *([None] * len(attributes))])
                    pending.extend(reversed(subdirs))
                frame = pd.DataFrame(rows, columns=columns + attributes, dtype=object)
                return frame.astype({"Size": "Int64", **dict.fromkeys(attributes, "boolean")})
            ''').lstrip(),
        "adapters/databricks.py": textwrap.dedent('''
            """Databricks Volumes and optional Unity Catalog Delta tables."""

            from pathlib import Path

            from ._mounted import _deltalake, _MountedFilesystemAdapter, _write_delta


            class DatabricksAdapter(_MountedFilesystemAdapter):
                def __init__(self, config=None, *, read_local=None, write_local=None, operations=None,
                             catalog=None, schema=None, volume_root="/Volumes/main/default/files",
                             input_subdir="", output_subdir="", default_format="volumes", write_mode="overwrite",
                             spark=None):
                    super().__init__(config, read_local, write_local, operations, volume_root, input_subdir, output_subdir)
                    self.catalog = catalog
                    self.schema = schema
                    self.volume_root = volume_root
                    self.default_format = default_format
                    self.write_mode = write_mode
                    self.spark = spark

                def _uses_delta(self, entry):
                    storage = entry.get("storage")
                    return (storage == "delta" or entry.get("delta_table") or entry.get("table")
                            or (self.default_format == "delta" and storage not in {"files", "volumes"}))

                def _spark_session(self):
                    if self.spark is not None:
                        return self.spark
                    try:
                        from pyspark.sql import SparkSession
                    except ImportError:
                        return None
                    return SparkSession.getActiveSession()

                def _table_name(self, table):
                    if self.catalog and self.schema and "." not in table:
                        return f"{self.catalog}.{self.schema}.{table}"
                    return table

                def _delta_path(self, entry, table):
                    return entry.get("delta_path") or str(Path(self.volume_root) / "tables" / table)

                def read_table(self, section, key, label):
                    entry = self.config.get(section, {}).get(key, {})
                    if section == "references" or not self._uses_delta(entry):
                        return super().read_table(section, key, label)
                    table = entry.get("table") or entry.get("delta_table") or key
                    spark = self._spark_session()
                    if spark is not None:
                        return spark.read.table(self._table_name(table)).toPandas()
                    return _deltalake().DeltaTable(self._delta_path(entry, table)).to_pandas()

                def write_table(self, frame, key, label):
                    entry = self.config.get("outputs", {}).get(key, {})
                    if not self._uses_delta(entry):
                        return super().write_table(frame, key, label)
                    named_table = entry.get("table") or entry.get("delta_table")
                    table = named_table or key
                    mode = entry.get("write_mode", self.write_mode)
                    spark = self._spark_session()
                    if spark is not None:
                        full_name = self._table_name(table)
                        spark.createDataFrame(frame).write.format("delta").mode(mode).saveAsTable(full_name)
                        return self._record_delta(full_name, frame, full_name if named_table else None)
                    path = _write_delta(self._delta_path(entry, table), frame, mode)
                    return self._record_delta(path, frame, named_table)
            ''').lstrip(),
    }


def render_runner_py(
    spec: ConfigSpec, io_helpers: list[str], operation_helpers: dict[str, str], *, debug_trace: bool = False,
) -> str:
    imports = ["from functools import partial"] if spec.operations or "file_exists" in operation_helpers else []
    if imports:
        imports.append("from pathlib import Path")
    if "command" in operation_helpers:
        imports.extend(["import tempfile", "from contextlib import nullcontext"])
    native_email = any(entry.get("format", "").startswith("email_") for entry in spec.outputs.values())
    if native_email:
        io_helpers = [*io_helpers, "queue_email_delivery", "flush_email_deliveries"]
    relative = ["from .audit_utils import create_audit_logger", "from .pipeline import _transform",
                "from .adapters.base import IOAdapter, RuntimeConfig",
                "from .adapters.databricks import DatabricksAdapter",
                "from .adapters.fabric_onelake import FabricOneLakeAdapter",
                "from .adapters.local_fs import LocalFilesystemAdapter"]
    if io_helpers:
        relative.append(f"from .io_utils import {', '.join(io_helpers)}")
    if "render_xlsx" in operation_helpers:
        relative.append("from .io_utils import resolve_output_path")
    dynamic_yxdb = any(key.startswith("dynamic_input_") and entry.get("expected_suffix") == ".yxdb"
                       for key, entry in spec.operations.items())
    if dynamic_yxdb:
        relative.append("from ._yxdb_amp import read_amp_yxdb_if_present")
    if operation_helpers:
        relative.append(f"from .helpers import {', '.join(dict.fromkeys(operation_helpers.values()))}")
    imports.extend(["if __package__:", *[f"    {line}" for line in relative], "else:"])
    imports.extend(f"    {line.replace('from .', 'from ', 1)}" for line in relative)

    blocks = ["\n".join(imports)]
    if "directory" in operation_helpers:
        blocks.append(textwrap.dedent(f"""
            def _list_directory(entry, input_dir, *, runtime):
                name = entry["directory"]
                directory = input_dir / name
                if runtime.get("fallback_to_input_dir"):
                    directory = {operation_helpers["mounted_input_path"]}(name, directory, input_dir, runtime.get("input_map"))
                directory = directory.resolve()
                return {operation_helpers['directory']}(directory, entry["file_spec"], entry["include_subdirs"])
        """).strip())
    if "dynamic" in operation_helpers:
        amp_reader = "amp_yxdb_reader=read_amp_yxdb_if_present," if dynamic_yxdb else ""
        blocks.append(textwrap.dedent(f"""
            def _read_dynamic(entry, input_dir, parameters, frame, field, *, runtime=None):
                runtime = runtime or {{}}
                template = parameters.get(entry.get("parameter"), entry["template"])
                logical_template = entry.get("logical_template") if template == entry.get("mounted_template") else None
                filename, _, _ = {operation_helpers["split_table_reference"]}(template, entry["read_options"].get("excel_driver"))
                if (entry["action"] != "Path" or not entry["read_options"].get("excel_driver")) and Path(filename).suffix.lower() != entry["expected_suffix"]:
                    raise ValueError("Dynamic Input template must keep its configured file format")
                input_dir = Path(entry.get("input_dir", input_dir))
                logical_base = entry.get("logical_base")
                aliases = entry.get("path_aliases")
                if entry.get("require_frozen_paths"):
                    for value in frame[field].dropna().unique():
                        if isinstance(value, str) and value.strip():
                            reference = {operation_helpers['dynamic_reference']}(value, template, entry["action"])
                            filename = {operation_helpers["split_table_reference"]}(reference, entry["read_options"].get("excel_driver"))[0]
                            source = str((input_dir / filename.replace(chr(92), "/")).resolve())
                            logical_reference = {operation_helpers['dynamic_reference']}(
                                value, logical_template or template, entry["action"], fallback_to_input_dir=True,
                            )
                            logical_filename = {operation_helpers["split_table_reference"]}(logical_reference, entry["read_options"].get("excel_driver"))[0]
                            written = {operation_helpers["completed_file"]}(logical_filename, runtime, logical_base)
                            if not written and source not in (aliases or {{}}):
                                raise ValueError(f"Dynamic Input path is absent from the frozen snapshot: {{filename}}")
                options = {{"header": None, "nrows": None, **entry["read_options"]}}
                return {operation_helpers['dynamic']}(
                    frame, field, template, options, input_dir, entry["behaviour"],
                    action=entry["action"], path_aliases=aliases,
                    schema_reference=entry.get("schema_reference"),
                    filename_mode=entry.get("filename_mode", "none"),
                    fallback_to_input_dir=bool(runtime.get("fallback_to_input_dir")),
                    input_map=runtime.get("input_map"), runtime=runtime, logical_base=logical_base,
                    logical_template=logical_template,
                    {amp_reader}
                )
        """).strip())
    if "file_exists" in operation_helpers:
        blocks.append(textwrap.dedent(f"""
            def _file_exists(runtime, value):
                if written := {operation_helpers["completed_file"]}(value, runtime):
                    return {operation_helpers["file_exists"]}(written)
                aliases = runtime.get("input_aliases")
                if aliases and isinstance(value, str) and value:
                    original = Path(runtime["original_input_dir"]) / value
                    value = aliases.get(str(original.resolve()), value)
                if runtime.get("fallback_to_input_dir") and isinstance(value, str) and value:
                    input_dir = Path(runtime["input_dir"])
                    value = {operation_helpers["mounted_input_path"]}(value, input_dir / value, input_dir, runtime.get("input_map"))
                return {operation_helpers['file_exists']}(value)
        """).strip())
    if "blob_input" in operation_helpers:
        bound_blob_options = ""
        if normalize := operation_helpers.get("blob_input_options"):
            bound_blob_options = f"""
                if "blob_config" in entry:
                    blob_config = {{**entry["blob_config"], **(binding or {{}})}}
                    if amp and blob_config.get("native_output") and str(blob_config.get("modify_method", "")).casefold() == "none":
                        raise ValueError("AMP Blob Input does not accept ModifyMethod=None")
                    options = {normalize}(blob_config)
            """
        blocks.append(textwrap.dedent(f"""
            def _read_blob(entry, input_dir, frame, *, runtime=None, binding=None, amp=False):
                runtime = runtime or {{}}
                options = entry.get("options", ())
                {bound_blob_options.strip()}
                logical_file_name = None
                if options and options[0] == entry.get("mounted_file_name") and "file_name" not in (binding or {{}}):
                    logical_file_name = entry.get("logical_file_name")
                return {operation_helpers['blob_input']}(
                    frame, input_dir, *options,
                    fallback_to_input_dir=bool(runtime.get("fallback_to_input_dir")),
                    input_map=runtime.get("input_map"),
                    path_aliases=entry.get("path_aliases", runtime.get("input_aliases")),
                    runtime=runtime, logical_base=entry.get("logical_base"), logical_file_name=logical_file_name,
                )
        """).strip())
    if "command" in operation_helpers:
        blocks.append(textwrap.dedent(f"""
            def _run_command(entry, runtime, input_dir, frame, **overrides):
                entry = {{**entry, **overrides}}
                program = entry["program_name"]
                if not Path(program).is_absolute() and (input_dir / program).is_file():
                    program = str((input_dir / program).resolve())
                isolated = runtime.get("command_working_dir")
                mounted = bool(runtime.get("fallback_to_input_dir"))
                scratch = mounted and not isolated
                source_file = entry["input_file"]
                result_file = entry["output_file"]
                if not isolated and not mounted:
                    source_file = str(input_dir.resolve() / source_file) if source_file else ""
                    result_file = str(input_dir.resolve() / result_file) if result_file else ""
                kind = entry.get("write_source_kind")
                limit = entry.get("write_source_limit", -1)
                write_options = (kind, None if limit == -1 else limit, entry["write_source_arguments"]) if kind else None
                if scratch:
                    directory = tempfile.TemporaryDirectory(prefix="a2p-cmd-")
                else:
                    directory = nullcontext(Path(isolated) if isolated else input_dir / entry["working_dir"])
                with directory as work_dir:
                    return {operation_helpers['command']}(
                        program, entry["arguments"], Path(work_dir), frame, source_file,
                        result_file, runtime.get("allowed_commands"),
                        timeout=runtime.get("command_timeout_seconds", 300 if mounted else 30),
                        write_source_options=write_options, isolate_write_source=bool(isolated),
                        skip_delays=bool(runtime.get("skip_delay_commands", False)), flatten_write_source=scratch,
                    )
        """).strip())

    trace_arg = ", trace_hook=None" if debug_trace else ""
    trace_call = ", trace_hook=trace_hook" if debug_trace else ""
    lines = [
        f"def run_pipeline(config: RuntimeConfig, *, adapter: IOAdapter | None = None{trace_arg}):",
        '    tracking = {"_touched_excel_outputs": set(), "_written_db_files": {}, "_output_records": [],',
        '                "_output_frames": {}, "_written_destinations": set(), "_consumed_destinations": set()}',
        '    runtime = {**config.get("runtime", {}), **tracking}',
        '    runtime.setdefault("original_input_dir", config.get("workflow_base"))',
        '    config = {**config, "runtime": runtime}',
        '    parameters = config.get("parameters", {})',
        "    audit = create_audit_logger(config)",
        "    written_outputs = {}",
        "    operations = {}",
    ]
    if native_email:
        lines.append("    email_queue = []")
    lines.extend([
        "",
        "    def read_table(section, key, label, config_override=None):",
        "        active_config = config if config_override is None else config_override",
    ])
    for section, reader in (("inputs", "read_input_table"), ("references", "read_reference_table")):
        if reader in io_helpers:
            lines.extend([
                f"        if section == {section!r}:",
                f"            return {reader}(active_config, key, audit=audit, tool_label=label)",
            ])
    lines.append("        raise KeyError((section, key))")
    sink = ""
    if "write_output_table" in io_helpers:
        lines.extend([
            "",
            "    def write_result(frame, key, label, config_override=None):",
            "        active_config = config if config_override is None else config_override",
        ])
        lines.append("        return write_output_table(frame, active_config, key, audit=audit, tool_label=label)")
        sink = ", write_result=write_adapter_result"
    writer = "write_result" if sink else "None"
    lines.extend([
        "",
        "    if adapter is None:",
        '        profile = config.get("profile", {})',
        '        adapter_kind = profile.get("adapter", "local_fs")',
        '        if adapter_kind == "fabric_onelake":',
        '            adapter = FabricOneLakeAdapter(',
        f'                config=config, read_local=read_table, write_local={writer}, operations=operations,',
        '                **profile.get("options", {}),',
        '            )',
        '        elif adapter_kind == "databricks":',
        '            adapter = DatabricksAdapter(',
        f'                config=config, read_local=read_table, write_local={writer}, operations=operations,',
        '                **profile.get("options", {}),',
        '            )',
        '        elif adapter_kind != "local_fs":',
        '            raise ValueError(f"Unknown I/O adapter profile: {adapter_kind}")',
        '    elif isinstance(adapter, (FabricOneLakeAdapter, DatabricksAdapter)):',
        '        from copy import copy',
        '',
        '        adapter = copy(adapter)',
        '        adapter.config = {**adapter.config, "runtime": {**adapter.config.get("runtime", {}),',
        '                          **tracking, "return_frames": runtime.get("return_frames")}}',
        '    if isinstance(adapter, (FabricOneLakeAdapter, DatabricksAdapter)):',
        '        runtime = {**runtime, "input_dir": adapter.input_dir, "output_dir": adapter.output_dir,',
        '                   "fallback_to_input_dir": True,',
        '                   "input_map": config.get("profile", {}).get("input_map", {})}',
    ])
    if spec.operations:
        lines.extend(["", '    input_dir = Path(runtime.get("input_dir", "."))'])
        for key in spec.operations:
            if key.startswith("directory_"):
                call = "_list_directory, entry, input_dir, runtime=runtime"
            elif key.startswith("dynamic_input_"):
                call = "_read_dynamic, entry, input_dir, parameters, runtime=runtime"
            elif key.startswith("blob_input_"):
                call = "_read_blob, entry, input_dir, runtime=runtime"
            else:
                call = "_run_command, entry, runtime, input_dir"
            lines.extend([
                f'    entry = config["operations"][{key!r}]',
                f"    operations[{key!r}] = partial({call})",
            ])
    if "file_exists" in operation_helpers:
        lines.append('    operations["file_exists"] = partial(_file_exists, runtime)')
    lines.extend([
        "",
        "    if adapter is None:",
        f"        adapter = LocalFilesystemAdapter(read_table, {writer}, operations)",
    ])
    if sink:
        lines.extend([
            "",
            "    def write_adapter_result(frame, key, label):",
        ])
        if native_email:
            lines.extend([
                '        if config["outputs"][key]["format"].startswith("email_"):',
                "            snapshot = frame.copy()",
                "            def deliver():",
                '                path = write_output_table(snapshot, {**config, "runtime": runtime}, key, audit=audit, tool_label=label,',
                "                                          output_paths=written_outputs)",
                "                if path is not None:",
                "                    written_outputs[key] = path",
                "            queue_email_delivery(email_queue, deliver)",
                "            return",
            ])
        lines.append("        written_outputs[key] = adapter.write_table(frame, key, label)")
    if spec.operations or "file_exists" in operation_helpers:
        lines.extend([
            "    bound_operations = {}",
            "    for key in operations:",
            "        if key.startswith('directory_'):",
            "            bound_operations[key] = partial(adapter.list_files, key)",
            "        elif key.startswith('blob_input_'):",
            "            bound_operations[key] = partial(adapter.read_blob, key)",
            "        else:",
            "            bound_operations[key] = partial(adapter.run_operation, key)",
        ])
    else:
        lines.append("    bound_operations = operations")
    lines.extend([
        "",
        "    audit.start_pipeline(parameters=parameters)",
        "    try:",
        f"        result = _transform(adapter.read_table, parameters, bound_operations, run_stage=audit.run_stage, audit=audit{sink}{trace_call})",
        *(["        flush_email_deliveries(email_queue)"] if native_email else []),
        "    except Exception as exc:",
        "        audit.fail_pipeline(exc)",
        "        raise",
        "    else:",
        "        audit.finish_pipeline(outputs=written_outputs)",
        "    finally:",
        "        audit.close()",
        '    records = runtime["_output_records"]',
        '    for record in records:',
        '        record["consumed"] = record.pop("_identity") in runtime["_consumed_destinations"]',
        '    return_frames = runtime.get("return_frames")',
        '    if return_frames is None:',
        '        frames = result if not written_outputs else {}',
        '    elif return_frames:',
        '        frames = runtime["_output_frames"] if config.get("outputs") or records else result',
        '    else:',
        '        frames = {}',
        '    return {"output_dir": str(runtime.get("output_dir", "output")), "outputs": written_outputs,',
        '            "output_records": records, "frames": frames, "audit": audit.records}',
    ])
    return "\n\n\n".join([*blocks, "\n".join(lines)]) + "\n"


def render_main_py() -> str:
    return textwrap.dedent(
        '''
        """Allow both `python -m <package>` and `python -I <package_dir>` execution."""

        from pathlib import Path
        import sys

        if __package__:
            from .cli import main
        else:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from cli import main

        if __name__ == "__main__":
            raise SystemExit(main())
        '''
    ).lstrip()


def render_audit_utils_py(stage_audit: dict[str, tuple[str, str]]) -> str:
    """Emit a framework-free stdlib logging module for step-by-step pipeline auditing."""
    return textwrap.dedent(
        '''
        """Step-by-step pipeline auditing utilities backed by Python stdlib logging."""

        from __future__ import annotations

        from datetime import datetime, timezone
        import json
        import logging
        from pathlib import Path
        import sys
        import time
        from uuid import uuid4

        import pandas as pd

        PACKAGE_DIR = Path(__file__).resolve().parent
        _SENSITIVE_KEYS = ("password", "secret", "token", "api_key", "apikey", "credential")
        _LEVEL_MAP = {
            "DEBUG": logging.DEBUG,
            "INFO": logging.INFO,
            "WARNING": logging.WARNING,
            "WARN": logging.WARNING,
            "ERROR": logging.ERROR,
        }


        __STAGE_AUDIT__


        def _redact_params(params: dict | None) -> dict:
            if not params:
                return {}
            redacted: dict = {}
            for key, val in params.items():
                low = str(key).lower()
                redacted[str(key)] = "***REDACTED***" if any(part in low for part in _SENSITIVE_KEYS) else val
            return redacted


        def _frame_shape(frame: pd.DataFrame) -> dict:
            return {
                "rows": int(len(frame)),
                "cols": int(len(frame.columns)),
                "columns": [str(col) for col in frame.columns],
            }


        def _extract_frames(value: object) -> list[pd.DataFrame]:
            if isinstance(value, pd.DataFrame):
                return [value]
            if isinstance(value, (tuple, list)):
                return [item for item in value if isinstance(item, pd.DataFrame)]
            if isinstance(value, dict):
                return [item for item in value.values() if isinstance(item, pd.DataFrame)]
            return []


        class _AuditFormatter(logging.Formatter):
            def __init__(self, fmt_mode: str) -> None:
                super().__init__()
                self.fmt_mode = fmt_mode

            def format(self, record: logging.LogRecord) -> str:
                payload = getattr(record, "audit_payload", None)
                if self.fmt_mode == "jsonl":
                    if payload is None:
                        payload = {
                            "kind": "log",
                            "logger": record.name,
                            "level": record.levelname,
                            "message": record.getMessage(),
                            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                        }
                    return json.dumps(payload, ensure_ascii=False, default=str)
                ts = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")
                return f"[{ts}] {record.levelname:<5} {record.getMessage()}"


        class AuditLogger:
            """Structured and human-readable step auditor for migrated data pipelines."""

            def __init__(
                self,
                *,
                enabled: bool = True,
                level: str = "INFO",
                fmt_mode: str = "text",
                log_file: str | Path | None = None,
                scope: str | None = None,
            ) -> None:
                self.run_id = uuid4().hex[:8]
                self.scope = scope
                self.records: list[dict] = []
                self._step_counter = 0
                self._started_perf = time.perf_counter()
                norm_level = str(level or "INFO").strip().upper()
                self.enabled = bool(enabled) and norm_level != "OFF"
                self._handlers: list[logging.Handler] = []
                self._workflow_loggers: list[tuple[logging.Logger, int, bool]] = []
                self._logger = logging.getLogger(f"pipeline.audit.{self.run_id}" + (f".{scope}" if scope else ""))
                self._logger.propagate = False
                self._logger.handlers.clear()

                if self.enabled:
                    py_level = _LEVEL_MAP.get(norm_level, logging.INFO)
                    self._logger.setLevel(py_level)
                    stream_handler = logging.StreamHandler(sys.stderr)
                    stream_handler.setLevel(py_level)
                    stream_handler.setFormatter(_AuditFormatter(fmt_mode))
                    self._logger.addHandler(stream_handler)
                    self._handlers.append(stream_handler)

                    if log_file:
                        file_path = Path(log_file)
                        if not file_path.is_absolute():
                            file_path = (PACKAGE_DIR / file_path).resolve()
                        file_path.parent.mkdir(parents=True, exist_ok=True)
                        file_fmt = "jsonl" if file_path.suffix.lower() == ".jsonl" and fmt_mode == "text" else fmt_mode
                        file_handler = logging.FileHandler(file_path, encoding="utf-8")
                        file_handler.setLevel(py_level)
                        file_handler.setFormatter(_AuditFormatter(file_fmt))
                        self._logger.addHandler(file_handler)
                        self._handlers.append(file_handler)

                    for name in ("workflow.python", "workflow.message"):
                        logger = logging.getLogger(name)
                        self._workflow_loggers.append((logger, logger.level, logger.propagate))
                        logger.setLevel(py_level)
                        logger.propagate = False
                        for handler in self._handlers:
                            logger.addHandler(handler)

            def _emit(self, py_level: int, text_msg: str, payload: dict) -> None:
                self.records.append(payload)
                if self.enabled:
                    prefix = f"[run={self.run_id}" + (f" scope={self.scope}] " if self.scope else "] ")
                    self._logger.log(py_level, prefix + text_msg, extra={"audit_payload": payload})

            def close(self) -> None:
                for logger, level, propagate in self._workflow_loggers:
                    for handler in self._handlers:
                        logger.removeHandler(handler)
                    logger.setLevel(level)
                    logger.propagate = propagate
                self._workflow_loggers.clear()
                for handler in list(self._handlers):
                    self._logger.removeHandler(handler)
                    try:
                        handler.flush()
                        handler.close()
                    except OSError:
                        pass
                self._handlers.clear()

            def start_pipeline(self, *, parameters: dict | None = None) -> None:
                self._started_perf = time.perf_counter()
                safe_params = _redact_params(parameters)
                payload = {
                    "run_id": self.run_id,
                    "scope": self.scope,
                    "kind": "pipeline_start",
                    "status": "started",
                    "parameters": safe_params,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                param_text = f" | params={safe_params}" if safe_params else ""
                lvl = logging.DEBUG if self.scope else logging.INFO
                self._emit(lvl, f"START pipeline{param_text}", payload)

            def record_io(
                self,
                kind: str,
                key: str,
                tool_label: str,
                df: pd.DataFrame,
                path: Path | str | None,
                duration_ms: float,
                *,
                matched: int = 1,
                skipped: int = 0,
            ) -> None:
                self._step_counter += 1
                shape = _frame_shape(df)
                artifact_name = Path(path).name if path else key
                direction = "<-" if kind in {"input", "reference"} else "->"
                col_preview = shape["columns"][:6]
                col_str = "[" + ", ".join(col_preview) + (", ..." if len(shape["columns"]) > 6 else "") + "]"
                tool_part = f" ({tool_label})" if tool_label else ""
                payload = {
                    "run_id": self.run_id,
                    "scope": self.scope,
                    "step_index": self._step_counter,
                    "kind": kind,
                    "step": key,
                    "tool": tool_label,
                    "status": "ok",
                    "rows": shape["rows"],
                    "cols": shape["cols"],
                    "matched": matched,
                    "skipped": skipped,
                    "columns": shape["columns"],
                    "artifact": artifact_name,
                    "artifact_path": str(path) if path else None,
                    "duration_ms": round(duration_ms, 2),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                lvl = logging.DEBUG if self.scope else logging.INFO
                self._emit(
                    lvl,
                    f"[Step {self._step_counter}] {kind.upper()} {key}{tool_part} | {shape['rows']} rows x {shape['cols']} cols {col_str} {direction} {artifact_name} ({duration_ms:.2f} ms)",
                    payload,
                )

            def run_stage(self, func, /, *args, **kwargs):
                name, label, description = self._stage_metadata(func)
                return self.run_step(name, label, description, func, *args, **kwargs)

            def skip_stage(self, func):
                name, label, description = self._stage_metadata(func)
                self.skip_step(name, label, description)

            @staticmethod
            def _stage_metadata(func):
                name = func.__name__
                doc = (func.__doc__ or "").strip()
                label, description = _STAGE_AUDIT.get(name, ("CustomStage", (doc or name).splitlines()[0]))
                return name, label, description

            def run_step(self, step_name: str, tool_label: str, description: str, func, /, *args, **kwargs):
                self._step_counter += 1
                step_idx = self._step_counter
                in_frames = [arg for arg in args if isinstance(arg, pd.DataFrame)]
                in_shapes = [_frame_shape(f) for f in in_frames]
                step_params = _redact_params({k: v for k, v in kwargs.items() if k != "config" and not isinstance(v, pd.DataFrame)})
                t0 = time.perf_counter()
                try:
                    result = func(*args, **kwargs)
                except Exception as exc:
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    err_payload = {
                        "run_id": self.run_id,
                        "scope": self.scope,
                        "step_index": step_idx,
                        "kind": "transform",
                        "step": step_name,
                        "tool": tool_label,
                        "summary": description,
                        "status": "failed",
                        "inputs": in_shapes,
                        "parameters": step_params,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                        "duration_ms": round(elapsed_ms, 2),
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                    self._emit(
                        logging.ERROR,
                        f"[Step {step_idx}] FAIL {step_name} ({tool_label}) | {description} | {type(exc).__name__}: {exc} ({elapsed_ms:.2f} ms)",
                        err_payload,
                    )
                    raise

                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                out_frames = _extract_frames(result)
                out_shapes = [_frame_shape(f) for f in out_frames]

                row_delta: int | None = None
                cols_added: list[str] = []
                cols_removed: list[str] = []
                if len(in_shapes) == 1 and len(out_shapes) == 1:
                    row_delta = out_shapes[0]["rows"] - in_shapes[0]["rows"]
                    in_col_set = set(in_shapes[0]["columns"])
                    out_col_set = set(out_shapes[0]["columns"])
                    cols_added = [c for c in out_shapes[0]["columns"] if c not in in_col_set]
                    cols_removed = [c for c in in_shapes[0]["columns"] if c not in out_col_set]
                    details = [f"rows {row_delta:+d}"]
                    if cols_added:
                        details.append(f"+cols={cols_added[:5]}" + ("..." if len(cols_added) > 5 else ""))
                    if cols_removed:
                        details.append(f"-cols={cols_removed[:5]}" + ("..." if len(cols_removed) > 5 else ""))
                    shape_msg = f"{in_shapes[0]['rows']}x{in_shapes[0]['cols']} -> {out_shapes[0]['rows']}x{out_shapes[0]['cols']} ({', '.join(details)})"
                else:
                    in_str = "[" + ", ".join(f"{s['rows']}x{s['cols']}" for s in in_shapes) + "]" if in_shapes else "0"
                    out_str = (
                        f"{out_shapes[0]['rows']}x{out_shapes[0]['cols']}"
                        if len(out_shapes) == 1
                        else "[" + ", ".join(f"{s['rows']}x{s['cols']}" for s in out_shapes) + "]"
                    )
                    shape_msg = f"{in_str} -> {out_str}"

                payload = {
                    "run_id": self.run_id,
                    "scope": self.scope,
                    "step_index": step_idx,
                    "kind": "transform",
                    "step": step_name,
                    "tool": tool_label,
                    "summary": description,
                    "status": "ok",
                    "inputs": in_shapes,
                    "outputs": out_shapes,
                    "row_delta": row_delta,
                    "columns_added": cols_added,
                    "columns_removed": cols_removed,
                    "parameters": step_params,
                    "duration_ms": round(elapsed_ms, 2),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                lvl = logging.DEBUG if self.scope else logging.INFO
                self._emit(
                    lvl,
                    f"[Step {step_idx}] STEP {step_name} ({tool_label}) | {description} | {shape_msg} ({elapsed_ms:.2f} ms)",
                    payload,
                )
                return result

            def skip_step(
                self,
                step_name: str,
                tool_label: str,
                description: str,
                *,
                reason: str = "guard_condition_false",
            ) -> None:
                self._step_counter += 1
                payload = {
                    "run_id": self.run_id,
                    "scope": self.scope,
                    "step_index": self._step_counter,
                    "kind": "skip",
                    "step": step_name,
                    "tool": tool_label,
                    "summary": description,
                    "status": "skipped",
                    "reason": reason,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                lvl = logging.DEBUG if self.scope else logging.INFO
                self._emit(
                    lvl,
                    f"[Step {self._step_counter}] SKIP {step_name} ({tool_label}) | {description} | reason={reason}",
                    payload,
                )

            def finish_pipeline(self, *, outputs: dict | None = None) -> None:
                total_ms = (time.perf_counter() - self._started_perf) * 1000.0
                out_names = {k: Path(v).name if isinstance(v, (Path, str)) else str(v) for k, v in (outputs or {}).items()}
                payload = {
                    "run_id": self.run_id,
                    "scope": self.scope,
                    "kind": "pipeline_end",
                    "status": "completed",
                    "steps_executed": self._step_counter,
                    "outputs": out_names,
                    "output_groups": {key: value for key, value in (outputs or {}).items() if isinstance(value, dict)},
                    "duration_ms": round(total_ms, 2),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                lvl = logging.DEBUG if self.scope else logging.INFO
                self._emit(
                    lvl,
                    f"DONE pipeline | steps={self._step_counter} | outputs={len(out_names)} | total={total_ms:.2f} ms",
                    payload,
                )
                self.close()

            def fail_pipeline(self, error: BaseException) -> None:
                total_ms = (time.perf_counter() - self._started_perf) * 1000.0
                payload = {
                    "run_id": self.run_id,
                    "scope": self.scope,
                    "kind": "pipeline_end",
                    "status": "failed",
                    "steps_executed": self._step_counter,
                    "error_type": type(error).__name__,
                    "error": str(error),
                    "duration_ms": round(total_ms, 2),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                self._emit(
                    logging.ERROR,
                    f"FAIL pipeline | steps={self._step_counter} | {type(error).__name__}: {error} | total={total_ms:.2f} ms",
                    payload,
                )
                self.close()


        def create_audit_logger(config: dict | None = None, *, scope: str | None = None) -> AuditLogger:
            log_cfg = (config or {}).get("logging") or {}
            return AuditLogger(
                enabled=bool(log_cfg.get("enabled", True)),
                level=str(log_cfg.get("level", "INFO")),
                fmt_mode=str(log_cfg.get("format", "text")).strip().lower() or "text",
                log_file=log_cfg.get("file") or None,
                scope=scope,
            )
        '''
    ).lstrip().replace("__STAGE_AUDIT__", "_STAGE_AUDIT = " + pformat(stage_audit))


def render_io_utils_py(
    spec: ConfigSpec,
    *,
    needs_excel_in: bool = False,
    needs_excel_out: bool = False,
    needs_render_html: bool = False,
    needs_render_xlsx: bool = False,
    needs_render_pdf: bool = False,
    needs_email: bool = False,
    needs_commands: bool = False,
    needs_events: bool = False,
) -> str:
    """Emit a concise, native Python io_utils.py tailored to the features actually used."""
    imports = [
        "from __future__ import annotations",
        "import codecs",
        "from copy import deepcopy",
        "import json",
        "import os",
        "from pathlib import Path, PureWindowsPath",
        "import time",
        "import tomllib",
        "import pandas as pd",
    ]
    if needs_events:
        imports.append("from contextlib import contextmanager")
        imports.extend(["import logging", "import warnings"])
    if needs_commands or any(e.get("kind") == "command" for e in spec.events):
        imports.extend(["import shlex", "import subprocess"])
    if any(e.get("kind") == "logging" for e in spec.events):
        imports.extend([
            "import csv",
            "from datetime import datetime, timezone",
            "import io",
            "import socket",
            "from uuid import uuid4",
        ])

    reference_linker = SourceLinker()
    restore_reference_types = "out_df = _restore_reference_types(df, entry)"
    if any(entry.get("cell_parameters") for entry in spec.references.values()):
        infer_types = reference_linker.function(_infer_types)
        cell_text = reference_linker.function(normalize_cell_text)
        imports.extend(reference_linker.imports)
        restore_reference_types = textwrap.dedent(f'''
            cell_params = entry.get("cell_parameters")
            if cell_params:
                params = config.get("parameters", {{}})
                for coord, param_name in cell_params.items():
                    row, col = map(int, coord.split(":", 1))
                    if param_name in params:
                        df.iat[row, col] = {cell_text}(params[param_name])
                out_df = {infer_types}(df)
            else:
                out_df = _restore_reference_types(df, entry)
        ''').strip()

    sections: list[str] = ['"""Configuration loading and native table I/O utilities."""']
    sections.extend(reference_linker.definitions.values())

    sections.append(
        textwrap.dedent(
            '''
            PACKAGE_DIR = Path(__file__).resolve().parent


            def _deep_merge(base: dict, override: dict) -> dict:
                merged = deepcopy(base)
                for key, value in override.items():
                    if isinstance(value, dict) and isinstance(merged.get(key), dict):
                        merged[key] = _deep_merge(merged[key], value)
                    else:
                        merged[key] = deepcopy(value)
                return merged


            def _parse_config_file(path: Path) -> dict:
                raw = path.read_bytes()
                if path.suffix.lower() in {".json", ".yaml", ".yml"}:
                    return json.loads(raw.decode("utf-8-sig"))
                return tomllib.loads(raw.decode("utf-8-sig"))


            def load_config(
                config_path: str | Path | None = None,
                *,
                overrides: dict | None = None,
                input_dir: str | Path | None = None,
                output_dir: str | Path | None = None,
                use_workflow_output_paths: bool = False,
            ) -> dict:
                if use_workflow_output_paths and output_dir is not None:
                    raise ValueError("Choose workflow output paths or an isolated output directory")
                defaults = PACKAGE_DIR / "config.toml"
                if not defaults.is_file():
                    defaults = PACKAGE_DIR / "config.yaml"
                config = _parse_config_file(defaults) if defaults.is_file() else {
                    "inputs": {}, "outputs": {}, "parameters": {},
                }
                config_dir = PACKAGE_DIR
                if config_path is not None:
                    cfg_file = Path(config_path).resolve()
                    config = _deep_merge(config, _parse_config_file(cfg_file))
                    config_dir = cfg_file.parent
                if overrides:
                    config = _deep_merge(config, overrides)
                runtime = config.setdefault("runtime", {})
                runtime["override_external_inputs"] = bool(input_dir or runtime.get("input_dir"))
                resolved_in = Path(input_dir or runtime.get("input_dir") or config_dir).resolve()
                resolved_out = Path(output_dir or runtime.get("output_dir") or (config_dir / "output")).resolve()
                use_wf_paths = bool(use_workflow_output_paths or runtime.get("use_workflow_output_paths", False))
                runtime["input_dir"] = str(resolved_in)
                runtime["output_dir"] = str(resolved_out)
                runtime["use_workflow_output_paths"] = use_wf_paths
                if not use_wf_paths:
                    resolved_out.mkdir(parents=True, exist_ok=True)
                return config


            def _expand_path_tokens(raw_path: str) -> str:
                if raw_path.lower().startswith("%temp%"):
                    suffix = raw_path[len("%temp%") :].lstrip("\\\\/")
                    return str(Path(os.environ.get("TEMP", ".")) / suffix)
                return raw_path


            def _input_mount_path(runtime: dict, path: Path) -> tuple[Path, Path | None]:
                roots = (Path(runtime[key]) for key in ("input_dir", "output_dir") if runtime.get(key))
                return _mounted_path_bounds(path, roots)


            def resolve_input_path(config: dict, entry: dict) -> Path:
                if producer := entry.get("generated_from_output"):
                    return resolve_output_path(config, config["outputs"][producer])
                input_dir = Path(config.get("runtime", {}).get("input_dir") or PACKAGE_DIR)
                param_key = entry.get("parameter")
                answer = config.get("parameters", {}).get(param_key) if param_key else None
                if entry.get("parameter_required") and not answer:
                    raise ValueError(f"Required input: {param_key}")
                raw = str(answer or entry["path"])
                if entry.get("format") == "excel":
                    raw = _split_table_reference(raw, "25")[0]
                expected_suffix = entry.get("expected_suffix")
                allowed_renamed_excel = entry.get("excel_driver") == "25" and Path(raw).suffix.lower() in {".xls", ".xlsx", ".xlsm"}
                if param_key and expected_suffix and not allowed_renamed_excel and Path(raw).suffix.lower() != str(expected_suffix).lower():
                    raise ValueError(f"Input file parameter {param_key!r} must have {expected_suffix} extension")
                raw = _expand_path_tokens(raw)
                windows_path = PureWindowsPath(raw)
                _validate_wildcard_pattern(windows_path)
                runtime = config.get("runtime", {})
                if runtime.get("fallback_to_input_dir") and not entry.get("_produced_output"):
                    candidate = input_dir / raw.replace(chr(92), "/")
                    if Path(raw).is_absolute():
                        path, base = _input_mount_path(runtime, candidate)
                        if base is not None:
                            return _casefold_path(path, base=base)
                    return _mounted_input_path(raw, candidate, input_dir, runtime.get("input_map"), preserve_live=False)
                if entry.get("external_path") and not answer:
                    if config.get("runtime", {}).get("override_external_inputs"):
                        return _resolve_input_pattern(input_dir / windows_path.name)
                    return Path(raw)
                candidate = Path(raw)
                if candidate.is_absolute():
                    return _resolve_input_pattern(candidate)
                rooted = input_dir / candidate
                if param_key and not any(char in candidate.name for char in "*?") and not rooted.exists() and candidate.is_file():
                    return candidate.resolve()
                return _resolve_input_pattern(rooted)


            def resolve_output_path(config: dict, entry: dict) -> Path:
                runtime = config.get("runtime", {})
                input_dir = Path(runtime.get("input_dir") or PACKAGE_DIR)
                output_dir = Path(runtime.get("output_dir") or (PACKAGE_DIR / "output"))
                use_wf_paths = bool(runtime.get("use_workflow_output_paths", False))
                param_key = entry.get("parameter")
                answer = config.get("parameters", {}).get(param_key) if param_key else None
                if entry.get("parameter_required") and not answer:
                    raise ValueError(f"Required input: {param_key}")
                raw = _output_file_reference(entry, config.get("parameters", {}))
                if entry.get("format") == "excel":
                    raw = _split_table_reference(raw, "25")[0]
                expected_suffix = entry.get("expected_suffix")
                if expected_suffix and (param_key or entry.get("format") == "excel") and Path(raw).suffix.lower() != str(expected_suffix).lower():
                    raise ValueError(f"Output destination must have {expected_suffix} extension")
                raw = _expand_path_tokens(raw)
                if use_wf_paths:
                    candidate = Path(raw)
                    return candidate.resolve() if candidate.is_absolute() else (input_dir / candidate).resolve()
                filename = PureWindowsPath(raw).name or entry.get("filename") or Path(raw).name
                return (output_dir / filename).resolve()
            '''
        ).strip()
    )

    dynamic_in = any("action_file_format" in entry for entry in spec.inputs.values())
    dynamic_out = any("action_file_format" in entry for entry in spec.outputs.values())
    multi_file_out = any("multi_file_field" in entry for entry in spec.outputs.values())
    has_yxdb_in = any(entry.get("format") == "yxdb" for entry in spec.inputs.values())
    has_excel_in = dynamic_in or needs_excel_in or any(entry.get("format") == "excel" for entry in spec.inputs.values())
    has_csv_in = dynamic_in or any(entry.get("format", "csv") == "csv" for entry in spec.inputs.values())
    has_parquet_in = any(entry.get("format") == "parquet" for entry in spec.inputs.values())
    has_json_in = any(entry.get("format") == "json" for entry in spec.inputs.values())
    has_xml_in = any(entry.get("format") == "xml" for entry in spec.inputs.values())
    has_flat_in = any(entry.get("format") == "flat" for entry in spec.inputs.values())
    has_structured_out = any(entry.get("format") in {"json", "parquet"} for entry in spec.outputs.values())
    has_excel_out = dynamic_out or needs_excel_out or any(entry.get("format") == "excel" for entry in spec.outputs.values())
    has_csv_out = dynamic_out or any(
        entry.get("format", "csv") == "csv"
        for entry in spec.outputs.values()
    )

    io_linker = SourceLinker()
    from alteryx2python.generator.native_io import effective_table_binding, read_json_table, read_xml_table
    from alteryx2python.tools.dbfileinput import read_csv_text_table, read_excel_table, read_input_files
    from alteryx2python.tools.dbfileoutput import excel_output_selection, prepare_output_frame
    from alteryx2python.tools.table_files import (
        casefold_path, mounted_input_path, mounted_path_bounds, output_file_reference, read_structured_file,
        mark_consumed_destination, record_completed_file, record_output_write, resolve_input_pattern,
        validate_wildcard_pattern, write_structured_file,
    )

    mounted_path = io_linker.function(mounted_input_path)
    mount_bounds = io_linker.function(mounted_path_bounds)
    folded_path = io_linker.function(casefold_path)
    resolve_pattern = io_linker.function(resolve_input_pattern)
    validate_pattern = io_linker.function(validate_wildcard_pattern)
    output_reference = io_linker.function(output_file_reference)
    record_completed = io_linker.function(record_completed_file)
    record_write = io_linker.function(record_output_write)
    mark_consumed = io_linker.function(mark_consumed_destination)
    sections[-1] = (
        sections[-1].replace("_mounted_input_path(", f"{mounted_path}(")
        .replace("_mounted_path_bounds(", f"{mount_bounds}(")
        .replace("_casefold_path(", f"{folded_path}(")
        .replace("_output_file_reference(", f"{output_reference}(")
        .replace("_resolve_input_pattern(", f"{resolve_pattern}(")
        .replace("_validate_wildcard_pattern(", f"{validate_pattern}(")
    )

    from alteryx2python.tools.bloboutput import blob_output_destination, write_blob_rows
    from alteryx2python.yxdb_writer import _amp_record, write_yxdb_table

    write_blob = io_linker.function(write_blob_rows) if any(
        entry.get("format") == "blob" for entry in spec.outputs.values()
    ) else None
    if write_blob:
        from alteryx2python.tools.bloboutput import blob_output_options

        blob_destination = io_linker.function(blob_output_destination)
        blob_options = io_linker.function(blob_output_options)
    yxdb_writer = io_linker.function(write_yxdb_table) if any(
        entry.get("format") == "yxdb" for entry in spec.outputs.values()
    ) else None
    if yxdb_writer and any(entry.get("amp") and not entry.get("compatible") for entry in spec.outputs.values()):
        amp_record = io_linker.function(_amp_record)
        scalar_record = f"{amp_record}_scalar"
        io_linker.definitions[scalar_record] = io_linker.definitions[amp_record].replace(
            f"def {amp_record}(", f"def {scalar_record}(", 1,
        )
        io_linker.definitions[amp_record] = textwrap.dedent(f'''
            def {amp_record}(values, fields):
                if all(field["type"] != "FixedDecimal" for field in fields):
                    return {scalar_record}(values, fields)
                body = bytearray()
                for value, field in zip(values, fields, strict=True):
                    if field["type"] != "FixedDecimal":
                        body.extend({scalar_record}((value,), (field,)))
                    elif pd.isna(value):
                        body.append(0x44)
                    else:
                        sign, digits, exponent = value.as_tuple()
                        # The AMP FixedDecimal record stores packed BCD and a separate sign/scale byte.
                        if not 1 <= len(digits) <= 256 or not 0 <= -exponent <= 127:
                            raise ValueError(f"FixedDecimal is outside AMP YXDB bounds: {{value}}")
                        body.extend((0x04, len(digits) - 1, (sign << 7) | -exponent))
                        padded = (*digits, 0) if len(digits) % 2 else digits
                        body.extend((high << 4) | low for high, low in zip(padded[::2], padded[1::2], strict=True))
                return body
        ''').strip()
    from alteryx2python.tools.flat_ascii import read_flat_ascii
    from alteryx2python.tools.delivery import (
        deliver_event_email, deliver_native_email, flush_email_deliveries, queue_email_delivery, render_options, render_report,
    )

    flat_reader = io_linker.function(read_flat_ascii) if has_flat_in else None
    email_event = io_linker.function(deliver_event_email) if any(
        str(event.get("kind", "")).startswith("email") for event in spec.events
    ) else None
    native_delivery = io_linker.function(deliver_native_email) if needs_email else None
    render = io_linker.function(render_report) if needs_render_html or needs_render_xlsx or needs_render_pdf else None
    bound_render = io_linker.function(render_options) if render and any(
        "render_settings" in entry for entry in spec.outputs.values()
    ) else None
    if needs_email:
        queue_email = io_linker.function(queue_email_delivery)
        flush_email = io_linker.function(flush_email_deliveries)
    read_files = io_linker.function(read_input_files)
    prepare_output = io_linker.function(prepare_output_frame)
    structured_reader = io_linker.function(read_structured_file) if has_parquet_in else None
    json_reader = io_linker.function(read_json_table) if has_json_in else None
    xml_reader = io_linker.function(read_xml_table) if has_xml_in else None
    structured_writer = io_linker.function(write_structured_file) if has_structured_out else None
    yxdb_reader = csv_writer = excel_writer = None
    csv_reader = io_linker.function(read_csv_text_table) if has_csv_in else None
    excel_reader = io_linker.function(read_excel_table) if has_excel_in else None
    if has_excel_in:
        from alteryx2python.tools.dbfileinput import excel_selection_options

        select_excel_runtime = io_linker.function(excel_selection_options)
    if has_yxdb_in:
        from alteryx2python.yxdb_file import read_yxdb_frame

        yxdb_reader = io_linker.function(read_yxdb_frame)
    if has_csv_out:
        from alteryx2python.tools.dbfileoutput import write_delimited_table

        csv_writer = io_linker.function(write_delimited_table)
    from alteryx2python.file_capabilities import split_table_reference

    split_reference = io_linker.function(split_table_reference)
    if has_excel_out:
        from alteryx2python.tools.dbfileoutput import excel_append_map, excel_output_mode, write_xlsx

        append_settings = io_linker.function(excel_append_map)
        output_mode = io_linker.function(excel_output_mode)

        excel_writer = io_linker.function(write_xlsx)
        output_selection = io_linker.function(excel_output_selection)
    if dynamic_in or dynamic_out:
        table_binding = io_linker.function(effective_table_binding)
    if multi_file_out:
        from alteryx2python.tools.dbfileoutput import multi_file_partitions, validate_multi_file_paths, write_excel_partitions

        excel_partitions = io_linker.function(write_excel_partitions) if has_excel_out else None

        output_selection = io_linker.function(excel_output_selection)
        partitions = io_linker.function(multi_file_partitions)
        validate_paths = io_linker.function(validate_multi_file_paths)
    if io_linker.definitions:
        imports.extend(io_linker.future_imports())
        sections.append(io_linker.render(include_future=False).strip())
    sections.append(f"_split_table_reference = {split_reference}")
    if record_write != "record_output_write":
        sections.append(f"record_output_write = {record_write}")
    if dynamic_in or dynamic_out:
        sections.append(f"apply_table_binding = {table_binding}")

    if email_event:
        sections.append(f"_deliver_email_message = {email_event}")
    if native_delivery:
        sections.append(f"queue_email_delivery = {queue_email}\nflush_email_deliveries = {flush_email}")
        sections.append(textwrap.dedent(f"""
            def _deliver_output_email(frame, config, entry, output_paths):
                runtime = config.get("runtime", {{}})
                input_dir = Path(runtime.get("input_dir") or PACKAGE_DIR)
                output_dir = Path(runtime.get("output_dir") or (PACKAGE_DIR / "output"))
                draft = entry["format"] == "email_draft"
                destination = resolve_output_path(config, entry) if draft else None
                aliases = {{}}
                recorded = dict(output_paths or {{}})
                for key, path in (output_paths or {{}}).items():
                    if path is None:
                        continue
                    source = config["outputs"].get(key, {{}})
                    recorded.setdefault(Path(path).name, path)
                    for name in (source.get("path"), source.get("filename")):
                        if name:
                            aliases[os.path.normcase(os.path.normpath(name))] = path
                            recorded.setdefault(name, path)
                paths = {native_delivery}(
                    frame, entry, "html-draft-v1" if draft else "html-smtp-v1", input_dir, output_dir,
                    destination=destination, output_paths=recorded, attachment_aliases=aliases, runtime=runtime,
                )
                return paths[0] if paths else None
        """).strip())

    # Emit only the input reader branches required by this workflow's configured inputs.
    read_branches: list[str] = []
    if has_yxdb_in:
        read_branches.append(
            'if fmt == "yxdb":\n'
            '    from ._yxdb_amp import is_amp_yxdb, read_amp_yxdb\n'
            '    if is_amp_yxdb(path):\n'
            '        schema, rows = read_amp_yxdb(path)\n'
            '        df = pd.DataFrame(rows[:nrows], columns=[field["name"] for field in schema], dtype=object)\n'
            '        df.attrs["alteryx_schema"] = schema\n'
            '    else:\n'
            '        df = _read_yxdb(path, limit=nrows)'
        )
    if json_reader:
        keyword = "elif" if read_branches else "if"
        read_branches.append(
            f'{keyword} fmt == "json":\n'
            f'    df = {json_reader}(path, nrows, encoding=entry["encoding"],\n'
            '        structured=entry["json_structured"], single_field=entry["json_single_field"])'
        )
    if xml_reader:
        keyword = "elif" if read_branches else "if"
        read_branches.append(
            f'{keyword} fmt == "xml":\n'
            f'    df = {xml_reader}(path, nrows, element=entry["xml_element"], parse_root=entry["xml_parse_root"],\n'
            '        child_values=entry["xml_child_values"], outer=entry["xml_outer"])'
        )
    if has_parquet_in:
        keyword = "elif" if read_branches else "if"
        read_branches.append(f'{keyword} fmt == "parquet":\n'
                             f'    df = {structured_reader}(path, fmt, nrows)')
    if flat_reader:
        keyword = "elif" if read_branches else "if"
        read_branches.append(
            f'{keyword} fmt == "flat":\n'
            f'    df = {flat_reader}(path, layout_xml=entry.get("flat_layout_xml", ""),\n'
            '        layout_base_dir=input_dir, encoding=entry.get("encoding"), nrows=nrows, skiprows=skiprows)'
        )
    if has_excel_in:
        keyword = "elif" if read_branches else "if"
        read_branches.append(
            f'{keyword} fmt == "excel":\n'
            f'    df = {excel_reader}(\n'
            '        path, header=header, skiprows=skiprows, nrows=nrows,\n'
            '        sheet_name=entry.get("sheet_name", 0), usecols=entry.get("usecols"),\n'
            '        defined_name=entry.get("defined_name"), sheet_list=entry.get("sheet_list", False),\n'
            '        allow_legacy_xls=entry.get("allow_legacy_xls", False),\n'
            '    )'
        )
    if has_csv_in:
        csv_call = (
            f'df = {csv_reader}(\n'
            '    path, encoding=entry.get("encoding") or None, delimiter=entry.get("delimiter", ","),\n'
            '    header=header, skiprows=skiprows, nrows=nrows,\n'
            '    field_length=entry.get("field_length", 254) if fmt == "csv" else None,\n'
            '    **{key: entry[key] for key in ("quoting", "quotechar", "on_bad_lines", "quote_record_break") if key in entry},\n'
            ')'
        )
        if read_branches:
            read_branches.append("else:\n" + textwrap.indent(csv_call, "    "))
        else:
            read_branches.append(csv_call)
    else:
        if read_branches:
            read_branches.append('else:\n    raise ValueError(f"Unsupported input format: {fmt}")')
        else:
            read_branches.append('raise ValueError(f"Unsupported input format: {fmt}")')

    read_dispatch = textwrap.indent("\n".join(read_branches), "    ")
    sections.append(
        textwrap.dedent(
            '''
            def _read_input_file(path, entry, input_dir):
                fmt = entry.get("format", "csv")
                has_header = bool(entry.get("has_header", True))
                header = 0 if has_header else None
                skiprows = int(entry.get("skip_rows", 0))
                nrows = entry.get("max_rows")
            __READ_DISPATCH__
                return df


            def _apply_column_aliases(df: pd.DataFrame, aliases: dict, key: str) -> pd.DataFrame:
                if not aliases:
                    return df
                if not isinstance(aliases, dict):
                    raise ValueError(f"Input {key!r} column_aliases must be a mapping")
                columns = list(df.columns)
                col_set = set(columns)
                active_renames: dict[str, str] = {}
                for raw_src, raw_dst in aliases.items():
                    src, dst = str(raw_src), str(raw_dst)
                    if src == dst:
                        continue
                    if src in col_set:
                        active_renames[src] = dst
                    elif dst not in col_set:
                        raise ValueError(f"Input {key!r} column alias source {src!r} not found (target {dst!r} also absent)")
                if not active_renames:
                    return df
                for src, dst in active_renames.items():
                    if dst in col_set and dst not in active_renames:
                        raise ValueError(f"Input {key!r} column alias collision: both {src!r} and {dst!r} exist")
                renamed_columns = [active_renames.get(col, col) for col in columns]
                if len(set(renamed_columns)) != len(renamed_columns):
                    seen: set[str] = set()
                    dups = [col for col in renamed_columns if col in seen or seen.add(col)]
                    raise ValueError(f"Input {key!r} column alias collision: duplicate target {dups[0]!r}")
                out = df.rename(columns=active_renames)
                if "alteryx_schema" in df.attrs:
                    out.attrs["alteryx_schema"] = [
                        {**field, "name": active_renames.get(field["name"], field["name"])}
                        for field in df.attrs["alteryx_schema"]
                    ]
                return out


            def read_input_table(config: dict, key: str, *, audit=None, tool_label: str = "") -> pd.DataFrame:
                t0 = time.perf_counter()
                entry = config["inputs"][key]
            __SELECT_EXCEL_RUNTIME__
                path = resolve_input_path(config, entry)
                if entry.get("saved_biff97_file") and not any(char in path.name for char in "*?") and not path.exists():
                    raise FileNotFoundError(f"Excel conversion replacement is missing: {path} (saved source: {entry['saved_biff97_file']})")
                runtime = config.get("runtime", {})
                input_dir = Path(runtime.get("input_dir") or PACKAGE_DIR)
                mount_root = None
                if runtime.get("fallback_to_input_dir") and any(char in path.name for char in "*?"):
                    path, mount_root = _input_mount_path(runtime, path)
                matched_files = []
                try:
                    df = __READ_FILES__(
                        path, _read_input_file, entry=entry, input_dir=input_dir,
                        name_mode=entry.get("filename_mode", "none"),
                        recursive=entry.get("search_subdirs", False),
                        directory_order=entry.get("directory_order", False),
                        matched_files=matched_files,
                        mount_root=mount_root,
                    )
                except FileNotFoundError as exc:
                    relative = Path(entry["path"])
                    if (not relative.anchor and len(relative.parts) > 1
                            and Path(relative.parts[0]) == Path(input_dir.name)
                            and path == __RESOLVE_INPUT_PATTERN__(input_dir / relative)):
                        raise FileNotFoundError(
                            f"{exc}. Pass {str(input_dir.parent)!r} as --input-dir "
                            f"or update the path for {key!r} in config.toml."
                        ) from exc
                    raise
                if aliases := entry.get("column_aliases"):
                    df = _apply_column_aliases(df, aliases, key)
                for file in matched_files:
                    __MARK_CONSUMED__(runtime, file)
                if audit is not None:
                    audit.record_io("input", key, tool_label, df, path, (time.perf_counter() - t0) * 1000.0,
                                    matched=len(matched_files))
                return df
            '''
            ).strip().replace("__READ_DISPATCH__", read_dispatch)
            .replace("__READ_FILES__", read_files)
            .replace("__MARK_CONSUMED__", mark_consumed)
            .replace("__RESOLVE_INPUT_PATTERN__", resolve_pattern)
            .replace("__SELECT_EXCEL_RUNTIME__", textwrap.indent(textwrap.dedent(f"""
                if entry.get("format") == "excel":
                    answer = config.get("parameters", {{}}).get(entry.get("parameter"))
                    _, marker, selector = _split_table_reference(answer, "25")
                    if marker:
                        entry = dict(entry)
                        limit = entry.get("selector_max_rows", -1)
                        selected = {select_excel_runtime if has_excel_in else None}(selector, {{
                            "skiprows": entry.get("selector_skip_rows", 0),
                            "nrows": None if limit == -1 else limit,
                            "header": 0 if entry.get("has_header", True) else None,
                        }})
                        for name in ("sheet_name", "defined_name", "usecols", "sheet_list"):
                            entry.pop(name, None)
                            if name in selected:
                                entry[name] = selected[name]
                        entry.update(skip_rows=selected["skiprows"], max_rows=selected["nrows"])
            """).strip(), "    ") if has_excel_in else "")
    )

    if spec.references:
        sections.append(
            textwrap.dedent(
                '''
                def read_reference_table(config: dict, key: str, *, audit=None, tool_label: str = "") -> pd.DataFrame:
                    t0 = time.perf_counter()
                    entry = config["references"][key]
                    rel_path = Path(entry["path"])
                    path = rel_path if rel_path.is_absolute() else (PACKAGE_DIR / rel_path)
                    df = pd.read_csv(path, dtype=object, keep_default_na=False)
                    for col, indices in (entry.get("null_rows") or {}).items():
                        if col in df.columns:
                            df.loc[indices, col] = None
                    __RESTORE_REFERENCE_TYPES__
                    if audit is not None:
                        audit.record_io("reference", key, tool_label, out_df, path, (time.perf_counter() - t0) * 1000.0)
                    return out_df


                def _restore_reference_types(df: pd.DataFrame, entry: dict) -> pd.DataFrame:
                    dtypes = entry.get("dtypes") or {}
                    result: dict[str, pd.Series] = {}
                    for col in entry.get("columns", list(df.columns)):
                        target_dtype = dtypes.get(col, "object")
                        series = df[col]
                        if target_dtype in {"int64", "Int64", "Int32", "Int16", "UInt8"}:
                            parsed = []
                            has_null = False
                            for v in series:
                                if v is None or v == "" or pd.isna(v):
                                    parsed.append(pd.NA)
                                    has_null = True
                                else:
                                    s = str(v).strip()
                                    try:
                                        parsed.append(int(s))
                                    except ValueError:
                                        try:
                                            f = float(s)
                                            parsed.append(int(f) if f.is_integer() else pd.NA)
                                            if not f.is_integer():
                                                has_null = True
                                        except ValueError:
                                            parsed.append(pd.NA)
                                            has_null = True
                            use_dtype = "int64" if target_dtype == "int64" and not has_null else (
                                "Int64" if target_dtype == "int64" else target_dtype
                            )
                            result[col] = pd.Series(parsed, index=series.index, dtype=use_dtype)
                        elif target_dtype in {"float64", "Float64"}:
                            result[col] = pd.to_numeric(series.replace("", pd.NA), errors="coerce").astype("float64")
                        elif target_dtype in {"bool", "boolean"}:
                            mapped = series.map(
                                lambda v: pd.NA if v is None or v == "" else str(v).strip().lower() in {"true", "1"}
                            )
                            result[col] = mapped.astype("boolean" if mapped.isna().any() or target_dtype == "boolean" else "bool")
                        elif target_dtype.startswith("datetime64"):
                            result[col] = pd.to_datetime(series.replace("", pd.NA), errors="coerce").astype(target_dtype)
                        else:
                            result[col] = series.astype(target_dtype)
                    out_df = pd.DataFrame(result)
                    if schema := entry.get("schema"):
                        out_df.attrs["alteryx_schema"] = schema
                    return out_df
                '''
            ).strip().replace(
                "    __RESTORE_REFERENCE_TYPES__",
                textwrap.indent(restore_reference_types, "    "),
            )
        )

    # Output writer
    writer_code = textwrap.dedent(
        f'''
        def _write_output_impl(out_df: pd.DataFrame, config: dict, entry: dict, *, logical_reference=None) -> Path:
            fmt = entry.get("format", "csv")
            runtime = config.get("runtime", {{}})
            logical_base = entry.get("logical_base")
            if logical_reference is None:
                logical_reference = {output_reference}(entry, config.get("parameters", {{}}), logical=True)

            def record(path, *, sheet_name=None):
                {record_completed}(runtime, logical_reference, logical_base, path)
                {record_write}(runtime, path, fmt, frame=out_df, sheet_name=sheet_name)
                return path
        '''
    ).strip()

    if write_blob:
        writer_code += "\n\n" + textwrap.indent(textwrap.dedent(f"""
            if fmt == "blob":
                input_dir = Path(runtime.get("input_dir") or PACKAGE_DIR)
                output_dir = Path(runtime.get("output_dir") or (PACKAGE_DIR / "output"))
                root, preserve_subdirs = {blob_destination}(
                    output_dir, runtime.get("use_workflow_output_paths"),
                    capture_root=entry.get("capture_output_root"), capture_dir=runtime.get("capture_output_dir"),
                )
                options = {blob_options}({{
                    "file_name": entry["path"],
                    "blob_field": entry["blob_field"],
                    "modify_method": entry["modify_method"],
                    "modify_filename_field": entry["filename_field"],
                }})
                paths = {write_blob}(out_df, input_dir, *options, output_root=root,
                                     preserve_subdirs=preserve_subdirs, runtime=runtime,
                                     logical_filename=logical_reference, logical_base=logical_base)
                for path in paths:
                    {record_write}(runtime, path, fmt, kind="blob")
                return paths[-1] if paths else output_dir
        """).strip(), "    ")

    if has_excel_out:
        writer_code += "\n\n" + textwrap.indent(
            textwrap.dedent(
                f'''
                if fmt == "excel":
                    path = resolve_output_path(config, entry)
                    sheet_name = str(entry.get("sheet_name") or "Sheet1")
                    cell_range = entry.get("cell_range")
                    answer = config.get("parameters", {{}}).get(entry.get("parameter"))
                    _, marker, selector = _split_table_reference(answer, "25")
                    if marker:
                        sheet_name, cell_range = {output_selection}(selector)
                    has_header = bool(entry.get("has_header", True))
                    seed = _excel_seed(config, entry)
                    touched = config.get("runtime", {{}}).get("_touched_excel_outputs")
                    mode = entry.get("excel_mode")
                    mapping, fields = entry.get("append_map"), entry.get("append_fields", ())
                    if "_action_output_option" in entry:
                        mode = {output_mode}({{"format_specific_options": {{"OutputOption": entry["_action_output_option"]}}}})
                    if mode not in ("append", "delete_and_append"):
                        mapping, fields = None, ()
                    elif "saved_append_map" in entry:
                        import json

                        saved_map = json.loads(entry["saved_append_map"])
                        mapping, fields = {append_settings}({{"format_specific_options": {{"AppendMap": saved_map}}}}, mode=mode)
                    sheet_name = _write_excel(
                        path, out_df, sheet_name, header=has_header,
                        replace_sheet=bool(entry.get("replace_sheet")), sheet_index=entry.get("sheet_index"),
                        mode=mode, cell_range=cell_range, initial_workbook=seed,
                        preserve_format=bool(entry.get("preserve_format", True)),
                        native_integer_style=entry.get("native_integer_style", False),
                        append_map=mapping, append_fields=fields,
                        expected_suffix=entry.get("expected_suffix"),
                        start_from_seed=bool(seed and (touched is None or path not in touched)),
                    )
                    if touched is not None:
                        touched.add(path)
                    return record(path, sheet_name=sheet_name)
                '''
            ).strip(),
            "    ",
        )

    if render:
        render_binding = (
            'if "render_settings" in entry:\n'
            '        settings = {**entry["render_settings"], "output_file": entry["path"]}\n'
            f'        entry = {{**entry, **{bound_render}(settings, entry["render_default"])}}'
        ) if bound_render else ""
        writer_code += "\n\n" + textwrap.indent(
            textwrap.dedent(
                f"""
                if fmt in {{"render_html", "render_xlsx", "render_pdf"}}:
                    __RENDER_BINDING__
                    workflow_base = Path(runtime.get("input_dir") or PACKAGE_DIR) if runtime.get("use_workflow_output_paths") else None
                    paths = {render}(out_df, resolve_output_path(config, entry), entry, workflow_base=workflow_base)
                    for path in paths:
                        {record_write}(runtime, path, fmt, kind="render")
                    return next(iter(paths)) if len(paths) == 1 else None
                """
            ).strip().replace("__RENDER_BINDING__", render_binding), "    ",
        )

    if has_structured_out:
        writer_code += (
            '\n\n    if fmt in {"json", "parquet"}:\n'
            '        path = resolve_output_path(config, entry)\n'
            f'        {structured_writer}(path, out_df, fmt)\n'
            '        return record(path)'
        )
    if yxdb_writer:
        writer_code += "\n\n" + textwrap.indent(textwrap.dedent(f'''
            if fmt == "yxdb":
                path = resolve_output_path(config, entry)
                fields = []
                for field in out_df.attrs.get("alteryx_schema", []):
                    if field["type"] == "FixedDecimal" and "." in str(field.get("size", "")):
                        width, scale = str(field["size"]).split(".")
                        field = dict(field, size=int(width), scale=int(scale))
                    fields.append(field)
                if fields:
                    out_df = out_df.copy(deep=False)
                    out_df.attrs["alteryx_schema"] = fields
                {yxdb_writer}(path, out_df, amp=entry["amp"], compatible=entry["compatible"],
                    save_source=entry["save_source"], text_input=entry["text_input"])
                return record(path)
        ''').strip(), "    ")
    if has_csv_out:
        writer_code += "\n\n" + textwrap.indent(
            textwrap.dedent(
                '''
                path = resolve_output_path(config, entry)
                path.parent.mkdir(parents=True, exist_ok=True)
                delimiter = str(entry.get("delimiter", ","))
                encoding = str(entry.get("encoding", "utf-8"))
                has_header = bool(entry.get("has_header", True))
                line_terminator = str(entry.get("line_terminator", "\\n"))
                _write_csv(path, out_df, header=has_header, delimiter=delimiter,
                           line_ending=line_terminator, encoding=encoding,
                           quote_mode=entry.get("quote_mode", "false"), midnight_as_date=True,
                           native_rendering=True)
                return record(path)
                '''
            ).strip(),
            "    ",
        )
    else:
        writer_code += '\n\n    raise ValueError(f"Unsupported output format: {fmt}")'
    if multi_file_out:
        writer_code += "\n\n\n" + textwrap.dedent(f'''
            def _write_multi_file(frame, config, entry, key, audit, tool_label, started):
                fmt = entry["format"]
                excel = fmt == "excel"
                runtime = config.get("runtime", {{}})
                groups = list({partitions}(
                    frame, entry["multi_file_template"], entry["multi_file_field"],
                    entry["multi_file_mode"], entry["keep_file_field"], entry.get("expected_suffix", ".csv"),
                    excel=excel, migrate_biff97=entry.get("migrate_biff97", False),
                ))
                paths = [resolve_output_path(config, {{**entry, "path": name}}) for name, _, _ in groups]
                if excel:
                    sheets = {excel_partitions}(
                        paths, groups, mode=entry["excel_mode"], header=bool(entry.get("has_header", True)),
                        preserve_format=bool(entry.get("preserve_format", True)),
                        native_integer_style=entry.get("native_integer_style", False),
                        append_map=entry.get("append_map"), append_fields=entry.get("append_fields", ()),
                        expected_suffix=entry.get("expected_suffix"),
                        initial_workbook=_excel_seed(config, entry),
                        touched=runtime.get("_touched_excel_outputs"),
                    )
                else:
                    {validate_paths}(paths)
                    sheets = [None] * len(paths)
                for path, (name, _, rows), sheet in zip(paths, groups, sheets, strict=True):
                    if not excel:
                        _write_output_impl(rows, config, {{**entry, "path": name}}, logical_reference=name)
                    else:
                        {record_completed}(runtime, name, entry.get("logical_base"), path)
                        {record_write}(runtime, path, fmt, frame=rows, sheet_name=sheet)
                    if audit is not None:
                        audit.record_io("output", key, tool_label, rows, path, (time.perf_counter() - started) * 1000.0)
                return paths[-1] if paths else None
        ''').strip()
    if has_excel_out:
        writer_code = textwrap.dedent('''
            def _excel_seed(config, entry):
                if seed := entry.get("initial_workbook"):
                    path, _, _ = _split_table_reference(seed, "25")
                    return resolve_input_path(config, {"path": path})

        ''').lstrip() + "\n" + writer_code
    writer_code += "\n\n\n" + textwrap.dedent(
        '''
        def write_output_table(
            df: pd.DataFrame,
            config: dict,
            key: str,
            *,
            audit=None,
            tool_label: str = "",
            output_paths=None,
        ) -> Path:
            t0 = time.perf_counter()
            entry = config["outputs"][key]
        __EMAIL_DISPATCH__
            out_df = __PREPARE_OUTPUT__(df, entry.get("max_rows"), entry.get("suppress_blank_file"))
            if out_df is None:
                if audit is not None:
                    audit.record_io("output", key, tool_label, df.iloc[:0], None,
                                    (time.perf_counter() - t0) * 1000.0, matched=0, skipped=1)
                return None
        __MULTI_FILE_DISPATCH__
            written_path = _write_output_impl(out_df, config, entry)
            if audit is not None:
                audit.record_io("output", key, tool_label, out_df, written_path, (time.perf_counter() - t0) * 1000.0)
            return written_path
        '''
    ).strip().replace("__PREPARE_OUTPUT__", prepare_output).replace(
        "__EMAIL_DISPATCH__",
        '    if entry["format"].startswith("email_"):\n'
        '        path = _deliver_output_email(df, config, entry, output_paths)\n'
        '        if audit is not None and path is not None:\n'
        '            audit.record_io("output", key, tool_label, df, path, (time.perf_counter() - t0) * 1000.0)\n'
        '        return path' if needs_email else "",
    ).replace(
        "__MULTI_FILE_DISPATCH__",
        '    if "multi_file_field" in entry:\n'
        '        return _write_multi_file(out_df, config, entry, key, audit, tool_label, t0)' if multi_file_out else "",
    )
    sections.append(writer_code)

    if needs_commands or any(e.get("kind") == "command" for e in spec.events):
        sections.append(
            textwrap.dedent(
                '''
                def run_allowlisted_command(
                    program: str,
                    arguments: str,
                    working_dir: Path,
                    allowed_commands: list[str] | tuple[str, ...],
                    timeout: int = 30,
                ) -> None:
                    prog_path = Path(program)
                    allowed_resolved = {Path(item).resolve() for item in allowed_commands}
                    allowed_names = {str(item).lower() for item in allowed_commands}
                    resolved_prog = prog_path.resolve() if prog_path.exists() else None
                    if (resolved_prog not in allowed_resolved) and (program.lower() not in allowed_names):
                        raise PermissionError(f"Command is not in allowed_commands: {program}")
                    working_dir.mkdir(parents=True, exist_ok=True)
                    argv = [str(resolved_prog or program), *shlex.split(arguments, posix=(os.name != "nt"))]
                    argv = [part.strip(\'"\') if os.name == "nt" and len(part) >= 2 and part[0] == part[-1] == \'"\' else part for part in argv]
                    subprocess.run(argv, cwd=str(working_dir), check=True, timeout=timeout)
                '''
            ).strip()
        )

    if any(e.get("kind") == "logging" for e in spec.events):
        sections.append(
            textwrap.dedent(
                '''
                def configure_workflow_logging(path: Path | None, columns_path: Path | None = None) -> None:
                    if columns_path is not None and path is None:
                        raise ValueError("--workflow-log-columns requires --workflow-log")
                    columns = json.loads(columns_path.read_text(encoding="utf-8-sig")) if columns_path else None

                    class _CsvFormatter(logging.Formatter):
                        def format(self, record: logging.LogRecord) -> str:
                            payload = json.loads(record.getMessage())
                            stream = io.StringIO(newline="")
                            csv.writer(stream).writerow(payload[k] for k in (columns or []))
                            return stream.getvalue().removesuffix("\\r\\n")

                    logger = logging.getLogger("workflow.audit")
                    logger.handlers.clear()
                    handler = logging.FileHandler(path, encoding="utf-8") if path else logging.StreamHandler()
                    handler.setFormatter(_CsvFormatter() if columns is not None else logging.Formatter("%(message)s"))
                    logger.addHandler(handler)
                    logger.setLevel(logging.INFO)
                    logger.propagate = False


                def _emit_workflow_log(
                    run_meta: tuple[str, str],
                    workflow_name: str,
                    event_id: str,
                    working_dir: Path,
                    warning_count: int,
                    error_count: int,
                    error: BaseException | None = None,
                ) -> None:
                    run_id, started_at = run_meta
                    payload = {
                        "run_id": run_id,
                        "workflow": workflow_name,
                        "event_id": event_id,
                        "started_at": started_at,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                        "status": "failed" if error is not None else "success",
                        "server": os.environ.get("ALTERYX_LOG_SERVER"),
                        "user": os.environ.get("USERNAME") or os.environ.get("USER"),
                        "computer_name": socket.gethostname(),
                        "working_dir": str(working_dir),
                        "warning_count": warning_count,
                        "error_count": error_count,
                        "conversion_error_count": None,
                        "error_type": type(error).__name__ if error is not None else None,
                        "error": str(error) if error is not None else None,
                    }
                    logger = logging.getLogger("workflow.audit")
                    logger.log(logging.ERROR if error is not None else logging.INFO, json.dumps(payload, ensure_ascii=False))
                '''
            ).strip()
        )

    if needs_events:
        has_log_ev = any(e.get("kind") == "logging" for e in spec.events)
        sections.append(
            textwrap.dedent(
                f'''
                NON_BLOCKING_WORKFLOW_EVENTS = True


                def _run_event_hooks(config: dict, phase: str, captured_warnings, error: BaseException | None = None, run_meta=None) -> None:
                    hooks = config.get("events", {{}}).get("hooks", [])
                    if not hooks:
                        return
                    runtime = config.get("runtime", {{}})
                    input_dir = Path(runtime.get("input_dir") or PACKAGE_DIR)
                    output_dir = Path(runtime.get("output_dir") or (PACKAGE_DIR / "output"))
                    params = {{k: str(v) for k, v in config.get("parameters", {{}}).items()}}
                    warning_count = len(captured_warnings)
                    warned = warning_count > 0
                    active_timings = {{"before"}} if phase == "before" else (
                        {{"after", "failure", "failure_or_warnings"}} if phase == "failure" else
                        {{"after", "success", "warnings" if warned else "clean_success", *({{"failure_or_warnings"}} if warned else set())}}
                    )

                    def fmt_str(template: str) -> str:
                        try:
                            return template.format(**params)
                        except KeyError:
                            return template

                    for hook in hooks:
                        if hook.get("when") not in active_timings:
                            continue
                        try:
                            kind = hook.get("kind", "command")
                            if kind == "logging":
                                {"_emit_workflow_log(run_meta, hook.get('workflow_name', 'workflow'), str(hook['id']), input_dir, warning_count, int(error is not None), error)" if has_log_ev else "pass"}
                            elif kind in {{"email_draft", "email_smtp"}}:
                                atts = []
                                for spec_att in hook.get("attachments", []):
                                    if str(spec_att).startswith("output:"):
                                        atts.append(output_dir / str(spec_att)[7:])
                                    else:
                                        atts.append(input_dir / fmt_str(str(spec_att)))
                                dest = (output_dir / hook["draft_filename"]) if kind == "email_draft" and hook.get("draft_filename") else None
                                _deliver_email_message(
                                    fmt_str(hook.get("sender", "")),
                                    fmt_str(hook.get("recipient", "")),
                                    fmt_str(hook.get("subject", "")),
                                    fmt_str(hook.get("body", "")),
                                    atts,
                                    dest,
                                    is_html=False,
                                    host=fmt_str(hook.get("host", "")),
                                    port=fmt_str(str(hook.get("port", ""))),
                                    security=fmt_str(hook.get("security", "")),
                                    authentication=bool(hook.get("authentication", False)),
                                    username=fmt_str(hook.get("username", "")),
                                    workflow_name=hook.get("workflow_name", "workflow"),
                                    working_dir=runtime.get("event_working_dir") or input_dir,
                                    warnings=[item.message for item in captured_warnings],
                                    error=error,
                                )
                            else:
                                prog = fmt_str(str(hook.get("program", "")))
                                if not Path(prog).is_absolute() and (input_dir / prog).is_file():
                                    prog = str((input_dir / prog).resolve())
                                work_dir_raw = fmt_str(str(hook.get("working_dir", "")))
                                ev_dir = Path(runtime["event_working_dir"]) if runtime.get("event_working_dir") else (
                                    (input_dir / work_dir_raw) if work_dir_raw else input_dir
                                )
                                run_allowlisted_command(
                                    prog,
                                    fmt_str(str(hook.get("arguments", ""))),
                                    ev_dir,
                                    runtime.get("allowed_commands", ()),
                                    int(hook.get("timeout", 30)),
                                )
                        except Exception as hook_error:
                            if not runtime.get("non_blocking_events", False):
                                raise
                            message = f"Workflow event {{hook.get('id')}} ({{hook.get('when')}}) failed: {{hook_error}}"
                            logging.getLogger(__name__ + ".events").warning(message)
                            warnings.warn(message, RuntimeWarning)


                @contextmanager
                def workflow_lifecycle(config: dict):
                    run_meta = {"(str(uuid4()), datetime.now(timezone.utc).isoformat())" if has_log_ev else "None"}
                    with warnings.catch_warnings(record=True) as captured_warnings:
                        warnings.simplefilter("always", RuntimeWarning)
                        try:
                            _run_event_hooks(config, "before", captured_warnings, None, run_meta)
                            yield captured_warnings
                        except Exception as exc:
                            try:
                                _run_event_hooks(config, "failure", captured_warnings, exc, run_meta)
                            except BaseException as hook_error:
                                logging.getLogger(__name__ + ".events").warning(
                                    "Failure workflow event dispatch failed: %s", hook_error
                                )
                            raise
                        else:
                            _run_event_hooks(config, "success", captured_warnings, None, run_meta)
                '''
            ).strip()
        )

    ordered_imports = sorted(set(imports), key=lambda line: (not line.startswith("from __future__ import "), line))
    sections[0] += "\n\n" + "\n".join(ordered_imports)
    rendered = "\n\n\n".join(sections) + "\n"
    if yxdb_reader:
        rendered = rendered.replace("_read_yxdb(path", f"{yxdb_reader}(path")
    if csv_writer:
        rendered = rendered.replace("_write_csv(path", f"{csv_writer}(path")
    if excel_writer:
        rendered = rendered.replace("_write_excel(", f"{excel_writer}(")
    return rendered


def render_cli_py(spec: ConfigSpec) -> str:
    """Emit cli.py supporting both `python -m <pkg>` and `python <pkg>/cli.py`."""
    has_events = bool(spec.events)
    has_log = any(e.get("kind") == "logging" for e in spec.events)

    imports = [
        "from __future__ import annotations",
        "import argparse",
        "from datetime import date",
        "from difflib import get_close_matches",
        "import math",
        "from pathlib import Path",
        "import sys",
    ]

    bootstrap = textwrap.dedent(
        '''
        if __package__ in {None, ""}:
            sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
            from {pkg_placeholder} import noop  # replaced dynamically if needed
        '''
    )
    # Use clean relative-or-local import fallback so both `python -m pkg` and `python pkg/cli.py` work!
    import_block = textwrap.dedent(
        f'''
        if __package__:
            from .io_utils import load_config{(", configure_workflow_logging" if has_log else "")}{(", workflow_lifecycle" if has_events else "")}
            from .runner import run_pipeline
        else:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from io_utils import load_config{(", configure_workflow_logging" if has_log else "")}{(", workflow_lifecycle" if has_events else "")}
            from runner import run_pipeline
        '''
    ).strip()

    meta_literal = repr(spec.parameter_meta)

    validation_block = textwrap.dedent(
        f'''
        PARAMETER_SCHEMA = {meta_literal}


        def _prompt_interactive(parameters: dict) -> dict:
            updated = dict(parameters)
            for key, meta in PARAMETER_SCHEMA.items():
                default = updated.get(key, "")
                label = meta.get("description") or meta.get("name") or key
                kind = meta.get("kind", "TextBox")
                if meta.get("choices"):
                    print(f"Choices for {{label}}: {{', '.join(map(str, meta['choices']))}}", file=sys.stderr)
                raw = input(f"{{label}} ({{kind}}) [{{default}}]: ").strip()
                if raw:
                    updated[key] = raw
            return updated


        def validate_parameters(parameters: dict, *, defaults: dict | None = None) -> dict:
            defaults = parameters if defaults is None else defaults
            cleaned = dict(parameters)
            for key, meta in PARAMETER_SCHEMA.items():
                val = cleaned.get(key)
                if meta.get("required") and (val is None or val == ""):
                    raise ValueError(f"Required parameter is empty: {{key}}")
                if key not in cleaned:
                    continue
                kind = meta.get("kind", "TextBox")
                if kind == "NumericUpDown":
                    val = float(val)
                    if not math.isfinite(val):
                        raise ValueError(f"Invalid numeric parameter: {{key}}")
                    if not isinstance(defaults.get(key), float) and val.is_integer():
                        val = int(val)
                    if meta.get("minimum") is not None and val < meta["minimum"]:
                        raise ValueError(f"Parameter {{key}} below minimum {{meta['minimum']}}")
                    if meta.get("maximum") is not None and val > meta["maximum"]:
                        raise ValueError(f"Parameter {{key}} above maximum {{meta['maximum']}}")
                elif kind in {{"BooleanGroup", "CheckBoxGroup", "RadioGroup", "RadioButtonGroup"}}:
                    if not isinstance(val, bool):
                        lowered = str(val).strip().lower()
                        if lowered not in {{"true", "false", "1", "0", "yes", "no", ""}}:
                            raise ValueError(f"Invalid boolean parameter: {{key}}")
                        val = lowered in {{"true", "1", "yes"}}
                elif kind == "ListBox":
                    if not isinstance(val, (str, list, tuple)):
                        raise ValueError(f"Invalid field states: {{key}}")
                else:
                    val = "" if val is None else str(val)
                    if kind == "Date" and val:
                        date.fromisoformat(val)
                if kind != "ListBox" and meta.get("choices") and val not in meta["choices"]:
                    raise ValueError(f"Invalid choice for {{key}}: {{val!r}} not in {{meta['choices']!r}}")
                # Expression actions compile to parameter references. Runtime text is data.
                cleaned[key] = val
            return cleaned
        '''
    ).strip()

    arg_lines = [
        "def main(argv: list[str] | None = None) -> int:",
        '    parser = argparse.ArgumentParser(description="Run the migrated native Python data pipeline")',
        '    parser.add_argument("--config", type=Path, help="Path to JSON-compatible YAML, TOML, or JSON override")',
        '    parser.add_argument("--input-dir", type=Path)',
        '    parser.add_argument("--output-dir", type=Path)',
        '    parser.add_argument("--use-workflow-output-paths", action="store_true")',
        '    parser.add_argument("--interactive", action="store_true", help="Prompt interactively for parameters")',
        '    parser.add_argument("--event-working-dir", type=Path)',
        '    parser.add_argument("--command-working-dir", type=Path)',
        '    parser.add_argument("--allow-command", action="append", default=[])',
        '    parser.add_argument("--as-of", default=None)',
        '    parser.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR", "OFF"], default=None, help="Audit log verbosity level")',
        '    parser.add_argument("--log-format", choices=["text", "jsonl"], default=None, help="Audit log output format")',
        '    parser.add_argument("--audit-log", type=Path, default=None, help="Optional file path to write step-by-step audit records")',
        '    parser.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE")',
    ]
    if has_log:
        arg_lines.append('    parser.add_argument("--workflow-log", type=Path)')
        arg_lines.append('    parser.add_argument("--workflow-log-columns", type=Path)')
    reserved_flags = {"--as-of", "--config", "--input-dir", "--output-dir", "--log-level", "--log-format", "--audit-log"}
    for py_name in spec.parameters:
        flag = "--" + py_name.replace("_", "-")
        if flag in reserved_flags:
            continue
        arg_lines.append(f'    parser.add_argument({flag!r}, dest="param__{py_name}", default=argparse.SUPPRESS)')

    arg_lines.extend([
        "    args = parser.parse_args(argv)",
        "    runtime_overrides: dict = {}",
        "    if args.allow_command:",
        '        runtime_overrides["allowed_commands"] = list(args.allow_command)',
        "    if args.event_working_dir is not None:",
        '        runtime_overrides["event_working_dir"] = str(args.event_working_dir.resolve())',
        "    if args.command_working_dir is not None:",
        '        runtime_overrides["command_working_dir"] = str(args.command_working_dir.resolve())',
        "    if args.as_of is not None:",
        '        runtime_overrides["as_of"] = args.as_of',
        "    logging_overrides: dict = {}",
        "    if args.log_level is not None:",
        '        logging_overrides["level"] = args.log_level',
        '        logging_overrides["enabled"] = args.log_level != "OFF"',
        "    if args.log_format is not None:",
        '        logging_overrides["format"] = args.log_format',
        "    if args.audit_log is not None:",
        '        logging_overrides["file"] = str(args.audit_log.resolve())',
        "    merged_overrides: dict = {}",
        "    if runtime_overrides:",
        '        merged_overrides["runtime"] = runtime_overrides',
        "    if logging_overrides:",
        '        merged_overrides["logging"] = logging_overrides',
        "    config = load_config(",
        "        args.config,",
        "        overrides=merged_overrides or None,",
        "        input_dir=args.input_dir,",
        "        output_dir=args.output_dir,",
        "        use_workflow_output_paths=args.use_workflow_output_paths,",
        "    )",
        '    defaults = config.get("parameters", {})',
        "    parameters = dict(defaults)",
        "    for item in args.overrides:",
        '        key, sep, value = item.partition("=")',
        "        if not sep:",
        '            raise ValueError(f"Expected KEY=VALUE for --set, got {item!r}")',
        "        key = key.strip()",
        "        if key not in defaults:",
        "            matches = get_close_matches(key, sorted(defaults), n=1)",
        '            valid = ", ".join(sorted(defaults)) or "(none)"',
        '            hint = f" Did you mean {matches[0]!r}?" if matches else ""',
        '            raise ValueError(f"Unknown --set parameter {key!r}. Valid parameters: {valid}.{hint}")',
        "        parameters[key] = value",
    ])
    for py_name in spec.parameters:
        flag = "--" + py_name.replace("_", "-")
        if flag in reserved_flags:
            continue
        arg_lines.append(f'    if hasattr(args, "param__{py_name}"):')
        arg_lines.append(f'        parameters[{py_name!r}] = getattr(args, "param__{py_name}")')
    if "__as_of__" in spec.python_param_names:
        as_of_py = spec.python_param_names["__as_of__"]
        arg_lines.append("    if args.as_of is not None:")
        arg_lines.append(f"        parameters[{as_of_py!r}] = args.as_of")
    arg_lines.extend([
        "    if args.interactive:",
        '        parameters = _prompt_interactive(parameters)',
        '    config["parameters"] = validate_parameters(parameters, defaults=defaults)',
    ])
    if has_log:
        arg_lines.append("    configure_workflow_logging(args.workflow_log, args.workflow_log_columns)")
    if has_events:
        arg_lines.append("    with workflow_lifecycle(config):")
        arg_lines.append("        result = run_pipeline(config)")
    else:
        arg_lines.append("    result = run_pipeline(config)")
    arg_lines.extend([
        '    print(result["output_dir"])',
        "    return 0",
        "",
        "",
        'if __name__ == "__main__":',
        "    raise SystemExit(main())",
    ])

    del bootstrap
    return "\n".join(imports) + "\n\n" + import_block + "\n\n\n" + validation_block + "\n\n\n" + "\n".join(arg_lines) + "\n"
