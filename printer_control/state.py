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
    return _fold(state, delta)


def _fold(state: dict, delta: dict) -> dict:
    for key, value in delta.items():
        if isinstance(value, dict) and isinstance(state.get(key), dict):
            _fold(state[key], value)
        else:
            state[key] = value
    return state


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
    """The filament set for the external spool (an AMS isn't used; jobs always print from this spool): its type and colour, or None
    if none is set. It is what was chosen on the printer's screen or in Bambu Handy, not measured."""
    tray = state.get("vt_tray")
    kind = str(tray.get("tray_type") or "").strip() if isinstance(tray, dict) else ""
    if not kind:
        return None
    color = str(tray.get("tray_color") or "")      # RRGGBBAA; alpha 00 means none was set
    return {"type": kind, "color": f"#{color[:6].upper()}"
            if re.fullmatch(r"[0-9A-Fa-f]{8}", color) and color[6:] != "00" else None}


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


def summarize(state: dict) -> dict:
    """The readable status. Missing fields come back as None, never as a guessed value."""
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
