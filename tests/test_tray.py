"""The tray's parts that need no display: the child-process supervisor (with small real Python children as
the fake program), the one-tray-at-a-time lock, the stop request and the links the tray opens."""
import os
import subprocess
import sys
import threading
import time

import pytest

from printer_control import setup, tray

PY = sys.executable
CRASH = [PY, "-c", "import sys; print('boom', flush=True); sys.exit(3)"]
LIVE = [PY, "-c", "import time; print('up', flush=True); time.sleep(120)"]


def until(condition, seconds=15.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return False


def supervisor(tmp_path, command, **kw):
    options = {"backoff": (0.01, 0.02), "stop_timeout": 10.0}
    options.update(kw)
    return tray.Supervisor(command, None, tmp_path, tmp_path / "logs" / "printwarden.log", **options)


# --- the supervisor ---------------------------------------------------------------------------------------

def test_it_starts_the_child_and_writes_its_output_to_the_log(tmp_path):
    s = supervisor(tmp_path, LIVE)
    s.start()
    try:
        assert until(lambda: s.state == "running" and "up" in tray.read_log(tmp_path / "logs"))
        assert "PrintWarden starts" in (tmp_path / "logs" / "printwarden.log").read_text()
        assert s.status() == "PrintWarden is running"
    finally:
        s.stop()


def test_quit_stops_the_child_and_the_loop(tmp_path):
    s = supervisor(tmp_path, LIVE)
    s.start()
    assert until(lambda: s.proc is not None and s.state == "running")
    proc = s.proc
    began = time.monotonic()
    s.stop()
    assert proc.poll() is not None and s.state == "stopped" and not s._thread.is_alive()
    assert time.monotonic() - began < 10
    assert s.status() == "PrintWarden is stopped"
    s.stop()                                              # quitting twice is harmless


def stop_after(s, count, waits):
    """Replace the pause between restarts: record it, and after `count` of them ask the supervisor to stop."""
    def pause(seconds):
        waits.append(seconds)
        if len(waits) >= count:
            s._stopping.set()
    s._wait = pause


def test_a_crashing_child_is_restarted_with_a_growing_pause(tmp_path):
    waits = []
    s = supervisor(tmp_path, CRASH, backoff=(2, 5, 10))
    stop_after(s, 4, waits)
    s.start()
    assert until(lambda: s.state == "stopped")
    assert waits == [2, 5, 10, 10]                       # grows, then holds at the last step
    assert s.restarts == 4 and s.last_code == 3
    log = (tmp_path / "logs" / "printwarden.log").read_text()
    assert log.count("boom") == 4 and log.count("PrintWarden starts") == 4


def test_the_status_says_it_died_and_when_it_will_try_again(tmp_path):
    gate, seen = threading.Event(), []
    s = supervisor(tmp_path, CRASH, backoff=(7,))
    s._wait = lambda seconds: gate.wait(10)
    s.on_change = lambda: seen.append(s.status())
    s.start()
    try:
        assert until(lambda: s.state == "waiting")
        assert s.status() == "Stopped unexpectedly (code 3); restarting in 7s. See the log."
    finally:
        s._stopping.set()
        gate.set()
        s.stop()
    assert "PrintWarden is running" in seen


def test_a_child_that_ran_a_while_starts_the_backoff_over(tmp_path):
    clock = iter([0, 1, 1, 100, 100, 101, 101, 102, 102, 103])    # two readings per run: short, long, short, short
    waits = []
    s = supervisor(tmp_path, CRASH, backoff=(1, 2, 3), healthy_after=50, clock=lambda: next(clock))
    stop_after(s, 4, waits)
    s.start()
    assert until(lambda: s.state == "stopped")
    assert waits[:3] == [1, 1, 2]                        # 1st crash: 1; the long run starts over: 1; next: 2


def test_a_program_that_cannot_start_is_reported_and_retried(tmp_path):
    waits = []
    s = supervisor(tmp_path, [str(tmp_path / "no-such-program")], backoff=(1,))
    stop_after(s, 2, waits)
    s.start()
    assert until(lambda: s.state == "stopped")
    assert len(waits) == 2 and "could not start" in str(s.last_code)
    s.state = "waiting"
    assert s.status().startswith("Could not start; retrying in")


class Stubborn:
    """A child that ignores a polite stop: wait() times out until it is killed."""
    pid = 1

    def __init__(self):
        self.calls, self.dead = [], threading.Event()

    def poll(self):
        return 0 if self.dead.is_set() else None

    def terminate(self):
        self.calls.append("terminate")

    def kill(self):
        self.calls.append("kill")
        self.dead.set()

    def wait(self, timeout=None):
        if not self.dead.wait(timeout):
            raise subprocess.TimeoutExpired("child", timeout)
        return -9


def test_a_child_that_ignores_terminate_is_killed(tmp_path):
    child = Stubborn()
    s = supervisor(tmp_path, ["x"], popen=lambda *a, **k: child, stop_timeout=0.2)
    s.start()
    assert until(lambda: s.state == "running")
    s.stop()
    assert child.calls == ["terminate", "kill"] and s.state == "stopped"


def test_the_log_is_moved_aside_when_it_gets_big(tmp_path, monkeypatch):
    monkeypatch.setattr(tray, "LOG_LIMIT", 10)
    log = tmp_path / "logs" / "printwarden.log"
    log.parent.mkdir()
    log.write_text("x" * 50)
    s = supervisor(tmp_path, [PY, "-c", "pass"])
    s.proc = s._spawn()
    s.proc.wait()
    assert (log.parent / "printwarden.log.1").read_text() == "x" * 50
    assert "x" * 50 not in log.read_text()


# --- one tray at a time -----------------------------------------------------------------------------------

def test_a_second_tray_cannot_take_the_lock_until_the_first_lets_go(tmp_path):
    first, second = tray.SingleInstance(tmp_path / "tray.lock"), tray.SingleInstance(tmp_path / "tray.lock")
    assert first.acquire() is True
    assert second.acquire() is False
    first.release()
    assert second.acquire() is True
    second.release()


def test_the_lock_is_free_after_the_holder_dies(tmp_path):
    code = ("import sys, time; from printer_control import tray; "
            "s = tray.SingleInstance(sys.argv[1]); print(s.acquire(), flush=True); time.sleep(60)")
    holder = subprocess.Popen([PY, "-c", code, str(tmp_path / "tray.lock")], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "True"
        mine = tray.SingleInstance(tmp_path / "tray.lock")
        assert mine.acquire() is False
        holder.kill()
        holder.wait()
        assert until(mine.acquire)
        mine.release()
    finally:
        holder.kill()


def test_stop_request_waits_for_the_tray_to_let_go(tmp_path):
    holder = tray.SingleInstance(tmp_path / tray.LOCK_NAME)
    assert holder.acquire()
    threading.Timer(0.5, holder.release).start()
    assert tray.request_stop(tmp_path, timeout=10) == "stopped"
    assert not (tmp_path / tray.STOP_NAME).exists()


def test_stop_request_gives_up_when_the_tray_keeps_running(tmp_path):
    holder = tray.SingleInstance(tmp_path / tray.LOCK_NAME)
    assert holder.acquire()
    try:
        assert tray.request_stop(tmp_path, timeout=0.5) == "timeout"
        assert (tmp_path / tray.STOP_NAME).exists()       # left for the running tray to see
    finally:
        holder.release()


@pytest.mark.parametrize("result, code", [("stopped", 0), ("none", 0), ("timeout", tray.STOP_TIMEOUT_CODE)])
def test_stop_exits_with_the_dedicated_code_only_when_the_tray_will_not_quit(result, code, tmp_path, monkeypatch):
    """install.ps1 refuses to go on only for this code; any other failure means a broken venv, not a running tray."""
    monkeypatch.setattr(tray.desktop, "choose_home", lambda: (tmp_path, "test"))
    monkeypatch.setattr(tray, "request_stop", lambda home: result)
    assert tray.STOP_TIMEOUT_CODE == 3
    assert tray.main(["--stop"]) == code


# --- what gets opened -------------------------------------------------------------------------------------

LOG = ("\n=== PrintWarden starts ===\nFirst-run setup starts.\nOpen this link in a browser on any device on your network:\n\n"
       "    http://192.168.1.50:8080/?key=abc_DEF-123\n\n(the key in the link keeps others out)\n")


def test_the_setup_link_is_taken_from_what_setup_printed():
    assert setup.find_link(LOG) == "http://localhost:8080/?key=abc_DEF-123"
    assert setup.find_link("no link here") is None
    two = LOG + "    http://192.168.1.50:8081/?key=newer\n"
    assert setup.find_link(two) == "http://localhost:8081/?key=newer"      # the latest one


def test_the_link_matches_what_setup_run_really_prints():
    printed = setup.links("192.168.1.9", 8080, "k3y_-x", in_container=True)
    assert setup.find_link("\n".join(printed)) == setup.url("localhost", 8080, "k3y_-x")


def test_open_dashboard_is_setup_until_there_is_a_config(tmp_path):
    assert tray.page_to_open(tmp_path) is None            # nothing printed yet
    (tmp_path / tray.LOG_NAME).write_text(LOG)
    assert tray.page_to_open(tmp_path) == "http://localhost:8080/?key=abc_DEF-123"
    assert tray.page_to_open(tmp_path, log_start=len(LOG)) is None      # an earlier run's link isn't this run's
    (tmp_path / "config.toml").write_text('dashboard_port = 8123\n')
    assert tray.page_to_open(tmp_path) == "http://localhost:8123"


def test_first_run_opens_the_setup_page_when_its_link_appears(tmp_path):
    s = type("S", (), {"state": "running", "log_start": 0})()
    opened = []
    threading.Timer(0.3, lambda: (tmp_path / tray.LOG_NAME).write_text(LOG)).start()
    tray.open_when_ready(tmp_path, s, background=True, deadline=10, sleep=lambda x: time.sleep(0.05), opener=opened.append)
    assert opened == ["http://localhost:8080/?key=abc_DEF-123"]       # even a start at login: setup is unfinished


def test_a_start_at_login_with_a_config_opens_nothing(tmp_path):
    (tmp_path / "config.toml").write_text("")
    opened = []
    tray.open_when_ready(tmp_path, type("S", (), {"state": "running", "log_start": 0})(), background=True, deadline=1, opener=opened.append)
    assert opened == []


def test_a_manual_start_opens_the_dashboard_once_it_answers(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text("dashboard_port = 8123\n")
    answers = iter([False, False, True])
    monkeypatch.setattr(tray, "port_open", lambda port: next(answers) if port == 8123 else False)
    opened = []
    tray.open_when_ready(tmp_path, type("S", (), {"state": "running", "log_start": 0})(), background=False, deadline=10,
                         sleep=lambda x: None, opener=opened.append)
    assert opened == ["http://localhost:8123"]


def test_stop_request_with_no_tray_running_says_so_and_leaves_nothing_behind(tmp_path):
    assert tray.request_stop(tmp_path, timeout=0.5) == "none"
    assert not (tmp_path / tray.STOP_NAME).exists()


# --- the job object (Windows) ----------------------------------------------------------------------------

windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects")


def in_job(pid, job) -> bool:
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    handle = k32.OpenProcess(0x1000, False, pid)             # PROCESS_QUERY_LIMITED_INFORMATION
    assert handle, f"process {pid} is gone"
    try:
        result = wintypes.BOOL()
        assert k32.IsProcessInJob(handle, job, ctypes.byref(result))
        return bool(result.value)
    finally:
        k32.CloseHandle(handle)


def alive(pid) -> bool:
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    handle = k32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        k32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
        return code.value == 259                               # STILL_ACTIVE
    finally:
        k32.CloseHandle(ctypes.c_void_p(handle))


def test_nothing_is_assigned_when_there_is_no_job(tmp_path):
    seen = []
    s = supervisor(tmp_path, [PY, "-c", "pass"], assign=lambda job, proc: seen.append(proc))
    s.proc = s._spawn()
    s.proc.wait()
    assert seen == []


def test_the_started_child_is_assigned_to_the_job_and_nothing_else(tmp_path):
    seen = []
    s = supervisor(tmp_path, [PY, "-c", "pass"], job="the-job", assign=lambda job, proc: seen.append((job, proc)))
    s.proc = s._spawn()
    s.proc.wait()
    assert seen == [("the-job", s.proc)]


def test_the_tray_no_longer_puts_itself_in_a_job():
    assert not hasattr(tray, "bind_children_to_me")


@windows
def test_the_child_and_its_own_children_die_with_the_job_but_this_process_is_not_in_it(tmp_path):
    """The child is a venv python.exe (a launcher that starts the real interpreter) that starts a grandchild
    after it was assigned. Closing the job's handle (the tray ending) kills all three; the test process, which
    stands in for the tray, is not in the job, so what it opens for the user would survive."""
    import ctypes
    job = tray.make_job()
    assert job
    code = "; ".join(["import os, subprocess, sys, time",
                      "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])",
                      "print(os.getpid(), g.pid, flush=True)",
                      "time.sleep(120)"])
    s = supervisor(tmp_path, [PY, "-c", code], job=job)
    try:
        s.proc = s._spawn()
        assert until(lambda: (tmp_path / "logs" / "printwarden.log").read_text().strip().splitlines()[-1].count(" ") == 1)
        real, grandchild = (int(x) for x in (tmp_path / "logs" / "printwarden.log").read_text().strip().splitlines()[-1].split())
        launcher = s.proc.pid
        assert in_job(launcher, job) and in_job(real, job) and in_job(grandchild, job)
        assert not in_job(os.getpid(), job)
        pids = {launcher, real, grandchild}
    finally:
        ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(job))           # the tray ending
    assert until(lambda: not any(alive(pid) for pid in pids), 15)
    s.proc.wait(timeout=10)


@windows
def test_a_program_the_tray_opens_for_the_user_is_not_killed_with_the_job(tmp_path):
    import ctypes
    job = tray.make_job()
    other = subprocess.Popen([PY, "-c", "import time; time.sleep(60)"], creationflags=0x08000000)     # "Notepad"
    try:
        s = supervisor(tmp_path, [PY, "-c", "import time; time.sleep(60)"], job=job)
        s.proc = s._spawn()
        ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(job))
        s.proc.wait(timeout=15)
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


class FakeChild:
    pid = 1
    def wait(self): return 0
    def poll(self): return 0


def spawn_with_fakes(tmp_path, assign):
    seen = {"order": []}

    def popen(cmd, **kw):
        seen.update(kw)
        seen["order"].append("start")
        return FakeChild()

    def assign_it(job, proc):
        seen["order"].append("assign")
        return assign(job, proc)

    s = supervisor(tmp_path, ["x"], popen=popen, job="the-job", assign=assign_it,
                   resume=lambda proc: seen["order"].append("resume") or True)
    s._spawn()
    return seen, s


@windows
def test_a_child_that_goes_in_a_job_starts_suspended_and_windowless_and_is_resumed_after_it_is_assigned(tmp_path):
    seen, s = spawn_with_fakes(tmp_path, lambda job, proc: True)
    assert seen["creationflags"] == 0x08000000 | 0x4            # no window, and suspended until it is in the job
    assert seen["order"] == ["start", "assign", "resume"]


@windows
def test_the_child_is_resumed_even_when_the_job_refuses_it_and_the_log_says_so(tmp_path):
    seen, s = spawn_with_fakes(tmp_path, lambda job, proc: False)
    assert seen["order"] == ["start", "assign", "resume"]
    assert "job object" in tray.read_log(tmp_path / "logs")

    def explode(job, proc):
        raise OSError("no job for you")
    seen, s = spawn_with_fakes(tmp_path, explode)
    assert seen["order"] == ["start", "assign", "resume"]


@windows
def test_a_child_that_cannot_be_resumed_is_killed_rather_than_left_frozen(tmp_path):
    killed = []
    child = type("P", (), {"pid": 1, "wait": lambda self: 0, "poll": lambda self: None, "kill": lambda self: killed.append(1)})()
    s = supervisor(tmp_path, ["x"], popen=lambda cmd, **kw: child, job="the-job", assign=lambda j, p: True, resume=lambda p: False)
    s._spawn()
    assert killed == [1] and "could not be resumed" in tray.read_log(tmp_path / "logs")


def test_no_job_means_no_suspended_start(tmp_path):
    seen = {}
    s = supervisor(tmp_path, ["x"], popen=lambda cmd, **kw: seen.update(kw) or FakeChild(), resume=lambda p: seen.update(resumed=1) or True)
    s._spawn()
    assert seen.get("creationflags", 0) in (0, 0x08000000) and "resumed" not in seen


@windows
def test_a_real_child_runs_after_the_job_refused_it(tmp_path):
    s = supervisor(tmp_path, LIVE, job=tray.make_job(), assign=lambda job, proc: False)
    try:
        s.proc = s._spawn()
        assert until(lambda: "up" in tray.read_log(tmp_path / "logs"))        # it was resumed, not left frozen
    finally:
        tray._kill_tree(s.proc, force=True)
        s.proc.wait(timeout=10)


@windows
def test_a_real_child_is_in_the_job_before_it_runs_a_line(tmp_path):
    """The job is inherited by whatever the child starts, so it must be assigned before the child runs: the
    child starts a grandchild as its very first act and the grandchild must be in the job too."""
    job = tray.make_job()
    code = "import subprocess, sys; g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); print(g.pid, flush=True); import time; time.sleep(60)"
    s = supervisor(tmp_path, [PY, "-c", code], job=job)
    try:
        s.proc = s._spawn()
        assert until(lambda: tray.read_log(tmp_path / "logs").strip().splitlines()[-1].isdigit())
        assert in_job(int(tray.read_log(tmp_path / "logs").strip().splitlines()[-1]), job)
    finally:
        import ctypes
        ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(job))
        s.proc.wait(timeout=15)


