"""Pure logic for the printer's reported state: no network, so it can be tested directly.

The A1 reports over MQTT as a full snapshot (after `pushall`) followed by small deltas that carry
only the fields that changed. `merge` folds a delta into the last known snapshot; `summarize`
turns the raw snapshot into the handful of fields a person (or Claude) actually reads.
"""
import re
import time
from pathlib import PurePosixPath

# States in which nothing is printing, so a new print may start.
READY_STATES = {"IDLE", "FINISH", "FAILED"}
ACTIVE_STATES = {"RUNNING", "PREPARE", "SLICING", "PAUSE"}
SPEED_NAMES = {1: "silent", 2: "standard", 3: "sport", 4: "ludicrous"}
SLICED = ".gcode.3mf"
# One job's progress. The A1 sends only what changed, so a new job doesn't resend what happens to
# match the last one (a reprint keeps total_layer_num): these are dropped when a job starts, and
# the next status read asks the printer for everything (bambu.Printer.handle_report).
PROGRESS = ("mc_percent", "mc_remaining_time", "layer_num", "total_layer_num", "gcode_file_prepare_percent",
            "gcode_start_time", "stg_cur", "s_obj")
# What went wrong with the last job. Kept until the next job is being prepared, so the error that
# ended a print stays readable (the A1 sends it, then FAILED, then gcode_file "", one by one).
ERRORS = ("print_error", "mc_print_error_code")


def merge(state: dict, delta: dict) -> dict:
    """Fold a report into the known state, recursing into nested dicts so a partial `ams` or
    `ipcam` update doesn't wipe the fields it didn't mention. Lists are replaced whole. A report
    that starts a new job first drops the last job's progress (the report's own values stay), and
    its error too once the new job is being prepared."""
    if starts_new_job(state, delta):
        forget_job(state, errors=_enters_prepare(state, delta))
    _fold(state, delta)
    _drop_absent_units(state, delta)
    return state


def _fold(state: dict, delta: dict, path: tuple = ()) -> dict:
    for key, value in delta.items():
        if path == ("ams",) and key == "ams" and isinstance(value, list):
            state[key] = _fold_units(state.get(key) if isinstance(state.get(key), list) else [], value)
        elif isinstance(value, dict) and isinstance(state.get(key), dict):
            _fold(state[key], value, path + (key,))
        else:
            state[key] = value
    return state


def _drop_absent_units(state: dict, delta: dict) -> None:
    """The AMS units a report says are no longer there. The one positive evidence is `ams_exist_bits` in the report's
    ams section (a bit per unit, bit n for unit n; AMS HT 128-135 at bit 4 + n - 128: Bambu Studio's DevFilaSystem.cpp,
    ha-bambulab): the printer sends it with a full AMS report and a unit whose bit is clear is gone. A report that
    merely lacks a unit proves nothing (the printer sends only what changed), so without the bits units are only merged."""
    section = delta.get("ams")
    bits = section.get("ams_exist_bits") if isinstance(section, dict) else None
    try:
        exist = int(str(bits), 16) if bits is not None else None
    except ValueError:
        exist = None
    units = state.get("ams", {}).get("ams") if isinstance(state.get("ams"), dict) else None
    if exist is None or not isinstance(units, list):
        return

    def present(unit) -> bool:
        number = _int(unit.get("id")) if isinstance(unit, dict) else None
        if number is None:
            return False
        bit = number if 0 <= number < 4 else 4 + number - 128 if 128 <= number < 136 else None
        return bit is None or bool(exist >> bit & 1)
    state["ams"]["ams"] = [u for u in units if present(u)]


def _fold_units(known: list, delta: list) -> list:
    """The AMS units in a delta, folded into the known ones by their "id" (the printer sends the unit and tray it
    is talking about, not the other three: OpenBambuAPI's mqtt.md, ha-bambulab's AMSList). A unit not seen before is
    added. Each unit's "tray" list is folded the same way by tray "id"."""
    units = [u for u in known if isinstance(u, dict)]
    for unit in delta:
        if not isinstance(unit, dict) or "id" not in unit:
            continue                  # a unit that names no id can't be matched to one: ignored, never added
        old = next((u for u in units if str(u.get("id")) == str(unit["id"])), None)
        if old is None:
            units.append(unit)
            continue
        for key, value in unit.items():
            if key == "tray" and isinstance(value, list) and isinstance(old.get("tray"), list):
                old["tray"] = _fold_trays(old["tray"], value)
            else:
                old[key] = value
    return units


