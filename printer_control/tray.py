"""The desktop app: a tray icon that runs Printwarden in the background and lets you quit it.

    python -m printer_control tray                 start it (a second launch just opens the dashboard)
    python -m printer_control tray --background    the same, started by logging in: no browser tab
    python -m printer_control tray --stop          ask a running one to quit (exit code 3 if it didn't in time)

The program itself runs as a child process (`python -m printer_control`) with its output appended to
printwarden.log in the data folder. The tray restarts it if it dies (at once if it exited on purpose with
procutil.RESTART_EXIT_CODE, as after a saved connector password), and Quit stops it. Where there is no
tray to show (a Linux desktop without an AppIndicator or system tray) it keeps running with no icon.
"Run setup again" in the menu restarts the child as `python -m printer_control setup` (one start only): the
setup page opens, and when it is saved the same process carries on as the normal program.
"""
import os
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from . import desktop
from .procutil import CREATE_NO_WINDOW, RESTART_EXIT_CODE, no_window

LOG_NAME, LOCK_NAME, STOP_NAME = "printwarden.log", "tray.lock", "tray.stop"
LOG_LIMIT = 5_000_000            # bytes: the log is moved aside to printwarden.log.1 when it gets this big
BACKOFF = (2, 5, 10, 30, 60)     # seconds before each restart of a child that keeps dying
HEALTHY_AFTER = 60.0             # a child that ran this long starts the backoff over
CREATE_SUSPENDED = 0x4          # Windows: start the child frozen, so it is in the job before it runs a line
STOP_TIMEOUT_CODE = 3            # `tray --stop` exits with this when a tray was asked to quit and didn't; install.ps1
                                 # waits only for this one (any other failure means a broken venv, not a running tray)


def say(text: str) -> None:
    if sys.stdout:               # none under pythonw
        print(text, flush=True)


# --- one tray at a time --------------------------------------------------------------------------------

class SingleInstance:
    """A lock on a file in the data folder, held while the tray runs and released by the system if it dies."""

    def __init__(self, path: Path):
        self.path, self._file = Path(path), None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            handle.seek(0)
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._file = handle
        return True

    def release(self) -> None:
        if self._file:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    self._file.seek(0)
                    msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            self._file.close()
            self._file = None


# --- running the program as a child ---------------------------------------------------------------------

def _kill_tree(proc, force: bool) -> None:
    """Stop a child and what it started (ffmpeg). On Windows a venv's python.exe is a small launcher that
    starts the real interpreter, so only taskkill /T reaches both; that is a hard stop, so Windows
    "terminate" and "kill" are the same thing. Elsewhere: SIGTERM, then SIGKILL, to the child's process group."""
    if not isinstance(proc, subprocess.Popen):
        return proc.kill() if force else proc.terminate()
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, **no_window())
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        proc.kill() if force else proc.terminate()


def _die_with_parent() -> None:    # runs in the child on Linux, before it execs
    try:
        import ctypes
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)    # PR_SET_PDEATHSIG
    except Exception:
        pass