# --- "Run setup again" ---------------------------------------------------------------------------------------

SETUP_CHILD = [PY, "-c", "import time; print('First-run setup starts.'); print('    http://192.168.1.50:8123/?key=abc_DEF', flush=True); time.sleep(120)"]


def test_restart_runs_the_other_command_once_then_the_normal_one_again(tmp_path):
    s = supervisor(tmp_path, LIVE, backoff=(30,))        # a 30 s pause would show if restart waited for it
    s.start()
    try:
        assert until(lambda: s.state == "running")
        first = s.proc
        began = time.monotonic()
        s.restart(SETUP_CHILD)
        assert until(lambda: s.starts == 2 and s.state == "running")
        assert time.monotonic() - began < 10 and first.poll() is not None
        assert s.once and until(lambda: "First-run setup starts" in tray.read_log(tmp_path / "logs"))
        assert s.restarts == 0                           # not counted as a crash
        s.restart()                                      # back to normal
        assert until(lambda: s.starts == 3 and s.state == "running")
        assert not s.once
        assert tray.read_log(tmp_path / "logs").count("PrintWarden starts") == 3
    finally:
        s.stop()


def test_a_child_that_exits_with_the_restart_code_is_started_again_at_once_and_is_not_a_crash(tmp_path):
    """The dashboard's restart (after a saved password, address or restore) exits with procutil.RESTART_EXIT_CODE."""
    from printer_control import procutil
    marker = tmp_path / "ran-once"
    code = (f"import os, sys, time; m = {str(marker)!r}\n"
            f"if os.path.exists(m): print('second run', flush=True); time.sleep(120)\n"
            f"open(m, 'w').close(); sys.exit({procutil.RESTART_EXIT_CODE})")
    waits, changes = [], []
    s = supervisor(tmp_path, [PY, "-c", code], backoff=(30,), wait=waits.append)
    s.on_change = lambda: changes.append(s.state)
    s.start()
    try:
        assert until(lambda: s.starts == 2 and s.state == "running")
        assert waits == [] and s.restarts == 0 and "waiting" not in changes     # no pause, not counted, never "Stopped unexpectedly"
        assert "Stopped unexpectedly" not in s.status()
    finally:
        s.stop()


