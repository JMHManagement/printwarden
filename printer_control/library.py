"""The owner's own records for the dashboard: settings, filament spools, maintenance reminders and
the print queue, plus statistics worked out from the journal's jobs. Kept in data/library.json.

Spools are deducted when a job ends, by the slicer's grams for the job (times the progress reached
for a job that didn't finish), from the spool marked loaded. A spool can also sit in an AMS slot
("A1" to "D4"; "Ext" is the external holder, which is what "loaded" has always meant): a job started
with slots is charged, filament by filament, to the spool in each slot. Maintenance is counted in print
hours: the journal's recorded jobs plus `hours_offset`, the hours the printer had before the journal.
"""
import json
import re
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


SLOT_HELP = ("A slot is a letter from A to D (the AMS unit) then a number from 1 to 4, such as A1 or C3, "
             "or Ext for the external spool.")
_SLOT = re.compile(r"[A-D][1-4]")
PLAN_KEEP_S = 30 * 86400      # a remembered start nobody ended is forgotten after a month


def slot_label(value) -> str:
    """A slot label as the printer's screen shows it ("A1".."D4" or "Ext"), tidied from what was typed
    ("a2", " ext "); anything else is refused in plain words."""
    text = str(value).strip() if isinstance(value, str) else ""
    if text.lower() == "ext":
        return "Ext"
    if _SLOT.fullmatch(text.upper()):
        return text.upper()
    raise PrinterError(f"{value!r} isn't a slot. {SLOT_HELP}")


def _slot_order(slot: str) -> tuple:
    return (1, "") if slot == "Ext" else (0, slot)


