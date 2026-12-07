"""Every program PrintWarden starts must start without a console window on Windows (the tray is windowless,
so a console child would flash a window on the user's desktop during every print)."""
import ast
import os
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


# ---------- the memory cap on the slicer ----------
# Bambu Studio once took a whole 64 GB machine (and its page file) down while slicing a two-filament plate. Every
# Studio run now sits in a Windows job object with a memory limit. These tests only ever start Python children;
# nothing here may start Bambu Studio.
import subprocess
import sys

import pytest

from printer_control import config, slicer
from printer_control.bambu import PrinterError

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows-only")
ALLOCATE = "b = bytearray({mb} * 1024 * 1024); b[::4096] = b'x' * len(b[::4096]); print('allocated')"


def child(code: str) -> list[str]:
    return [sys.executable, "-c", code]


@windows_only
def test_a_child_under_the_cap_runs_normally():
    done = procutil.run_capped(child(ALLOCATE.format(mb=20)), memory_gb=0.5, timeout=60)
    assert done.returncode == 0 and "allocated" in done.stdout


@windows_only
def test_a_child_that_allocates_past_the_cap_is_stopped_and_the_parent_lives():
    with pytest.raises(procutil.MemoryCapExceeded, match="more than 0.25 GB"):
        procutil.run_capped(child(ALLOCATE.format(mb=600)), memory_gb=0.25, timeout=60)
    assert procutil.run_capped(child("print('still here')"), memory_gb=0.5, timeout=60).stdout.strip() == "still here"


@windows_only
def test_a_child_that_keeps_growing_in_steps_is_stopped_too():
    grow = "keep = []\nwhile True:\n    keep.append(bytearray(32 * 1024 * 1024))\n"
    with pytest.raises(procutil.MemoryCapExceeded):
        procutil.run_capped(child(grow), memory_gb=0.25, timeout=60)


@windows_only
def test_a_timeout_kills_the_whole_job_including_what_the_child_started(tmp_path):
    marker = tmp_path / "grandchild.pid"
    code = ("import subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            f"open({str(marker)!r}, 'w').write(str(p.pid))\n"
            "time.sleep(120)\n")
    with pytest.raises(subprocess.TimeoutExpired):
        procutil.run_capped(child(code), memory_gb=1, timeout=4)
    pid = int(marker.read_text())
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    handle = k32.OpenProcess(0x00100000, False, pid)      # SYNCHRONIZE
    if handle:                                            # still a process object: it must be finished
        assert k32.WaitForSingleObject(ctypes.c_void_p(handle), 5000) == 0
        k32.CloseHandle(ctypes.c_void_p(handle))


@windows_only
def test_a_job_that_cannot_be_made_refuses_to_start_the_program(monkeypatch):
    monkeypatch.setattr(procutil, "make_capped_job", lambda cap: None)
    with pytest.raises(OSError, match="memory limit"):
        procutil.run_capped(child("print(1)"), memory_gb=1, timeout=10)


def test_off_windows_the_program_is_run_exactly_as_before():
    seen = {}

    def fake(command, **kwargs):
        seen.update(command=command, **kwargs)
        return subprocess.CompletedProcess(command, 0, "out", "")
    done = procutil.run_capped(["x", "y"], memory_gb=8, timeout=99, platform="linux", run=fake, cwd="/tmp")
    assert done.stdout == "out"
    assert seen == {"command": ["x", "y"], "capture_output": True, "text": True, "timeout": 99, "cwd": "/tmp"}


def test_a_cap_of_zero_means_no_cap_even_on_windows():
    seen = {}
    fake = lambda command, **kw: (seen.update(kw), subprocess.CompletedProcess(command, 0, "", ""))[1]
    procutil.run_capped(["x"], memory_gb=0, timeout=5, platform="win32", run=fake)
    assert "creationflags" not in seen and seen["timeout"] == 5


def test_the_cap_in_bytes():
    assert procutil.cap_bytes(8) == 8 * 1024 ** 3
    assert procutil.cap_bytes(0.25) == 256 * 1024 ** 2
    assert procutil.cap_bytes(0) == procutil.cap_bytes(None) == procutil.cap_bytes(-3) == 0


def test_the_tray_still_uses_the_shared_job_helpers():
    from printer_control import tray
    assert tray.make_job is procutil.make_job and tray.assign_to_job is procutil.assign_to_job
    assert tray.resume_process is procutil.resume_process and tray.CREATE_SUSPENDED == procutil.CREATE_SUSPENDED


# ---------- the slicer reads the setting ----------

def fake_studio(tmp_path, monkeypatch):
    model = tmp_path / "part.stl"
    model.write_text("solid")
    monkeypatch.setattr(slicer, "load_profile", lambda kind, name: {"name": name, "type": kind})
    monkeypatch.setattr(slicer, "PROFILES", tmp_path)               # as if Bambu Studio were installed
    monkeypatch.setattr(slicer, "memory_gb", 8)
    monkeypatch.setattr(procutil, "total_memory_bytes", lambda: 8 * 1024 ** 3)   # never the real RAM
    return model


