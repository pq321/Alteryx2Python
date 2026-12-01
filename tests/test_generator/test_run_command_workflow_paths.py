import os
import shutil
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from alteryx2python.generator.package_compiler import ModularPackageGenerator
from alteryx2python.parser.xml_parser import XmlWorkflowParser
from alteryx2python.workflow_generator import WorkflowBuilder, escape


@pytest.mark.skipif(os.name != "nt", reason="Windows command fixture")
@pytest.mark.parametrize("extension", [".bat", ".cmd", ".ps1"])
@pytest.mark.parametrize("level", [0, 2])
def test_command_working_dir_does_not_rebase_workflow_io(tmp_path, extension, level):
    working = tmp_path / "command work"
    working.mkdir()
    scripts = tmp_path / "command scripts"
    scripts.mkdir()
    script = scripts / f"copy table{extension}"
    arguments = r'"..\source.csv" "..\result.csv" "desk A"'

    if extension == ".ps1":
        program = shutil.which("powershell.exe")
        if program is None:
            pytest.skip("Windows PowerShell is unavailable")
        script.write_text(
            "param([string]$Source, [string]$Destination, [string]$Desk)\n"
            '$ErrorActionPreference = "Stop"\n'
            'if ($Desk -ne "desk A") { exit 9 }\n'
            "Copy-Item -LiteralPath $Source -Destination $Destination\n",
            encoding="utf-8",
        )
        arguments = rf'-NoProfile -NonInteractive -File "..\command scripts\copy table.ps1" {arguments}'
        allowed = program
    else:
        program = str(script.relative_to(tmp_path))
        script.write_bytes(
            b'@echo off\r\nif not "%~3"=="desk A" exit /b 9\r\n'
            b'copy /b "%~1" "%~2" >nul\r\nexit /b %errorlevel%\r\n'
        )
        allowed = str(script)

    builder = WorkflowBuilder()
    source = builder.add_text_input(["Trade"], [["T01"], ["T02"]])
    command = builder._node(
        "RunCommand",
        f"<ProgramName>{escape(program)}</ProgramName><Arguments>{escape(arguments)}</Arguments>"
        "<WorkingDir>command work</WorkingDir>"
        '<OutputConfiguration><Configuration><File FileFormat="0">source.csv</File>'
        "</Configuration></OutputConfiguration>"
        '<InputConfiguration><Configuration><File FileFormat="0">result.csv</File>'
        "</Configuration></InputConfiguration>",
        (200, 100),
    )
    builder.connect(source, command)
    builder.connect(command, builder.add_csv_output("final.csv"))
    workflow = tmp_path / "command.yxmd"
    workflow.write_text(builder.render(), encoding="utf-8")
    ir = XmlWorkflowParser().parse(workflow)
    ModularPackageGenerator().generate(ir, optimization_level=level).write(tmp_path / "target")
    outputs = tmp_path / "outputs"
    result = subprocess.run(
        [sys.executable, "-m", "target", "--input-dir", str(tmp_path), "--output-dir", str(outputs),
         "--allow-command", allowed],
        cwd=tmp_path, capture_output=True, text=True, check=False, timeout=25,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "source.csv").read_bytes() == (tmp_path / "result.csv").read_bytes()
    assert pd.read_csv(outputs / "final.csv")["Trade"].tolist() == ["T01", "T02"]
    assert list(working.iterdir()) == []
