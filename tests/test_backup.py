"""Backup and restore of the settings, history and verdicts (never config.toml or any secret)."""
import json
import sqlite3
import zipfile
from pathlib import Path

import pytest

from printer_control import backup
from printer_control.verdicts import VerdictDB
from printer_control.watcher import Verdict
from ziputil import put

JOB = {"id": "100", "name": "caps", "result": "finished", "photo": "end-1.jpg", "plate": "plate-1.png", "bed": "bed-1.jpg",
       "snaps": [{"file": "snap-1.jpg", "layer": 1, "time": 1}], "trace": [[1, 2, 3, 4]]}


def make_data(root: Path, name="a") -> Path:
    data = root / name
    (data / "journal" / "media").mkdir(parents=True)
    (data / "verdicts" / "photos").mkdir(parents=True)
    (data / "library.json").write_text(json.dumps({"settings": {"currency": "$"}, "spools": [{"id": 1}], "tasks": []}))
    (data / "journal" / "journal.json").write_text(json.dumps({
        "jobs": [JOB], "looks": [{"time": 5, "id": 1, "photos": [{"label": "printer", "file": "look-1.jpg"}]}]}))
    for f in ("end-1.jpg", "plate-1.png", "bed-1.jpg", "snap-1.jpg", "look-1.jpg", "timelapse-100-3-8.mp4", "orphan.jpg"):
        (data / "journal" / "media" / f).write_bytes(b"x" * 10)
    db = VerdictDB(data / "verdicts")
    i = db.record(time=1000, trigger="scheduled", frames={"p": b"jpeg"}, status={"file": "caps", "layer": 3},
                  detector_score=0.1, verdict=Verdict("failed", 0.9, "Loops.", failure_mode="spaghetti", seen_in=["a", "b"]),
                  model="m", prompt_version="v")
    db.label(i, "wrong", "it was a brim")
    db._db.close()
    return data


def names(zpath: Path) -> set:
    with zipfile.ZipFile(zpath) as z:
        return set(z.namelist())


@pytest.fixture
def data(tmp_path):
    return make_data(tmp_path)


def test_a_data_backup_has_settings_history_and_verdicts_but_no_pictures_and_no_secrets(data, tmp_path):
    (data.parent / "config.toml").write_text('access_code = "SECRET"')
    (data / "push.json").write_text("{}")
    z = backup.create(data)
    assert names(z) == {"manifest.json", "library.json", "journal/journal.json", "verdicts/verdicts.db"}
    with zipfile.ZipFile(z) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        journal = json.loads(zf.read("journal/journal.json"))
        assert b"SECRET" not in b"".join(zf.read(n) for n in zf.namelist())
    assert manifest["app"] == "printwarden" and manifest["format"] == 1 and manifest["includes_pictures"] is False
    job = journal["jobs"][0]
    assert job["name"] == "caps" and job["snaps"] == [] and job["photo"] is None and job["plate"] is None
    assert job["trace"] == [[1, 2, 3, 4]] and journal["looks"] == []
    out = tmp_path / "out.db"
    with zipfile.ZipFile(z) as zf:
        out.write_bytes(zf.read("verdicts/verdicts.db"))
    db = sqlite3.connect(out)
    assert db.execute("SELECT COUNT(*) FROM looks").fetchone()[0] == 1
    assert db.execute("SELECT label FROM labels").fetchone()[0] == "wrong"
    assert db.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 0
    db.close()


def test_a_backup_with_pictures_adds_them_but_not_the_timelapse_videos_which_can_be_rebuilt(data):
    got = names(backup.create(data, pictures=True))
    assert "journal/media/snap-1.jpg" in got and "journal/media/look-1.jpg" in got
    assert any(n.startswith("verdicts/photos/") for n in got)
    assert not any("timelapse-" in n for n in got)
    with zipfile.ZipFile(backup.create(data, pictures=True)) as z:
        assert json.loads(z.read("journal/journal.json"))["jobs"][0]["snaps"][0]["file"] == "snap-1.jpg"


def test_a_backup_of_a_fresh_install_with_nothing_yet_still_works(tmp_path):
    z = backup.create(tmp_path / "empty")
    assert names(z) == {"manifest.json"}