class Supervisor:
    """Keeps one child process running: starts it, restarts it when it exits (with a growing pause if it
    keeps dying), and stops it on request. `status()` says in words what is going on."""

    def __init__(self, command, env, cwd, log_path: Path, *, popen=subprocess.Popen, clock=time.monotonic,
                 wait=None, backoff=BACKOFF, healthy_after=HEALTHY_AFTER, stop_timeout=10.0, on_change=None,
                 job=None, assign=None, resume=None):
        self.command, self.env, self.cwd, self.log_path = list(command), env, cwd, Path(log_path)
        self.popen, self.clock, self.backoff = popen, clock, tuple(backoff)
        self.healthy_after, self.stop_timeout, self.on_change = healthy_after, stop_timeout, on_change
        self.job, self.assign = job, assign or assign_to_job     # Windows: the job object the child is put in
        self.resume = resume or resume_process
        self._stopping = threading.Event()
        self._wake = threading.Event()                    # cut a pause short: stop, or a restart on request
        self._wait = wait or self._pause                  # sleeps between restarts; ends early on stop or restart
        self._replacing = False
        self.next_command: list | None = None             # runs once, for the next start (setup), then the normal one
        self.once, self.starts, self.spawned_at = False, 0, 0.0
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.proc = None
        self.state, self.restarts, self.last_code, self.retry_in = "starting", 0, None, 0.0
        self.log_start = 0                                 # where this run's output begins in the log

    def status(self) -> str:
        if self.state == "running":
            return "PrintWarden is running" + (f" (restarted {self.restarts}x)" if self.restarts else "")
        if self.state == "waiting":
            if not isinstance(self.last_code, int):
                return f"Could not start; retrying in {self.retry_in:g}s. See the log."
            return f"Stopped unexpectedly (code {self.last_code}); restarting in {self.retry_in:g}s. See the log."
        if self.state == "failed":
            return "Could not start. See the log."
        return "PrintWarden is stopped" if self.state == "stopped" else "PrintWarden is starting"

    def _pause(self, seconds: float) -> None:
        self._wake.wait(seconds)
        self._wake.clear()

    def _set(self, state: str) -> None:
        self.state = state
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass

    def start(self) -> None:
        self._stopping.clear()
        self._thread = threading.Thread(target=self._run, name="supervisor", daemon=True)
        self._thread.start()

    def _spawn(self):
        self._replacing = False                            # a restart() asked for before this start is served by it
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        if self.log_path.exists() and self.log_path.stat().st_size > LOG_LIMIT:
            self.log_path.replace(self.log_path.with_name(self.log_path.name + ".1"))
        with open(self.log_path, "ab") as log:
            log.write(f"\n=== PrintWarden starts {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n".encode())
            log.flush()
            self.log_start = log.tell()
            options = {"cwd": self.cwd, "env": self.env, "stdin": subprocess.DEVNULL, "stdout": log, "stderr": subprocess.STDOUT}
            if sys.platform != "win32":
                options["start_new_session"] = True
                if sys.platform.startswith("linux"):
                    options["preexec_fn"] = _die_with_parent
            command, self.next_command = self.next_command or self.command, None
            self.once = command is not self.command
            flags = no_window().get("creationflags", 0)
            suspended = bool(self.job) and sys.platform == "win32"
            if suspended:         # frozen until it is in the job: a process it starts before that would escape the job
                flags |= CREATE_SUSPENDED
            proc = self.popen(command, **options, creationflags=flags)     # the child has its own copy of the log handle
            self.starts += 1
            self.spawned_at = time.time()
            try:
                if self.job:      # only the child (and what it starts from now on) joins the job, nothing it opens for the user
                    if not self.assign(self.job, proc):
                        log.write(b"Could not put the program in the job object; Quit still stops it, but it may outlive the tray.\n")
            except Exception as e:
                log.write(f"Could not put the program in the job object ({type(e).__name__}: {e}).\n".encode())
            finally:
                if suspended and not self.resume(proc):     # always let it run, whatever happened above
                    log.write(b"The program could not be resumed after it was started; stopping it so it is started again.\n")
                    proc.kill()
            return proc

    def _run(self) -> None:
        attempt = 0                                        # how many starts in a row ended soon
        while not self._stopping.is_set():
            began = self.clock()
            try:
                with self._lock:
                    if self._stopping.is_set():
                        break
                    self.proc = self._spawn()
            except OSError as e:
                self.last_code = f"could not start: {e}"
                self._set("failed")
            else:
                self._set("running")
                self.last_code = self.proc.wait()
            if self._stopping.is_set():
                break
            if self._replacing or self.last_code == RESTART_EXIT_CODE:
                # restart() ended it on purpose, or the program asked for a restart itself (a saved password or
                # address, a restore): start again at once, no pause, not a crash
                self._replacing, attempt = False, 0
                self._wake.clear()                         # a restart() that found the child already gone set it
                continue
            attempt = 1 if self.clock() - began >= self.healthy_after else attempt + 1
            self.retry_in = self.backoff[min(attempt, len(self.backoff)) - 1]
            self.restarts += 1
            self._set("waiting")
            self._wait(self.retry_in)
        self._set("stopped")

    def restart(self, command=None) -> None:
        """Replace the running child now: stop it and start again, with no pause and without counting it as a
        crash. `command` is used for that one start only; after it the normal command is back."""
        with self._lock:
            self.next_command = list(command) if command else None
            self._replacing = True
            proc = self.proc
        if proc is not None and proc.poll() is None:
            _kill_tree(proc, force=False)                  # the loop sees it end and starts the next one
        else:
            self._wake.set()                               # it was between runs: don't wait out the pause

    def stop(self) -> None:
        """Stop the child (terminate, wait, then kill) and the restart loop, and wait for both."""
        self._stopping.set()
        self._wake.set()
        with self._lock:
            proc = self.proc
        if proc is not None and proc.poll() is None:
            _kill_tree(proc, force=False)
            try:
                proc.wait(timeout=self.stop_timeout)
            except subprocess.TimeoutExpired:
                _kill_tree(proc, force=True)
                try:
                    proc.wait(timeout=self.stop_timeout)
                except subprocess.TimeoutExpired:
                    pass
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=self.stop_timeout)
        self.state = "stopped"