def _job_key(name) -> str:
    """The printer names a job after its file without .gcode.3mf; a start names the file."""
    text = str(name or "")
    for ending in (".gcode.3mf", ".3mf", ".gcode"):
        if text.lower().endswith(ending):
            return text[:-len(ending)]
    return text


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
        self.plans: dict = {}         # job name -> {"slots": [...], "at": t}: which slot fed each filament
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
        self.plans = data.get("plans") or {}
        self._migrate_slots()

    def _migrate_slots(self) -> None:
        """Records saved before slots existed only say "loaded": that spool is on the external holder.
        Afterwards `loaded` always agrees with the slot, and a slot holds at most one spool."""
        taken = set()
        for s in self.spools:
            slot = s["slot"] if "slot" in s else ("Ext" if s.get("loaded") else None)
            if slot in taken:
                slot = None
            if slot is not None:
                taken.add(slot)
            s["slot"], s["loaded"] = slot, slot == "Ext"

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"settings": self.settings, "spools": self.spools, "tasks": self.tasks,
                                   "queue": self.queue, "used": self.used, "plans": self.plans}),
                       encoding="utf-8")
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
        """The spool on the external holder (what "loaded" has always meant)."""
        return next((s for s in self.spools if s.get("loaded")), None)

    def on_printer(self) -> dict:
        """{slot: spool} for every spool on the printer: AMS slots in A1..D4 order, then "Ext"."""
        return {s["slot"]: s for s in sorted((s for s in self.spools if s.get("slot")),
                                             key=lambda s: _slot_order(s["slot"]))}

    def put_in_slot(self, spool_id: str, slot) -> str:
        """Record that this spool is now in `slot` ("A1".."D4" or "Ext"), or off the printer (None). A
        slot holds one spool, so whoever was there is taken off, and the spool's old slot is left empty.
        This only keeps the owner's records: the printer itself is set by filament.set_spool_on_printer."""
        with self._lock:
            found = self.get(spool_id)
            if found is None:
                raise PrinterError("No such spool.")
            self._place(found, None if slot is None else slot_label(slot))
            self._save()
        return f"{found['name'] or found['material']} is " + (f"in {found['slot']}." if found["slot"]
                                                              else "off the printer.")

    def _place(self, spool: dict, slot: str | None) -> None:
        for s in self.spools:
            if s is not spool and slot is not None and s.get("slot") == slot:
                s["slot"], s["loaded"] = None, False
        spool["slot"], spool["loaded"] = slot, slot == "Ext"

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
                         "loaded": False, "slot": None, "added": int(self.now())}
                _label_facts(body, spool)
                where = slot_label(body["slot"]) if body.get("slot") else None
                self.spools.append(spool)
                self.last_added = spool["id"]
                if where:
                    self._place(spool, where)
                elif "slot" not in body and (body.get("loaded") or len(self.spools) == 1):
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
            if action == "slot":
                message = self.put_in_slot(found["id"], body.get("slot"))
                return message
            if action == "delete":
                self.spools.remove(found)
                self._save()
                return "Spool removed."
        raise PrinterError("Unknown spool action.")

    def _load_spool(self, spool: dict) -> None:
        self._place(spool, "Ext")

    def spool_warning(self, grams, slots: list | None = None) -> str | None:
        """Why the spool(s) for a job may not be enough, or None.

        Without `slots` this is the loaded (external) spool against `grams`, as it always was. With
        `slots` (one label per filament, in the slice's filament order) each slot's spool is checked
        against that filament's grams, so `grams` is then a list of grams or of slice_facts'
        `filaments`. One total with one slot is fine too; one total shared by several slots can't be
        split, so it warns about nothing. A slot with no spool recorded gives no warning."""
        if slots and len(slots) == 1 and str(slots[0]).strip().lower() == "ext":
            if isinstance(grams, (list, tuple)):          # the one-filament list: its grams
                grams = grams[0].get("grams") if grams and isinstance(grams[0], dict) else (grams[0] if grams else None)
            slots = None                                  # the external spool: the message it always had
        if not slots:
            s = self.loaded()
            if s is None or grams is None:
                return None
            if s["remaining_g"] < grams:
                return (f"This job needs about {grams:.0f} g and the loaded spool has about "
                        f"{s['remaining_g']:.0f} g left.")
            return None
        if isinstance(grams, (int, float)) and len(slots) == 1:
            grams = [grams]
        if not isinstance(grams, (list, tuple)) or len(grams) != len(slots):
            return None
        held, short = self.on_printer(), []
        for slot, need in zip(slots, grams):
            need = need.get("grams") if isinstance(need, dict) else need
            try:
                spool = held.get(slot_label(slot))
            except PrinterError:
                continue
            if spool is not None and need and spool["remaining_g"] < need:
                short.append(f"the spool in {slot_label(slot)} has about {spool['remaining_g']:.0f} g left "
                             f"and this filament needs about {need:.0f} g")
        return ("This job needs more than is left: " + "; ".join(short) + ".") if short else None

    def _plan_for(self, job: dict) -> dict | None:
        """The slots remembered for the job's file, unless it was remembered after the job began (a later
        start of the same file must not be charged by an earlier plan)."""
        plan = self.plans.get(_job_key(job.get("name")))
        if plan and job.get("started") and job["started"] < plan.get("at", 0) - 600:
            return None
        return plan

    def _slot_parts(self, job: dict, plan: dict, fraction: float) -> list | None:
        """[(slot, spool, grams, type)] for a job started with slots: one per filament, or the whole job
        for one slot. None when the plan doesn't fit what the job used (then nothing is guessed)."""
        slots, filaments = plan["slots"], job.get("filaments") or []
        if filaments:
            if len(filaments) != len(slots):
                return None
            wanted = [(slot, f.get("grams") or 0, f.get("type")) for slot, f in zip(slots, filaments)]
        elif len(slots) == 1:
            wanted = [(slots[0], job["grams"], job.get("material"))]
        else:
            return None
        held = self.on_printer()
        return [(slot, held[slot], grams * fraction, kind) for slot, grams, kind in wanted
                if slot in held and grams * fraction > 0]

    def job_ended(self, job: dict) -> None:
        """Deduct a finished or stopped job's filament, once: from the spool in each slot the job was
        started with (filament by filament), else from the loaded spool by the job's total. A job's plan
        is used up when the job ends, even one that deducted nothing (stopped at 0%, or no grams known):
        left behind, it would charge a later start of the same file from the printer's screen."""
        grams = job.get("grams")
        with self._lock:
            if job["id"] in self.used:
                return
            plan = self._plan_for(job)
            if plan:
                self.plans.pop(_job_key(job.get("name")), None)
                fraction = 1.0 if job.get("result") == "finished" else (job.get("progress") or 0) / 100
                parts = self._slot_parts(job, plan, fraction) if grams else None
                if parts:
                    for slot, s, g, kind in parts:
                        s["remaining_g"] = round(max(0.0, s["remaining_g"] - g), 1)
                    record = {"spool": parts[0][1]["id"], "grams": round(sum(p[2] for p in parts), 1)}
                    if len(parts) > 1:
                        record["parts"] = [{"slot": slot, "spool": s["id"], "grams": round(g, 1), "material": kind}
                                           for slot, s, g, kind in parts]
                    self.used[job["id"]] = record
                self._save()
                return
            if not grams:
                return
            fraction = 1.0 if job.get("result") == "finished" else (job.get("progress") or 0) / 100
            used = grams * fraction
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

    def started(self, name: str, slots: list | None = None) -> None:
        """A start went through from the dashboard: the first queued entry for that file leaves the
        queue, and the slot plan is recorded (see plan_slots)."""
        with self._lock:
            item = next((q for q in self.queue if q["name"] == name), None)
            if item:
                self.queue.remove(item)
            changed = self._plan(name, slots)
            if item or changed:
                self._save()

    def plan_slots(self, name: str, slots: list | None) -> None:
        """Remember which slot feeds each filament of the job that file is starting (one label per filament
        the plate uses, in filament order), so job_ended can charge each slot's spool. None or ["Ext"]
        (the external spool: no plan, today's deduction from the loaded spool) forgets any older plan for
        that file. The queue is not touched: a start from chat never changed it."""
        with self._lock:
            if self._plan(name, slots):
                self._save()

    def _plan(self, name: str, slots) -> bool:
        """Record or clear the plan for `name`; True when something changed (the caller saves)."""
        now, key, changed = int(self.now()), _job_key(name), False
        for old in [k for k, p in self.plans.items() if now - p.get("at", 0) > PLAN_KEEP_S]:
            del self.plans[old]
            changed = True
        try:
            labels = [slot_label(x) for x in slots] if slots else []
        except PrinterError:
            labels = []         # the start already went through: a bad label costs the plan, not the start
        if labels and labels != ["Ext"]:
            self.plans[key], changed = {"slots": labels, "at": now}, True
        elif self.plans.pop(key, None) is not None:
            changed = True
        return changed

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
            record = self.used.get(j["id"]) or {}
            g = record.get("grams")
            if g is None and j.get("grams"):
                g = j["grams"] if j.get("result") == "finished" else j["grams"] * (j.get("progress") or 0) / 100
            if g and record.get("parts"):        # a job fed from several spools: each at its own price
                for part in record["parts"]:
                    kind = part.get("material") or j.get("material") or "Other"
                    grams[kind] = round(grams.get(kind, 0) + part["grams"], 1)
                cost += self._parts_cost([(p["grams"], self.get(p["spool"])) for p in record["parts"]])
            elif g:
                kind = j.get("material") or "Other"
                grams[kind] = round(grams.get(kind, 0) + g, 1)
                cost += g / 1000 * self._price_per_kg(j)
        return {"jobs": len(ended), "finished": finished, "failed": failed,
                "success_rate": round(finished / (finished + failed), 3) if finished + failed else None,
                "hours": round(self.print_hours(jobs, self.now()), 1), "grams": grams, "cost": round(cost, 2)}

    def _price(self, spool: dict | None) -> float:
        if spool and spool.get("price_per_kg"):
            return float(spool["price_per_kg"])
        return float(self.settings.get("cost_per_kg") or 0)

    def _parts_cost(self, parts: list) -> float:
        return sum(g / 1000 * self._price(s) for g, s in parts)

    def _running_spool(self, job: dict) -> dict | None:
        """The spool a running job is drawing on: its one planned slot's, else the loaded one."""
        plan = self._plan_for(job)
        if plan and len(plan["slots"]) == 1:
            return self.on_printer().get(plan["slots"][0])
        return self.loaded()

    def _price_per_kg(self, job: dict) -> float:
        spool_id = (self.used.get(job["id"]) or {}).get("spool")
        s = next((s for s in self.spools if s["id"] == spool_id), None)
        if s is None:
            s = self._running_spool(job) if job.get("ended") is None else None     # the running job's spool
        return self._price(s)

    def _cost_parts(self, job: dict) -> list | None:
        """[(grams, spool)] when the job is fed from several spools: what was deducted for a job that
        ended, the slice's per-filament grams for one still running. None for a one-spool job."""
        record = self.used.get(job["id"]) or {}
        if record.get("parts"):
            return [(p["grams"], self.get(p["spool"])) for p in record["parts"]]
        plan = self._plan_for(job) if job.get("ended") is None else None
        filaments = job.get("filaments") or []
        if plan and len(plan["slots"]) > 1 and len(filaments) == len(plan["slots"]):
            held = self.on_printer()
            return [(f.get("grams") or 0, held.get(slot)) for slot, f in zip(plan["slots"], filaments)]
        return None

    def job_cost(self, job: dict) -> float | None:
        parts = self._cost_parts(job)
        if parts:
            total = self._parts_cost(parts)
            return round(total, 2) if total else None
        g, per_kg = job.get("grams"), self._price_per_kg(job)
        return round(g / 1000 * per_kg, 2) if g and per_kg else None

    def view(self, jobs: list) -> dict:
        with self._lock:
            hours = self.print_hours(jobs, self.now()) + float(self.settings.get("hours_offset") or 0)
            tasks = [{**t, "since_h": round(hours - t["done_at_h"], 1),
                      "due": hours - t["done_at_h"] >= t["every_h"]} for t in self.tasks]
            return {"settings": dict(self.settings), "spools": json.loads(json.dumps(self.spools)),
                    "tasks": tasks, "hours": round(hours, 1), "queue": list(self.queue),
                    "on_printer": {slot: s["id"] for slot, s in self.on_printer().items()},
                    "stats": self.stats(jobs),
                    "costs": {j["id"]: self.job_cost(j) for j in jobs if j.get("grams")}}
