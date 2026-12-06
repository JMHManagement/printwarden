"""install.ps1: it parses, it skips Microsoft's Store stub for Python, and a .venv that can't be removed gets a
friendly message. PowerShell is run hidden (no window), and only where there is one."""
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from printer_control.procutil import no_window

SCRIPT = Path(__file__).parent.parent / "install.ps1"
POWERSHELL = shutil.which("powershell.exe") if sys.platform == "win32" else None
windows_only = pytest.mark.skipif(not POWERSHELL, reason="needs Windows PowerShell")


def powershell(code: str) -> str:
    done = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", code],
                          capture_output=True, text=True, timeout=60, **no_window())
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@windows_only
def test_the_script_parses():
    code = (f"$e = $null; [void][System.Management.Automation.Language.Parser]::ParseFile('{SCRIPT}', [ref]$null, [ref]$e); "
            "$e.Count")
    assert powershell(code) == "0"


@windows_only
def test_the_store_stub_is_recognised_by_its_folder_and_a_real_install_is_not():
    code = (f"$ast = [System.Management.Automation.Language.Parser]::ParseFile('{SCRIPT}', [ref]$null, [ref]$null); "
            "$fn = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] "
            "-and $n.Name -eq 'Test-StoreStub' }, $true)[0]; Invoke-Expression $fn.Extent.Text; "
            "Test-StoreStub 'C:\\Users\\x\\AppData\\Local\\Microsoft\\WindowsApps\\python.exe'; "
            "Test-StoreStub 'C:\\Python312\\python.exe'; Test-StoreStub ''")
    assert powershell(code).split() == ["True", "False", "False"]


def test_the_script_says_what_to_do_when_the_tray_still_holds_the_program_folder():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "Couldn't remove the .venv folder" in text and "choose Quit" in text
    assert "-ErrorAction Stop" in text.split("Couldn't remove the .venv folder")[0].rsplit("Remove-Item", 1)[1]
    assert "Microsoft's Store shortcut" in text           # said when the stub was the only 'python'
    assert "Test-StoreStub $where.Source" in text         # and the stub is never run


def run_stop_tray(tmp_path, exit_code: int | None) -> tuple[int, str]:
    """Run install.ps1's own Invoke-Native and Stop-Tray against a stand-in for the .venv's python.exe that exits
    with `exit_code` (None: the file does not exist). Returns (the script's exit code, what it printed)."""
    fake = tmp_path / "python.cmd"
    if exit_code is not None:
        fake.write_text(f"@echo off\r\nexit /b {exit_code}\r\n")
    text = SCRIPT.read_text(encoding="utf-8")
    timeout_code = re.search(r"^\$script:StopTimeoutCode = .*$", text, re.M).group(0)
    funcs = "\n".join(re.search(rf"^function {name} \{{.*?^\}}", text, re.M | re.S).group(0)
                      for name in ("Invoke-Native", "Stop-Tray"))
    script = tmp_path / "t.ps1"
    script.write_text(f"$ErrorActionPreference = 'Stop'\n$venvPython = '{fake}'\n{timeout_code}\n{funcs}\n"
                      '$r = Stop-Tray\nWrite-Host "RESULT=$r"\n')
    done = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                          capture_output=True, text=True, timeout=60, **no_window())
    return done.returncode, done.stdout


@windows_only
def test_the_installer_waits_only_when_the_tray_was_asked_and_would_not_quit(tmp_path):
    code, out = run_stop_tray(tmp_path, 3)                 # tray.STOP_TIMEOUT_CODE
    assert code == 1 and "still running" in out and "RESULT" not in out


@windows_only
def test_a_venv_that_cannot_run_python_does_not_block_the_installer(tmp_path):
    for broken in (1, 2, 9009):                            # a traceback, argparse, "program not found"
        code, out = run_stop_tray(tmp_path, broken)
        assert code == 0 and "RESULT=False" in out and "still running" not in out


@windows_only
def test_a_clean_stop_and_a_missing_venv_both_go_on(tmp_path):
    assert "RESULT=True" in run_stop_tray(tmp_path, 0)[1]
    other = tmp_path / "none"
    other.mkdir()
    code, out = run_stop_tray(other, None)
    assert code == 0 and "RESULT=True" in out


def test_a_broken_venv_is_deleted_and_recreated_and_the_timeout_code_matches_the_tray():
    from printer_control import tray
    text = SCRIPT.read_text(encoding="utf-8")
    assert f"$script:StopTimeoutCode = {tray.STOP_TIMEOUT_CODE} " in text
    install = text.split("# ---------------------------------------------------------------- install")[1]
    before_create = install.split('"-m", "venv"')[0]
    assert "if (-not (Stop-Tray))" in before_create
    assert 'Remove-Item (Join-Path $PSScriptRoot ".venv") -Recurse -Force -ErrorAction Stop' in before_create
