"""RunCommand portability through the generated Fabric runner and onboarding."""

import ast
import importlib
import json
import tomllib
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.platform_onboard import onboard_package
from alteryx2python.tools import delivery
from alteryx2python.workflow_generator import WorkflowBuilder


@pytest.mark.parametrize(("program", "arguments", "expected"), [
    (r"C:\Windows\System32\cmd.exe", "/c timeout /t 40 /nobreak", 40),
    ("cmd", "/c timeout /t 40", 40),
    ("%COMSPEC%", '/D /s /Q /C "TIMEOUT.EXE /NOBREAK /T 40 >NUL 2>&1"', 40),
    ("cmd.exe", "/c timeout /t 40 1>nul", 40),
    ("cmd", "/c timeout /nobreak 40", 40),
    ("cmd", "/c ping localhost -n 41 -w 100 > nul", 40),
    ("cmd", '/c powershell.exe -c "Start-Sleep -m 1500"', 1.5),
    ("timeout.exe", "/t 40", 40),
    ("timeout", "/nobreak /t 40 > nul", 40),
    ("/usr/bin/sleep", "40", 40),
    ("/bin/sleep", "40.0s", 40),
    ("sleep", "40s", 40),
    ("sleep", "0.5", 0.5),
    ("sleep", "0", 0),
    ("ping", "-n 41 127.0.0.1", 40),
    ("ping.exe", "-n 41 -w 250 localhost 2>&1", 40),
    ("ping.exe", "localhost -n 0", 0),
    ("powershell", "-NoProfile -Command Start-Sleep -Seconds 40", 40),
    ("powershell.exe", '-NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -c "Start-Sleep -s 40"', 40),
    ("pwsh", "Start-Sleep 40", 40),
    ("pwsh.exe", "-c 'Start-Sleep -Milliseconds 500'", 0.5),
    ("cmd", "/c copy a b", None),
    ("cmd", "/c my_script.bat", None),
    ("cmd", "/c timeout /t 5 && run.bat", None),
    ("cmd", "/c timeout /t 5 > nul 2>&1 & run.bat", None),
    ("cmd", "/c timeout /t 5 > result.txt", None),
    ("cmd", "/c timeout /t 5\r", None),
    ("cmd", "/c timeout /t 5\n", None),
    ("cmd", "/k timeout /t 5", None),
    ("timeout", "/t -1", None),
    ("sleep", "-1", None),
    ("ping", "-n 41 example.com", None),
    ("powershell", "-File run.ps1", None),
    ("powershell", '-Command "Start-Sleep 5; Write-Output x"', None),
    ("pwsh", "-c Start-Sleep 5 | Write-Output", None),
])
def test_classifies_only_pure_delays(monkeypatch, program, arguments, expected):
    monkeypatch.delenv("SystemRoot", raising=False)
    actual = delivery.command_delay_seconds(program, arguments)
    assert actual == expected
    assert type(actual) is type(expected)


def test_command_with_read_results_uses_subprocess(tmp_path, monkeypatch):
    def run(command, **options):
        assert options["timeout"] is None
        (options["cwd"] / "result.csv").write_text("Code\nexternal\n", encoding="utf-8")

    def unexpected_sleep(seconds):
        pytest.fail(f"Command with Read Results was replaced with a {seconds}s delay")

    monkeypatch.setattr(delivery.subprocess, "run", run)
    monkeypatch.setattr(delivery.time, "sleep", unexpected_sleep)
    result = delivery.run_checked_command(
        "cmd", "/c timeout /t 40", tmp_path, None, "", "result.csv", None, timeout=None, skip_delays=True,
    )
    assert result["Code"].tolist() == ["external"]


