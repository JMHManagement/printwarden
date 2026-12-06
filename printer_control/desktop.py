"""Printwarden as a desktop app on an ordinary home computer: where its data lives, the Start Menu
entry (Windows) or app-launcher entry (Linux), "start when I log in", and the systemd user unit.

The installers (install.ps1, install.sh) call this through `python -m printer_control desktop ...`, and the
tray menu uses the same functions, so each file is written by exactly one piece of code. Everything takes
its platform and environment as arguments so it can be tested on any machine. Nothing here needs admin
rights or the registry: shortcuts and .desktop files in the user's own folders.

    python -m printer_control desktop home             print the data folder this install uses
    python -m printer_control desktop install          icon + Start Menu / app-launcher entry
    python -m printer_control desktop uninstall        remove those and the start-at-login entry
    python -m printer_control desktop autostart on|off|status
    python -m printer_control desktop service-unit     print a systemd --user unit for this folder
"""
import os
import subprocess
import sys
from pathlib import Path

from .procutil import CREATE_NO_WINDOW, RESTART_EXIT_CODE, no_window

APP = "PrintWarden"
PACKAGE = Path(__file__).resolve().parent
SOURCE = PACKAGE.parent                       # the folder the program runs from (holds .venv and the installer)
ICON_PNG = PACKAGE / "static" / "icon-512.png"
NO_WINDOW = CREATE_NO_WINDOW


# --- where the data lives ----------------------------------------------------------------------------

def default_home(platform: str = sys.platform, env=os.environ, user_home: Path | None = None) -> Path:
    """The per-user data folder of a desktop install: config.toml, history, journals, the log."""
    user_home = user_home or Path.home()
    if platform == "win32":
        return Path(env.get("APPDATA") or user_home / "AppData" / "Roaming") / APP
    if platform == "darwin":
        return user_home / "Library" / "Application Support" / APP
    return Path(env.get("XDG_DATA_HOME") or user_home / ".local" / "share") / APP.lower()


def choose_home(env=os.environ, source: Path = SOURCE, platform: str = sys.platform,
                user_home: Path | None = None) -> tuple[Path, str]:
    """The data folder for a desktop run, and why. In order: PRINTWARDEN_HOME if set (what config.py also
    honours); the program's own folder if it already holds a config.toml or data/ (an install that kept its
    data next to the code keeps doing so: it never moves silently); otherwise the per-user folder."""
    if env.get("PRINTWARDEN_HOME"):
        return Path(env["PRINTWARDEN_HOME"]).resolve(), "PRINTWARDEN_HOME"
    if (source / "config.toml").exists() or (source / "data").exists():
        return source, "existing data next to the program"
    return default_home(platform, env, user_home), "per-user folder"


# --- the entries in the Start Menu, the app launcher and the login list --------------------------------

def _roaming(env, user_home: Path) -> Path:
    return Path(env.get("APPDATA") or user_home / "AppData" / "Roaming")


def start_menu_shortcut(env=os.environ, user_home: Path | None = None) -> Path:
    return _roaming(env, user_home or Path.home()) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{APP}.lnk"


def autostart_file(platform: str = sys.platform, env=os.environ, user_home: Path | None = None) -> Path:
    """The file whose presence means "start when I log in" (a Startup-folder shortcut, or an XDG autostart entry)."""
    user_home = user_home or Path.home()
    if platform == "win32":
        return start_menu_shortcut(env, user_home).parent / "Startup" / f"{APP}.lnk"
    return Path(env.get("XDG_CONFIG_HOME") or user_home / ".config") / "autostart" / "printwarden.desktop"


def launcher_file(env=os.environ, user_home: Path | None = None) -> Path:
    """Linux: the app-launcher entry."""
    user_home = user_home or Path.home()
    return Path(env.get("XDG_DATA_HOME") or user_home / ".local" / "share") / "applications" / "printwarden.desktop"


