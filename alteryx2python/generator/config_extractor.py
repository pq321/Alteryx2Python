"""Extract externalizable inputs, outputs, parameters, references, and events into config.toml."""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
import io
import json
import math
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import tomllib
from typing import Any

import pandas as pd

from alteryx2python.generator.ir_optimizer import OptimizationResult
from alteryx2python.generator.business_layout import operation_name, parameter_name, table_name, unique_key
from alteryx2python.generator.stage_names import _annotation_name
from alteryx2python.file_capabilities import resolve_file_capability, split_table_reference
from alteryx2python.generator.native_io import _portable_input, csv_field_length
from alteryx2python.generator.source_linker import UnsupportedLowering
from alteryx2python.ir.models import NodeIR, WorkflowIR
from alteryx2python.tools.dbfileinput import (
    _delimiter as input_delimiter,
    _encoding as input_encoding,
    _header_row,
    _import_line,
    _record_limit,
    _option as input_option,
    _split_alteryx_file_reference,
    csv_input_options,
    excel_selection_options,
    input_file_options,
    flat_input_options,
)
from alteryx2python.tools.dbfileoutput import (
    _format_option,
    delimited_output_options,
    _max_records,
    xlsx_output_options,
    excel_preserve_format,
    excel_output_mode,
    excel_append_map,
    excel_output_selection,
    output_policy,
)
from alteryx2python.tools.textinput import _infer_types, _normalize_row


def _csv_output_settings(config, *, amp, explicit_options):
    header, delimiter, ending, encoding, quote_mode = delimited_output_options(config)
    code_page = _format_option(config, "CodePage")
    if code_page == "65001" and not _format_option(config, "WriteBOM"):
        encoding = "utf-8" if amp else "utf-8-sig"
    elif amp and not code_page and explicit_options:
        encoding = "utf-16-le"
    settings = {"delimiter": delimiter, "encoding": encoding, "has_header": header, "line_terminator": ending}
    if quote_mode in {"true", "never"}:
        settings["quote_mode"] = quote_mode
    return settings


def _excel_output_settings(config, selector):
    sheet, header = xlsx_output_options(config, selector)
    mode = excel_output_mode(config)
    settings = {
        "sheet_name": sheet, "has_header": header, "replace_sheet": mode == "overwrite_sheet", "excel_mode": mode,
        "preserve_format": excel_preserve_format(config), "native_integer_style": True,
    }
    mapping, fields = excel_append_map(config)
    if mapping:
        settings.update(append_map=mapping, append_fields=fields)
    if append_option := (config.get("format_specific_options") or {}).get("AppendMap"):
        settings["saved_append_map"] = json.dumps(append_option, ensure_ascii=False)
    if bounds := excel_output_selection(selector)[1]:
        settings["cell_range"] = bounds
    return settings


def secret_parameter(name, description=""):
    return bool(re.search(r"password|passphrase|passwd|pwd|secret|api[ _-]?key|access[ _-]?token|auth[ _-]?token",
                          f"{name} {description}", re.I))


def _slug(value: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", str(value)).strip("_").lower()
    if not cleaned:
        return fallback
    return f"_{cleaned}" if cleaned[0].isdigit() else cleaned


def _pure_path(raw: str) -> PurePosixPath | PureWindowsPath:
    win = PureWindowsPath(raw)
    return win if win.drive or "\\" in raw else PurePosixPath(raw)


@dataclass
class ConfigSpec:
    """Structured external configuration and extracted reference files for a package."""

    inputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    outputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    parameters: dict[str, Any] = field(default_factory=dict)
    parameter_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    logging: dict[str, Any] = field(
        default_factory=lambda: {
            "enabled": True,
            "level": "INFO",
            "format": "text",
            "file": "",
        }
    )
    references: dict[str, dict[str, Any]] = field(default_factory=dict)
    operations: dict[str, dict[str, Any]] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    reference_files: dict[str, str] = field(default_factory=dict)  # rel POSIX path -> CSV text
    input_key_by_node: dict[str, str] = field(default_factory=dict)
    output_key_by_node: dict[str, str] = field(default_factory=dict)
    reference_key_by_node: dict[str, str] = field(default_factory=dict)
    python_param_names: dict[str, str] = field(default_factory=dict)  # logical/Question/User name -> python kwarg
    workflow_base: str = ""
    parameter_env: dict[str, str] = field(default_factory=dict)
    operation_key_by_node: dict[str, str] = field(default_factory=dict)
    macro_name_by_node: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "inputs": self.inputs,
            "outputs": self.outputs,
            "parameters": self.parameters,
            "logging": self.logging,
        }
        if self.parameter_env:
            payload["parameter_env"] = self.parameter_env
        if self.references:
            payload["references"] = self.references
        if self.operations:
            payload["operations"] = self.operations
        if self.events:
            payload["events"] = {"hooks": self.events}
        if self.workflow_base:
            payload["workflow_base"] = self.workflow_base
        return payload

    def to_toml(self) -> str:
        text = _render_config_toml(self)
        # Guarantee round-trip validity with Python's built-in tomllib
        tomllib.loads(text)
        return text


