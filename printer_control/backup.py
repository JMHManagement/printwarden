"""Backup and restore of what the dashboard remembers: settings and spools (library.json), the job
history (journal/journal.json) and the verdict database with its Right/Wrong labels. A backup is a
zip. It never holds config.toml, the printer's access code, API keys, password hashes or session
secrets: those are not data you would want in a file you might share or lose.

A data backup is small (records only). With pictures it also holds the journal's photos and the
verdict photos; timelapse videos are left out because they can be rebuilt from the frames.

Restore checks the whole zip before it touches anything (only the files above, plain names, a size
cap, valid JSON, a SQLite integrity check), saves a copy of the current data in `backups/`, then
replaces the files. The service has the old data in memory, so the caller restarts it afterwards.
"""
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
import zlib
from pathlib import Path

FORMAT = 1
MAX_RESTORE_BYTES = 4_000_000_000       # what a backup may expand to
KEEP_PRE_RESTORE = 5
EXACT = ("manifest.json", "library.json", "journal/journal.json", "verdicts/verdicts.db")
FOLDERS = ("journal/media/", "verdicts/photos/")
PLAIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_LOCK = threading.Lock()                # one restore at a time


class Refused(ValueError):
    """A restore that must not go ahead right now (a print is on, another restore is running)."""


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def create(data: Path, pictures: bool = False, now=time.time) -> Path:
    """A backup zip of `data` in a temporary file (the caller deletes it)."""
    data = Path(data)
    for stale in Path(tempfile.gettempdir()).glob("printwarden-backup-*.zip"):    # left by an interrupted download
        try:
            if time.time() - stale.stat().st_mtime > 3600:
                stale.unlink()
        except OSError:
            pass
    fd, name = tempfile.mkstemp(suffix=".zip", prefix="printwarden-backup-")
    os.close(fd)
    Path(name).unlink(missing_ok=True)
    out = Path(name)
    manifest = {"app": "printwarden", "format": FORMAT, "includes_pictures": bool(pictures),
                "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now()))}
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest))
        if (data / "library.json").is_file():
            z.write(data / "library.json", "library.json")
        journal = _read_json(data / "journal" / "journal.json")
        if isinstance(journal, dict):
            if not pictures:       # records only: the pictures they point at are not in this backup
                for job in journal.get("jobs") or []:
                    job.update(snaps=[], photo=None, plate=None, bed=None)
                journal["looks"] = []
            z.writestr("journal/journal.json", json.dumps(journal))
        db = data / "verdicts" / "verdicts.db"
        if db.is_file():
            with tempfile.TemporaryDirectory() as tmp:
                copy = Path(tmp) / "verdicts.db"
                src = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
                dst = sqlite3.connect(copy)
                try:
                    src.backup(dst)               # a consistent snapshot even while the service writes
                    if not pictures:
                        dst.execute("DELETE FROM photos")
                        dst.commit()
                        dst.execute("VACUUM")
                finally:
                    src.close()
                    dst.close()
                z.write(copy, "verdicts/verdicts.db")
        if pictures:
            for folder, prefix in ((data / "journal" / "media", "journal/media/"), (data / "verdicts" / "photos", "verdicts/photos/")):
                for f in sorted(folder.glob("*")) if folder.is_dir() else []:
                    if f.is_file() and not f.name.startswith("timelapse-") and PLAIN.match(f.name):
                        z.write(f, prefix + f.name)
    return out


def _allowed(name: str) -> bool:
    if name in EXACT:
        return True
    for prefix in FOLDERS:
        if name.startswith(prefix):
            leaf = name[len(prefix):]
            return bool(PLAIN.match(leaf)) and ".." not in leaf
    return False


def _dicts(x) -> bool:
    return isinstance(x, list) and all(isinstance(i, dict) for i in x)


def _check(staged: Path) -> dict:
    """The staged files, or ValueError. Nothing real has been touched yet. Element types are checked
    too: the service reads these files at start-up and would crash on a job that isn't an object."""
    out = {}
    lib = staged / "library.json"
    if lib.is_file():
        body = _read_json(lib)
        if (not isinstance(body, dict) or not isinstance(body.get("settings", {}), dict)
                or not _dicts(body.get("spools", [])) or not _dicts(body.get("tasks", []))
                or not isinstance(body.get("queue", []), list) or not isinstance(body.get("used", {}), dict)):
            raise ValueError("library.json in the backup isn't valid.")
        out["library"] = True
    jr = staged / "journal" / "journal.json"
    if jr.is_file():
        body = _read_json(jr)
        ok = isinstance(body, dict) and _dicts(body.get("jobs")) and _dicts(body.get("looks", []))
        ok = ok and all(_dicts(j.get("snaps", [])) and isinstance(j.get("trace", []), list) for j in body["jobs"])
        ok = ok and all(_dicts(look.get("photos", [])) for look in body.get("looks", []))
        if not ok:
            raise ValueError("The job history in the backup isn't valid.")
        out["journal"] = body
    db = staged / "verdicts" / "verdicts.db"
    if db.is_file():
        from .verdicts import SCHEMA
        try:
            con = sqlite3.connect(db)
            try:
                if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("The verdict database in the backup is damaged.")
                want = sqlite3.connect(":memory:")
                want.executescript(SCHEMA)
                for table in ("looks", "photos", "labels"):
                    have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
                    need = {r[1] for r in want.execute(f"PRAGMA table_info({table})")}
                    if not need <= have:
                        raise ValueError("The verdict database in the backup isn't one of ours.")
                want.close()
                out["photos"] = {r[0] for r in con.execute("SELECT file FROM photos")}
            finally:
                con.close()
        except sqlite3.DatabaseError:
            raise ValueError("The verdict database in the backup isn't readable.") from None
    return out


