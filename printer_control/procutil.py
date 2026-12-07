"""Small helpers for starting other programs (curl, ffmpeg, Bambu Studio, PowerShell)."""
import os
import sys

CREATE_NO_WINDOW = 0x08000000
# What the program exits with when it restarts itself on purpose (after a saved connector password or address, or a
# restore). The tray's Supervisor starts it again at once and does not count it as a crash; systemd restarts it
# on any exit (Restart=always, and RestartForceExitStatus names this code too). 75 is EX_TEMPFAIL.
RESTART_EXIT_CODE = 75


def no_window(platform: str = sys.platform) -> dict:
    """Keyword arguments for subprocess.run / Popen: on Windows, don't open a console window for the child.
    The tray is a windowless program (pythonw.exe), so any console program it starts would otherwise flash
    a window on the user's desktop. Elsewhere there is nothing to add."""
    return {"creationflags": CREATE_NO_WINDOW} if platform == "win32" else {}


# --- Windows job objects: keeping a child, and everything it starts, inside limits ----------------------------
# The tray puts the supervised program in a job that dies with the tray; the slicer puts every Bambu Studio run in
# one with a memory limit as well. A job object is the only way on Windows to cap a process tree's memory (and to
# be sure a timeout kills what the child started). Linux and macOS have no equivalent here and are unchanged:
# a program is started and, on a timeout, its direct child is killed, as before.
CREATE_SUSPENDED = 0x4          # Windows: start the child frozen, so it is in the job before it runs a line
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x200            # the whole job may commit at most JobMemoryLimit bytes
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000    # everything in the job is killed when its last handle closes
JOB_OBJECT_MSG_JOB_MEMORY_LIMIT = 10           # sent to the job's completion port when a commit was refused
_EXTENDED_LIMITS = 9                           # JobObjectExtendedLimitInformation
_ASSOCIATE_PORT = 7                            # JobObjectAssociateCompletionPortInformation


class MemoryCapExceeded(Exception):
    """A program in a capped job asked for more memory than the cap allows, and the job was stopped."""

    def __init__(self, gb: float):
        self.gb = gb
        super().__init__(f"used more than {gb:g} GB")


def cap_bytes(gb) -> int:
    """A memory cap in GB as bytes; 0 (no cap) for anything that isn't a positive number."""
    try:
        return int(float(gb) * 1024 ** 3) if float(gb) > 0 else 0
    except (TypeError, ValueError):
        return 0


AUTO = "auto"
AUTO_FALLBACK_GB = 8      # the cap "auto" uses when the machine's memory size can't be read


def total_memory_bytes(platform: str = sys.platform):
    """The machine's physical memory in bytes, or None if it can't be read (no extra packages needed)."""
    try:
        if platform == "win32":
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32),
                            ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
                            ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                            ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
                            ("ullAvailExtendedVirtual", ctypes.c_uint64)]
            status = MemoryStatus()
            status.dwLength = ctypes.sizeof(status)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            total = int(status.ullTotalPhys)
        else:
            page, pages = int(os.sysconf("SC_PAGE_SIZE")), int(os.sysconf("SC_PHYS_PAGES"))
            total = page * pages if page > 0 and pages > 0 else 0       # sysconf says -1 for "unknown"
        return total if total > 0 else None
    except Exception:
        return None


def normalize_memory_setting(value):
    """What `slicer_memory_gb` means: a number of GB (0 = no cap) or "auto". Anything else is "auto"."""
    if isinstance(value, str):
        text = value.strip().lower()
        if text == AUTO:
            return AUTO
        try:
            value = float(text)
        except ValueError:
            return AUTO
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < float("inf"):
        return AUTO                          # not a number, negative, infinite or NaN
    return value


def resolve_memory_gb(setting) -> float:
    """The cap in GB for a `slicer_memory_gb` setting, worked out now: a number as it is (0 = no cap), "auto"
    (or anything invalid) as half of this machine's memory to one decimal, or AUTO_FALLBACK_GB if that is unknown.
    Rounding keeps the "used more than N GB" message short."""
    setting = normalize_memory_setting(setting)
    if setting != AUTO:
        return setting
    total = total_memory_bytes()
    if not total:
        return AUTO_FALLBACK_GB
    return max(0.1, round(total / 2 / 1024 ** 3, 1))


def _structures():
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

    class Port(ctypes.Structure):
        _fields_ = [("CompletionKey", ctypes.c_void_p), ("CompletionPort", wintypes.HANDLE)]
    return Extended, Port


def _kernel32():
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CreateIoCompletionPort.restype = wintypes.HANDLE
    k32.CreateIoCompletionPort.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    k32.GetQueuedCompletionStatus.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
                                              ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                                              wintypes.DWORD]
    return k32