def _toml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return json.dumps(str(value))
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_scalar(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(_render_table_entries(value)) + " }"
    if value is None:
        return '""'
    return json.dumps(str(value), ensure_ascii=False)


def _toml_key(key: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _render_table_entries(mapping: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    nested: list[tuple[str, dict[str, Any]]] = []
    for k, v in mapping.items():
        if v is None:
            continue
        if isinstance(v, dict):
            nested.append((k, v))
        else:
            lines.append(f"{_toml_key(k)} = {_toml_scalar(v)}")
    for k, sub in nested:
        inline_items = ", ".join(f"{_toml_key(sk)} = {_toml_scalar(sv)}" for sk, sv in sub.items() if sv is not None)
        lines.append(f"{_toml_key(k)} = {{ {inline_items} }}")
    return lines


def _render_config_toml(spec: ConfigSpec) -> str:
    blocks: list[str] = [
        "# Workflow runtime configuration (inputs, outputs, parameters, references, events).",
        "# Edit paths or parameter values here or supply an override file via --config.",
        '# To remap renamed upstream feed headers without editing Python, add column_aliases = { "Upstream_Col" = "Internal_Col" } under [inputs.<name>].',
    ]

    if spec.workflow_base:
        blocks.append(f"workflow_base = {_toml_scalar(spec.workflow_base)}")
    blocks.append("\n[parameters]")
    if not spec.parameters:
        blocks.append("# No external runtime parameters.")
    for py_name, val in spec.parameters.items():
        meta = spec.parameter_meta.get(py_name, {})
        comment_parts: list[str] = []
        if meta.get("description"):
            comment_parts.append(str(meta["description"]))
        if meta.get("kind"):
            comment_parts.append(f"type={meta['kind']}")
        if meta.get("required"):
            comment_parts.append("required = true")
        if meta.get("choices"):
            comment_parts.append(f"choices={meta['choices']!r}")
        if meta.get("minimum") is not None or meta.get("maximum") is not None:
            comment_parts.append(f"range=[{meta.get('minimum')}, {meta.get('maximum')}]")
        if comment_parts:
            blocks.append(f"# {' | '.join(comment_parts)}")
        blocks.append(f"{_toml_key(py_name)} = {_toml_scalar(val)}")

    if spec.parameter_env:
        blocks.append("\n[parameter_env]")
        blocks.append("# Set these environment variables before running. Do not store credentials in this file.")
        blocks.extend(_render_table_entries(spec.parameter_env))
    if not spec.inputs:
        blocks.append("\n[inputs]")
    for key, entry in spec.inputs.items():
        blocks.append(f"\n[inputs.{_toml_key(key)}]")
        blocks.extend(_render_table_entries(entry))

    if not spec.outputs:
        blocks.append("\n[outputs]")
    for key, entry in spec.outputs.items():
        blocks.append(f"\n[outputs.{_toml_key(key)}]")
        blocks.extend(_render_table_entries(entry))

    for key, entry in spec.references.items():
        blocks.append(f"\n[references.{_toml_key(key)}]")
        blocks.extend(_render_table_entries(entry))

    for key, entry in spec.operations.items():
        blocks.append(f"\n[operations.{_toml_key(key)}]")
        blocks.extend(_render_table_entries(entry))

    for hook in spec.events:
        blocks.append("\n[[events.hooks]]")
        blocks.extend(_render_table_entries(hook))

    if spec.logging:
        blocks.append("\n[logging]")
        blocks.append("# Step-by-step pipeline audit logging (format: \"text\" or \"jsonl\"; level: \"DEBUG\", \"INFO\", \"WARNING\", \"ERROR\", \"OFF\").")
        blocks.extend(_render_table_entries(spec.logging))

    return "\n".join(blocks) + "\n"


def _extract_user_constants_used(workflow: WorkflowIR) -> dict[str, Any]:
    """Find User.* workflow constants referenced in active nodes or events."""
    all_consts = workflow.metadata.get("workflow_constants", {})
    if not all_consts:
        return {}
    user_consts = {k: v for k, v in all_consts.items() if k.startswith("User.")}
    if not user_consts:
        return {}
    haystack_parts = [str(workflow.source_xml or "")]
    for node in workflow.nodes:
        haystack_parts.append(json.dumps(node.config, default=str))
    haystack = "\n".join(haystack_parts)
    used: dict[str, Any] = {}
    for key, val in sorted(user_consts.items()):
        short = key.removeprefix("User.")
        if key in haystack or f"%User.{short}%" in haystack:
            used[key] = val
    return used


def validate_delivery_config(node, cfg, delivery_profile):
    """Return independent delivery policy and configuration findings for audit."""
    from alteryx2python.tools import delivery

    kind = node if isinstance(node, str) else node.tool_type
    defects = []
    if kind == "PortfolioComposerRender":
        try:
            delivery.render_options(cfg, delivery_profile)
        except NotImplementedError as exc:
            defects.append({"code": "unsupported_render_format", "detail": str(exc)})
        except ValueError as exc:
            if "requires a delivery profile" in str(exc):
                return {"requires_profile": True, "defects": []}
            defects.append({"code": "invalid_render_configuration", "detail": str(exc)})
        return {"requires_profile": False, "defects": defects}
    if kind != "Email" or not cfg.get("enabled", True):
        return {"requires_profile": False, "defects": defects}
    profile = delivery.email_delivery_profile(delivery_profile)
    if cfg.get("unsupported_options"):
        defects.append({"code": "unsupported_email_options",
                        "detail": f"Email configuration needs a template: {cfg['unsupported_options']}"})
    # Addresses and credentials are editable runtime settings. The delivery
    # adapter checks the resolved fields before writing or sending messages.
    if profile == delivery.SMTP_PROFILE:
        if cfg.get("dcm"):
            defects.append({"code": "unsupported_email_dcm", "detail": "Email DCM connection needs an explicit SMTP adapter"})
        try:
            delivery.smtp_security(cfg.get("encryption"))
        except ValueError as exc:
            defects.append({"code": "invalid_smtp_encryption", "detail": str(exc)})
        try:
            delivery.smtp_endpoint(cfg.get("smtp_server"), cfg.get("smtp_port"))
        except ValueError as exc:
            code = "invalid_smtp_port" if str(exc).startswith("SMTP port must") else "invalid_smtp_endpoint"
            defects.append({"code": code, "detail": str(exc)})
        for key in ("smtp_username_env", "smtp_password_env"):
            if key in cfg and not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", str(cfg[key])):
                defects.append({"code": "invalid_smtp_binding", "detail": f"Invalid environment binding: {key}"})
    return {"requires_profile": False, "defects": defects}


def event_email_config(event):
    return {
        "from": event["sender"], "to": event["recipient"], "smtp_port": event["port"],
        "smtp_server": event.get("host", ""), "encryption": event["security"], "dcm": event["dcm"],
    }


def validate_event_email(event, profile):
    return validate_delivery_config("Email", event_email_config(event), profile)


def extract_config(
    opt: OptimizationResult,
    *,
    original_workflow: WorkflowIR | None = None,
    delivery_profile: str | None = None,
    log_event_ids: tuple[str, ...] = (),
    alteryx_csv_outputs: set[str] | None = None,
) -> ConfigSpec:
    """Extract ConfigSpec and reference CSV files from an optimized WorkflowIR."""
    from alteryx2python.tools import delivery as delivery_tools
    from alteryx2python.runtime.executor import workflow_uses_amp
    from alteryx2python.workflow_events import (
        attachment_bindings,
        attachment_output,
        bind_logging_events,
        workflow_events,
    )

    workflow = opt.workflow
    source_wf = original_workflow or workflow
    from alteryx2python.workflow_events import redact_email_passwords

    redact_email_passwords(source_wf)
    if workflow is not source_wf:
        redact_email_passwords(workflow)
    amp = workflow_uses_amp(source_wf.source_xml)
    text_inputs = {node.node_id for node in source_wf.nodes if node.tool_type == "TextInput"}
    text_input_sinks = {edge.target_node_id for edge in source_wf.edges if edge.source_node_id in text_inputs}
    spec = ConfigSpec(workflow_base=str(Path(workflow.source_file).parent))
    alteryx_csv_outputs = alteryx_csv_outputs or set()
    sink_bindings = attachment_bindings(workflow, redirect_sinks=True)

    # All exposed keys must work in a generated signature and as CLI flags.
    used_param_py = {
        "config", "df", "input_dir", "output_dir", "operations", "macro_scope", "workflow_errors",
        "params", "pd", "np", "left_df", "right_df", "input_df", "targets_df", "source_df",
        "help", "set", "interactive", "use_workflow_output_paths", "event_working_dir",
        "command_working_dir", "allow_command", "workflow_log", "workflow_log_columns",
        "log_level", "log_format", "audit_log",
    }
    # 1. Register Analytic App Questions & folded 1-row TextInput parameters
    for param in opt.parameters:
        orig_name = str(param["name"])
        py_name = unique_key(parameter_name(param), used_param_py, "param")
        spec.python_param_names[orig_name] = py_name
        spec.python_param_names[f"Question.{orig_name}"] = py_name
        default_val = param.get("default")
        if default_val is None:
            default_val = ""
        if secret_parameter(orig_name, param.get("description", "")):
            default_val = ""
            spec.parameter_env[py_name] = py_name.upper()
        spec.parameters[py_name] = default_val
        spec.parameter_meta[py_name] = {
            "name": orig_name,
            "kind": param.get("kind", "TextBox"),
            "description": " ".join(str(param.get("description") or "").splitlines()),
            "secret": py_name in spec.parameter_env,
            "minimum": param.get("minimum"),
            "maximum": param.get("maximum"),
            "required": bool(param.get("required", False)),
            "choices": list(param.get("choices") or []),
            "expression_text": bool(param.get("expression_text", False)),
        }

    # 2. Register referenced User.* workflow constants into [parameters]
    for const_key, const_val in _extract_user_constants_used(workflow).items():
        short = const_key.removeprefix("User.")
        py_name = unique_key(f"user_{_slug(short)}", used_param_py, "user_var")
        spec.python_param_names[const_key] = py_name
        if secret_parameter(short):
            spec.parameter_env[py_name] = py_name.upper()
        spec.parameters[py_name] = "" if py_name in spec.parameter_env else const_val
        spec.parameter_meta[py_name] = {
            "name": const_key,
            "kind": "NumericUpDown" if isinstance(const_val, (int, float)) and not isinstance(const_val, bool) else (
                "BooleanGroup" if isinstance(const_val, bool) else "TextBox"
            ),
            "description": f"Workflow constant {const_key}",
            "secret": py_name in spec.parameter_env,
            "required": False,
            "choices": [],
        }

    # Add as_of parameter if any expression calls DateTimeNow / DateTimeToday
    wf_dump = json.dumps([
        [node.config for node in workflow.nodes],
        workflow.metadata.get("action_bindings", ()),
        workflow.metadata.get("action_validations", ()),
    ], default=str).upper()
    if any(name in wf_dump for name in ("DATETIMENOW", "DATETIMETODAY", "DATETIMESTART")) or any(
        n.tool_type == "DateTimeNow" for n in workflow.nodes
    ):
        py_name = unique_key("as_of", used_param_py, "clock")
        spec.python_param_names["__as_of__"] = py_name
        spec.parameters[py_name] = ""
        spec.parameter_meta[py_name] = {
            "name": "as_of",
            "kind": "TextBox",
            "description": "Optional ISO timestamp override for DateTimeNow/DateTimeToday",
            "required": False,
            "choices": [],
        }

    file_param_by_node: dict[str, str] = {}
    file_template_by_node = {}
    dynamic_template_params: dict[str, str] = {}
    for binding in opt.parameter_bindings:
        parameter = spec.python_param_names.get(binding.get("name"))
        if parameter and binding.get("kind") == "file":
            file_param_by_node[str(binding["node_id"])] = parameter
            if "prefix" in binding:
                file_template_by_node[str(binding["node_id"])] = (binding["prefix"], binding["suffix"])
        elif parameter and binding.get("kind") == "dynamic_template":
            dynamic_template_params[str(binding["node_id"])] = parameter

    # Detect DbFileInput/DbFileOutput nodes whose original XML <File> was a %User.*% token
    raw_xml_files: dict[str, str] = {}
    if source_wf.source_xml:
        from xml.etree import ElementTree as ET

        try:
            xml_root = ET.fromstring(source_wf.source_xml)
            for el in xml_root.iter("Node"):
                tid = el.get("ToolID")
                f_text = el.findtext("Properties/Configuration/File")
                if tid and f_text:
                    raw_xml_files[tid] = f_text.strip()
        except ET.ParseError:
            pass
    for nid, f_text in raw_xml_files.items():
        m_user = re.fullmatch(r"%User\.([^%|]+)%(?:\|(?:\|\|)?.*)?", f_text, flags=re.IGNORECASE)
        if m_user:
            u_key = f"User.{m_user.group(1)}"
            if u_key in spec.python_param_names and nid not in file_param_by_node:
                file_param_by_node[nid] = spec.python_param_names[u_key]

    used_inputs: set[str] = set()
    used_outputs: set[str] = set()
    used_refs: set[str] = set()

    from alteryx2python.runtime.scheduling import normalize_static_file_path, scheduling_dependencies

    required = {}
    for predecessor, successor in scheduling_dependencies(workflow.nodes, workflow.edges):
        required.setdefault(successor, set()).add(predecessor)

    def ordered_predecessors(node_id):
        pending = list(required.get(node_id, ()))
        seen = set()
        while pending:
            ancestor = pending.pop()
            if ancestor not in seen:
                seen.add(ancestor)
                pending.extend(required.get(ancestor, ()))
        return seen

    def configured_file(node):
        cfg = node.normalized_config
        filename_mode = cfg.get("multi_file_type", "").casefold() == "filename"
        if node.node_id in file_param_by_node or (cfg.get("multi_file") and not filename_mode):
            return None
        return normalize_static_file_path(cfg.get("file"), cfg.get("base_dir"))

    format_actions = {str(binding["node_id"])
                      for binding in workflow.metadata.get("action_bindings", ())
                      if binding["kind"] == "file_format"}

    dynamic_nodes = {item["node_id"] for item in workflow.metadata.get("action_bindings", ())}
    used_operations = set()
    used_macros = set()
    saved_nodes = {node.node_id: node for node in source_wf.nodes}
    # 3. Extract I/O & Reference nodes
    for node in workflow.nodes:
        cfg = node.normalized_config
        kind = node.tool_type

        if kind in {"MacroSubgraphCall", "MacroLoopCall"}:
            macro = node.metadata.get("loop_macro_key") or node.metadata["reusable_macro_key"]
            spec.macro_name_by_node[node.node_id] = unique_key(_annotation_name(node) or macro, used_macros, "macro")
        if kind in {"DynamicInput", "BlobInput", "Directory", "RunCommand"}:
            operation = unique_key(operation_name(node), used_operations, "operation")
            spec.operation_key_by_node[node.node_id] = operation

        if kind == "DbFileInput":
            file_val = str(cfg.get("file", ""))
            raw, selector = _split_alteryx_file_reference(file_val, (cfg.get("file_attributes") or {}).get("FileFormat"))
            capability = resolve_file_capability(kind, cfg, parameterized=not raw or node.node_id in file_param_by_node)
            if not capability.supported:
                raise UnsupportedLowering(capability.reason_detail)
            suffix, format_name = capability.suffix, capability.format_name
            is_csv = format_name == "csv"
            is_excel = format_name == "excel"

            explicit_binding = bool(cfg.get("explicit_input_binding"))
            portable = _portable_input(raw, cfg.get("base_dir"), explicit_binding=explicit_binding) if raw else ""
            name_path, name_sheet = raw, selector
            if explicit_binding:
                saved = saved_nodes.get(node.node_id)
                original_file = saved.normalized_config.get("file", "") if saved else ""
                name_path, name_sheet = _split_alteryx_file_reference(
                    original_file, (cfg.get("file_attributes") or {}).get("FileFormat")
                )
            stem = table_name(node, "inputs", path=name_path, sheet=name_sheet, parameter=file_param_by_node.get(node.node_id),
                              dynamic=node.node_id in dynamic_nodes)
            key = unique_key(stem, used_inputs, "source")
            spec.input_key_by_node[node.node_id] = key

            has_header = _header_row(cfg)
            skiprows = max(_import_line(cfg) - 1, 0)
            limit = _record_limit(cfg)
            entry: dict[str, Any] = {
                "path": portable,
                "format": format_name,
                "has_header": bool(has_header),
                "skip_rows": int(skiprows),
            }
            if is_excel and node.node_id in file_param_by_node and node.node_id in raw_xml_files:
                selector = _split_alteryx_file_reference(raw_xml_files[node.node_id], capability.format_id)[1]
            if node.node_id in format_actions:
                entry.update(action_file_format=capability.format_id, action_skip_rows=skiprows,
                             action_max_rows=limit if limit is not None else -1)
                if selector:
                    entry["action_selector"] = selector
                if is_excel:
                    alternate = {"delimiter": input_delimiter(cfg), "field_length": csv_field_length(cfg),
                                 **csv_input_options(cfg)}
                    if enc := input_encoding(cfg):
                        alternate["encoding"] = enc
                    entry["action_alternate_options"] = alternate
            if not explicit_binding and _pure_path(portable).anchor:
                entry["external_path"] = True
            name_mode, recursive = input_file_options(cfg)
            if name_mode != "none":
                entry["filename_mode"] = name_mode
            if recursive:
                entry["search_subdirs"] = True
                if amp:
                    entry["directory_order"] = True
            if limit is not None:
                entry["max_rows"] = int(limit)
            if node.node_id in file_param_by_node:
                if selector and not is_excel:
                    raise UnsupportedLowering("File parameters with worksheet/range selectors require a binding template")
                entry["parameter"] = file_param_by_node[node.node_id]
                entry["expected_suffix"] = suffix
                if spec.parameter_meta[entry["parameter"]].get("required"):
                    entry["parameter_required"] = True
            if is_excel:
                entry["excel_driver"] = capability.format_id
                if "_saved_biff97_file" in cfg:
                    entry["saved_biff97_file"] = cfg["_saved_biff97_file"]
                entry.update(selector_skip_rows=skiprows, selector_max_rows=limit if limit is not None else -1)
            if is_csv:
                entry["delimiter"] = input_delimiter(cfg)
                entry["field_length"] = csv_field_length(cfg)
                entry.update(csv_input_options(cfg))
                enc = input_encoding(cfg)
                if enc:
                    entry["encoding"] = enc
            elif format_name == "flat":
                options = flat_input_options(cfg, capability)
                entry["flat_layout_xml"] = options["layout_xml"]
                if options["encoding"]:
                    entry["encoding"] = options["encoding"]
            elif format_name == "json":
                entry["encoding"] = input_encoding(cfg) or "utf-8-sig"
                entry["json_single_field"] = input_option(cfg, "SingleField", "False").casefold() == "true"
                entry["json_structured"] = input_option(cfg, "ReadStructured", "False").casefold() == "true"
                if entry["json_structured"] and not amp:
                    raise UnsupportedLowering("JSON ReadStructured requires AMP")
                if not amp and not input_option(cfg, "CodePage"):
                    raise UnsupportedLowering("Classic JSON input requires an explicit CodePage")
            elif format_name == "xml":
                entry["xml_element"] = input_option(cfg, "XmlElement")
                entry["xml_parse_root"] = input_option(cfg, "ParseRoot", "False").casefold() == "true"
                entry["xml_child_values"] = input_option(cfg, "ChildValues", "True").casefold() == "true"
                entry["xml_outer"] = input_option(cfg, "OuterXML", "False").casefold() == "true"
                if input_option(cfg, "IgnoreErrors", "False").casefold() == "true":
                    raise UnsupportedLowering("XML IgnoreErrors has no verified target implementation")
            elif is_excel:
                if capability.subtype == "xls97":
                    entry["allow_legacy_xls"] = True
                excel_opts = excel_selection_options(
                    selector,
                    {"skiprows": skiprows, "nrows": limit, "header": 0 if has_header else None},
                )
                if "sheet_name" in excel_opts and excel_opts["sheet_name"] is not None:
                    entry["sheet_name"] = excel_opts["sheet_name"]
                if "usecols" in excel_opts and excel_opts["usecols"] is not None:
                    entry["usecols"] = excel_opts["usecols"]
                if "skiprows" in excel_opts:
                    entry["skip_rows"] = int(excel_opts["skiprows"])
                if excel_opts.get("nrows") is not None:
                    entry["max_rows"] = int(excel_opts["nrows"])
                for option in ("defined_name", "sheet_list"):
                    if option in excel_opts:
                        entry[option] = excel_opts[option]
            spec.inputs[key] = entry

        elif kind == "DynamicInput":
            from alteryx2python.tools.dynamicinput import read_list_options

            try:
                _, template, behaviour, options = read_list_options(cfg)
            except (NotImplementedError, ValueError) as exc:
                raise UnsupportedLowering(f"DynamicInput #{node.node_id}: {exc}") from exc
            raw, separator, selector = split_table_reference(template, options.get("excel_driver"))
            filename_mode = options.pop("filename_mode")
            spec.operations[operation] = {
                "template": _pure_path(raw).as_posix() + separator + selector,
                "expected_suffix": _pure_path(raw).suffix.lower(),
                "behaviour": behaviour,
                "action": cfg["read_list_type"],
                "read_options": options,
                "filename_mode": filename_mode,
                "logical_base": cfg.get("base_dir") or str(Path(workflow.source_file).parent),
            }
            if node.node_id in dynamic_template_params:
                spec.operations[operation]["parameter"] = dynamic_template_params[node.node_id]

        elif kind == "Directory":
            spec.operations[operation] = {
                "directory": _pure_path(str(cfg.get("directory", "."))).as_posix(),
                "file_spec": str(cfg.get("file_spec", "*.*")),
                "include_subdirs": bool(cfg.get("include_subdirs", False)),
            }

        elif kind == "BlobInput":
            from alteryx2python.generator.native_io import target_blob_input_options

            if any(binding["node_id"] == node.node_id for binding in workflow.metadata.get("action_bindings", ())):
                keys = ("file_name", "modify_method", "modify_filename_field", "stop_on_error",
                        "split_blobs", "blob_chunk_size", "native_output")
                spec.operations[operation] = {
                    "blob_config": {key: cfg[key] for key in keys if key in cfg},
                }
            else:
                spec.operations[operation] = {"options": list(target_blob_input_options(cfg))}
            spec.operations[operation]["logical_base"] = (
                cfg.get("base_dir") or str(Path(workflow.source_file).parent)
            )

        elif kind == "BlobOutput":
            from alteryx2python.tools.bloboutput import blob_output_options

            field, path, method, filename_field = blob_output_options(cfg)
            key = unique_key(table_name(node, "outputs", path=path), used_outputs, "blob")
            spec.output_key_by_node[node.node_id] = key
            spec.outputs[key] = {
                "path": path, "format": "blob", "blob_field": field,
                "modify_method": method, "filename_field": filename_field,
                "logical_base": cfg.get("base_dir") or str(Path(workflow.source_file).parent),
            }

        elif kind == "RunCommand":
            from alteryx2python.tools.delivery import command_source_options

            spec.operations[operation] = {
                key: cfg.get(key) or ""
                for key in ("program_name", "arguments", "working_dir", "input_file", "output_file")
            }
            options = command_source_options(cfg.get("input_file", ""), cfg.get("write_source_options"))
            if options:
                kind_name, limit, arguments = options
                spec.operations[operation].update(
                    write_source_kind=kind_name, write_source_limit=-1 if limit is None else limit,
                    write_source_arguments=list(arguments),
                )

        elif kind == "TextInput":
            fields_list = [str(f) for f in cfg.get("fields", [])]
            rows = cfg.get("rows", [])
            if not fields_list or len(set(fields_list)) != len(fields_list):
                raise UnsupportedLowering("TextInput requires nonempty, unique fields")
            if not isinstance(rows, list):
                raise UnsupportedLowering("TextInput config requires rows to be a list")

            # Check if any cell is bound dynamically to a Question parameter
            cell_params = {
                (int(b["path"][1]), int(b["path"][2])): spec.python_param_names[b["name"]]
                for b in opt.parameter_bindings
                if b.get("kind") == "cell" and str(b.get("node_id")) == node.node_id and b.get("name") in spec.python_param_names
            }
            normalized = [_normalize_row(r, fields_list) for r in rows]
            inferred = _infer_types(pd.DataFrame(normalized, columns=fields_list, dtype=object))

            stem = table_name(node, "references")
            key = unique_key(stem, used_refs, "reference")
            spec.reference_key_by_node[node.node_id] = key
            rel_csv = f"references/{key}.csv"

            buf = io.StringIO(newline="")
            writer = csv.writer(buf, lineterminator="\n")
            writer.writerow(fields_list)
            for row_vals in normalized:
                writer.writerow(["" if v is None else str(v) for v in row_vals])
            spec.reference_files[rel_csv] = buf.getvalue()

            dtypes_map = {col: str(inferred[col].dtype) for col in fields_list}
            null_Sentinels: dict[str, list[int]] = {}
            for c_idx, col in enumerate(fields_list):
                null_rows = [r_idx for r_idx, r in enumerate(normalized) if r[c_idx] is None]
                if null_rows:
                    null_Sentinels[col] = null_rows

            ref_entry: dict[str, Any] = {
                "path": rel_csv,
                "columns": fields_list,
                "dtypes": dtypes_map,
            }
            if schema := inferred.attrs.get("alteryx_schema"):
                ref_entry["schema"] = schema
            if null_Sentinels:
                ref_entry["null_rows"] = {k: v for k, v in null_Sentinels.items()}
            if cell_params:
                ref_entry["cell_parameters"] = {f"{r}:{c}": p for (r, c), p in cell_params.items()}
            spec.references[key] = ref_entry

        elif kind == "DbFileOutput":
            file_val = str(cfg.get("file", ""))
            raw, selector = _split_alteryx_file_reference(file_val, (cfg.get("file_attributes") or {}).get("FileFormat"))
            stem = table_name(node, "outputs", path=raw, sheet=selector, parameter=file_param_by_node.get(node.node_id),
                              dynamic=node.node_id in dynamic_nodes)
            key = unique_key(stem, used_outputs, "output")
            spec.output_key_by_node[node.node_id] = key

            limit = _max_records(cfg)
            capability = resolve_file_capability(kind, cfg, parameterized=not raw or node.node_id in file_param_by_node)
            if not capability.supported:
                raise UnsupportedLowering(capability.reason_detail)
            suffix, format_name = capability.suffix, capability.format_name
            p = _pure_path(raw or f"output-{node.node_id}{suffix}")
            explicit_options = "FormatSpecificOptions" in node.raw_config
            out_entry = {"path": p.as_posix(), "filename": p.name, "format": format_name}
            if format_name == "excel":
                if node.node_id in file_param_by_node and node.node_id in raw_xml_files:
                    selector = _split_alteryx_file_reference(raw_xml_files[node.node_id], capability.format_id)[1]
                out_entry["expected_suffix"] = f".{capability.subtype}"
                out_entry.update(_excel_output_settings(
                    cfg, selector if not cfg.get("multi_file") or cfg.get("multi_file_type", "").casefold() == "suffix" else None,
                ))
            elif format_name == "csv":
                if not p.name:
                    raise UnsupportedLowering("DbFileOutput requires a filename")
                out_entry.update(_csv_output_settings(cfg, amp=amp, explicit_options=explicit_options))
                if node.node_id in alteryx_csv_outputs:
                    out_entry["alteryx_Compat_format"] = True
            elif format_name in {"json", "parquet", "yxdb"}:
                out_entry = {"path": p.as_posix(), "filename": p.name, "format": format_name}
                if format_name == "yxdb":
                    if selector:
                        raise UnsupportedLowering("YXDB output does not support a sheet or range selector")
                    out_entry["amp"] = amp
                    out_entry["compatible"] = _format_option(cfg, "WriteCompatibleVersion", "False").casefold() == "true"
                    out_entry["save_source"] = _format_option(cfg, "SaveSource", "True").casefold() == "true"
                    out_entry["text_input"] = node.node_id in text_input_sinks
            if node.node_id in format_actions:
                out_entry["action_file_format"] = capability.format_id
                if selector:
                    out_entry["action_selector"] = selector
                try:
                    if format_name == "csv":
                        csv_only = {"Delimeter", "CodePage", "LineEndStyle", "WriteBOM", "ForceQuotes"}
                        options = {name: value for name, value in cfg.get("format_specific_options", {}).items()
                                   if name not in csv_only}
                        alternate = _excel_output_settings({**cfg, "format_specific_options": options}, None)
                    else:
                        alternate = _csv_output_settings(cfg, amp=amp, explicit_options=explicit_options)
                    out_entry["action_alternate_options"] = alternate
                except (ValueError, NotImplementedError) as exc:
                    out_entry["action_alternate_error"] = str(exc)
            policy = output_policy(cfg)
            if policy["multi_file"]:
                if node.node_id in format_actions or node.node_id in file_param_by_node:
                    raise UnsupportedLowering("Combining MultiFile output with file or format Actions is unsupported")
                out_entry.update(multi_file_field=cfg["multi_file_field"],
                                 multi_file_mode=cfg["multi_file_type"].casefold(),
                                 keep_file_field=cfg["keep_file_field"],
                                 multi_file_template=file_val)
                if "_saved_biff97_file" in cfg:
                    out_entry["migrate_biff97"] = True
            if policy["disabled"]:
                out_entry["disabled"] = True
            if policy["suppress_blank_file"]:
                out_entry["suppress_blank_file"] = True
            if limit is not None:
                out_entry["max_rows"] = int(limit)
            if node.node_id in file_param_by_node:
                out_entry["parameter"] = file_param_by_node[node.node_id]
                out_entry.setdefault("expected_suffix", suffix)
                if spec.parameter_meta[out_entry["parameter"]].get("required"):
                    out_entry["parameter_required"] = True
                if template := file_template_by_node.get(node.node_id):
                    out_entry["parameter_prefix"], out_entry["parameter_suffix"] = template
            out_entry["logical_base"] = cfg.get("base_dir") or str(Path(workflow.source_file).parent)
            spec.outputs[key] = out_entry

        elif kind == "PortfolioComposerRender":
            try:
                entry = delivery_tools.render_options(cfg, delivery_profile)
            except (ValueError, NotImplementedError) as exc:
                raise UnsupportedLowering(str(exc)) from exc
            key = unique_key(table_name(node, "outputs", path=entry.get("filename"), dynamic=node.node_id in dynamic_nodes), used_outputs, "report")
            spec.output_key_by_node[node.node_id] = key
            if any(binding["node_id"] == node.node_id and binding["kind"] == "file"
                   for binding in workflow.metadata.get("action_bindings", ())):
                entry["render_settings"] = {name: value for name, value in cfg.items()
                    if name in delivery_tools.RENDER_BINDING_SETTINGS
                    and value is not None}
                entry["render_default"] = delivery_profile or ""
            spec.outputs[key] = entry

        elif kind == "Email":
            validation = validate_delivery_config(node, cfg, delivery_profile)
            if validation["defects"]:
                raise UnsupportedLowering("; ".join(issue["detail"] for issue in validation["defects"]))
            key = unique_key(_annotation_name(node) or "email", used_outputs, "email")
            spec.output_key_by_node[node.node_id] = key
            profile = delivery_tools.email_delivery_profile(delivery_profile)
            filename = f"email-{node.node_id}.eml"
            fields = (
                "enabled", "from", "from_is_field", "to", "to_is_field", "cc", "cc_is_field", "bcc", "bcc_is_field",
                "subject", "subject_is_field", "body", "body_is_field", "body_enabled", "plain_body", "attachments",
                "encryption", "use_auth",
            )
            spec.outputs[key] = {
                "path": filename if profile == delivery_tools.PROFILE else "",
                "filename": filename,
                "mode": "smtp" if profile == delivery_tools.SMTP_PROFILE else "draft",
                "format": "email_smtp" if profile == delivery_tools.SMTP_PROFILE else "email_draft",
                **{field: cfg[field] for field in fields if field in cfg},
                "smtp_server": cfg.get("smtp_server") or "",
                "smtp_port": cfg.get("smtp_port") or "",
                "smtp_username_env": cfg.get("smtp_username_env") or "SMTP_USERNAME",
                "smtp_password_env": cfg.get("smtp_password_env") or "SMTP_PASSWORD",
            }

    outputs_by_path = {}
    nodes_by_id = {node.node_id: node for node in workflow.nodes}
    for node_id, key in spec.output_key_by_node.items():
        node = nodes_by_id[node_id]
        if node.tool_type == "DbFileOutput" and not node.normalized_config.get("disabled") and (path := configured_file(node)):
            outputs_by_path.setdefault(path, []).append((node_id, key))
    for node_id, key in spec.input_key_by_node.items():
        node = nodes_by_id[node_id]
        if node.tool_type != "DbFileInput" or not (path := configured_file(node)):
            continue
        if path not in outputs_by_path:
            continue
        predecessors = ordered_predecessors(node_id)
        entry = spec.inputs[key]
        producers = [output_key for producer, output_key in outputs_by_path[path] if producer in predecessors]
        # A read opens the physical workbook. The reader retains its own selector,
        # including integer sheet indices, regardless of which sheets were written.
        if producers:
            sheet = entry.get("sheet_name")
            matching = [
                producer for producer in producers
                if isinstance(sheet, str)
                and spec.outputs[producer].get("sheet_name", "").casefold() == sheet.casefold()
            ]
            entry["generated_from_output"] = (matching or producers)[0]

    # 4. Extract Workflow Events into [[events.hooks]]
    if source_wf.source_xml:
        try:
            raw_events = bind_logging_events(
                workflow_events(source_wf.source_xml), log_event_ids, migrate_known_script=True,
            )
        except (ValueError, NotImplementedError) as exc:
            raise UnsupportedLowering(str(exc)) from exc
        event_consts = workflow.metadata.get("workflow_constants", {})

        from alteryx2python.runtime.variables import TOKEN, resolve_variable_tokens

        def template_event_str(raw_val: str) -> str:
            pieces: list[str] = []
            pos = 0
            for m in TOKEN.finditer(raw_val):
                ns, name = m.group(1), m.group(2)
                full = f"{ns}.{name}" if ns else name
                if full in spec.python_param_names:
                    pieces.append(resolve_variable_tokens(raw_val[pos : m.start()], event_consts))
                    pieces.append("{" + spec.python_param_names[full] + "}")
                    pos = m.end()
            pieces.append(resolve_variable_tokens(raw_val[pos:], event_consts))
            return "".join(pieces)

        for ev in raw_events:
            ev_kind = ev.get("kind", "command")
            if ev_kind == "logging":
                spec.events.append({
                    "id": str(ev["id"]),
                    "when": str(ev["when"]),
                    "kind": "logging",
                    "workflow_name": Path(source_wf.source_file).stem if source_wf.source_file else "workflow",
                })
            elif ev_kind == "email":
                validation = validate_event_email(ev, delivery_profile)
                if validation["defects"]:
                    raise UnsupportedLowering("; ".join(issue["detail"] for issue in validation["defects"]))
                att_specs: list[str] = []
                for item in ev.get("attachments", []):
                    resolved = resolve_variable_tokens(item, event_consts)
                    produced = attachment_output(resolved, sink_bindings)
                    att_specs.append(f"output:{produced}" if produced else template_event_str(item))
                spec.events.append({
                    "id": str(ev["id"]),
                    "when": str(ev["when"]),
                    "mode": "smtp" if delivery_profile == delivery_tools.SMTP_PROFILE else "draft",
                    "kind": "email_smtp" if delivery_profile == delivery_tools.SMTP_PROFILE else "email_draft",
                    "workflow_name": Path(source_wf.source_file).stem if source_wf.source_file else "workflow",
                    "sender": template_event_str(ev["sender"]),
                    "recipient": template_event_str(ev["recipient"]),
                    "subject": template_event_str(ev["subject"]),
                    "body": template_event_str(ev["body"]),
                    "attachments": att_specs,
                    "draft_filename": f"event-{ev['id']}.eml" if delivery_profile != delivery_tools.SMTP_PROFILE else "",
                    "host": template_event_str(ev["host"]),
                    "port": template_event_str(str(ev["port"])),
                    "security": template_event_str(ev["security"]),
                    "authentication": bool(ev["authentication"]),
                    "username": "",
                })
            else:
                spec.events.append({
                    "id": str(ev["id"]),
                    "when": str(ev["when"]),
                    "kind": "command",
                    "program": template_event_str(ev["program"]),
                    "arguments": template_event_str(ev["arguments"]),
                    "working_dir": template_event_str(ev["working_dir"]),
                    "timeout": int(ev["timeout"]),
                })

    return spec
