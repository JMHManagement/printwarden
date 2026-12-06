"""Every watcher look, kept for good: its pictures, what the detector and the judge said, and the
owner's label ("right", "wrong" or "unsure"). Labelled looks are the dataset that tunes the
thresholds and lets tools/eval_watcher.py replay real cases.

SQLite (standard library) in `folder/verdicts.db`; pictures as files in `folder/photos/`. The
pictures of the oldest unlabelled looks are deleted beyond `keep_photos` looks; rows and labelled
looks' pictures are kept. Pictures show the room, so they leave this machine only by `export`.
"""
import json
import shutil
import sqlite3
import threading
from pathlib import Path

LABELS = ("right", "wrong", "unsure")

SCHEMA = """
CREATE TABLE IF NOT EXISTS looks (
    id INTEGER PRIMARY KEY, time INTEGER, trigger TEXT, job TEXT, layer INTEGER, total_layers INTEGER,
    status TEXT, detector_score REAL, verdict TEXT, confidence REAL, failure_mode TEXT, reason TEXT,
    seen_in TEXT, visibility TEXT, observations TEXT, check_next TEXT, error TEXT, model TEXT,
    prompt_version TEXT);
CREATE TABLE IF NOT EXISTS photos (look_id INTEGER, label TEXT, file TEXT);
CREATE TABLE IF NOT EXISTS labels (look_id INTEGER PRIMARY KEY, label TEXT, note TEXT, time INTEGER);
CREATE INDEX IF NOT EXISTS photos_look ON photos(look_id);
"""