def _fold_trays(known: list, delta: list) -> list:
    """A tray in a delta is folded into the known tray with the same "id". A tray carrying nothing but its "id" is an
    empty slot (OpenBambuAPI: "An empty tray contains only id"): it replaces the old tray whole, so nothing of the
    spool that was taken out is kept."""
    trays = [t for t in known if isinstance(t, dict)]
    for tray in delta:
        if not isinstance(tray, dict) or "id" not in tray:
            continue
        at = next((i for i, t in enumerate(trays) if str(t.get("id")) == str(tray["id"])), None)
        if at is None:
            trays.append(tray)
        elif set(tray) <= {"id"}:
            trays[at] = tray
        else:
            trays[at] = {**trays[at], **tray}
    return trays


def _enters_prepare(state: dict, delta: dict) -> bool:
    """Seen going into PREPARE. From an unknown state (the first report) is no change seen."""
    return delta.get("gcode_state") == "PREPARE" and state.get("gcode_state") not in (None, "PREPARE")


def starts_new_job(state: dict, delta: dict) -> bool:
    """The printer entering PREPARE, or another job name than the known one. Not gcode_file: it
    changes within a job (the A1 reports "" for it after a failed print)."""
    renamed = "subtask_name" in delta and "subtask_name" in state and delta["subtask_name"] != state["subtask_name"]
    return renamed or _enters_prepare(state, delta)


def forget_job(state: dict, errors: bool = False) -> None:
    """Drop the last job's progress; its error too with errors=True."""
    for key in PROGRESS + (ERRORS if errors else ()):
        state.pop(key, None)


def refills_job(report: dict) -> bool:
    """Whether a report carries the progress that starting a job drops, as a full report does."""
    return all(key in report for key in ("mc_percent", "mc_remaining_time", "layer_num", "total_layer_num"))


def job_name(filename: str) -> str:
    """The name a file prints under: without the .gcode.3mf, so "v1.2_bracket.gcode.3mf" is
    "v1.2_bracket" (not "v1")."""
    name = PurePosixPath(filename.replace("\\", "/")).name
    return name[:-len(SLICED)] if name.lower().endswith(SLICED) else name


def is_job(state: dict, filename: str) -> bool:
    """Whether the printer's current job is this file, by the job name start_print gave it or by
    the file the printer says it is running."""
    name = PurePosixPath(filename.replace("\\", "/")).name
    running = PurePosixPath(str(state.get("gcode_file") or "").replace("\\", "/")).name
    return state.get("subtask_name") in (job_name(name), name) or running == name


def job_started(state: dict, filename: str) -> bool:
    """The printer has taken up this file: preparing or printing it."""
    return state.get("gcode_state") in ("PREPARE", "RUNNING") and is_job(state, filename)


def in_use(state: dict, filename: str) -> bool:
    """The printer is busy with this file (printing, preparing or paused)."""
    return state.get("gcode_state") in ACTIVE_STATES and is_job(state, filename)


def nozzle_mm(state: dict) -> float | None:
    """The nozzle the printer says it has, in mm; None if it hasn't said."""
    try:
        return float(state.get("nozzle_diameter"))
    except (TypeError, ValueError):
        return None


def spool(state: dict) -> dict | None:
    """The filament set for the external spool: its type and colour, or None if none is set. It is what was chosen on
    the printer's screen or in Bambu Handy, not measured. An AMS slot's is ams_slots()."""
    tray = state.get("vt_tray")
    kind = str(tray.get("tray_type") or "").strip() if isinstance(tray, dict) else ""
    if not kind:
        return None
    color = str(tray.get("tray_color") or "")      # RRGGBBAA; alpha 00 means none was set
    return {"type": kind, "color": f"#{color[:6].upper()}"
            if re.fullmatch(r"[0-9A-Fa-f]{8}", color) and color[6:] != "00" else None}


# ---------- the AMS ----------
# The P1S's report (OpenBambuAPI mqtt.md; ha-bambulab pybambu AMSList.print_update; Bambu Studio's
# DeviceCore/DevFilaSystem.cpp): print.ams = {"ams": [{"id": "0", "humidity": "4", "tray": [{"id": "0",
# "tray_type": "PLA", "tray_color": "RRGGBBAA", "tray_sub_brands": ..., "remain": 0-100 or -1, ...}, ...]}],
# "tray_exist_bits": hex, bit unit*4+tray set when a spool is in the slot, "tray_now": "255" none, "254" the external
# spool, else unit*4+tray}. Slots are named as the printer's screen names them: A1..D4 (unit A-D, slot 1-4), and Ext.
UNIT_NAMES = "ABCD"


def _ams_units_raw(state: dict) -> list[dict]:
    """The AMS units the printer reports, as dicts with a usable id (0-3), in id order."""
    ams = state.get("ams")
    units = ams.get("ams") if isinstance(ams, dict) else None
    found = {}
    for unit in units if isinstance(units, list) else []:
        number = _int(unit.get("id")) if isinstance(unit, dict) else None
        if number is not None and 0 <= number < len(UNIT_NAMES):
            found[number] = unit
    return [found[n] for n in sorted(found)]


