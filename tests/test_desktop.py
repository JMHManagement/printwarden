"""The desktop install helpers: where the data lives, the paths of the launcher and start-at-login entries,
the files written. A fake home and fake environment throughout; no real shortcut is made."""
from pathlib import Path, PurePosixPath as Posix

import pytest

from printer_control import desktop


@pytest.fixture
def user(tmp_path):
    home = tmp_path / "user"
    home.mkdir()
    return home


# --- the data folder -----------------------------------------------------------------------------------

def test_default_home_per_platform(user):
    assert desktop.default_home("win32", {"APPDATA": str(user / "Roaming")}, user) == user / "Roaming" / "PrintWarden"
    assert desktop.default_home("win32", {}, user) == user / "AppData" / "Roaming" / "PrintWarden"
    assert desktop.default_home("linux", {}, user) == user / ".local" / "share" / "printwarden"
    assert desktop.default_home("linux", {"XDG_DATA_HOME": str(user / "xdg")}, user) == user / "xdg" / "printwarden"
    assert desktop.default_home("darwin", {}, user) == user / "Library" / "Application Support" / "PrintWarden"


def test_a_fresh_checkout_gets_the_per_user_folder(tmp_path, user):
    source = tmp_path / "code"
    source.mkdir()
    home, why = desktop.choose_home({}, source, "linux", user)
    assert home == user / ".local" / "share" / "printwarden" and "per-user" in why


@pytest.mark.parametrize("existing", ["config.toml", "data"])
def test_existing_data_next_to_the_code_never_moves(tmp_path, user, existing):
    source = tmp_path / "code"
    source.mkdir()
    (source / existing).mkdir() if existing == "data" else (source / existing).write_text("x")
    assert desktop.choose_home({}, source, "win32", user)[0] == source


def test_printwarden_home_wins_over_everything(tmp_path, user):
    source = tmp_path / "code"
    source.mkdir()
    (source / "config.toml").write_text("x")
    chosen = tmp_path / "elsewhere"
    home, why = desktop.choose_home({"PRINTWARDEN_HOME": str(chosen)}, source, "linux", user)
    assert home == chosen.resolve() and why == "PRINTWARDEN_HOME"


# --- the entries -----------------------------------------------------------------------------------------

def test_windows_paths_are_in_the_users_own_folders(user):
    env = {"APPDATA": str(user / "Roaming")}
    programs = user / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    assert desktop.start_menu_shortcut(env, user) == programs / "PrintWarden.lnk"
    assert desktop.autostart_file("win32", env, user) == programs / "Startup" / "PrintWarden.lnk"


def test_linux_paths_follow_the_xdg_folders(user):
    assert desktop.autostart_file("linux", {}, user) == user / ".config" / "autostart" / "printwarden.desktop"
    assert desktop.launcher_file({}, user) == user / ".local" / "share" / "applications" / "printwarden.desktop"
    assert desktop.service_file({}, user) == user / ".config" / "systemd" / "user" / "printwarden.service"
    assert desktop.autostart_file("linux", {"XDG_CONFIG_HOME": str(user / "cfg")}, user) == user / "cfg" / "autostart" / "printwarden.desktop"


def test_the_tray_command_and_its_login_variant():
    assert desktop.tray_command("/v/python") == ["/v/python", "-m", "printer_control", "tray"]
    assert desktop.tray_command("/v/python", background=True)[-1] == "--background"


def test_windows_runs_the_tray_with_pythonw_when_it_is_there(tmp_path):
    (tmp_path / "python.exe").write_text("")
    assert desktop.app_python("win32", str(tmp_path / "python.exe")) == str(tmp_path / "python.exe")
    (tmp_path / "pythonw.exe").write_text("")
    assert desktop.app_python("win32", str(tmp_path / "python.exe")) == str(tmp_path / "pythonw.exe")
    assert desktop.app_python("linux", "/v/bin/python") == "/v/bin/python"


def test_the_desktop_entry_quotes_a_path_with_spaces():
    text = desktop.desktop_entry("/home/a b/pw/.venv/bin/python", Posix("/home/a b/pw"), Posix("/home/a b/pw/icon.png"))
    assert 'Exec="/home/a b/pw/.venv/bin/python" -m printer_control tray\n' in text
    assert "Path=/home/a b/pw\n" in text and "Terminal=false" in text and "X-GNOME-Autostart" not in text
    login = desktop.desktop_entry("/p/python", Posix("/p"), Posix("/p/i.png"), background=True)
    assert "Exec=/p/python -m printer_control tray --background\n" in login and "X-GNOME-Autostart-enabled=true" in login