def restore(zip_path: Path, data: Path, max_bytes: int = MAX_RESTORE_BYTES, now=time.time,
            before_apply=None) -> dict:
    """Replace `data`'s settings, history and verdicts with the backup's. ValueError (and nothing
    changed) for anything that isn't a good backup of ours; `Refused` when it must wait.
    `before_apply()` runs after everything is checked and just before any file is replaced: it may
    raise `Refused` (the dashboard uses it to look again for a print that began during the upload)."""
    if not _LOCK.acquire(blocking=False):
        raise Refused("A restore is already under way.")
    try:
        return _restore(Path(zip_path), Path(data), max_bytes, now, before_apply)
    finally:
        _LOCK.release()


def _restore(zip_path: Path, data: Path, max_bytes: int, now, before_apply) -> dict:
    try:
        z = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError):
        raise ValueError("That isn't a backup file (not a zip).") from None
    with z:
        members = [i for i in z.infolist() if not i.filename.endswith("/")]
        for info in members:
            if not _allowed(info.filename):
                raise ValueError(f"The backup holds a file it should not: {info.filename[:60]!r}.")
        if sum(i.file_size for i in members) > max_bytes:
            raise ValueError("The backup is too large to restore.")
        try:
            manifest = json.loads(z.read("manifest.json"))
        except (KeyError, ValueError):
            raise ValueError("That isn't a Printwarden backup (no manifest).") from None
        if not isinstance(manifest, dict) or manifest.get("app") != "printwarden":
            raise ValueError("That isn't a Printwarden backup.")
        if not isinstance(manifest.get("format"), int) or manifest["format"] > FORMAT:
            raise ValueError("That backup is from a newer version: update before restoring it.")
        data.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=data, prefix=".restore-staging-"))
        try:
            try:
                for info in members:
                    if info.filename == "manifest.json":
                        continue
                    target = staging / info.filename
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(info) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
            except (zipfile.BadZipFile, NotImplementedError, EOFError, zlib.error):
                raise ValueError("The backup file is damaged: it could not be unpacked.") from None
            found = _check(staging)
            if before_apply is not None:
                before_apply()
            saved = _save_current(data, now)
            _apply(staging, data, found, pictures=bool(manifest.get("includes_pictures")))
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    journal = found.get("journal") or {}
    return {"restored": [k for k in ("library", "journal") if k in found] + (["verdicts"] if "photos" in found else []),
            "jobs": len(journal.get("jobs") or []), "looks": len(journal.get("looks") or []),
            "pre_restore": str(saved) if saved else None}


def _save_current(data: Path, now) -> Path | None:
    """A copy of what is there now, in backups/, before anything is replaced."""
    if not any((data / n).exists() for n in ("library.json", "journal", "verdicts")):
        return None
    folder = data / "backups"
    folder.mkdir(exist_ok=True)
    tmp = create(data, pictures=False, now=now)
    target = folder / ("pre-restore-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime(now())) + ".zip")
    shutil.move(str(tmp), target)
    for old in sorted(folder.glob("pre-restore-*.zip"))[:-KEEP_PRE_RESTORE]:
        old.unlink(missing_ok=True)
    return target


def _move(src: Path, dst: Path) -> None:
    src.replace(dst)


def _apply(staging: Path, data: Path, found: dict, pictures: bool) -> None:
    """Replace the files. If anything fails part-way the files already replaced are put back, so a
    restore either happens completely or not at all."""
    (data / "journal" / "media").mkdir(parents=True, exist_ok=True)
    (data / "verdicts" / "photos").mkdir(parents=True, exist_ok=True)
    rollback = staging / ".rollback"
    rollback.mkdir()
    done: list = []
    try:
        for rel in ("library.json", "journal/journal.json", "verdicts/verdicts.db"):
            if (staging / rel).is_file():
                if (data / rel).is_file():
                    shutil.copy2(data / rel, rollback / rel.replace("/", "__"))
                done.append(rel)
                (data / rel).parent.mkdir(parents=True, exist_ok=True)
                _move(staging / rel, data / rel)
        for folder in ("journal/media", "verdicts/photos"):
            if (staging / folder).is_dir():
                for f in (staging / folder).iterdir():
                    _move(f, data / folder / f.name)
    except Exception as e:
        for rel in done:
            saved = rollback / rel.replace("/", "__")
            if saved.is_file():
                shutil.copy2(saved, data / rel)
            else:
                (data / rel).unlink(missing_ok=True)
        raise ValueError(f"The restore failed and was undone, nothing changed: {e}") from e
    if not pictures:
        return          # a data-only backup brings no pictures: the ones on disk are kept, never deleted
    # a backup with pictures: those nothing in the restored records points at would only take up room.
    # (Timelapse videos are never referenced by the records, and can be rebuilt: left alone.)
    if "journal" in found:
        used = set()
        for job in found["journal"].get("jobs") or []:
            used.update(filter(None, [job.get("photo"), job.get("plate"), job.get("bed")]))
            used.update(s.get("file") for s in job.get("snaps") or [])
        for look in found["journal"].get("looks") or []:
            used.update(p.get("file") for p in look.get("photos") or [])
        for f in (data / "journal" / "media").iterdir():
            if f.is_file() and f.name not in used and not f.name.startswith("timelapse-"):
                f.unlink(missing_ok=True)
    if "photos" in found:
        for f in (data / "verdicts" / "photos").iterdir():
            if f.is_file() and f.name not in found["photos"]:
                f.unlink(missing_ok=True)