class VerdictDB:
    def __init__(self, folder: Path, keep_photos: int = 500, now=None):
        import time
        self.folder, self.keep_photos, self.now = Path(folder), keep_photos, now or time.time
        self.photos = self.folder / "photos"
        self.photos.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.folder / "verdicts.db", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    def record(self, time, trigger, frames: dict, status: dict, detector_score, verdict, error=None,
               model: str = "", prompt_version: str = "") -> int:
        """Store one look; returns its id. `verdict` is a watcher.Verdict or None (no opinion)."""
        v = verdict
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO looks (time, trigger, job, layer, total_layers, status, detector_score, verdict,"
                " confidence, failure_mode, reason, seen_in, visibility, observations, check_next, error, model,"
                " prompt_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (int(time), trigger, status.get("file"), status.get("layer"), status.get("total_layers"),
                 json.dumps(status, default=str), detector_score,
                 v and v.verdict, v and v.confidence, v and v.failure_mode, v and v.reason,
                 None if v is None or v.seen_in is None else json.dumps(v.seen_in),
                 v and v.visibility, v and v.observations, v and v.check_next, error, model, prompt_version))
            look_id = cur.lastrowid
            for i, (label, data) in enumerate(frames.items()):
                if not data:
                    continue
                name = f"{look_id}-{i}.jpg"
                (self.photos / name).write_bytes(data)
                self._db.execute("INSERT INTO photos VALUES (?,?,?)", (look_id, label, name))
            self._prune()
        return look_id

    def _prune(self) -> None:
        old = self._db.execute(
            "SELECT p.rowid, p.file FROM photos p WHERE p.look_id NOT IN (SELECT look_id FROM labels)"
            " AND p.look_id NOT IN (SELECT id FROM looks WHERE id NOT IN (SELECT look_id FROM labels)"
            " ORDER BY id DESC LIMIT ?)", (self.keep_photos,)).fetchall()
        for row in old:
            (self.photos / row["file"]).unlink(missing_ok=True)
            self._db.execute("DELETE FROM photos WHERE rowid = ?", (row["rowid"],))

    def label(self, look_id: int, label: str | None, note: str = "") -> None:
        """Mark a look "right", "wrong" or "unsure"; None clears the label."""
        if label is not None and label not in LABELS:
            raise ValueError(f"A label is one of {', '.join(LABELS)}.")
        with self._lock, self._db:
            if self._db.execute("SELECT 1 FROM looks WHERE id = ?", (look_id,)).fetchone() is None:
                raise KeyError(look_id)
            if label is None:
                self._db.execute("DELETE FROM labels WHERE look_id = ?", (look_id,))
            else:
                self._db.execute("INSERT OR REPLACE INTO labels VALUES (?,?,?,?)",
                                 (look_id, label, str(note or "")[:500], int(self.now())))

    def _rows(self, where: str = "", args=(), limit: int | None = None) -> list:
        sql = ("SELECT l.*, b.label, b.note FROM looks l LEFT JOIN labels b ON b.look_id = l.id "
               + where + " ORDER BY l.id DESC" + (" LIMIT ?" if limit is not None else ""))
        with self._lock:
            rows = [dict(r) for r in self._db.execute(sql, (*args, *([limit] if limit is not None else [])))]
            for r in rows:
                r["photos"] = [dict(p) for p in self._db.execute(
                    "SELECT label, file FROM photos WHERE look_id = ? ORDER BY rowid", (r["id"],))]
        for r in rows:
            r["status"] = json.loads(r["status"] or "{}")
            r["seen_in"] = None if r["seen_in"] is None else json.loads(r["seen_in"])
        return rows

    def scorecard(self) -> dict:
        """How often the watcher was right, from the owner's labels. Accuracy is right over
        right-plus-wrong ("unsure" is left out); None until something is rated. A false alarm is a
        failed or watch look rated wrong, a miss an ok look rated wrong."""
        with self._lock:
            looks = self._db.execute("SELECT COUNT(*) FROM looks").fetchone()[0]
            rows = self._db.execute(
                "SELECT l.verdict, l.trigger, l.model, l.prompt_version, b.label FROM looks l "
                "JOIN labels b ON b.look_id = l.id").fetchall()
        card = {"looks": looks, "rated": 0, "right": 0, "wrong": 0, "unsure": 0, "accuracy": None,
                "false_alarms": 0, "misses": 0, "by_verdict": {}, "by_trigger": {}, "by_model": []}
        models: dict = {}

        def tally(bucket: dict, key, label: str) -> None:
            t = bucket.setdefault(key, {"rated": 0, "right": 0, "wrong": 0})
            t["rated"] += 1
            t[label] += 1

        for r in rows:
            label = r["label"]
            if label == "unsure":
                card["unsure"] += 1
                continue
            if label not in ("right", "wrong"):
                continue                                    # a label this version doesn't know (a newer backup)
            if r["verdict"] is None:
                continue                                    # no verdict was given: nothing to be right or wrong about
            card["rated"] += 1
            card[label] += 1
            tally(card["by_verdict"], r["verdict"], label)
            tally(card["by_trigger"], r["trigger"] or "unknown", label)
            tally(models, (r["model"] or "", r["prompt_version"] or ""), label)
            if label == "wrong":
                card["false_alarms" if r["verdict"] in ("failed", "watch") else "misses"] += 1
        if card["rated"]:
            card["accuracy"] = card["right"] / card["rated"]
        card["by_model"] = [{"model": m, "prompt_version": v, **t} for (m, v), t in sorted(models.items())]
        return card

    def get(self, look_id: int) -> dict | None:
        found = self._rows("WHERE l.id = ?", (look_id,))
        return found[0] if found else None

    def recent(self, limit: int = 50) -> list:
        return self._rows(limit=limit)

    def labels(self, ids) -> dict:
        """{look id: label} for the given ids that have one."""
        ids = [int(i) for i in ids]
        if not ids:
            return {}
        with self._lock:
            return {r["look_id"]: r["label"] for r in self._db.execute(
                f"SELECT look_id, label FROM labels WHERE look_id IN ({','.join('?' * len(ids))})", ids)}

    def photo_file(self, name: str) -> Path | None:
        file = self.photos / name
        if name != Path(name).name or name.startswith(".") or not file.is_file():
            return None
        return file

    def export(self, dest: Path, labelled_only: bool = False) -> int:
        """Copy looks and their pictures to `dest` with a manifest.json; returns how many looks."""
        rows = self._rows("WHERE b.label IS NOT NULL" if labelled_only else "")
        (Path(dest) / "photos").mkdir(parents=True, exist_ok=True)
        for r in rows:
            for p in r["photos"]:
                shutil.copy2(self.photos / p["file"], Path(dest) / "photos" / p["file"])
        (Path(dest) / "manifest.json").write_text(json.dumps({"looks": rows}, indent=1), encoding="utf-8")
        return len(rows)