def test_restoring_into_a_new_folder_brings_everything_back_including_the_labels(data, tmp_path):
    z = backup.create(data, pictures=True)
    fresh = tmp_path / "b"
    fresh.mkdir()
    info = backup.restore(z, fresh)
    assert json.loads((fresh / "library.json").read_text())["spools"] == [{"id": 1}]
    assert json.loads((fresh / "journal" / "journal.json").read_text())["jobs"][0]["snaps"][0]["file"] == "snap-1.jpg"
    assert (fresh / "journal" / "media" / "snap-1.jpg").is_file()
    db = VerdictDB(fresh / "verdicts")
    [row] = db.recent()
    assert row["label"] == "wrong" and row["note"] == "it was a brim" and len(row["photos"]) == 1
    assert info["jobs"] == 1 and info["looks"] == 1


def test_restoring_over_existing_data_first_saves_a_copy_of_what_was_there(data, tmp_path):
    z = backup.create(data)
    other = make_data(tmp_path, "c")
    (other / "library.json").write_text(json.dumps({"settings": {"currency": "EUR"}, "spools": [], "tasks": []}))
    info = backup.restore(z, other)
    saved = Path(info["pre_restore"])
    assert saved.is_file() and saved.parent == other / "backups"
    with zipfile.ZipFile(saved) as zf:
        assert json.loads(zf.read("library.json"))["settings"]["currency"] == "EUR"
    assert json.loads((other / "library.json").read_text())["settings"]["currency"] == "$"


def test_a_data_only_restore_never_deletes_pictures_it_cannot_bring_back(data, tmp_path):
    z = backup.create(data)
    other = make_data(tmp_path, "d")
    before = {p.name for p in (other / "journal" / "media").iterdir()}
    photos = {p.name for p in (other / "verdicts" / "photos").iterdir()}
    backup.restore(z, other)
    assert {p.name for p in (other / "journal" / "media").iterdir()} == before
    assert {p.name for p in (other / "verdicts" / "photos").iterdir()} == photos


def test_a_restore_with_pictures_tidies_the_ones_it_does_not_use_but_never_the_timelapse_videos(data, tmp_path):
    z = backup.create(data, pictures=True)
    other = make_data(tmp_path, "e")
    backup.restore(z, other)
    left = {p.name for p in (other / "journal" / "media").iterdir()}
    assert "snap-1.jpg" in left and "orphan.jpg" not in left
    assert "timelapse-100-3-8.mp4" in left


def zipped(tmp_path, members: dict, manifest=True) -> Path:
    path = tmp_path / "bad.zip"
    with zipfile.ZipFile(path, "w") as z:
        if manifest:
            put(z, "manifest.json", json.dumps({"app": "printwarden", "format": 1, "includes_pictures": False}))
        for name, body in members.items():
            put(z, name, body)
    return path


@pytest.mark.parametrize("member", ["../evil.json", "/abs.json", "journal/media/../../x", "config.toml", "journal/other.json",
                                    "journal/media/sub/x.jpg", "journal/media/.hidden", "verdicts/photos/a b.jpg", "library.json/../x"])
def test_a_backup_with_an_unexpected_or_unsafe_member_is_refused_and_nothing_is_touched(member, data, tmp_path):
    before = (data / "library.json").read_text()
    with pytest.raises(ValueError):
        backup.restore(zipped(tmp_path, {member: b"x"}), data)
    assert (data / "library.json").read_text() == before and not (data / "backups").exists()


def test_not_a_zip_or_not_one_of_ours_or_a_future_format_is_refused(data, tmp_path):
    notzip = tmp_path / "x.zip"
    notzip.write_bytes(b"not a zip")
    for bad in (notzip, zipped(tmp_path, {}, manifest=False)):
        with pytest.raises(ValueError):
            backup.restore(bad, data)
    future = tmp_path / "f.zip"
    with zipfile.ZipFile(future, "w") as z:
        put(z, "manifest.json", json.dumps({"app": "printwarden", "format": 99}))
    with pytest.raises(ValueError, match="newer"):
        backup.restore(future, data)


def test_broken_contents_are_refused_before_anything_is_replaced(data, tmp_path):
    before = (data / "library.json").read_text()
    for members in ({"library.json": b"{not json"}, {"journal/journal.json": b'{"jobs": "no"}'},
                    {"verdicts/verdicts.db": b"this is not a database"}):
        with pytest.raises(ValueError):
            backup.restore(zipped(tmp_path, members), data)
    assert (data / "library.json").read_text() == before