def make_job(memory_bytes: int = 0):
    """Windows: a job object that kills everything assigned to it when its last handle closes. The tray holds
    the handle for as long as it lives, so when the tray goes away however it goes (Quit, Task Manager, a
    crash) whatever is in the job goes with it. Only the supervised child is assigned to it (assign_to_job),
    not the tray: the browser and Notepad that the tray opens for the user must outlive it. With `memory_bytes`
    the job's processes together may commit at most that much. None elsewhere, or if Windows refuses."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        Extended, _ = _structures()
        k32 = _kernel32()
        job = k32.CreateJobObjectW(None, None)
        try:
            info = Extended()
            info.Basic.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if memory_bytes:
                info.Basic.LimitFlags |= JOB_OBJECT_LIMIT_JOB_MEMORY
                info.JobMemoryLimit = int(memory_bytes)
            if job and k32.SetInformationJobObject(job, _EXTENDED_LIMITS, ctypes.byref(info), ctypes.sizeof(info)):
                return job
        except Exception:
            pass
        if job:
            k32.CloseHandle(job)          # a job that could not be set up must not be left open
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
        return bool(_kernel32().AssignProcessToJobObject(job, int(handle)))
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


class CappedJob:
    """A kill-on-close job with a memory cap, and the completion port Windows reports a refused allocation to
    (JOB_OBJECT_MSG_JOB_MEMORY_LIMIT): the program that hits the cap usually just fails to allocate and dies, so
    this is how a cap hit is told from any other crash."""

    def __init__(self, job, port):
        self.job, self.port, self._hit = job, port, False

    def exceeded(self) -> bool:
        """Whether the cap has been hit (stays true once seen)."""
        if self._hit or not self.port:
            return self._hit
        import ctypes
        from ctypes import wintypes
        k32 = _kernel32()
        size, key, overlapped = wintypes.DWORD(), ctypes.c_void_p(), ctypes.c_void_p()
        while k32.GetQueuedCompletionStatus(self.port, ctypes.byref(size), ctypes.byref(key),
                                            ctypes.byref(overlapped), 0):
            if size.value == JOB_OBJECT_MSG_JOB_MEMORY_LIMIT:
                self._hit = True
        return self._hit

    def terminate(self) -> None:
        """Kill everything in the job, whatever it has started."""
        if self.job:
            _kernel32().TerminateJobObject(self.job, 1)

    def close(self) -> None:
        """Close the handles; with kill-on-close this ends anything still running in the job."""
        k32 = _kernel32()
        for handle in (self.job, self.port):
            if handle:
                k32.CloseHandle(handle)
        self.job = self.port = None


def make_capped_job(memory_bytes: int):
    """A CappedJob limited to `memory_bytes`, or None if Windows won't make one."""
    job = make_job(memory_bytes)
    if not job:
        return None
    try:
        import ctypes
        _, Port = _structures()
        k32 = _kernel32()
        port = k32.CreateIoCompletionPort(ctypes.c_void_p(-1).value, None, None, 1)
        if port:
            assoc = Port(ctypes.c_void_p(1), port)
            if k32.SetInformationJobObject(job, _ASSOCIATE_PORT, ctypes.byref(assoc), ctypes.sizeof(assoc)):
                return CappedJob(job, port)
            k32.CloseHandle(port)
    except Exception:
        pass
    _kernel32().CloseHandle(job)
    return None


def run_capped(command: list, *, memory_gb, timeout: float, capture_output: bool = True, text: bool = True,
               platform: str = sys.platform, run=None, **kwargs):
    """subprocess.run for a program that can eat the machine (Bambu Studio). On Windows the program starts
    suspended, joins a job object limited to `memory_gb` GB (0 = no cap), then runs; a cap hit or the timeout
    kills the whole job, Studio and anything it started, and raises MemoryCapExceeded or
    subprocess.TimeoutExpired. If the job can't be made the program is not started: running it uncapped is
    what took a PC down. Elsewhere this is plain subprocess.run with the timeout, unchanged."""
    import subprocess
    cap = cap_bytes(memory_gb)
    if platform != "win32" or not cap:
        return (run or subprocess.run)(command, capture_output=capture_output, text=text, timeout=timeout, **kwargs)
    import time
    job = make_capped_job(cap)
    if job is None:
        raise OSError("Couldn't set up a memory limit for the slicer, so it was not started.")
    flags = kwargs.pop("creationflags", 0) | CREATE_SUSPENDED | CREATE_NO_WINDOW
    pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE} if capture_output else {}
    try:
        proc = subprocess.Popen(command, text=text, creationflags=flags, **pipes, **kwargs)
        try:
            if not assign_to_job(job.job, proc) or not resume_process(proc):
                proc.kill()
                proc.wait()                                # reaped, and its pipes closed: nothing is left behind
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()
                raise OSError("Couldn't put the slicer in its memory-limited job, so it was stopped.")
            deadline = time.monotonic() + timeout
            while True:
                try:
                    out, err = proc.communicate(timeout=max(0.05, min(1.0, deadline - time.monotonic())))
                    break
                except subprocess.TimeoutExpired:
                    stopped = job.exceeded()
                    if stopped or time.monotonic() >= deadline:
                        job.terminate()
                        proc.communicate()
                        if stopped:
                            raise MemoryCapExceeded(float(memory_gb)) from None
                        raise subprocess.TimeoutExpired(command, timeout) from None
            if job.exceeded():
                raise MemoryCapExceeded(float(memory_gb))
            return subprocess.CompletedProcess(command, proc.returncode, out, err)
        finally:
            job.terminate()
    finally:
        job.close()
