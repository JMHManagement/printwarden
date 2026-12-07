"""What the dashboard remembers: past jobs (history), webcam frames taken while each job prints
(the timelapse), how the print went over time (progress, layer, speed level), and the pictures each
watcher look judged. Kept under data/journal/ so it survives a service restart. Only jobs seen from
now on are recorded; nothing is backfilled.

`tick()` runs every few seconds on the printer object's merged state (no network). Pictures are
taken in the same thread, outside the lock, so a slow camera only delays the journal, never a page.
"""
import io
import json
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from .procutil import no_window
from .state import ACTIVE_STATES, error_code, spool

KEEP_JOBS = 200
DEFAULT_FRAME_BUDGET = 2_000_000_000   # bytes of timelapse frames kept; the oldest jobs' go first
MAX_FRAMES = 160            # no layer number: past this many frames, every other one is dropped
MAX_LAYER_FRAMES = 300      # with layer numbers: one frame per layer, or every nth layer above this many
MIN_FRAME_GAP = 5           # seconds: layers that change faster (vase mode) are not all photographed
FRAME_WIDTH = 960           # frames are shrunk to this width; a timelapse needs no more
KEEP_LOOKS = 24
SNAP_SECONDS = 120          # no layer number from the printer: a webcam frame every 2 min, to begin with
TRACE_SECONDS = 60          # progress, layer and speed level once a minute
VERDICTS = ("ok", "watch", "failed", "error")


def plate_png(path: Path, plate: int = 1) -> bytes | None:
    """The slicer's preview picture inside a .3mf, or None."""
    try:
        with zipfile.ZipFile(path) as z:
            return z.read(f"Metadata/plate_{plate}.png")
    except (OSError, KeyError, zipfile.BadZipFile):
        return None


def _filaments(elements: list) -> list:
    """The plate's `<filament>` entries as [{"index", "type", "color", "grams"}]. `index` is the project
    filament's 0-based number (slice_info's id minus 1, which is also the position in Bambu's ams_mapping);
    an entry with no id takes its place in the list. Missing details are None."""
    out = []
    for position, f in enumerate(elements):
        try:
            index = int(f.get("id")) - 1
        except (TypeError, ValueError):
            index = position
        try:
            grams = round(float(f.get("used_g")), 1)
        except (TypeError, ValueError):
            grams = None
        out.append({"index": index, "type": f.get("type") or None, "color": f.get("color") or None,
                    "grams": grams})
    out.sort(key=lambda f: f["index"])      # slots are chosen in filament order, whatever order the file lists them
    return out


def slice_facts(path: Path, plate: int = 1) -> dict:
    """What the slicer says about a sliced .3mf: grams of filament, estimated seconds, and the
    filament type. A slice that uses more than one filament also lists them (`filaments`), so a job can
    be charged to the spool in each slot; a one-filament slice leaves that out, as it always has. Empty
    when the file can't be read."""
    try:
        with zipfile.ZipFile(path) as z:
            root = ET.fromstring(z.read("Metadata/slice_info.config"))
    except (OSError, KeyError, zipfile.BadZipFile, ET.ParseError):
        return {}
    for p in root.findall("plate"):
        meta = {m.get("key"): m.get("value") for m in p.findall("metadata")}
        if meta.get("index", str(plate)) != str(plate):
            continue
        facts = {}
        try:
            facts["grams"] = round(float(meta["weight"]), 1)
        except (KeyError, TypeError, ValueError):
            try:
                used = [float(f.get("used_g")) for f in p.findall("filament") if f.get("used_g")]
                if used:
                    facts["grams"] = round(sum(used), 1)
            except ValueError:
                pass
        try:
            facts["seconds"] = int(float(meta["prediction"]))
        except (KeyError, TypeError, ValueError):
            pass
        kinds = [f.get("type") for f in p.findall("filament") if f.get("type")]
        if kinds:
            facts["material"] = kinds[0]
        used = p.findall("filament")
        if len(used) > 1:
            facts["filaments"] = _filaments(used)
        return facts
    return {}


