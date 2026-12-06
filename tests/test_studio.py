"""Finding Bambu Studio's command line on Windows and Linux, and what happens when it isn't there."""
from pathlib import Path

import pytest

from printer_control import setup, slicer
from printer_control.bambu import PrinterError


def installed(*folders):
    """`exists` for find_studio: true only for the program files inside these folders."""
    programs = {slicer.studio_command(Path(f), "win32") for f in folders} | {slicer.studio_command(Path(f), "linux") for f in folders}
    return lambda path: path in programs


def test_windows_install_is_found_in_program_files(tmp_path):
    env = {"ProgramFiles": str(tmp_path / "PF")}
    root = tmp_path / "PF" / "Bambu Studio"
    assert slicer.find_studio("win32", env, tmp_path, installed(root)) == root
    assert slicer.studio_command(root, "win32") == root / "bambu-studio.exe"
    assert slicer.find_studio("win32", env, tmp_path, installed()) is None


def test_windows_also_looks_in_the_per_user_programs_folder(tmp_path):
    env = {"ProgramFiles": str(tmp_path / "PF"), "LOCALAPPDATA": str(tmp_path / "Local")}
    root = tmp_path / "Local" / "Programs" / "Bambu Studio"
    assert slicer.find_studio("win32", env, tmp_path, installed(root)) == root


def test_linux_finds_the_server_path_and_an_unpacked_appimage_in_the_home_folder(tmp_path):
    assert slicer.find_studio("linux", {}, tmp_path, installed(slicer.LINUX_STUDIO)) == slicer.LINUX_STUDIO
    mine = tmp_path / "bambu-studio" / "squashfs-root"
    assert slicer.find_studio("linux", {}, tmp_path, installed(mine)) == mine
    assert slicer.studio_command(mine, "linux") == mine / "AppRun"
    assert slicer.find_studio("linux", {}, tmp_path, installed()) is None


def test_an_explicit_folder_wins(tmp_path):
    chosen = tmp_path / "anywhere"
    assert slicer.find_studio("linux", {"PRINTWARDEN_STUDIO": str(chosen)}, tmp_path, installed(chosen, slicer.LINUX_STUDIO)) == chosen


def test_slicing_without_studio_says_how_to_get_it(tmp_path, monkeypatch):
    monkeypatch.setattr(slicer, "PROFILES", tmp_path / "nothing")
    model = tmp_path / "cube.stl"
    model.write_text("solid")
    with pytest.raises(PrinterError) as e:
        slicer.slice_model(model, tmp_path / "out", "0.20mm Standard", "Generic PLA", {})
    text = str(e.value)
    assert "isn't installed" in text and slicer.STUDIO_URL in text and "Everything else works" in text and "upload" in text


def test_the_message_fits_the_platform():
    assert "appimage-extract" in slicer.studio_missing_message("linux")
    assert "appimage-extract" not in slicer.studio_missing_message("win32")


def test_setup_says_where_to_get_studio():
    env = setup.environment(which=lambda n: "/usr/bin/" + n, studio=Path("/nope"))
    studio = next(e for e in env if e["name"] == "Bambu Studio")
    assert studio["ok"] is False and slicer.STUDIO_URL in studio["for"]
