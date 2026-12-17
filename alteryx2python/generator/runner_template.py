"""Bind operations and file adapters for the generated pipeline."""

from __future__ import annotations

import textwrap

from alteryx2python.generator.adapter_templates import mounted_adapters
from alteryx2python.generator.config_extractor import ConfigSpec


def _scoped_dispatch(native_email: bool, mounted: bool) -> str:
    scope_setup = textwrap.dedent("""
        def scoped_config(section, key, binding):
            entry = dict(config[section][key])
            if entry.pop("action_file_format", None) is not None:
                from .io_utils import apply_table_binding

                fallback = entry["path"]
                if selector := entry.pop("action_selector", None):
                    fallback += "|||" + selector
                reference = binding.get("_bound_file") or fallback
                entry = apply_table_binding(
                    entry, reference, binding["_bound_format"], binding, input_side=section == "inputs",
                )
            else:
                entry.update(binding)
            active = {**config, "runtime": runtime, section: {**config[section], key: entry}}
            if path := entry.pop("_bound_file", None):
                entry.update(path=path, parameter="_bound_file")
                entry.pop("parameter_prefix", None)
                entry.pop("parameter_suffix", None)
                entry.pop("logical_path", None)
                entry.pop("logical_parameter_default", None)
                entry.pop("mounted_parameter_default", None)
                entry.pop("generated_from_output", None)
                entry.pop("external_path", None)
                active["parameters"] = {**parameters, "_bound_file": path}
            if selection := entry.pop("_input_selection", None):
                for name in ("sheet_name", "defined_name", "usecols", "sheet_list"):
                    entry.pop(name, None)
                entry.update({key: value for key, value in selection.items() if value is not None})
                entry["skip_rows"] = selection["skiprows"]
                entry["max_rows"] = selection.get("nrows")
            return active

        def scoped_adapter(section, key, binding):
            active = scoped_config(section, key, binding)
            if isinstance(adapter, LocalFilesystemAdapter):
                return adapter, {"config_override": active}
            __MOUNTED_BINDING__
            if hasattr(adapter, "with_bindings"):
                return adapter.with_bindings(active), {}
            # Custom adapters that own their own data locations still receive
            # the namespaced key, never a replacement filesystem adapter.
            return adapter, {}

        def read_scoped(section, key, label, binding=None):
            # The shared table reader marks consumption from the actual read path,
            # after these scoped bindings and any mounted path aliases are resolved.
            binding = dict(binding or {})
            if section == "inputs" and not binding:
                predecessors = config["inputs"][key].get("macro_output_predecessors", ())
                if predecessors:
                    for written, path in reversed(list(written_outputs.items())):
                        if written in predecessors and path is not None:
                            from pathlib import PureWindowsPath

                            expected = PureWindowsPath(config["inputs"][key]["path"]).name.casefold()
                            if PureWindowsPath(path).name.casefold() != expected:
                                continue
                            binding["_bound_file"] = str(path)
                            binding["_produced_output"] = True
                            break
            if not binding:
                return adapter.read_table(section, key, label)
            view, options = scoped_adapter(section, key, binding)
            return view.read_table(section, key, label, **options)

        def write_scoped(frame, key, label, binding=None):
    """).strip()
    email = textwrap.dedent("""
        if config["outputs"][key]["format"].startswith("email_"):
            active = scoped_config("outputs", key, binding or {})
            snapshot = frame.copy()

            def deliver():
                path = write_output_table(snapshot, active, key, audit=audit, tool_label=label,
                                          output_paths=written_outputs)
                if path is not None:
                    written_outputs[key] = path

            queue_email_delivery(email_queue, deliver)
            return None
    """).strip()
    write_body = textwrap.dedent("""
            if binding:
                view, options = scoped_adapter("outputs", key, binding)
                path = view.write_table(frame, key, label, **options)
            else:
                path = adapter.write_table(frame, key, label)
            if path is not None:
                # Dict order represents the latest write even when a batch
                # writes the same sink more than once.
                written_outputs.pop(key, None)
                written_outputs[key] = path
            return path

        macro_scope = _BindingScope(read_scoped, write_scoped, bound_operations)
    """).strip("\n")
    if native_email:
        scope_setup += "\n" + textwrap.indent(email, "    ")
    scope_setup += "\n" + write_body
    mounted_binding = textwrap.dedent("""
        if isinstance(adapter, _MountedFilesystemAdapter):
            from copy import copy

            view = copy(adapter)
            view.config = active
            return view, {}
    """).strip() if mounted else ""
    scope_setup = scope_setup.replace("    __MOUNTED_BINDING__\n", textwrap.indent(mounted_binding, "    ") + "\n")
    return textwrap.indent(scope_setup, "    ")