# --- the dashboard and the setup page ------------------------------------------------------------------

def port_open(port: int, host: str = "127.0.0.1") -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def dashboard_port(home: Path) -> int:
    from . import setup
    return setup.setup_port(home / "config.toml")     # the config's dashboard_port, else 8080


def dashboard_url(home: Path) -> str:
    return f"http://localhost:{dashboard_port(home)}"


def read_log(home: Path, start: int = 0) -> str:
    try:
        with open(home / LOG_NAME, "rb") as f:
            f.seek(start)
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def setup_open(home: Path, supervisor) -> bool:
    """True while the child runs as the setup page ("Run setup again") and it hasn't been saved: the program
    isn't watching the printer until then. Saved = config.toml was written after this start."""
    if not getattr(supervisor, "once", False):
        return False
    try:
        return (home / "config.toml").stat().st_mtime < supervisor.spawned_at
    except OSError:
        return True


def page_to_open(home: Path, log_start: int = 0, setup_since: float | None = None) -> str | None:
    """What "Open dashboard" opens: the dashboard once there is a config, else the setup page's link from this
    run's log (the one setup.run printed). None while that link isn't printed yet. `setup_since` is the time
    a "Run setup again" start began: until config.toml is newer than that, the setup page is what is up."""
    config = home / "config.toml"
    if config.exists() and not (setup_since is not None and config.stat().st_mtime < setup_since):
        return dashboard_url(home)
    from . import setup
    return setup.find_link(read_log(home, log_start))


def open_page(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception as e:
        say(f"Couldn't open a browser: {e}")


def open_path(path: Path) -> None:
    """Open a file or folder the way a double-click would (outside the supervised job: it must outlive the tray)."""
    if sys.platform == "win32":
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **no_window())


def confirm(text: str) -> bool:
    """A yes/no box (Windows only; elsewhere there is no box and the answer is yes)."""
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        return ctypes.windll.user32.MessageBoxW(None, text, "PrintWarden", 0x04 | 0x20 | 0x40000) == 6   # Yes/No, ?, on top
    except Exception:
        return True


SETUP_WARNING = ("Run setup again?\n\nWhile the setup page is open PrintWarden is not watching your printer. "
                 "Don't do this during a print. It carries on by itself when you save the setup page "
                 "(or choose Cancel setup in this menu).")


def run_setup_again(supervisor: Supervisor, home: Path, opener=open_page, sleep=time.sleep, deadline: float = 120.0,
                    ask=confirm, command=None) -> bool:
    """Restart the child as `python -m printer_control setup` (this once) and open the setup page when it
    prints its link. Saving the page writes config.toml and the same process carries on as the normal program."""
    if not ask(SETUP_WARNING):
        return False
    before = supervisor.starts
    supervisor.restart(command or [*supervisor.command, "setup"])
    end = time.monotonic() + deadline
    from . import setup
    while time.monotonic() < end and supervisor.state != "stopped":
        if supervisor.starts > before:
            link = setup.find_link(read_log(home, supervisor.log_start))
            if link:
                opener(link)
                return True
        sleep(0.5)
    return False