def service_file(env=os.environ, user_home: Path | None = None) -> Path:
    """Linux: the systemd --user unit."""
    user_home = user_home or Path.home()
    return Path(env.get("XDG_CONFIG_HOME") or user_home / ".config") / "systemd" / "user" / "printwarden.service"


def app_python(platform: str = sys.platform, exe: str = sys.executable) -> str:
    """The interpreter that runs the tray: pythonw.exe beside python.exe on Windows (no console window)."""
    if platform == "win32":
        windowed = Path(exe).with_name("pythonw.exe")
        if windowed.exists():
            return str(windowed)
    return exe


def child_python(platform: str = sys.platform, exe: str = sys.executable) -> str:
    """The interpreter the tray runs the program with: python.exe beside pythonw.exe on Windows. The tray
    itself is windowless (pythonw.exe), and a windowless parent's console children (curl, ffmpeg) each get
    a console window of their own; python.exe, started with CREATE_NO_WINDOW, has one hidden console that its
    children share."""
    if platform == "win32":
        console = Path(exe).with_name("python.exe")
        if console.exists():
            return str(console)
    return exe


def tray_command(python: str, background: bool = False) -> list[str]:
    """Background = started by logging in: it doesn't open the browser (unless setup is unfinished)."""
    return [python, "-m", "printer_control", "tray", *(["--background"] if background else [])]


def _exec_quote(arg: str) -> str:
    """One argument of a .desktop Exec line: quoted when it has anything the format treats specially."""
    if arg and not any(c in arg for c in ' \t\n"\'\\><~|&;$*?#()`%'):
        return arg
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$").replace("%", "%%")
    return f'"{escaped}"'


def desktop_entry(python: str, source: Path, icon: Path, background: bool = False) -> str:
    """The text of printwarden.desktop (the app launcher, or the autostart copy of it)."""
    exec_line = " ".join(_exec_quote(a) for a in tray_command(python, background))
    lines = ["[Desktop Entry]", "Type=Application", f"Name={APP}",
             "Comment=Dashboard and failure watcher for a Bambu Lab printer",
             f"Exec={exec_line}", f"Path={source}", f"Icon={icon}", "Terminal=false",
             "Categories=Utility;", "StartupNotify=false"]
    if background:
        lines.append("X-GNOME-Autostart-enabled=true")
    return "\n".join(lines) + "\n"


def _unit_quote(text: str) -> str:
    return f'"{text}"' if any(c in text for c in ' \t"\\') else text


def service_unit(python: str, source: Path, home: Path | None = None) -> str:
    """A systemd --user unit that runs the program (not the tray) from this folder. `home` is set as
    PRINTWARDEN_HOME unless it is the program's own folder, where the data already is."""
    env = [f'Environment="PRINTWARDEN_HOME={home}"'] if home and Path(home) != Path(source) else []
    return "\n".join([
        "# Written by install.sh --service. Logs: journalctl --user -u printwarden -f",
        "[Unit]", "Description=PrintWarden (Bambu Lab dashboard and failure watcher)",
        "After=network-online.target", "Wants=network-online.target", "",
        "[Service]", f"WorkingDirectory={_unit_quote(str(source))}",
        f"ExecStart={_unit_quote(python)} -m printer_control",
        "Environment=PYTHONUNBUFFERED=1", *env, "Restart=always", f"RestartForceExitStatus={RESTART_EXIT_CODE}",
        "RestartSec=5", "",
        "[Install]", "WantedBy=default.target", ""])


def make_icon(dest: Path, png: Path = ICON_PNG) -> Path:
    """The app icon as a Windows .ico (several sizes), made from the PNG the dashboard uses."""
    from PIL import Image
    dest.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(png) as image:
        image.convert("RGBA").save(dest, format="ICO", sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])
    return dest


