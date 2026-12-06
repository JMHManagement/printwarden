"""The owner's own records for the dashboard: settings, filament spools, maintenance reminders and
the print queue, plus statistics worked out from the journal's jobs. Kept in data/library.json.

Spools are deducted when a job ends, by the slicer's grams for the job (times the progress reached
for a job that didn't finish), from the spool marked loaded. Maintenance is counted in print hours:
the journal's recorded jobs plus `hours_offset`, the hours the printer had before the journal.
"""
import json
import secrets
import threading
import time
from pathlib import Path

from .bambu import PrinterError

MATERIALS = ("PLA", "PETG", "TPU", "ABS", "ASA", "PLA-CF", "PETG-CF", "Other")
DEFAULT_TASKS = [
    ("Clean the build plate (dish soap and water)", 20),
    ("Check and clean the nozzle", 50),
    ("Wipe and lubricate the linear rails and rods", 200),
    ("Check belt tension", 200),
    ("Clean the extruder gears and filament path", 300),
]
SETTINGS = {"cost_per_kg": (float, 0, 1000), "hours_offset": (float, 0, 100000),
            "currency": (str, 0, 4), "spool_warning_g": (float, 0, 2000)}


def _clean(text, limit: int = 60) -> str:
    return " ".join(str(text or "").split())[:limit]


# what a spool's label can say besides its type and colour: the ranges are optional, and absent on spools
# added before this existed. A blank or 0 means "not printed".
LABEL_NUMBERS = {"nozzle_min": (150, 350, "Nozzle minimum"), "nozzle_max": (150, 350, "Nozzle maximum"),
                 "bed_min": (0, 120, "Bed minimum"), "bed_max": (0, 120, "Bed maximum"),
                 "diameter_mm": (1, 3.5, "Diameter")}


def _number(value, low: float, high: float, what: str) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise PrinterError(f"{what} must be a number.") from None
    if not low <= value <= high:
        raise PrinterError(f"{what} must be from {low:g} to {high:g}.")
    return value


def _label_facts(body: dict, spool: dict) -> None:
    """Store (or, when blank, remove) the label fields present in `body` on `spool`, then check that
    each range still has its low end at or below its high end."""
    for key, (low, high, what) in LABEL_NUMBERS.items():
        if key not in body:
            continue
        if body[key] in (None, "", 0):
            spool.pop(key, None)
        else:
            value = _number(body[key], low, high, what)
            spool[key] = value if key == "diameter_mm" else int(round(value))
    if "color_name" in body:
        spool["color_name"] = _clean(body["color_name"], 40)
    for lo, hi, what in (("nozzle_min", "nozzle_max", "nozzle"), ("bed_min", "bed_max", "bed")):
        if lo in spool and hi in spool and spool[lo] > spool[hi]:
            raise PrinterError(f"The {what} minimum can't be above the maximum.")


