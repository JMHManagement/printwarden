"""Small helpers for starting other programs (curl, ffmpeg, Bambu Studio, PowerShell)."""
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