def slice_with(model, tmp_path, **kwargs):
    return slicer.slice_model(model, tmp_path / "out", "0.20mm Standard", "Bambu PLA Basic", {}, **kwargs)


def test_the_setting_defaults_to_auto_and_is_read_from_the_config(tmp_path):
    assert config.Config().slicer_memory_gb == "auto"
    path = tmp_path / "config.toml"
    for text, expected in (('slicer_memory_gb = "auto"', "auto"), ("slicer_memory_gb = 3.5", 3.5),
                           ("slicer_memory_gb = 16", 16), ("slicer_memory_gb = 0", 0),
                           ('slicer_memory_gb = "lots"', "auto"), ("slicer_memory_gb = -2", "auto"),
                           ("slicer_memory_gb = true", "auto"), ("", "auto")):
        path.write_text(text + "\n", encoding="utf-8")
        assert config.load(path).slicer_memory_gb == expected, text
    assert "slicer_memory_gb" in (Path(config.__file__).parent.parent / "config.example.toml").read_text(encoding="utf-8")


def test_every_slice_runs_under_the_configured_cap(tmp_path, monkeypatch):
    model = fake_studio(tmp_path, monkeypatch)
    slicer.configure("auto")                 # fake_studio's 8 GB machine: half of it
    seen = []
    monkeypatch.setattr(procutil, "run_capped", lambda command, **kw: seen.append(kw))
    with pytest.raises(PrinterError, match="no result"):
        slice_with(model, tmp_path)
    assert seen[0]["memory_gb"] == 4 and seen[0]["timeout"] == 900 and seen[0]["capture_output"] is True
    slicer.configure(3)
    with pytest.raises(PrinterError, match="no result"):
        slice_with(model, tmp_path)
    assert seen[1]["memory_gb"] == 3
    with pytest.raises(PrinterError, match="no result"):
        slice_with(model, tmp_path, memory_gb=2)
    assert seen[2]["memory_gb"] == 2


def test_configure_takes_a_number_or_auto_and_anything_else_means_auto(monkeypatch):
    monkeypatch.setattr(slicer, "memory_gb", 8)
    slicer.configure(0)                      # the owner's choice: no cap
    assert slicer.memory_gb == 0
    slicer.configure("12")
    assert slicer.memory_gb == 12
    for nonsense in ("lots", None, -1, True, float("nan")):
        slicer.configure(4)
        slicer.configure(nonsense)
        assert slicer.memory_gb == "auto", nonsense
    slicer.configure(4)
    slicer.configure(" Auto ")
    assert slicer.memory_gb == "auto"


def caps_with(tmp_path, monkeypatch, setting, ram_gb, **kwargs):
    """The memory_gb the slicer hands to run_capped on a machine with `ram_gb` of RAM (None = unreadable)."""
    model = fake_studio(tmp_path, monkeypatch)
    monkeypatch.setattr(procutil, "total_memory_bytes", lambda: None if ram_gb is None else int(ram_gb * 1024 ** 3))
    seen = []
    monkeypatch.setattr(procutil, "run_capped", lambda command, **kw: seen.append(kw))
    monkeypatch.setattr(slicer, "memory_gb", setting)
    with pytest.raises(PrinterError, match="no result"):
        slice_with(model, tmp_path, **kwargs)
    return seen[0]["memory_gb"]


def test_auto_caps_at_half_the_machines_memory(tmp_path, monkeypatch):
    assert caps_with(tmp_path, monkeypatch, "auto", 32) == 16
    assert caps_with(tmp_path, monkeypatch, "auto", 6) == 3
    assert caps_with(tmp_path, monkeypatch, "auto", 64) == 32


def test_auto_rounds_to_one_decimal_so_the_message_stays_short(tmp_path, monkeypatch):
    assert caps_with(tmp_path, monkeypatch, "auto", 31.86) == 15.9      # 15.93 GB, as Windows reports a "32 GB" PC
    assert caps_with(tmp_path, monkeypatch, "auto", 0.01) > 0           # never rounds down to "no cap"


def test_auto_falls_back_to_8_gb_when_the_memory_size_cannot_be_read(tmp_path, monkeypatch):
    assert caps_with(tmp_path, monkeypatch, "auto", None) == 8
    assert caps_with(tmp_path, monkeypatch, "auto", 0) == 8


def test_a_configured_number_beats_auto_and_zero_means_no_cap(tmp_path, monkeypatch):
    assert caps_with(tmp_path, monkeypatch, 5, 32) == 5
    assert caps_with(tmp_path, monkeypatch, 0, 32) == 0
    assert procutil.cap_bytes(caps_with(tmp_path, monkeypatch, 0, 32)) == 0


def test_an_explicit_memory_gb_argument_beats_both(tmp_path, monkeypatch):
    assert caps_with(tmp_path, monkeypatch, "auto", 32, memory_gb=2) == 2
    assert caps_with(tmp_path, monkeypatch, 5, 32, memory_gb=0) == 0