SHORTCUT_SCRIPT = (
    "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:PW_LNK);"
    "$s.TargetPath = $env:PW_TARGET; $s.Arguments = $env:PW_ARGS; $s.WorkingDirectory = $env:PW_CWD;"
    "$s.IconLocation = $env:PW_ICON; $s.Description = 'PrintWarden'; $s.Save()")


def make_shortcut(lnk: Path, target: str, args: list[str], cwd: Path, icon: Path, run=subprocess.run) -> None:
    """Write a .lnk with PowerShell's WScript.Shell (no extra package). The values go in through the
    environment, so spaces and quotes in a path can't break the command."""
    lnk.parent.mkdir(parents=True, exist_ok=True)
    arguments = subprocess.list2cmdline(args)
    done = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", SHORTCUT_SCRIPT],
               env={**os.environ, "PW_LNK": str(lnk), "PW_TARGET": target, "PW_ARGS": arguments,
                    "PW_CWD": str(cwd), "PW_ICON": str(icon)},
               capture_output=True, text=True, **no_window())
    if done.returncode != 0 or not lnk.exists():
        raise OSError(f"Couldn't create the shortcut {lnk}: {(done.stderr or done.stdout or '').strip()[:200]}")


class Desktop:
    """The install helpers bound to one platform and environment (the tests build one with a fake home)."""

    def __init__(self, platform: str = sys.platform, env=os.environ, user_home: Path | None = None,
                 python: str | None = None, source: Path = SOURCE, run=subprocess.run):
        self.platform, self.env, self.user_home = platform, env, user_home or Path.home()
        self.python = python or app_python(platform)
        self.source, self.run = source, run

    @property
    def home(self) -> Path:
        return choose_home(self.env, self.source, self.platform, self.user_home)[0]

    @property
    def icon(self) -> Path:
        """Windows reads the .ico; Linux launchers take the PNG as it is."""
        return self.home / f"{APP.lower()}.ico" if self.platform == "win32" else ICON_PNG

    def _entry(self, path: Path, background: bool) -> None:
        if self.platform == "win32":
            make_icon(self.icon)
            make_shortcut(path, self.python, tray_command(self.python, background)[1:], self.source, self.icon, self.run)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(desktop_entry(self.python, self.source, self.icon, background), encoding="utf-8")

    def launcher(self) -> Path:
        return start_menu_shortcut(self.env, self.user_home) if self.platform == "win32" else launcher_file(self.env, self.user_home)

    def install(self) -> Path:
        """The Start Menu shortcut (Windows) or the app-launcher entry (Linux). Returns where it went."""
        self._entry(self.launcher(), background=False)
        return self.launcher()

    def autostart_path(self) -> Path:
        return autostart_file(self.platform, self.env, self.user_home)

    def autostart_enabled(self) -> bool:
        return self.autostart_path().exists()

    def set_autostart(self, on: bool) -> None:
        path = self.autostart_path()
        if on:
            self._entry(path, background=True)
        else:
            path.unlink(missing_ok=True)

    def uninstall(self) -> list[Path]:
        """Remove the launcher and the start-at-login entry (never the data). Returns what was removed."""
        gone = []
        for path in (self.launcher(), self.autostart_path()):
            if path.exists():
                path.unlink()
                gone.append(path)
        return gone


def main(argv: list[str]) -> int:
    d = Desktop()
    what = argv[0] if argv else ""
    if what == "home":
        print(d.home)
    elif what == "install":
        print(f"Created {d.install()}")
    elif what == "uninstall":
        for path in d.uninstall():
            print(f"Removed {path}")
    elif what == "autostart" and argv[1:2] in (["on"], ["off"]):
        d.set_autostart(argv[1] == "on")
        print(f"Start when I log in: {argv[1]}")
    elif what == "autostart" and argv[1:2] == ["status"]:
        print("on" if d.autostart_enabled() else "off")
    elif what == "service-unit":
        print(service_unit(sys.executable, SOURCE, d.home), end="")
    else:
        print(__doc__)
        return 2
    return 0