def test_any_other_exit_code_is_still_a_crash_with_a_pause(tmp_path):
    from printer_control import procutil
    waits = []
    s = supervisor(tmp_path, [PY, "-c", f"import sys; sys.exit({procutil.RESTART_EXIT_CODE - 1})"], backoff=(30,))
    stop_after(s, 1, waits)
    s.start()
    try:
        assert until(lambda: s.state == "stopped") and s.restarts >= 1
    finally:
        s.stop()


def test_restart_between_runs_does_not_wait_out_the_pause(tmp_path):
    s = supervisor(tmp_path, CRASH, backoff=(60,))
    s.start()
    try:
        assert until(lambda: s.state == "waiting")
        s.restart([PY, "-c", "import time; time.sleep(60)"])
        assert until(lambda: s.starts == 2 and s.state == "running", 10)
    finally:
        s.stop()


def test_setup_again_opens_the_setup_page_and_is_open_until_the_config_is_saved(tmp_path):
    s = tray.Supervisor(LIVE, None, tmp_path, tmp_path / tray.LOG_NAME, backoff=(0.01,))
    s.start()
    opened = []
    try:
        assert until(lambda: s.state == "running")
        (tmp_path / "config.toml").write_text("dashboard_port = 8123\n")
        assert tray.setup_open(tmp_path, s) is False
        assert tray.run_setup_again(s, tmp_path, opener=opened.append, sleep=lambda x: time.sleep(0.05),
                                    ask=lambda text: True, command=SETUP_CHILD) is True
        assert opened == ["http://localhost:8123/?key=abc_DEF"]
        assert tray.setup_open(tmp_path, s) is True
        assert tray.page_to_open(tmp_path, s.log_start, s.spawned_at) == "http://localhost:8123/?key=abc_DEF"   # not the dashboard
        time.sleep(0.05)
        (tmp_path / "config.toml").write_text("dashboard_port = 8123\n")     # the setup page saved
        assert tray.setup_open(tmp_path, s) is False
        assert tray.page_to_open(tmp_path, 0, s.spawned_at) == "http://localhost:8123"
    finally:
        s.stop()