def _compile_command(tmp_path, program, arguments, *, write_source="", write_source_format="0", read_results=""):
    builder = WorkflowBuilder()
    source = builder.add_text_input(["Code"], [["sample"]])
    command = builder._node(
        "RunCommand",
        f"<ProgramName>{escape(program)}</ProgramName><Arguments>{escape(arguments)}</Arguments>"
        "<WorkingDir>configured-working-directory</WorkingDir>"
        f'<OutputConfiguration><Configuration><File FileFormat="{write_source_format}">{escape(write_source)}</File>'
        "</Configuration></OutputConfiguration>"
        f'<InputConfiguration><Configuration><File FileFormat="0">{escape(read_results)}</File>'
        "</Configuration></InputConfiguration>",
        (200, 100),
    )
    builder.connect(source, command)
    builder.connect(command, builder.add_csv_output("pipeline-result.csv"))
    workflow = tmp_path / "runcommand.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    package = tmp_path / f"fabric_runcommand_{tmp_path.name}"
    ModularPackageGenerator().generate(XmlWorkflowParser().parse(workflow), optimization_level=2, target="fabric").write(package)
    return package


@pytest.fixture
def fabric_run(tmp_path, monkeypatch):
    mount = tmp_path / "mount"
    shortcut = mount / "shortcut"
    shortcut.mkdir(parents=True)
    original_mkdir = Path.mkdir
    original_open = Path.open

    def mkdir(path, *args, **kwargs):
        if path.resolve().is_relative_to(shortcut):
            raise PermissionError(f"Read-only OneLake Shortcut: {path}")
        return original_mkdir(path, *args, **kwargs)

    def open_file(path, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+") and path.resolve().is_relative_to(shortcut):
            raise PermissionError(f"Read-only OneLake Shortcut: {path}")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    monkeypatch.setattr(Path, "open", open_file)
    monkeypatch.syspath_prepend(str(tmp_path))

    def run(package, **runtime):
        config = tomllib.loads((package / "config.toml").read_text(encoding="utf-8"))
        config.setdefault("runtime", {}).update(runtime)
        config["profile"] = {"adapter": "fabric_onelake", "options": {
            "files_root": str(mount), "input_subdir": "shortcut", "output_subdir": "output",
        }}
        return importlib.import_module(package.name).run_pipeline(config)

    yield run, shortcut, mount / "output"
    for name in tuple(sys.modules):
        if name.startswith(f"fabric_runcommand_{tmp_path.name}"):
            sys.modules.pop(name)


@pytest.mark.parametrize(("program", "arguments", "write_source_format", "seconds"), [
    (r"C:\Windows\System32\cmd.exe", "/c timeout /t 40 /nobreak", "0", 40),
    ("/usr/bin/sleep", "40", "0", 40),
    ("cmd", "/c timeout /t 20 /nobreak", "21", 20),
])
def test_compiled_fabric_delay_writes_only_to_scratch(
    tmp_path, monkeypatch, fabric_run, program, arguments, write_source_format, seconds,
):
    flat_text = write_source_format == "21"
    filename = "trigger.txt" if flat_text else "trigger.csv"
    package = _compile_command(tmp_path, program, arguments, write_source=rf"C:\temp\{filename}",
                               write_source_format=write_source_format)
    ast.parse((package / "runner.py").read_text(encoding="utf-8"))
    run, shortcut, output = fabric_run
    waits = []
    source_paths = []
    original_open = Path.open

    def record_write(path, mode="r", *args, **kwargs):
        if "w" in mode and path.name == filename:
            source_paths.append(path)
        return original_open(path, mode, *args, **kwargs)

    def sleep(duration):
        waits.append(duration)
        assert source_paths[-1].read_bytes().splitlines() == expected_lines

    def unexpected_subprocess(*args, **kwargs):
        pytest.fail("Pure delay spawned an external process")

    expected_lines = [b"sample"] if flat_text else [b"Code", b"sample"]
    monkeypatch.delenv("SystemRoot", raising=False)
    monkeypatch.setattr(Path, "open", record_write)
    monkeypatch.setattr(delivery.time, "sleep", sleep)
    monkeypatch.setattr(delivery.subprocess, "run", unexpected_subprocess)
    run(package, allowed_commands=[])
    run(package, allowed_commands=[], skip_delay_commands=True)
    assert waits == [seconds]
    assert len(source_paths) == 2
    assert len({path.parent for path in source_paths}) == 2
    assert all(path.parent.name.startswith("a2p-cmd-") and not path.parent.exists() for path in source_paths)
    assert not list(shortcut.iterdir())
    assert pd.read_csv(output / "pipeline-result.csv")["Code"].tolist() == ["sample"]

    replay = tmp_path / "replay"
    run(package, command_working_dir=str(replay), allowed_commands=[])
    assert waits == [seconds]
    assert source_paths[-1] == replay / filename
    assert source_paths[-1].read_bytes().splitlines() == expected_lines


def test_compiled_fabric_forwards_external_command_timeout(tmp_path, fabric_run):
    script = (
        "import time; from pathlib import Path; time.sleep(0.2); "
        "Path('command-result.csv').write_bytes(Path('trigger.csv').read_bytes())"
    )
    package = _compile_command(tmp_path, sys.executable, f'-c "{script}"',
                               write_source="../trigger.csv", read_results="command-result.csv")
    run, shortcut, output = fabric_run
    runtime = {"allowed_commands": [sys.executable], "skip_delay_commands": True}
    with pytest.raises(subprocess.TimeoutExpired) as error:
        run(package, command_timeout_seconds=0.05, **runtime)
    assert error.value.timeout == 0.05
    run(package, command_timeout_seconds=5, **runtime)
    assert pd.read_csv(output / "pipeline-result.csv")["Code"].tolist() == ["sample"]
    assert not list(shortcut.iterdir())


def test_onboard_fabric_documents_delay_and_warns_about_windows_command(tmp_path):
    package = tmp_path / "generated"
    package.mkdir()
    for name in ("runner.py", "pipeline.py"):
        (package / name).touch()
    operations = {
        "command_1": {"program_name": r"C:\Windows\System32\cmd.exe", "arguments": "/c timeout /t 40",
                      "input_file": r"C:\temp\dummy.csv", "output_file": "", "working_dir": ""},
        "command_2": {"program_name": "powershell.exe", "arguments": "-File sync.ps1",
                      "input_file": "inputs/2/source.csv", "output_file": r"\\host\share\result.csv",
                      "working_dir": r"C:\temp"},
    }
    from alteryx2python.generator.config_extractor import _toml_scalar

    (package / "config.toml").write_text(f"operations = {_toml_scalar(operations)}", encoding="utf-8")

    output = tmp_path / "fabric"
    report = onboard_package(package, output, platform="fabric", build_wheel=False)
    config = json.loads((output / report["config"]).read_bytes())
    assert config["operations"] == {
        "command_1": {**operations["command_1"], "input_file": "dummy.csv"},
        "command_2": {**operations["command_2"], "input_file": "source.csv", "output_file": "result.csv",
                      "working_dir": ""},
    }
    assert tomllib.loads((package / "config.toml").read_text(encoding="utf-8"))["operations"] == operations
    warnings = json.loads((output / "deployment.json").read_bytes())["path_warnings"]
    assert len(warnings) == 2
    assert any("working directory" in warning and "local scratch" in warning for warning in warnings)
    assert any("`command_2` invokes Windows-only command `powershell.exe`" in warning
               and "Fabric Linux" in warning and "Fabric Data Pipeline" in warning for warning in warnings)
    assert all("command_1" not in warning for warning in warnings)
    checklist = (output / report["required_inputs_doc"]).read_text(encoding="utf-8")
    assert "`command_1` (RunCommand) uses a pure-Python delay of 40s" in checklist
    assert "`runtime.skip_delay_commands: true`" in checklist
    assert all(warning in checklist for warning in warnings)