def test_the_service_unit_sets_the_data_folder_only_when_it_isnt_the_code_folder(tmp_path):
    unit = desktop.service_unit("/opt/pw/.venv/bin/python", Posix("/opt/pw"), Posix("/home/u/.local/share/printwarden"))
    assert "ExecStart=/opt/pw/.venv/bin/python -m printer_control" in unit and "WorkingDirectory=/opt/pw" in unit
    assert 'Environment="PRINTWARDEN_HOME=' in unit and "WantedBy=default.target" in unit
    assert "PRINTWARDEN_HOME" not in desktop.service_unit("/opt/pw/.venv/bin/python", Posix("/opt/pw"), Posix("/opt/pw"))
    assert 'ExecStart="/my pw/.venv/bin/python" -m' in desktop.service_unit("/my pw/.venv/bin/python", Posix("/my pw"), None)


def test_both_service_units_restart_on_the_programs_own_restart_code():
    from printer_control import procutil
    deploy = (Path(__file__).parent.parent / "deploy" / "printwarden.service").read_text(encoding="utf-8")
    for unit in (deploy, desktop.service_unit("/opt/pw/.venv/bin/python", Posix("/opt/pw"), None)):
        assert "Restart=always" in unit
        assert f"RestartForceExitStatus={procutil.RESTART_EXIT_CODE}\n" in unit      # even if someone relaxes Restart=


def test_the_icon_becomes_a_multi_size_ico(tmp_path):
    from PIL import Image
    ico = desktop.make_icon(tmp_path / "sub" / "pw.ico")
    with Image.open(ico) as image:
        assert image.format == "ICO" and {(16, 16), (32, 32), (256, 256)} <= set(image.info["sizes"])


# --- writing and removing them -------------------------------------------------------------------------------

def make(user, platform, runs, tmp_path):
    source = tmp_path / "code dir"
    source.mkdir(exist_ok=True)

    def fake_run(cmd, env=None, **kw):
        runs.append((cmd, env))
        Path(env["PW_LNK"]).write_text("lnk")          # what PowerShell would have produced
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()
    env = {"APPDATA": str(user / "Roaming"), "PRINTWARDEN_HOME": str(tmp_path / "data")}
    return desktop.Desktop(platform, env, user, python="/py/python", source=source, run=fake_run)


def test_windows_install_makes_the_icon_and_one_start_menu_shortcut(user, tmp_path):
    runs = []
    d = make(user, "win32", runs, tmp_path)
    lnk = d.install()
    assert lnk == desktop.start_menu_shortcut(d.env, user) and lnk.exists()
    assert (tmp_path / "data" / "printwarden.ico").exists()
    cmd, env = runs[0]
    assert cmd[0] == "powershell.exe"
    assert env["PW_TARGET"] == "/py/python" and env["PW_ARGS"] == "-m printer_control tray"
    assert env["PW_CWD"].endswith("code dir") and env["PW_ICON"].endswith("printwarden.ico")


def test_start_at_login_is_a_startup_shortcut_that_starts_quietly(user, tmp_path):
    runs = []
    d = make(user, "win32", runs, tmp_path)
    assert not d.autostart_enabled()
    d.set_autostart(True)
    assert d.autostart_enabled() and d.autostart_path().parent.name == "Startup"
    assert runs[0][1]["PW_ARGS"].endswith("tray --background")
    d.set_autostart(False)
    assert not d.autostart_enabled()
    d.set_autostart(False)                              # off twice is fine


def test_linux_install_writes_the_launcher_and_the_login_entry(user, tmp_path):
    d = make(user, "linux", [], tmp_path)
    launcher = d.install()
    assert launcher == user / ".local" / "share" / "applications" / "printwarden.desktop"
    assert "Exec=/py/python -m printer_control tray\n" in launcher.read_text()
    d.set_autostart(True)
    assert "--background" in d.autostart_path().read_text()
    assert d.uninstall() == [launcher, d.autostart_path()] and not launcher.exists() and not d.autostart_enabled()


def test_a_failing_powershell_is_an_error_not_a_silent_miss(user, tmp_path):
    d = make(user, "win32", [], tmp_path)
    d.run = lambda cmd, **kw: type("Done", (), {"returncode": 1, "stdout": "", "stderr": "boom"})()
    with pytest.raises(OSError, match="boom"):
        d.install()


def test_uninstall_leaves_the_data_alone(user, tmp_path):
    d = make(user, "linux", [], tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "config.toml").write_text("keep")
    d.install()
    d.uninstall()
    assert (tmp_path / "data" / "config.toml").read_text() == "keep"


def test_the_command_line_entry_points(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("PRINTWARDEN_HOME", str(tmp_path / "data"))
    assert desktop.main(["home"]) == 0
    assert capsys.readouterr().out.strip() == str((tmp_path / "data").resolve())
    assert desktop.main(["service-unit"]) == 0
    assert "ExecStart=" in capsys.readouterr().out
    assert desktop.main(["nonsense"]) == 2