def test_a_backup_that_expands_past_the_limit_is_refused(data, tmp_path):
    z = zipped(tmp_path, {"library.json": json.dumps({"settings": {}, "spools": [], "tasks": []}) + " " * 5000})
    with pytest.raises(ValueError, match="too large"):
        backup.restore(z, data, max_bytes=1000)


def test_the_wrong_kind_of_thing_inside_valid_json_is_refused_before_anything_is_replaced(data, tmp_path):
    before = (data / "library.json").read_text()
    bad = [{"journal/journal.json": b'{"jobs": [1], "looks": []}'},
           {"journal/journal.json": b'{"jobs": [{"snaps": ["x"]}], "looks": []}'},
           {"journal/journal.json": b'{"jobs": [], "looks": [{"photos": 3}]}'},
           {"library.json": b'{"settings": "text"}'},
           {"library.json": b'{"spools": [1, 2]}'}]
    for members in bad:
        with pytest.raises(ValueError):
            backup.restore(zipped(tmp_path, members), data)
    assert (data / "library.json").read_text() == before


def test_a_verdict_database_missing_columns_is_refused(data, tmp_path):
    odd = tmp_path / "odd.db"
    con = sqlite3.connect(odd)
    con.executescript("CREATE TABLE looks (id INTEGER PRIMARY KEY); CREATE TABLE photos (look_id INTEGER, label TEXT, file TEXT);"
                      "CREATE TABLE labels (look_id INTEGER PRIMARY KEY, label TEXT, note TEXT, time INTEGER);")
    con.close()
    with pytest.raises(ValueError, match="verdict database"):
        backup.restore(zipped(tmp_path, {"verdicts/verdicts.db": odd.read_bytes()}), data)


def test_a_failure_halfway_through_replacing_files_is_undone(data, tmp_path, monkeypatch):
    z = backup.create(data)
    other = make_data(tmp_path, "f")
    (other / "library.json").write_text(json.dumps({"settings": {"currency": "EUR"}, "spools": [], "tasks": []}))
    journal_before = (other / "journal" / "journal.json").read_text()
    calls = []
    real = backup._move

    def flaky(src, dst):
        calls.append(dst.name)
        if len(calls) == 2:
            raise OSError("disk full")
        real(src, dst)
    monkeypatch.setattr(backup, "_move", flaky)
    with pytest.raises(ValueError, match="undone"):
        backup.restore(z, other)
    assert json.loads((other / "library.json").read_text())["settings"]["currency"] == "EUR"
    assert (other / "journal" / "journal.json").read_text() == journal_before


def test_the_caller_can_veto_the_restore_at_the_last_moment_and_nothing_changes(data, tmp_path):
    z = backup.create(data)
    other = make_data(tmp_path, "g")
    before = (other / "library.json").read_text()

    def busy():
        raise backup.Refused("a print started")
    with pytest.raises(backup.Refused, match="print started"):
        backup.restore(z, other, before_apply=busy)
    assert (other / "library.json").read_text() == before and not (other / "backups").exists()


def test_only_one_restore_at_a_time(data, tmp_path):
    z = backup.create(data)
    with backup._LOCK:
        with pytest.raises(backup.Refused, match="already"):
            backup.restore(z, make_data(tmp_path, "h"))


def test_an_error_while_unpacking_is_a_refusal_not_a_crash(data, tmp_path, monkeypatch):
    z = backup.create(data)
    other = make_data(tmp_path, "i")

    def boom(*a, **k):
        raise zipfile.BadZipFile("bad CRC")
    monkeypatch.setattr(backup.shutil, "copyfileobj", boom)
    with pytest.raises(ValueError, match="damaged"):
        backup.restore(z, other)


def test_old_temporary_backups_left_behind_are_cleaned_up_when_a_new_one_is_made(data):
    import os
    import tempfile
    old = Path(tempfile.gettempdir()) / "printwarden-backup-stale-test.zip"
    old.write_bytes(b"x")
    os.utime(old, (1, 1))
    backup.create(data)
    assert not old.exists()
