"""Every program PrintWarden starts must start without a console window on Windows (the tray is windowless,
so a console child would flash a window on the user's desktop during every print)."""
import ast
from pathlib import Path

import pytest

from printer_control import procutil

PACKAGE = Path(procutil.__file__).parent
STARTERS = {"run", "Popen", "check_output", "check_call", "call"}


def test_no_window_flags_on_windows_only():
    assert procutil.no_window("win32") == {"creationflags": 0x08000000}
    assert procutil.no_window("linux") == {} and procutil.no_window("darwin") == {}


def starts_a_program(node: ast.Call) -> bool:
    f = node.func
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "subprocess":
        return f.attr in STARTERS
    # a program started through an injected `run=subprocess.run`: called as run([...]) or self.popen([...])
    if isinstance(f, ast.Name) and f.id in ("run", "popen"):
        return bool(node.args) and isinstance(node.args[0], ast.List)     # run([...]); not asyncio's run() or a local run()
    return isinstance(f, ast.Attribute) and f.attr == "popen" and isinstance(f.value, ast.Name) and f.value.id == "self"


def has_no_window(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg is None and isinstance(kw.value, ast.Call):          # **no_window() / **procutil.no_window()
            name = kw.value.func
            if getattr(name, "id", getattr(name, "attr", "")) == "no_window":
                return True
        if kw.arg == "creationflags":
            return True
    return False


def offenders() -> list[str]:
    found = []
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and starts_a_program(node) and not has_no_window(node):
                found.append(f"{path.name}:{node.lineno}")
    return found


def test_every_subprocess_call_in_the_package_is_windowless():
    assert offenders() == [], "start these with **procutil.no_window() (or creationflags=): " + ", ".join(offenders())


def test_the_scan_really_sees_calls():
    """The scan above must not pass by finding nothing."""
    seen = 0
    for path in PACKAGE.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            seen += isinstance(node, ast.Call) and starts_a_program(node)
    assert seen >= 8


def test_the_scan_catches_a_call_without_it():
    bad = ast.parse("subprocess.run(['x'], capture_output=True)").body[0].value
    good = ast.parse("subprocess.run(['x'], **no_window())").body[0].value
    assert starts_a_program(bad) and not has_no_window(bad)
    assert starts_a_program(good) and has_no_window(good)


@pytest.mark.parametrize("module", ["bambu", "camera", "journal", "slicer"])
def test_the_modules_that_start_programs_use_the_helper(module):
    assert "no_window" in (PACKAGE / f"{module}.py").read_text(encoding="utf-8")


def test_a_usb_webcam_on_windows_says_it_is_linux_only_instead_of_running_a_linux_ffmpeg_input():
    from printer_control import camera
    from printer_control.bambu import PrinterError
    with pytest.raises(PrinterError, match="only supported on Linux"):
        with camera.open_webcam("video=Cam", platform="win32"):
            pass