class Journal:
    def __init__(self, folder: Path, get_state, feeds: dict, job_file: Path | None = None,
                 sliced: Path | None = None, entered_since=None, now=time.time,
                 snap_seconds: float = SNAP_SECONDS, ffmpeg: str = "ffmpeg",
                 frame_budget: int = DEFAULT_FRAME_BUDGET):
        """`get_state()` the printer's merged state; `feeds` camera name -> CameraFeed;
        `job_file` the running job's .3mf (data/job/current.3mf); `sliced` the folder of files
        send_to_printer uploads; `entered_since(n)` the printer's record of state entries."""
        self.folder, self.media = Path(folder), Path(folder) / "media"
        self.get_state, self.feeds, self.job_file, self.sliced = get_state, feeds, job_file, sliced
        self.entered_since, self.now, self.snap_seconds, self.ffmpeg = entered_since, now, snap_seconds, ffmpeg
        self.frame_budget = frame_budget
        self._lock = threading.RLock()
        self.jobs: list = []          # newest first
        self.current: dict | None = None
        self.looks: list = []         # newest first: {time, photos: [{label, file}]}
        self.on_end: list = []        # callbacks(job) when a job ends
        self.on_begin: list = []      # callbacks(job) when a job begins
        self._last_snap = self._last_trace = 0.0
        self._last_layer = None       # the layer of the last timelapse frame
        self._seq = 0
        self._pending_bed = None
        self.media.mkdir(parents=True, exist_ok=True)
        self._load()

    # ---------- storage ----------
    def _load(self) -> None:
        try:
            data = json.loads((self.folder / "journal.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.jobs = data.get("jobs") or []
        self.looks = data.get("looks") or []
        self.current = next((j for j in self.jobs if j.get("ended") is None), None)

    def _save(self) -> None:
        body = json.dumps({"jobs": self.jobs, "looks": self.looks})
        tmp = self.folder / "journal.json.tmp"
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(self.folder / "journal.json")

    def _write(self, stem: str, suffix: str, data: bytes) -> str:
        self._seq += 1
        name = f"{stem}-{int(self.now())}-{self._seq}{suffix}"
        (self.media / name).write_bytes(data)
        return name

    def _drop(self, name: str | None) -> None:
        if name:
            (self.media / name).unlink(missing_ok=True)

    def media_file(self, name: str) -> Path | None:
        """A stored picture by plain file name, never a path."""
        if name != Path(name).name or name.startswith(".") or "/" in name or "\\" in name:
            return None
        file = self.media / name
        return file if file.is_file() else None

    # ---------- pictures ----------
    def _camera(self) -> str | None:
        return "webcam" if "webcam" in self.feeds else next(iter(self.feeds), None)

    def _frame(self) -> bytes | None:
        name = self._camera()
        if name is None:
            return None
        try:
            return self.feeds[name].frame()
        except Exception:     # a dead camera costs a picture, nothing else
            return None

    def _sliced_file(self, job: dict) -> Path | None:
        """The job's own sliced file: the server's copy, else the running job's file once it was
        fetched for this job (written after the job began)."""
        if self.sliced is not None and (self.sliced / f"{job['name']}.gcode.3mf").is_file():
            return self.sliced / f"{job['name']}.gcode.3mf"
        if self.job_file is not None:
            try:
                if self.job_file.stat().st_mtime >= (job.get("started") or 0) - 5:
                    return self.job_file
            except OSError:
                pass
        return None

    def _facts(self, job: dict) -> bool:
        """Fill in the plate picture and the slicer's numbers once the file is at hand."""
        if job.get("plate") and job.get("grams") is not None:
            return False
        source = self._sliced_file(job)
        if source is None:
            return False
        changed = False
        if not job.get("plate"):
            png = plate_png(source)
            if png:
                job["plate"], changed = self._write("plate", ".png", png), True
        if job.get("grams") is None:
            facts = slice_facts(source)
            if facts:
                job["grams"], job["estimate_s"] = facts.get("grams"), facts.get("seconds")
                job["material"] = job.get("material") or facts.get("material")
                if facts.get("filaments"):
                    job["filaments"] = facts["filaments"]       # the library charges each slot's spool
                changed = True
        return changed

    # ---------- the loop ----------
    def tick(self) -> None:
        try:
            state = self.get_state() or {}
        except Exception:
            return
        gcode_state = state.get("gcode_state")
        name = state.get("subtask_name") or state.get("gcode_file") or ""
        now = self.now()
        # Pictures first, outside the lock: a camera can take seconds, page reads must not wait.
        ending = self.current is not None and gcode_state in ("FINISH", "FAILED")
        layer, total = state.get("layer_num"), state.get("total_layer_num")
        snapping = gcode_state == "RUNNING" and bool(name) and self._frame_due(now, layer, total)
        frame = self._frame() if ending or snapping else None
        ended = None
        with self._lock:
            cur = self.current
            if cur and name and name != cur["name"] and gcode_state in ACTIVE_STATES:
                ended = self._end(cur, None, state, None)     # the next job began before we saw this one end
                cur = None
            if cur is None and gcode_state in ACTIVE_STATES and name:
                cur = self._begin(name, state, now)
            if cur is not None and gcode_state in ("FINISH", "FAILED", "IDLE"):
                ended = self._end(cur, gcode_state if gcode_state != "IDLE" else None, state, frame)
                cur = None
            if cur is not None:
                changed = self._facts(cur)
                if state.get("total_layer_num"):
                    cur["layers"] = state.get("total_layer_num")
                if state.get("mc_percent") is not None:
                    cur["progress"] = state.get("mc_percent")
                if gcode_state == "RUNNING" and now - self._last_trace >= TRACE_SECONDS:
                    self._last_trace = now
                    cur.setdefault("trace", []).append([int(now), state.get("mc_percent"), state.get("layer_num"),
                                                        state.get("spd_lvl")])
                    changed = True
                if snapping:
                    self._last_snap, self._last_layer = now, layer if isinstance(layer, int) else None
                    if frame:
                        self._add_frame(cur, frame, layer if isinstance(layer, int) else None)
                        self._enforce_budget()
                        changed = True
                if changed:
                    self._save()
        if ended is not None:
            self._tell(self.on_end, ended)

    def _frame_due(self, now: float, layer, total) -> bool:
        """Is it time for a timelapse frame? With a layer number: when a new layer has started (every
        nth layer on a tall print), no faster than MIN_FRAME_GAP. Without one: every few minutes."""
        if not isinstance(layer, int):
            return now - self._last_snap >= self._gap()
        if self.current is None:                  # a job about to begin: its first frame is always due
            return True
        step = max(1, -(-(total or 0) // MAX_LAYER_FRAMES))
        if self._last_layer is not None and layer < self._last_layer + step:
            return False
        return now - self._last_snap >= MIN_FRAME_GAP

    def _gap(self) -> float:
        cur = self.current
        return self.snap_seconds * (cur.get("gap", 1) if cur else 1)

    @staticmethod
    def _shrink(frame: bytes) -> bytes:
        """The frame at most FRAME_WIDTH wide (a long print's frames add up); anything that isn't a
        picture Pillow can read is kept as it is."""
        try:
            from PIL import Image
            img = Image.open(io.BytesIO(frame))
            if img.width <= FRAME_WIDTH:
                return frame
            img = img.convert("RGB").resize((FRAME_WIDTH, round(img.height * FRAME_WIDTH / img.width)))
            out = io.BytesIO()
            img.save(out, "JPEG", quality=80)
            return out.getvalue()
        except Exception:
            return frame

    def _add_frame(self, job: dict, frame: bytes, layer) -> None:
        snaps = job.setdefault("snaps", [])
        frame = self._shrink(frame)
        snaps.append({"time": int(self.now()), "file": self._write("snap", ".jpg", frame), "layer": layer,
                      "bytes": len(frame)})
        if layer is None and len(snaps) > MAX_FRAMES:   # no layers: thin out evenly, then go slower
            for s in snaps[1::2]:
                self._drop(s["file"])
            job["snaps"] = snaps[::2]
            job["gap"] = job.get("gap", 1) * 2

    def _size(self, snap: dict) -> int:
        if "bytes" not in snap:
            try:
                snap["bytes"] = (self.media / snap["file"]).stat().st_size
            except OSError:
                snap["bytes"] = 0
        return snap["bytes"]

    def _drop_frames(self, job: dict) -> None:
        for s in job.get("snaps") or []:
            self._drop(s["file"])
        job["snaps"] = []
        for video in self.media.glob(f"timelapse-{job['id']}-*.mp4"):
            video.unlink(missing_ok=True)

    def _enforce_budget(self) -> None:
        """Keep the timelapse frames within `frame_budget` bytes, taking the oldest finished jobs'
        first. The running job's frames, and every job's end photo, always stay."""
        total = sum(self._size(s) for j in self.jobs for s in j.get("snaps") or [])
        for job in reversed(self.jobs):
            if total <= self.frame_budget:
                break
            if job is self.current or not job.get("snaps"):
                continue
            total -= sum(self._size(s) for s in job["snaps"])
            self._drop_frames(job)

    def delete_timelapse(self, job_id: str) -> bool:
        """Delete a finished job's frames and video (its record and end photo stay). False if there
        is no such job, or it is still printing."""
        with self._lock:
            job = next((j for j in self.jobs if j["id"] == job_id), None)
            if job is None or job is self.current:
                return False
            self._drop_frames(job)
            self._save()
            return True

    def _tell(self, callbacks: list, job: dict) -> None:
        for fn in callbacks:
            try:
                fn(json.loads(json.dumps(job)))
            except Exception as e:      # one listener failing must not stop the others
                print(f"journal listener: {e}", flush=True)

    def _begin(self, name: str, state: dict, now: float) -> dict:
        self._last_snap = self._last_trace = 0.0
        self._last_layer = None
        # A job already well under way when first seen (the service started mid-print) has an
        # unknown start: its duration would be a guess, so it is marked partial.
        partial = state.get("gcode_state") == "RUNNING" and (state.get("mc_percent") or 0) > 1
        fil = spool(state)
        job = {"id": f"{int(now)}", "name": name, "started": int(now), "ended": None, "result": None,
               "partial": partial, "filament": fil, "material": (fil or {}).get("type"),
               "layers": state.get("total_layer_num"), "progress": state.get("mc_percent"),
               "grams": None, "estimate_s": None, "plate": None, "photo": None, "bed": None,
               "error": None, "snaps": [], "trace": []}
        if self._pending_bed and now - self._pending_bed[1] <= 600:
            job["bed"] = self._pending_bed[0]
        self._pending_bed = None
        self.jobs.insert(0, job)
        while len(self.jobs) > KEEP_JOBS:
            old = self.jobs.pop()
            for key in ("plate", "photo", "bed"):
                self._drop(old.get(key))
            for s in old.get("snaps") or []:
                self._drop(s["file"])
        self.current = job
        self._facts(job)
        self._save()
        self._tell(self.on_begin, job)
        return job

    def _end(self, job: dict, gcode_state: str | None, state: dict, frame: bytes | None) -> dict:
        if gcode_state is None and self.entered_since is not None:
            # The printer's own record may say how this job ended, even if we missed it.
            try:
                ends = [e for e in self.entered_since(0)
                        if e.get("state") in ("FINISH", "FAILED") and e.get("job") == job["name"]]
            except Exception:
                ends = []
            if ends:
                gcode_state = ends[-1]["state"]
        job["ended"] = int(self.now())
        job["result"] = {"FINISH": "finished", "FAILED": "failed"}.get(gcode_state, "unknown")
        if gcode_state == "FINISH":
            job["progress"] = 100
        if gcode_state == "FAILED":
            job["error"] = error_code(state.get("print_error") or 0)
        self._facts(job)
        if frame:
            job["photo"] = self._write("end", ".jpg", frame)
        self.current = None
        self._save()
        return job

    def run_forever(self, every: float = 5.0) -> None:
        def loop():
            while True:
                try:
                    self.tick()
                except Exception as e:      # never let the journal take the service down
                    print(f"journal: {e}", flush=True)
                time.sleep(every)
        threading.Thread(target=loop, daemon=True).start()

    # ---------- recorded from elsewhere ----------
    def record_look(self, frames: dict, look_id: int | None = None, at: float | None = None) -> None:
        """The pictures of one watcher look, as the watcher got them ({label: jpeg}), taken `at`
        (default now). `look_id` is its row in the verdict database, for the right/wrong label."""
        if not frames:
            return
        with self._lock:
            photos = [{"label": label, "file": self._write("look", ".jpg", data)}
                      for label, data in frames.items() if data]
            entry = {"time": int(self.now() if at is None else at), "photos": photos}
            if look_id is not None:
                entry["id"] = look_id
            self.looks.insert(0, entry)
            while len(self.looks) > KEEP_LOOKS:
                for p in self.looks.pop()["photos"]:
                    self._drop(p["file"])
            self._save()

    def record_bed(self, data: bytes) -> str:
        """A bed photo the owner is shown before starting a print. Ones no job kept are cleared
        out after an hour."""
        with self._lock:
            kept = {j.get("bed") for j in self.jobs} | {self._pending_bed[0] if self._pending_bed else None}
            for old in self.media.glob("bed-*.jpg"):
                try:
                    if old.name not in kept and old.stat().st_mtime < self.now() - 3600:
                        old.unlink()
                except OSError:
                    pass
            return self._write("bed", ".jpg", data)

    def started_with(self, file: str) -> None:
        """The owner confirmed this bed photo empty and the start went through: the next job
        that begins (within 10 min) keeps it."""
        with self._lock:
            self._pending_bed = (file, self.now())

    # ---------- what the page reads ----------
    @staticmethod
    def _brief(job: dict) -> dict:
        out = {k: v for k, v in job.items() if k not in ("snaps", "trace")}
        out["frames"] = len(job.get("snaps") or [])
        return out

    def history(self) -> dict:
        """Every job in brief (no frames or trace), newest first, and the running one in full."""
        with self._lock:
            return {"jobs": [self._brief(j) for j in self.jobs],
                    "current": json.loads(json.dumps(self.current)) if self.current else None}

    def job(self, job_id: str) -> dict | None:
        with self._lock:
            found = next((j for j in self.jobs if j["id"] == job_id), None)
            return json.loads(json.dumps(found)) if found else None

    def timeline(self, events: list) -> list:
        """Each look's pictures with the watcher's verdict on them: the first verdict (or error)
        logged after the pictures were taken and before the next look's."""
        with self._lock:
            looks = [dict(l) for l in self.looks]
        verdicts = sorted((e for e in events if e.get("kind") in VERDICTS), key=lambda e: e["time"])
        out, later = [], None
        for look in looks:                                     # newest first
            found = next((e for e in verdicts if e["time"] >= look["time"]
                          and (later is None or e["time"] < later)), None)
            out.append({**look, "verdict": found["kind"] if found else None,
                        "text": found["text"] if found else None})
            later = look["time"]
        return out

    @staticmethod
    def frame_rate(frames: int) -> int:
        """Frames per second that make a video of 10 to 20 seconds where possible: 8 to 30."""
        return max(8, min(30, round(frames / 15)))

    def timelapse(self, job_id: str, fps: int | None = None, run=subprocess.run) -> Path | None:
        """The job's frames as an H.264 video (plays on an iPhone), made once per frame count."""
        job = self.job(job_id)
        frames = [self.media / s["file"] for s in (job or {}).get("snaps") or [] if (self.media / s["file"]).is_file()]
        if len(frames) < 2:
            return None
        fps = fps or self.frame_rate(len(frames))
        out = self.media / f"timelapse-{job['id']}-{len(frames)}-{fps}.mp4"
        if out.is_file():
            return out
        for old in self.media.glob(f"timelapse-{job['id']}-*.mp4"):
            old.unlink(missing_ok=True)
        with tempfile.TemporaryDirectory(dir=self.folder) as tmp:
            listing = Path(tmp) / "frames.txt"
            listing.write_text("".join(f"file '{f.as_posix()}'\nduration {1 / fps:.4f}\n" for f in frames)
                               + f"file '{frames[-1].as_posix()}'\n", encoding="utf-8")
            part = Path(tmp) / "out.mp4"
            try:
                done = run([self.ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
                            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p", "-r", str(fps),
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-movflags", "+faststart",
                            str(part)], capture_output=True, timeout=300, **no_window())
            except (OSError, subprocess.SubprocessError):
                return None                      # no ffmpeg installed, or it took too long: no video
            if done.returncode != 0 or not part.is_file():
                return None
            with self._lock:      # the owner may have deleted the timelapse while it was being encoded
                still = next((j for j in self.jobs if j["id"] == job["id"]), None)
                if not still or not still.get("snaps"):
                    return None
                part.replace(out)
        return out