def has_ams(state: dict) -> bool:
    """Whether the printer reports at least one AMS unit."""
    return bool(_ams_units_raw(state))


def _int(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _exist_bits(state: dict) -> int | None:
    bits = state["ams"].get("tray_exist_bits") if isinstance(state.get("ams"), dict) else None
    try:
        return int(str(bits), 16) if bits is not None else None
    except ValueError:
        return None


def _slot(unit_number: int, tray_number: int, tray: dict | None, bits: int | None, active: int | None) -> dict:
    """One slot. Empty when the printer sent the tray as just its id, or its exist bit is clear (the P1S reports the
    bits even though it sends no per-tray state: ha-bambulab). A tray present but with no type set is not empty:
    a spool is there, but nothing says what it is."""
    index = unit_number * 4 + tray_number
    tray = tray if isinstance(tray, dict) else {}
    empty = set(tray) <= {"id"} or (bits is not None and not bits >> index & 1)
    kind = "" if empty else str(tray.get("tray_type") or "").strip()
    color = "" if empty else str(tray.get("tray_color") or "")        # RRGGBBAA; alpha 00 means none was set
    remain = _int(tray.get("remain")) if not empty else None          # -1: the printer doesn't know
    low, high = (_int(tray.get(k)) for k in ("nozzle_temp_min", "nozzle_temp_max"))
    return {"slot": f"{UNIT_NAMES[unit_number]}{tray_number + 1}", "unit": unit_number, "tray": tray_number,
            "index": index, "empty": empty, "type": kind or None,
            "color": f"#{color[:6].upper()}" if re.fullmatch(r"[0-9A-Fa-f]{8}", color) and color[6:] != "00" else None,
            "name": (str(tray.get("tray_sub_brands") or "").strip() or None) if not empty else None,
            "remain_percent": remain if remain is not None and 0 <= remain <= 100 else None,
            "nozzle_min": low if low and low > 0 else None, "nozzle_max": high if high and high > 0 else None,
            "tray_info_idx": "" if empty else str(tray.get("tray_info_idx") or ""), "active": active == index}


def _active_index(state: dict) -> int | None:
    ams = state.get("ams")
    now = _int(ams.get("tray_now")) if isinstance(ams, dict) else None
    return now if now is not None and 0 <= now < 16 else None


def ams_slots(state: dict) -> list[dict]:
    """Every slot of every reported AMS unit, A1 first: {"slot", "unit", "tray", "index" (unit*4+tray, the number
    Bambu uses for tray_now and ams_mapping), "empty", "type", "color" "#RRGGBB", "name", "remain_percent",
    "nozzle_min", "nozzle_max", "tray_info_idx", "active"}. Unknown values are None, never guessed."""
    bits, active, slots = _exist_bits(state), _active_index(state), []
    for unit in _ams_units_raw(state):
        number = _int(unit["id"])
        trays = {_int(t.get("id")): t for t in unit.get("tray") or [] if isinstance(t, dict)} \
            if isinstance(unit.get("tray"), list) else {}
        slots += [_slot(number, n, trays.get(n), bits, active) for n in range(4)]
    return slots


def ams_units(state: dict) -> list[dict]:
    """The AMS units with their slots: {"unit", "name" "A", "humidity_level" 1-5 (the printer's own scale), "humidity_percent"
    (only newer firmware sends it), "temp_c", "slots"}."""
    slots = ams_slots(state)
    out = []
    for unit in _ams_units_raw(state):
        number = _int(unit["id"])
        level, percent = _int(unit.get("humidity")), _int(unit.get("humidity_raw"))
        try:
            temp = float(unit.get("temp"))
        except (TypeError, ValueError):
            temp = None
        out.append({"unit": number, "name": UNIT_NAMES[number],
                    "humidity_level": level if level is not None and 1 <= level <= 5 else None,
                    "humidity_percent": percent if percent is not None and 0 <= percent <= 100 else None,
                    "temp_c": temp, "slots": [s for s in slots if s["unit"] == number]})
    return out


def active_slot(state: dict) -> str | None:
    """The slot the printer is feeding from now: "A2", "Ext" for the external spool, None for nothing (tray_now 255)."""
    ams = state.get("ams")
    now = _int(ams.get("tray_now")) if isinstance(ams, dict) else None
    if now == 254:
        return "Ext"
    if now is None or not 0 <= now < 16:
        return None
    return f"{UNIT_NAMES[now // 4]}{now % 4 + 1}"


def is_full_report(report: dict) -> bool:
    """A delta may omit almost everything; only a full snapshot is safe to act on."""
    return "gcode_state" in report and "nozzle_temper" in report and "mc_percent" in report


def hms_codes(state: dict) -> list[str]:
    """Health-management alerts as the HMS_xxxx codes Bambu's wiki uses. An entry that can't be
    read is skipped: one odd entry must not break every status read."""
    items = state.get("hms")
    codes = []
    for item in items if isinstance(items, list) else []:
        try:
            attr, code = int(item.get("attr", 0)), int(item.get("code", 0))
        except (AttributeError, TypeError, ValueError):
            continue
        codes.append(f"HMS_{attr >> 16:04X}_{attr & 0xFFFF:04X}_{code >> 16:04X}_{code & 0xFFFF:04X}")
    return codes


def summarize(state: dict, model=None) -> dict:
    """The readable status. Missing fields come back as None, never as a guessed value. With a `model` (printers.py)
    that takes no AMS, "ams" is None whatever the printer reports (an A1's AMS lite, say): a job can only start from
    the external spool there, so the display must not offer more."""
    gcode_state = state.get("gcode_state")
    return {
        "state": gcode_state,
        "printing": gcode_state in ACTIVE_STATES,
        "ready_for_new_print": gcode_state in READY_STATES,
        "finished": gcode_state == "FINISH",
        # FAILED is also how a print someone stopped ends; print_error says what went wrong, if anything
        "failed": gcode_state == "FAILED",
        "file": state.get("subtask_name") or state.get("gcode_file") or None,
        "filament": spool(state),
        "ams": ({"units": ams_units(state), "active": active_slot(state)}
                if has_ams(state) and (model is None or getattr(model, "ams", False)) else None),
        "progress_percent": state.get("mc_percent"),
        "minutes_remaining": state.get("mc_remaining_time"),
        "layer": state.get("layer_num"),
        "total_layers": state.get("total_layer_num"),
        "nozzle_temp": _round(state.get("nozzle_temper")),
        "nozzle_target": _round(state.get("nozzle_target_temper")),
        "bed_temp": _round(state.get("bed_temper")),
        "bed_target": _round(state.get("bed_target_temper")),
        "speed": SPEED_NAMES.get(state.get("spd_lvl")),
        "print_error": state.get("print_error") or 0,
        # the same number the way the printer screen and Bambu's wiki write it, e.g. 0300_8013
        "print_error_code": error_code(state.get("print_error") or 0),
        "alerts": hms_codes(state),
        "light": next((l.get("mode") for l in state.get("lights_report") or []
                       if l.get("node") == "chamber_light"), None),
    }


class LayerClock:
    """How long the printer has been on its current layer, timed from its reports as they arrive.
    The printer doesn't say; the dashboard's nozzle needs it to place itself within the layer.
    Monotonic time, and time paused doesn't count. Unknown (None) until a layer change is actually
    seen: just after start-up, or when the reports stopped for a while around the change."""

    GAP = 15.0      # seconds without a report after which a layer change can't be timed

    def __init__(self, now=time.monotonic):
        self.now = now
        self.layer = self.started = self.paused_since = self.heard = None
        self.paused = 0.0

    def observe(self, layer, gcode_state) -> None:
        """Call on every report, after merging it."""
        now = self.now()
        lately = self.heard is not None and now - self.heard <= self.GAP
        self.heard = now
        if layer != self.layer:
            self.started = now if self.layer is not None and lately else None
            self.layer, self.paused = layer, 0.0
            self.paused_since = now if gcode_state == "PAUSE" else None
        elif gcode_state == "PAUSE" and self.paused_since is None:
            self.paused_since = now
        elif gcode_state != "PAUSE" and self.paused_since is not None:
            self.paused += now - self.paused_since
            self.paused_since = None

    def seconds(self) -> float | None:
        """Seconds of printing on the current layer so far, or None if its start wasn't seen."""
        if self.started is None:
            return None
        now = self.now()
        held = self.paused + (now - self.paused_since if self.paused_since is not None else 0.0)
        return round(max(0.0, now - self.started - held), 1)


def error_code(number: int) -> str | None:
    return f"{number >> 16:04X}_{number & 0xFFFF:04X}" if number else None


def _round(value):
    return None if value is None else round(float(value), 1)


def can_start(state: dict) -> tuple[bool, str]:
    """Whether a new print may start, and the reason when it may not."""
    gcode_state = state.get("gcode_state")
    if gcode_state is None:
        return False, "The printer's state is unknown (no report received yet)."
    if gcode_state not in READY_STATES:
        return False, f"The printer is busy (state {gcode_state})."
    if hms_codes(state):
        return False, f"The printer is reporting alerts: {', '.join(hms_codes(state))}."
    return True, ""