def test_the_cap_message_names_the_gb_it_stopped_at(tmp_path, monkeypatch):
    model = fake_studio(tmp_path, monkeypatch)
    monkeypatch.setattr(slicer, "memory_gb", "auto")
    for ram, said in ((32, "more than 16 GB and"), (31.86, "more than 15.9 GB and")):
        monkeypatch.setattr(procutil, "total_memory_bytes", lambda ram=ram: int(ram * 1024 ** 3))

        def over(command, **kw):
            raise procutil.MemoryCapExceeded(kw["memory_gb"])
        monkeypatch.setattr(procutil, "run_capped", over)
        with pytest.raises(PrinterError) as e:
            slice_with(model, tmp_path)
        assert said in str(e.value), str(e.value)


# ---------- reading the machine's memory ----------

def test_the_real_memory_size_is_a_positive_number():
    total = procutil.total_memory_bytes()
    assert isinstance(total, int) and total > 256 * 1024 ** 2


def test_memory_size_elsewhere_is_page_size_times_pages(monkeypatch):
    values = {"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": 2 * 1024 ** 2}
    monkeypatch.setattr(os, "sysconf", lambda name: values[name], raising=False)
    assert procutil.total_memory_bytes("linux") == 8 * 1024 ** 3


def test_memory_size_is_none_when_it_cannot_be_read(monkeypatch):
    def broken(name):
        raise ValueError(name)
    monkeypatch.setattr(os, "sysconf", broken, raising=False)
    assert procutil.total_memory_bytes("linux") is None
    monkeypatch.setattr(os, "sysconf", lambda name: -1, raising=False)         # sysconf's "unknown"
    assert procutil.total_memory_bytes("linux") is None


def test_a_slicer_that_hits_the_cap_is_reported_in_words(tmp_path, monkeypatch):
    model = fake_studio(tmp_path, monkeypatch)

    def over(command, **kw):
        raise procutil.MemoryCapExceeded(kw["memory_gb"])
    monkeypatch.setattr(procutil, "run_capped", over)
    with pytest.raises(PrinterError) as e:
        slice_with(model, tmp_path)
    assert "used more than 8 GB and was stopped" in str(e.value) and "slicer_memory_gb" in str(e.value)


def test_a_slice_that_runs_too_long_is_still_stopped_with_its_old_message(tmp_path, monkeypatch):
    model = fake_studio(tmp_path, monkeypatch)

    def slow(command, **kw):
        raise subprocess.TimeoutExpired(command, kw["timeout"])
    monkeypatch.setattr(procutil, "run_capped", slow)
    with pytest.raises(PrinterError, match="Slicing took too long and was stopped"):
        slice_with(model, tmp_path)


def test_an_injected_runner_is_called_as_before_with_no_cap_argument(tmp_path, monkeypatch):
    model = fake_studio(tmp_path, monkeypatch)
    seen = []
    with pytest.raises(PrinterError, match="no result"):
        slice_with(model, tmp_path, run=lambda *a, **k: seen.append((a, k)))
    (args, kwargs), = seen
    assert "memory_gb" not in kwargs and kwargs["timeout"] == 900


# ---------- leaks ----------

class FakeKernel32:
    """Just enough of kernel32 for make_job, noting which handles were closed."""
    def __init__(self, accepts: bool):
        self.accepts, self.closed = accepts, []

    def CreateJobObjectW(self, *args):
        return 4242

    def SetInformationJobObject(self, *args):
        return 1 if self.accepts else 0

    def CloseHandle(self, handle):
        self.closed.append(handle)


@windows_only
def test_a_job_the_system_wont_configure_is_closed_not_leaked(monkeypatch):
    fake = FakeKernel32(accepts=False)
    monkeypatch.setattr(procutil, "_kernel32", lambda: fake)
    assert procutil.make_job(1 << 30) is None
    assert fake.closed == [4242]


@windows_only
def test_a_job_that_is_configured_stays_open_for_the_caller(monkeypatch):
    fake = FakeKernel32(accepts=True)
    monkeypatch.setattr(procutil, "_kernel32", lambda: fake)
    assert procutil.make_job(1 << 30) == 4242 and fake.closed == []


@windows_only
@pytest.mark.parametrize("which", ["assign_to_job", "resume_process"])
def test_a_child_that_cannot_be_put_in_its_job_is_killed_waited_for_and_its_pipes_closed(monkeypatch, which):
    made = []

    class SpyPopen(subprocess.Popen):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)

    monkeypatch.setattr(subprocess, "Popen", SpyPopen)
    monkeypatch.setattr(procutil, which, lambda *a: False)
    with pytest.raises(OSError, match="memory-limited job"):
        procutil.run_capped(child("import time; time.sleep(60)"), memory_gb=0.5, timeout=30)
    (proc,) = made
    assert proc.returncode is not None                               # reaped, not left a zombie handle
    assert proc.stdout.closed and proc.stderr.closed