def test_declining_the_warning_leaves_the_running_program_alone(tmp_path):
    s = supervisor(tmp_path, LIVE)
    s.start()
    try:
        assert until(lambda: s.state == "running")
        proc = s.proc
        assert tray.run_setup_again(s, tmp_path, ask=lambda text: False, command=SETUP_CHILD) is False
        assert s.proc is proc and proc.poll() is None and s.starts == 1
    finally:
        s.stop()


def test_the_default_setup_command_is_the_programs_command_with_setup(tmp_path):
    seen = []
    s = supervisor(tmp_path, ["prog", "-m", "printer_control"])
    s.restart = lambda command=None: seen.append(command)
    tray.run_setup_again(s, tmp_path, ask=lambda t: True, deadline=0)
    assert seen == [["prog", "-m", "printer_control", "setup"]]


# --- which python runs the program --------------------------------------------------------------------------

def test_the_child_runs_on_python_exe_not_pythonw_so_its_console_children_share_one_hidden_console(tmp_path):
    from printer_control import desktop
    (tmp_path / "pythonw.exe").write_text("")
    (tmp_path / "python.exe").write_text("")
    assert desktop.child_python("win32", str(tmp_path / "pythonw.exe")) == str(tmp_path / "python.exe")
    assert desktop.child_python("linux", "/usr/bin/python3") == "/usr/bin/python3"
    (tmp_path / "python.exe").unlink()
    assert desktop.child_python("win32", str(tmp_path / "pythonw.exe")) == str(tmp_path / "pythonw.exe")   # no sibling: as before