class Library:
    def __init__(self, path: Path, now=time.time):
        self.path, self.now = Path(path), now
        self._lock = threading.RLock()
        # cost_per_kg is only the fallback for a spool without a price; 0 means no cost is shown
        self.settings = {"cost_per_kg": 0.0, "hours_offset": 0.0, "currency": "$", "spool_warning_g": 50.0}
        self.spools: list = []
        self.tasks = [{"id": f"t{i}", "name": n, "every_h": h, "done_at_h": 0.0, "done_on": None}
                      for i, (n, h) in enumerate(DEFAULT_TASKS)]
        self.queue: list = []
        self.used: dict = {}          # job id -> {"spool": id, "grams": g}: each job deducted once
        self.last_added = ""          # id of the spool the latest "add" made
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.settings.update(data.get("settings") or {})
        self.spools = data.get("spools") or []
        self.tasks = data.get("tasks") or self.tasks
        self.queue = data.get("queue") or []
        self.used = data.get("used") or {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"settings": self.settings, "spools": self.spools, "tasks": self.tasks,
                                   "queue": self.queue, "used": self.used}), encoding="utf-8")
        tmp.replace(self.path)

    # ---------- settings ----------
    def set_settings(self, body: dict) -> str:
        with self._lock:
            for key, value in body.items():
                if key not in SETTINGS:
                    continue
                kind, low, high = SETTINGS[key]
                self.settings[key] = _clean(value, int(high)) if kind is str else _number(value, low, high, key)
            self._save()
        return "Settings saved."

    # ---------- spools ----------
    def loaded(self) -> dict | None:
        return next((s for s in self.spools if s.get("loaded")), None)

    def get(self, spool_id: str) -> dict | None:
        return next((s for s in self.spools if s["id"] == spool_id), None)

    def spool(self, body: dict) -> str:
        action = body.get("action")
        with self._lock:
            found = next((s for s in self.spools if s["id"] == body.get("id")), None)
            if action == "add":
                total = _number(body.get("total_g", 1000), 1, 10000, "Spool weight")
                spool = {"id": "s" + secrets.token_hex(4), "material": _clean(body.get("material"), 12) or "PLA",
                         "color": _clean(body.get("color"), 9) or "#888888", "brand": _clean(body.get("brand"), 40),
                         "name": _clean(body.get("name"), 60), "total_g": total,
                         "remaining_g": _number(body.get("remaining_g", total), 0, total, "Remaining"),
                         "price_per_kg": _number(body.get("price_per_kg", 0) or 0, 0, 1000, "Price per kg"),
                         "loaded": False, "added": int(self.now())}
                _label_facts(body, spool)
                self.spools.append(spool)
                self.last_added = spool["id"]
                if body.get("loaded") or len(self.spools) == 1:
                    self._load_spool(spool)
                self._save()
                return "Spool added."
            if found is None:
                raise PrinterError("No such spool.")
            if action == "update":
                _label_facts(body, dict(found))     # a refused value must leave the spool as it was
                for key, limit in (("material", 12), ("color", 9), ("brand", 40), ("name", 60)):
                    if key in body:
                        found[key] = _clean(body[key], limit)
                if "total_g" in body:
                    found["total_g"] = _number(body["total_g"], 1, 10000, "Spool weight")
                if "remaining_g" in body:
                    found["remaining_g"] = _number(body["remaining_g"], 0, found["total_g"], "Remaining")
                if "price_per_kg" in body:
                    found["price_per_kg"] = _number(body["price_per_kg"] or 0, 0, 1000, "Price per kg")
                _label_facts(body, found)
                self._save()
                return "Spool saved."
            if action == "load":
                self._load_spool(found)
                self._save()
                return f"{found['name'] or found['material']} marked as loaded."
            if action == "delete":
                self.spools.remove(found)
                self._save()
                return "Spool removed."
        raise PrinterError("Unknown spool action.")

    def _load_spool(self, spool: dict) -> None:
        for s in self.spools:
            s["loaded"] = s is spool

    def spool_warning(self, grams) -> str | None:
        """Why the loaded spool may not be enough for a job of `grams`, or None."""
        s = self.loaded()
        if s is None or grams is None:
            return None
        if s["remaining_g"] < grams:
            return (f"This job needs about {grams:.0f} g and the loaded spool has about "
                    f"{s['remaining_g']:.0f} g left.")
        return None

    def job_ended(self, job: dict) -> None:
        """Deduct a finished or stopped job's filament from the loaded spool, once."""
        grams = job.get("grams")
        with self._lock:
            if not grams or job["id"] in self.used:
                return
            used = grams if job.get("result") == "finished" else grams * (job.get("progress") or 0) / 100
            s = self.loaded()
            if s is None or used <= 0:
                return
            s["remaining_g"] = round(max(0.0, s["remaining_g"] - used), 1)
            self.used[job["id"]] = {"spool": s["id"], "grams": round(used, 1)}
            self._save()

    # ---------- maintenance ----------
    def task(self, body: dict, hours: float) -> str:
        action = body.get("action")
        with self._lock:
            found = next((t for t in self.tasks if t["id"] == body.get("id")), None)
            if action == "add":
                self.tasks.append({"id": "t" + secrets.token_hex(4), "name": _clean(body.get("name"), 80) or "Task",
                                   "every_h": _number(body.get("every_h", 100), 1, 10000, "Interval"),
                                   "done_at_h": round(hours, 1), "done_on": int(self.now())})
                self._save()
                return "Reminder added."
            if found is None:
                raise PrinterError("No such reminder.")
            if action == "done":
                found["done_at_h"], found["done_on"] = round(hours, 1), int(self.now())
                self._save()
                return f"{found['name']}: done."
            if action == "update":
                if "name" in body:
                    found["name"] = _clean(body["name"], 80) or found["name"]
                if "every_h" in body:
                    found["every_h"] = _number(body["every_h"], 1, 10000, "Interval")
                self._save()
                return "Reminder saved."
            if action == "delete":
                self.tasks.remove(found)
                self._save()
                return "Reminder removed."
        raise PrinterError("Unknown reminder action.")

    # ---------- queue ----------
    def queue_change(self, body: dict, card: list | None = None) -> str:
        action, name = body.get("action"), str(body.get("name", ""))
        with self._lock:
            if action == "add":
                if card is not None and name not in card:
                    raise PrinterError(f"There is no file called {name!r} on the printer.")
                if not name.lower().endswith(".gcode.3mf"):
                    raise PrinterError("Only sliced .gcode.3mf files can be queued.")
                self.queue.append({"id": "q" + secrets.token_hex(4), "name": name, "added": int(self.now())})
                self._save()
                return f"{name} queued."
            item = next((q for q in self.queue if q["id"] == body.get("id")), None)
            if item is None:
                raise PrinterError("Not in the queue.")
            if action == "remove":
                self.queue.remove(item)
            elif action == "move":
                to = int(_number(body.get("to", 0), 0, max(0, len(self.queue) - 1), "Position"))
                self.queue.remove(item)
                self.queue.insert(to, item)
            else:
                raise PrinterError("Unknown queue action.")
            self._save()
            return "Queue saved."

    def started(self, name: str) -> None:
        """A start went through: the first queued entry for that file leaves the queue."""
        with self._lock:
            item = next((q for q in self.queue if q["name"] == name), None)
            if item:
                self.queue.remove(item)
                self._save()

    # ---------- reading ----------
    @staticmethod
    def print_hours(jobs: list, now: float) -> float:
        seconds = 0.0
        for j in jobs:
            if j.get("started"):
                seconds += max(0, (j.get("ended") or now) - j["started"])
        return seconds / 3600

    def stats(self, jobs: list) -> dict:
        ended = [j for j in jobs if j.get("ended")]
        finished = sum(1 for j in ended if j.get("result") == "finished")
        failed = sum(1 for j in ended if j.get("result") == "failed")
        grams: dict = {}
        cost = 0.0
        for j in jobs:
            g = (self.used.get(j["id"]) or {}).get("grams")
            if g is None and j.get("grams"):
                g = j["grams"] if j.get("result") == "finished" else j["grams"] * (j.get("progress") or 0) / 100
            if g:
                kind = j.get("material") or "Other"
                grams[kind] = round(grams.get(kind, 0) + g, 1)
                cost += g / 1000 * self._price_per_kg(j)
        return {"jobs": len(ended), "finished": finished, "failed": failed,
                "success_rate": round(finished / (finished + failed), 3) if finished + failed else None,
                "hours": round(self.print_hours(jobs, self.now()), 1), "grams": grams, "cost": round(cost, 2)}

    def _price_per_kg(self, job: dict) -> float:
        spool_id = (self.used.get(job["id"]) or {}).get("spool")
        s = next((s for s in self.spools if s["id"] == spool_id), None)
        if s is None:
            s = self.loaded() if job.get("ended") is None else None     # the running job: the loaded spool
        if s and s.get("price_per_kg"):
            return float(s["price_per_kg"])
        return float(self.settings.get("cost_per_kg") or 0)

    def job_cost(self, job: dict) -> float | None:
        g, per_kg = job.get("grams"), self._price_per_kg(job)
        return round(g / 1000 * per_kg, 2) if g and per_kg else None

    def view(self, jobs: list) -> dict:
        with self._lock:
            hours = self.print_hours(jobs, self.now()) + float(self.settings.get("hours_offset") or 0)
            tasks = [{**t, "since_h": round(hours - t["done_at_h"], 1),
                      "due": hours - t["done_at_h"] >= t["every_h"]} for t in self.tasks]
            return {"settings": dict(self.settings), "spools": json.loads(json.dumps(self.spools)),
                    "tasks": tasks, "hours": round(hours, 1), "queue": list(self.queue),
                    "stats": self.stats(jobs),
                    "costs": {j["id"]: self.job_cost(j) for j in jobs if j.get("grams")}}