def cancel_setup(supervisor: Supervisor) -> None:
    supervisor.restart()                                     # the normal command again


def open_when_ready(home: Path, supervisor: Supervisor, background: bool, deadline: float = 120.0,
                    sleep=time.sleep, opener=open_page) -> None:
    """On a start: the setup page the moment it has a link (setup is unfinished, so even at login), or the
    dashboard once it answers (unless this start is the quiet one at login)."""
    end = time.monotonic() + deadline
    unfinished = not (home / "config.toml").exists()
    if background and not unfinished:
        return
    while time.monotonic() < end and supervisor.state != "stopped":
        if unfinished:
            link = page_to_open(home, supervisor.log_start)
            if link:
                return opener(link)
        elif port_open(dashboard_port(home)):
            return opener(dashboard_url(home))
        sleep(0.5)


def request_stop(home: Path, timeout: float = 20.0) -> str:
    """Ask a running tray to quit (it checks for this file) and wait for it to let go of its lock.
    "stopped"; "none" if no tray was running (nothing was asked); "timeout" if it didn't quit in time."""
    probe = SingleInstance(home / LOCK_NAME)
    if probe.acquire():                                      # nobody holds the lock: there is no tray
        probe.release()
        return "none"
    (home / STOP_NAME).write_text("stop", encoding="utf-8")
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if probe.acquire():
            probe.release()
            (home / STOP_NAME).unlink(missing_ok=True)
            return "stopped"
        time.sleep(0.3)
    return "timeout"


# --- keeping the child inside this process's reach (Windows) ---------------------------------------------

