"""Clean, framework-free Python module templates for Phase 2 generated packages."""

from __future__ import annotations

import textwrap
from pprint import pformat

from alteryx2python.generator.adapter_templates import render_io_adapters as render_io_adapters
from alteryx2python.generator.audit_template import render_audit_utils_py as render_audit_utils_py
from alteryx2python.generator.config_extractor import ConfigSpec
from alteryx2python.generator.io_template import render_io_utils_py as render_io_utils_py
from alteryx2python.generator.runner_template import render_runner_py as render_runner_py


def render_init_py() -> str:
    return '"""Generated native Python data pipeline package."""\n\nfrom .pipeline import transform\nfrom .runner import run_pipeline\n\n__all__ = ["transform", "run_pipeline"]\n'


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


def render_settings_py(spec: ConfigSpec) -> str:
    from inspect import getsource

    from alteryx2python.config_data import parse_settings

    if not spec.parameter_meta:
        return (
            "PARAMETER_SCHEMA = {}\n\n\n"
            "def validate_parameters(parameters, *, defaults=None):\n    return dict(parameters)\n\n\n"
            + getsource(parse_settings)
        )
    schema = {
        key: {field: value for field, value in meta.items()
              if field not in {"name", "expression_text"} and value not in (None, "", []) and value is not False}
        for key, meta in spec.parameter_meta.items()
    }
    meta_literal = textwrap.indent(pformat(schema, width=92, sort_dicts=False), "        ").lstrip()

    validation = textwrap.dedent(
        f"""
        from datetime import date
        import math

        PARAMETER_SCHEMA = {meta_literal}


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
        """
    ).strip()

    return validation + "\n\n\n" + getsource(parse_settings)


def render_cli_py(spec: ConfigSpec) -> str:
    """Emit cli.py supporting both `python -m <pkg>` and `python <pkg>/cli.py`."""
    has_events = bool(spec.events)
    has_log = any(e.get("kind") == "logging" for e in spec.events)

    imports = [
        "from __future__ import annotations",
        "import argparse",
        *(["from difflib import get_close_matches"] if spec.parameters else []),
        "from pathlib import Path",
        "import sys",
    ]

    import_block = textwrap.dedent(
        f"""
        if not __package__:
            # Direct execution can use any directory name, including spaces and dots.
            from importlib.util import module_from_spec, spec_from_file_location

            __package__ = "_generated_workflow"
            spec = spec_from_file_location(__package__, Path(__file__).with_name("__init__.py"))
            sys.modules[__package__] = module_from_spec(spec)

        from .io_utils import load_config{(", configure_workflow_logging" if has_log else "")}{(", workflow_lifecycle" if has_events else "")}
        from .runner import run_pipeline
        from .settings import validate_parameters{", PARAMETER_SCHEMA" if spec.parameters else ""}
        """
    ).strip()

    prompt = textwrap.dedent("""
        def _prompt_interactive(parameters: dict) -> dict:
            updated = dict(parameters)
            for key, meta in PARAMETER_SCHEMA.items():
                default = updated.get(key, "")
                label = meta.get("description") or key
                kind = meta.get("kind", "TextBox")
                if meta.get("choices"):
                    print(f"Choices for {label}: {', '.join(map(str, meta['choices']))}", file=sys.stderr)
                if meta.get("secret"):
                    from getpass import getpass
                    raw = getpass(f"{label} (hidden): ")
                else:
                    raw = input(f"{label} ({kind}) [{default}]: ").strip()
                if raw:
                    updated[key] = raw
            return updated


    """).strip()

    arg_lines = [
        "def main(argv: list[str] | None = None) -> int:",
        '    parser = argparse.ArgumentParser(description="Run the migrated native Python data pipeline")',
        '    parser.add_argument("--config", type=Path, help="Path to JSON-compatible YAML, TOML, or JSON override")',
        '    parser.add_argument("--input-dir", type=Path)',
        '    parser.add_argument("--output-dir", type=Path)',
        '    parser.add_argument("--use-workflow-output-paths", action="store_true")',
        '    parser.add_argument("--event-working-dir", type=Path)',
        '    parser.add_argument("--command-working-dir", type=Path)',
        '    parser.add_argument("--allow-command", action="append", default=[])',
        '    parser.add_argument("--as-of", default=None)',
        '    parser.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR", "OFF"], default=None, help="Audit log verbosity level")',
        '    parser.add_argument("--log-format", choices=["text", "jsonl"], default=None, help="Audit log output format")',
        '    parser.add_argument("--audit-log", type=Path, default=None, help="Optional file path to write step-by-step audit records")',
    ]
    if spec.parameters:
        arg_lines.extend([
            '    parser.add_argument("--interactive", action="store_true", help="Prompt interactively for parameters")',
            '    parser.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE")',
        ])
    if has_log:
        arg_lines.append('    parser.add_argument("--workflow-log", type=Path)')
        arg_lines.append('    parser.add_argument("--workflow-log-columns", type=Path)')
    if spec.parameters:
        arg_lines.extend([
            '    for key in PARAMETER_SCHEMA:',
            '        flag = "--" + key.replace("_", "-")',
            '        if flag != "--as-of":',
            '            parser.add_argument(flag, dest="param__" + key, default=argparse.SUPPRESS)',
        ])

    arg_lines.extend(
        [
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
        ]
    )
    if spec.parameters:
        arg_lines.extend([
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
            '    parameters.update({key.removeprefix("param__"): value for key, value in vars(args).items()',
            '                       if key.startswith("param__")})',
        ])
    if "__as_of__" in spec.python_param_names or "as_of" in spec.parameters:
        as_of_py = spec.python_param_names.get("__as_of__", "as_of")
        arg_lines.append("    if args.as_of is not None:")
        arg_lines.append(f"        parameters[{as_of_py!r}] = args.as_of")
    if spec.parameters:
        arg_lines.extend([
            "    if args.interactive:",
            "        parameters = _prompt_interactive(parameters)",
            '    config["parameters"] = validate_parameters(parameters, defaults=defaults)',
        ])
    if has_log:
        arg_lines.append("    configure_workflow_logging(args.workflow_log, args.workflow_log_columns)")
    if has_events:
        arg_lines.append("    with workflow_lifecycle(config):")
        arg_lines.append("        result = run_pipeline(config)")
    else:
        arg_lines.append("    result = run_pipeline(config)")
    arg_lines.extend(
        [
            '    print(result["output_dir"])',
            "    return 0",
            "",
            "",
            'if __name__ == "__main__":',
            "    raise SystemExit(main())",
        ]
    )

    return (
        "\n".join(imports)
        + "\n\n"
        + import_block
        + "\n\n\n"
        + (prompt + "\n\n\n" if spec.parameters else "")
        + "\n".join(arg_lines)
        + "\n"
    )