@windows
def test_the_supervised_child_is_started_without_a_console_window_on_windows(tmp_path):
    seen = {}
    s = supervisor(tmp_path, ["x"], popen=lambda cmd, **kw: seen.update(kw) or type("P", (), {"wait": lambda self: 0})())
    s._spawn()
    assert seen["creationflags"] == 0x08000000


def test_the_program_restarts_itself_with_the_restart_code_everywhere():
    """restart_soon() in __main__.serve is nested in a function that starts the printer connection, so check the source."""
    from pathlib import Path
    text = (Path(tray.__file__).parent / "__main__.py").read_text(encoding="utf-8")
    assert "_exit(0)" not in text and text.count("os._exit(RESTART_EXIT_CODE)") == 1
    assert text.count("restart_soon") == 3                    # defined once, used by the password hash and the dashboard


def test_a_restart_after_the_child_already_exited_leaves_no_stale_wake_for_the_next_backoff(tmp_path):
    """restart() on a child that is already gone sets the wake flag; the loop then restarts at once without ever
    pausing, so the flag must be cleared or the next crash would skip its pause."""
    seen = []

    class Child:
        pid = 1
        def __init__(self, first):
            self.first = first
        def poll(self):
            return 1
        def wait(self):
            if self.first:
                s.restart()               # it has exited; the loop has not noticed yet
            return 1

    children = iter([Child(True), Child(False)])
    def wait(seconds):
        seen.append(s._wake.is_set())     # a pause that would be cut short by a leftover wake
        s._stopping.set()
    s = supervisor(tmp_path, ["x"], popen=lambda cmd, **kw: next(children), wait=wait)
    s.start()
    assert until(lambda: s.state == "stopped")
    assert seen == [False] and s.restarts == 1