def make_job():
    """Windows: a job object that kills everything assigned to it when its last handle closes. The tray holds
    the handle for as long as it lives, so when the tray goes away however it goes (Quit, Task Manager, a
    crash) whatever is in the job goes with it. Only the supervised child is assigned to it (assign_to_job),
    not the tray: the browser and Notepad that the tray opens for the user must outlive it. None elsewhere,
    or if Windows refuses."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("Basic", Basic), ("IoCounters", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        job = k32.CreateJobObjectW(None, None)
        info = Extended()
        info.Basic.LimitFlags = 0x2000                  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if job and k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            return job
    except Exception:
        pass
    return None


def assign_to_job(job, proc) -> bool:
    """Put a just-started child in the job. Processes it starts afterwards (a venv's python.exe is a launcher
    that starts the real interpreter; the program starts curl and ffmpeg) are in the job too. True if it took;
    if not, Quit still ends the whole tree with taskkill /T."""
    handle = getattr(proc, "_handle", None)
    if not job or handle is None or sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        return bool(k32.AssignProcessToJobObject(job, int(handle)))
    except Exception:
        return False


def resume_process(proc) -> bool:
    """Windows: let a child that was started with CREATE_SUSPENDED run (ntdll.NtResumeProcess resumes its threads).
    True if it took."""
    handle = getattr(proc, "_handle", None)
    if handle is None or sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        return ntdll.NtResumeProcess(int(handle)) == 0
    except Exception:
        return False


# --- the tray itself ------------------------------------------------------------------------------------

def make_tray(supervisor: Supervisor, home: Path, d: desktop.Desktop, quit_app):
    """A pystray icon with the menu, or raises if this machine can't show one (no tray backend)."""
    import pystray
    from PIL import Image

    def toggle_autostart(icon=None, item=None):
        try:
            d.set_autostart(not d.autostart_enabled())
        except OSError as e:
            say(f"Couldn't change start at login: {e}")

    def open_dashboard(icon=None, item=None):
        link = page_to_open(home, supervisor.log_start, supervisor.spawned_at if supervisor.once else None)
        if link:
            open_page(link)

    def view_log(icon=None, item=None):
        log = home / LOG_NAME
        log.touch()
        open_path(log)

    def open_folder(icon=None, item=None):
        open_path(home)

    def setup_clicked(icon=None, item=None):
        if setup_open(home, supervisor):
            cancel_setup(supervisor)
        else:
            threading.Thread(target=run_setup_again, args=(supervisor, home), daemon=True).start()

    with Image.open(desktop.ICON_PNG) as source:
        image = source.convert("RGBA").resize((64, 64))
    menu = pystray.Menu(
        pystray.MenuItem(lambda item: "Setup is open in your browser (not watching until saved)" if setup_open(home, supervisor)
                         else supervisor.status(), None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Open dashboard", open_dashboard, default=True),
        pystray.MenuItem("Start when I log in", toggle_autostart, checked=lambda item: d.autostart_enabled()),
        pystray.MenuItem(lambda item: "Cancel setup" if setup_open(home, supervisor) else "Run setup again", setup_clicked),
        pystray.MenuItem("Open settings folder", open_folder),
        pystray.MenuItem("View log", view_log),
        pystray.MenuItem("Quit", lambda icon, item: quit_app()))
    return pystray.Icon("PrintWarden", image, "PrintWarden", menu)


def main(argv: list[str]) -> int:
    d = desktop.Desktop()
    home, why = desktop.choose_home()
    home.mkdir(parents=True, exist_ok=True)
    if "--stop" in argv:
        result = request_stop(home)
        say({"stopped": "PrintWarden stopped.", "none": "No PrintWarden tray is running.",
             "timeout": "PrintWarden didn't stop in time. Quit it from its tray icon, or end it in Task Manager."}[result])
        return {"stopped": 0, "none": 0, "timeout": STOP_TIMEOUT_CODE}[result]
    lock = SingleInstance(home / LOCK_NAME)
    if not lock.acquire():                                   # already running: just show it
        link = page_to_open(home, 0)
        if link:
            open_page(link)
        return 0
    (home / STOP_NAME).unlink(missing_ok=True)
    env = {**os.environ, "PRINTWARDEN_HOME": str(home), "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1"}
    done, icon_box = threading.Event(), []
    supervisor = Supervisor([desktop.child_python(), "-m", "printer_control"], env, desktop.SOURCE, home / LOG_NAME,
                            on_change=lambda: refresh(icon_box, supervisor), job=make_job())

    def quit_app() -> None:
        supervisor.stop()
        done.set()
        for icon in icon_box:
            icon.stop()

    def watch_for_stop() -> None:                            # `tray --stop`, and a plain kill signal
        while not done.wait(1.0):
            if (home / STOP_NAME).exists():
                (home / STOP_NAME).unlink(missing_ok=True)
                return quit_app()

    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: threading.Thread(target=quit_app, daemon=True).start())
    say(f"PrintWarden data folder: {home} ({why})")
    supervisor.start()
    threading.Thread(target=watch_for_stop, daemon=True).start()
    threading.Thread(target=open_when_ready, args=(home, supervisor, "--background" in argv), daemon=True).start()
    try:
        icon = make_tray(supervisor, home, d, quit_app)
        icon_box.append(icon)
        icon.run()                                           # returns when the icon is stopped (Quit)
    except Exception as e:                                   # no tray backend here: keep running without an icon
        icon_box.clear()
        say(f"No tray icon ({type(e).__name__}: {e}); running without one. Stop it with: python -m printer_control tray --stop")
        with open(home / LOG_NAME, "ab") as log:
            log.write(f"No tray icon available ({type(e).__name__}: {e}); running without one.\n".encode())
        while not done.wait(1.0):
            pass
    finally:
        supervisor.stop()
        lock.release()
    return 0


def refresh(icon_box: list, supervisor: Supervisor) -> None:
    """The child's state changed: update the hover text and the status line of the menu."""
    for icon in icon_box:
        try:
            icon.title = supervisor.status()[:120]
            icon.update_menu()
        except Exception:
            pass
