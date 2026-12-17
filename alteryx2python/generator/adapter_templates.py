"""Generated filesystem and table adapters."""

from __future__ import annotations

import textwrap


def mounted_adapters(target):
    return {
        module: name for platform, module, name in (
            ("fabric", "fabric_onelake", "FabricOneLakeAdapter"),
            ("databricks", "databricks", "DatabricksAdapter"),
        )
        if target in ("portable", platform)
    }


def render_io_adapters(target: str) -> dict[str, str]:
    mounted = mounted_adapters(target)
    files = {
        "adapters/__init__.py": '"""Filesystem adapters selected for this package."""\n',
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

            from ..io_utils import record_output_write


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
                    # Reports, workbooks and binary files have delivery semantics of their own.
                    if entry.get("format", "csv") not in {"csv", "json", "parquet", "yxdb", "flat"}:
                        return False
                    if entry.get("storage"):
                        return entry["storage"] == "delta"
                    return bool(entry.get("delta_table")) or self.default_format == "delta"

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
    if not mounted:
        del files["adapters/_mounted.py"]
    for module in mounted_adapters("portable").keys() - mounted.keys():
        del files[f"adapters/{module}.py"]
    return files