def render_runner_py(
    spec: ConfigSpec,
    io_helpers: list[str],
    operation_helpers: dict[str, str],
    *,
    debug_trace: bool = False,
    uses_scope: bool = False,
    business: bool = False,
    target: str = "local",
) -> str:
    imports = (
        ["from functools import partial"] if spec.operations or "file_exists" in operation_helpers else []
    )
    if imports:
        imports.append("from pathlib import Path")
    if "command" in operation_helpers:
        imports.extend(["import tempfile", "from contextlib import nullcontext"])
    native_email = any(entry.get("format", "").startswith("email_") for entry in spec.outputs.values())
    if native_email:
        io_helpers = [*io_helpers, "queue_email_delivery", "flush_email_deliveries"]
    mounted = mounted_adapters(target)
    relative = [
        "from .audit_utils import create_audit_logger" + (", SOURCE_LABELS" if business else ""),
        "from .pipeline import _transform",
        *(["from .bindings import _BindingScope"] if uses_scope else []),
        "from .adapters.base import IOAdapter, RuntimeConfig",
        *(["from .adapters._mounted import _MountedFilesystemAdapter"] if mounted else []),
        *(f"from .adapters.{module} import {name}" for module, name in mounted.items()),
        "from .adapters.local_fs import LocalFilesystemAdapter",
    ]
    if io_helpers:
        relative.append(f"from .io_utils import {', '.join(io_helpers)}")
    if "render_xlsx" in operation_helpers:
        relative.append("from .io_utils import resolve_output_path")
    dynamic_yxdb = any(
        key.startswith("dynamic_input_") and entry.get("expected_suffix") == ".yxdb"
        for key, entry in spec.operations.items()
    )
    if dynamic_yxdb:
        relative.append("from ._yxdb_amp import read_amp_yxdb_if_present")
    if operation_helpers:
        relative.append(f"from .helpers import {', '.join(dict.fromkeys(operation_helpers.values()))}")
    imports.extend(relative)

    blocks = ["\n".join(imports)]
    if "directory" in operation_helpers:
        blocks.append(
            textwrap.dedent(f"""
            def _list_directory(entry, input_dir, *, runtime):
                name = entry["directory"]
                directory = input_dir / name
                if runtime.get("fallback_to_input_dir"):
                    directory = {operation_helpers["mounted_input_path"]}(name, directory, input_dir, runtime.get("input_map"))
                directory = directory.resolve()
                return {operation_helpers["directory"]}(directory, entry["file_spec"], entry["include_subdirs"])
        """).strip()
        )
    if "dynamic" in operation_helpers:
        amp_reader = "amp_yxdb_reader=read_amp_yxdb_if_present," if dynamic_yxdb else ""
        blocks.append(
            textwrap.dedent(f"""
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
                            reference = {operation_helpers["dynamic_reference"]}(value, template, entry["action"])
                            filename = {operation_helpers["split_table_reference"]}(reference, entry["read_options"].get("excel_driver"))[0]
                            source = str((input_dir / filename.replace(chr(92), "/")).resolve())
                            logical_reference = {operation_helpers["dynamic_reference"]}(
                                value, logical_template or template, entry["action"], fallback_to_input_dir=True,
                            )
                            logical_filename = {operation_helpers["split_table_reference"]}(logical_reference, entry["read_options"].get("excel_driver"))[0]
                            written = {operation_helpers["completed_file"]}(logical_filename, runtime, logical_base)
                            if not written and source not in (aliases or {{}}):
                                raise ValueError(f"Dynamic Input path is absent from the frozen snapshot: {{filename}}")
                options = {{"header": None, "nrows": None, **entry["read_options"]}}
                return {operation_helpers["dynamic"]}(
                    frame, field, template, options, input_dir, entry["behaviour"],
                    action=entry["action"], path_aliases=aliases,
                    schema_reference=entry.get("schema_reference"),
                    filename_mode=entry.get("filename_mode", "none"),
                    fallback_to_input_dir=bool(runtime.get("fallback_to_input_dir")),
                    input_map=runtime.get("input_map"), runtime=runtime, logical_base=logical_base,
                    logical_template=logical_template,
                    {amp_reader}
                )
        """).strip()
        )
    if "file_exists" in operation_helpers:
        blocks.append(
            textwrap.dedent(f"""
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
                return {operation_helpers["file_exists"]}(value)
        """).strip()
        )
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
        blocks.append(
            textwrap.dedent(f"""
            def _read_blob(entry, input_dir, frame, *, runtime=None, binding=None, amp=False):
                runtime = runtime or {{}}
                options = entry.get("options", ())
                {bound_blob_options.strip()}
                logical_file_name = None
                if options and options[0] == entry.get("mounted_file_name") and "file_name" not in (binding or {{}}):
                    logical_file_name = entry.get("logical_file_name")
                return {operation_helpers["blob_input"]}(
                    frame, input_dir, *options,
                    fallback_to_input_dir=bool(runtime.get("fallback_to_input_dir")),
                    input_map=runtime.get("input_map"),
                    path_aliases=entry.get("path_aliases", runtime.get("input_aliases")),
                    runtime=runtime, logical_base=entry.get("logical_base"), logical_file_name=logical_file_name,
                )
        """).strip()
        )
    if "command" in operation_helpers:
        blocks.append(
            textwrap.dedent(f"""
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
                    return {operation_helpers["command"]}(
                        program, entry["arguments"], Path(work_dir), frame, source_file,
                        result_file, runtime.get("allowed_commands"),
                        timeout=runtime.get("command_timeout_seconds", 300 if mounted else 30),
                        write_source_options=write_options, isolate_write_source=bool(isolated),
                        skip_delays=bool(runtime.get("skip_delay_commands", False)), flatten_write_source=scratch,
                    )
        """).strip()
        )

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
        "    written_outputs = {}",
        "    operations = {}",
    ]
    if native_email:
        lines.append("    email_queue = []")
    lines.extend(
        [
            "",
            "    def read_table(section, key, label, config_override=None):",
            "        active_config = config if config_override is None else config_override",
        ]
    )
    for section, reader in (("inputs", "read_input_table"), ("references", "read_reference_table")):
        if reader in io_helpers:
            lines.extend(
                [
                    f"        if section == {section!r}:",
                    f"            return {reader}(active_config, key, audit=audit, tool_label=label)",
                ]
            )
    lines.append("        raise KeyError((section, key))")
    sink = ""
    if "write_output_table" in io_helpers:
        lines.extend(
            [
                "",
                "    def write_result(frame, key, label, config_override=None):",
                "        active_config = config if config_override is None else config_override",
            ]
        )
        lines.append(
            "        return write_output_table(frame, active_config, key, audit=audit, tool_label=label)"
        )
        sink = ", write_result=write_adapter_result"
    writer = "write_result" if sink else "None"
    lines.extend(
        [
            "",
            "    if adapter is None:",
            '        profile = config.get("profile", {})',
            '        adapter_kind = profile.get("adapter", "local_fs")',
        ]
    )
    branch = "if"
    for module, name in mounted.items():
        lines += [
            f'        {branch} adapter_kind == "{module}":',
            f"            adapter = {name}(",
            f"                config=config, read_local=read_table, write_local={writer}, operations=operations,",
            '                **profile.get("options", {}),',
            "            )",
        ]
        branch = "elif"
    lines += [
        f'        {branch} adapter_kind != "local_fs":',
        '            raise ValueError(f"Unavailable I/O adapter profile: {adapter_kind}")',
    ]
    if mounted:
        lines += [
            "    elif isinstance(adapter, _MountedFilesystemAdapter):",
            "        from copy import copy",
            "",
            "        adapter = copy(adapter)",
            '        adapter.config = {**adapter.config, "runtime": {**adapter.config.get("runtime", {}),',
            '                          **tracking, "return_frames": runtime.get("return_frames")}}',
            "    if isinstance(adapter, _MountedFilesystemAdapter):",
            '        runtime = {**runtime, "input_dir": adapter.input_dir, "output_dir": adapter.output_dir,',
            '                   "fallback_to_input_dir": True,',
            '                   "input_map": config.get("profile", {}).get("input_map", {})}',
        ]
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
            lines.extend(
                [f'    entry = config["operations"][{key!r}]', f"    operations[{key!r}] = partial({call})"]
            )
    if "file_exists" in operation_helpers:
        lines.append('    operations["file_exists"] = partial(_file_exists, runtime)')
    lines.extend(
        [
            "",
            "    if adapter is None:",
            f"        adapter = LocalFilesystemAdapter(read_table, {writer}, operations)",
        ]
    )
    if sink and not uses_scope:
        lines.extend(["", "    def write_adapter_result(frame, key, label):"])
        if native_email:
            lines.extend(
                [
                    '        if config["outputs"][key]["format"].startswith("email_"):',
                    "            snapshot = frame.copy()",
                    "            def deliver():",
                    '                path = write_output_table(snapshot, {**config, "runtime": runtime}, key, audit=audit, tool_label=label,',
                    "                                          output_paths=written_outputs)",
                    "                if path is not None:",
                    "                    written_outputs[key] = path",
                    "            queue_email_delivery(email_queue, deliver)",
                    "            return",
                ]
            )
        lines.append("        written_outputs[key] = adapter.write_table(frame, key, label)")
    if spec.operations or "file_exists" in operation_helpers:
        lines.extend(
            [
                "    bound_operations = {}",
                "    for key in operations:",
                "        if key.startswith('directory_'):",
                "            bound_operations[key] = partial(adapter.list_files, key)",
                "        elif key.startswith('blob_input_'):",
                "            bound_operations[key] = partial(adapter.read_blob, key)",
                "        else:",
                "            bound_operations[key] = partial(adapter.run_operation, key)",
            ]
        )
    else:
        lines.append("    bound_operations = operations")
    if uses_scope:
        sink = ""
        lines.extend(["", _scoped_dispatch(native_email, bool(mounted))])
    reader = "adapter.read_table"
    if business:
        reader = "read_source"
        lines += ["", "    def read_source(section, key):", "        return adapter.read_table(section, key, SOURCE_LABELS[section][key])"]
    scope_arg = ", macro_scope=macro_scope" if uses_scope else ""
    lines.extend(
        [
            "",
            "    audit = create_audit_logger(config)",
            "    try:",
            "        audit.start_pipeline(parameters=parameters)",
            f"        result = _transform({reader}, parameters, bound_operations{scope_arg}, run_stage=audit.run_stage, audit=audit{sink}{trace_call})",
            *(["        flush_email_deliveries(email_queue)"] if native_email else []),
            "    except Exception as exc:",
            "        audit.fail_pipeline(exc)",
            "        raise",
            "    else:",
            "        audit.finish_pipeline(outputs=written_outputs)",
            "    finally:",
            "        audit.close()",
            '    records = runtime["_output_records"]',
            "    for record in records:",
            '        record["consumed"] = record.pop("_identity") in runtime["_consumed_destinations"]',
            '    return_frames = runtime.get("return_frames")',
            "    if return_frames is None:",
            "        frames = result if not written_outputs else {}",
            "    elif return_frames:",
            '        frames = runtime["_output_frames"] if config.get("outputs") or records else result',
            "    else:",
            "        frames = {}",
            '    return {"output_dir": str(runtime.get("output_dir", "output")), "outputs": written_outputs,',
            '            "output_records": records, "frames": frames, "audit": audit.records}',
        ]
    )
    return "\n\n\n".join([*blocks, "\n".join(lines)]) + "\n"
