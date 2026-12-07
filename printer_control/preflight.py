"""Checks a sliced file against the printer before start_print sends it. No network: it reads a
local copy of the file and the printer state it is given, so it can be tested directly.

Why the G-code itself is read, not only the settings: a file was once started whose
settings said PETG at 255 °C, but whose start G-code was not Bambu's A1 one and held the nozzle at
205 °C, and the print failed. Bambu's own start G-code (A1 or P1S) sets many temperatures on the way
(140 °C to probe the bed, 170 °C to wipe, the print temperature minus 50 for a moment); what
decides the print is the setpoint when the first layer starts, and any change after that.
"""
import io
import json
import re
import zipfile
import zlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from . import ams
from . import state as st
from .printers import A1, PrinterModel

# Sane temperatures (°C) while printing, per filament type; a type not listed is not started.
NOZZLE_RANGES = {"PLA": (190, 230), "PETG": (230, 270), "TPU": (200, 240)}
BED_RANGES = {"PLA": (45, 70), "PETG": (60, 90), "TPU": (25, 55)}
# The hottest the nozzle may be in a filament change's flush (G-code between "; FLUSH_START" and "; FLUSH_END"),
# per filament type, with the coolest (the new filament's printing temperature, which the last flush ends on).
# Bambu's P1S change_filament_gcode template (Studio 02.09, "Bambu Lab P1S 0.4 nozzle template
# change_filament_gcode.json") says "always use highest temperature to flush": it heats to
# flush_temperatures[next filament], and Studio sets that to the filament's nozzle_temperature_range_high when
# filament_flush_temp is 0 (libslic3r/GCode.cpp): PLA 240 (fdm_filament_common, Generic PLA), TPU 250 (Generic TPU).
# For PETG the template hard-codes `M109 S260` (the profile's range high is 270). So a flush may be hotter than
# the temperature the filament prints at, which is why it has its own table; anything hotter is refused.
FLUSH_RANGES = {"PLA": (190, 240), "PETG": (230, 260), "TPU": (200, 250)}
# Where a plate's bed temperatures are in the project settings: <key>_temp_initial_layer for the
# first layer, <key>_temp after it (Bambu Studio's names; bed_type_to_gcode_string in PrintConfig.hpp).
PLATE_KEYS = {"Cool Plate": "cool_plate", "Engineering Plate": "eng_plate", "High Temp Plate": "hot_plate",
              "Textured PEI Plate": "textured_plate", "Supertack Plate": "supertack_plate"}
# Temperature commands however they are written: m104, M104S220, M109 R220 (wait, heating or
# cooling), N10 M104 S220*45 (a line number, and a checksum after the *).
SETPOINT = re.compile(r"\s*(?:N\d+\s*)?M(104|109|140|190)(?!\d)(.*)", re.IGNORECASE)
PARAM = re.compile(r"([A-Za-z])\s*(-?\d+(?:\.\d*)?|-?\.\d+)")
# A tool select: T<n> on a line of its own. Below 16 it is a filament (Bambu's T[next_extruder]); T1000, T255 and the
# like are the firmware's own specials and select nothing.
TOOL = re.compile(r"\s*(?:N\d+\s*)?T(\d+)\s*(?:;.*)?$", re.IGNORECASE)
FILAMENTS = 16


@dataclass
class Gcode:
    bambu_start: bool = False           # Bambu's start G-code for the model runs before the first layer
    layers: bool = False                # it has layers at all ("; CHANGE_LAYER")
    first_layer: float | None = None    # nozzle setpoint (°C) when the first layer starts
    later: list = field(default_factory=list)       # nozzle setpoints changed to while printing
    bed_first_layer: float | None = None            # bed setpoint (°C) when the first layer starts
    bed_later: list = field(default_factory=list)   # bed setpoints changed to while printing
    flush: list = field(default_factory=list)       # nozzle setpoints inside a filament change's flush (a subset of `later`)
    printing: list = field(default_factory=list)    # the rest of `later`: nozzle setpoints outside a flush
    first_filament: int | None = None               # the filament (T<n>) selected when the first layer starts; None if none was
    # Every nozzle setpoint that is a printing temperature after the first layer, with the filament selected when it
    # was set: (filament index or None before any T<n>, °C, "later" | "change"). "change" is the temperature a
    # filament change's flush leaves the nozzle at, which printing then continues on.
    printing_by: list = field(default_factory=list)
    unclosed_flush: bool = False                    # a "; FLUSH_START" that is still open at a layer change or the end


def setpoint(line: str) -> tuple[str, float] | None:
    """("nozzle" or "bed", °C) for a temperature command; None for anything else."""
    found = SETPOINT.match(line)
    if not found:
        return None
    code = found.group(1)
    words = found.group(2).split(";", 1)[0].split("*", 1)[0]
    params = {letter.upper(): float(value) for letter, value in PARAM.findall(words)}
    value = params.get("S")
    if value is None and code in ("109", "190"):
        value = params.get("R")
    if value is None:
        return None
    return ("nozzle" if code in ("104", "109") else "bed"), value


def scan(lines, model: PrinterModel = A1) -> Gcode:
    """What a plate's G-code does with the nozzle and bed temperatures, in the order the printer
    runs it. `lines` is any iterable of text lines, read one at a time (the file can be tens of MB).
    It follows which filament is selected (T<n>), so each printing temperature can be judged against its own
    filament, and it separates a filament change's flush (between "; FLUSH_START" and "; FLUSH_END", which runs hotter
    than printing) from printing: the temperature the nozzle is left at when the flush ends counts as printing.
    Only T<n> changes the active filament, not M620 S<n>A: Bambu's change G-code sends M620 S<next>A first and sets the
    old filament's temperature (M104 S[old_filament_temp]) after it, before T<next>, so that set point is still the old one's."""
    g = Gcode()
    nozzle = bed = None
    flushing = False
    active = None           # the filament selected by the last T<n>
    pending = False         # a flush has ended and the nozzle is at whatever it left it

    def settle() -> None:
        """Printing goes on at the temperature the last flush left: that is a printing set point of the active filament."""
        nonlocal pending
        if pending and g.layers and nozzle is not None:
            g.printing_by.append((active, nozzle, "change"))
        pending = False

    def close() -> None:
        nonlocal flushing
        if flushing:
            g.unclosed_flush = True
        flushing = False
        settle()

    for line in lines:
        if line.startswith(";"):
            if line.startswith("; FLUSH_START"):
                flushing, pending = True, False
            elif line.startswith("; FLUSH_END"):
                flushing, pending = False, True
            if line.startswith("; CHANGE_LAYER"):
                close()
                if not g.layers:
                    g.layers, g.first_layer, g.bed_first_layer, g.first_filament = True, nozzle, bed, active
            elif line.startswith(("; MACHINE_END_GCODE_START", "; EXECUTABLE_BLOCK_END")):
                break
            elif not g.layers and model.start_gcode.match(line):
                g.bambu_start = True
            continue
        picked = TOOL.match(line)
        if picked:
            if int(picked.group(1)) < FILAMENTS:
                settle()            # the old filament's temperature, before the next one is selected
                active = int(picked.group(1))
            continue
        if line.lstrip()[:1] not in ("M", "m", "N", "n"):
            continue
        found = setpoint(line)
        if found is None:
            continue
        # Every change after the first layer counts, a heater turned off too: the end G-code,
        # which turns them off, comes after MACHINE_END_GCODE_START and isn't read.
        heater, value = found
        if heater == "bed":
            bed = value
            if g.layers:
                g.bed_later.append(value)
        else:
            if g.layers and not flushing:
                settle()            # printing went on at what the flush left, until this set point: check that first
            nozzle = value
            if g.layers:
                g.later.append(value)
                (g.flush if flushing else g.printing).append(value)
                if not flushing:
                    g.printing_by.append((active, value, "later"))
    close()
    return g


def check(path: Path, state: dict, plate: int = 1, *, model: PrinterModel, slots: list[str] | None = None) -> list[str]:
    """Why this file must not be started on this model of printer in this state; empty if nothing is
    wrong. Each reason is a sentence for the user. `model` has no default: a file must never be
    checked against the wrong printer by leaving it out. `slots` is the owner's choice of AMS slots (see plan)."""
    return plan(path, state, plate, model=model, slots=slots)[0]


def plan(path: Path, state: dict, plate: int = 1, *, model: PrinterModel,
         slots: list[str] | None = None) -> tuple[list[str], ams.Plan | None]:
    """check(), and the mapping of the plate's filaments to slots (ams.Plan) for a caller that has to send it; None
    when the file couldn't be read that far. On a printer with an AMS each filament is paired with a slot (the
    owner's `slots`, or ams.choose's own pick where that can't be wrong) and checked against its own type; on one
    without, a plate prints from the external spool as it always has."""
    try:
        z = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile):
        return ["It isn't a sliced 3MF file (not a zip)."], None
    try:
        with z:
            try:
                settings = json.loads(z.read("Metadata/project_settings.config"))
            except KeyError:
                return ["It has no Metadata/project_settings.config, so it isn't a file Bambu Studio sliced."], None
            except ValueError:
                settings = None
            if not isinstance(settings, dict):
                return ["Its Metadata/project_settings.config can't be read."], None
            if f"Metadata/plate_{plate}.gcode" not in z.namelist():
                return [f"It has no G-code for plate {plate}."], None
            with z.open(f"Metadata/plate_{plate}.gcode") as f:
                gcode = scan(io.TextIOWrapper(f, encoding="utf-8", errors="replace"), model)
            used, model_id = _slice_info(z, plate)
            filaments = ams.plate_filaments(z, plate)
    # RuntimeError: a password-protected member
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, OSError) as e:
        return [f"It is damaged or protected and can't be read ({e})."], None
    chosen, rest = _filaments(settings, state, used, filaments, gcode, model, slots)
    return [*_printer(settings, model_id, model), *_nozzle(settings, state), *_plate(settings, model),
            *_start_gcode(settings, gcode, model), *rest], chosen


def _value(settings: dict, key: str, index: int = 0):
    """One project setting; per-filament settings are lists."""
    value = settings.get(key)
    if isinstance(value, list):
        return value[index] if 0 <= index < len(value) else None
    return value


def _number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _printer(settings: dict, model_id: str, model: PrinterModel) -> list[str]:
    """By the printer model, not the profile's name: a renamed copy of the A1 profile is fine."""
    sliced_for = str(settings.get("printer_model") or "")
    if sliced_for == model.name or (not sliced_for and model_id == model.model_id):
        return []
    who = sliced_for or ("an unknown printer" + (f" (model id {model_id})" if model_id else ""))
    return [f"It was sliced for {who}, not a {model.name}."]


def _nozzle(settings: dict, state: dict) -> list[str]:
    sliced, fitted = _number(_value(settings, "nozzle_diameter")), st.nozzle_mm(state)
    if sliced is None:
        return ["It doesn't say which nozzle it was sliced for."]
    if fitted is None:
        return ["The printer didn't report its nozzle size, so the file can't be checked against it."]
    if abs(sliced - fitted) > 0.001:
        return [f"It was sliced for a {sliced:g} mm nozzle, but the printer has a {fitted:g} mm one."]
    return []


def _plate(settings: dict, model: PrinterModel) -> list[str]:
    bed = str(settings.get("curr_bed_type") or "")
    if not bed:
        return ["It doesn't say which build plate it was sliced for (curr_bed_type), so its bed "
                "temperature can't be trusted."]
    if bed not in model.bed_types:
        return [f"It was sliced for a {bed!r}, which isn't one of the {model.key}'s build plates."]
    return []


def _start_gcode(settings: dict, gcode: Gcode, model: PrinterModel) -> list[str]:
    in_settings = any(model.start_gcode.match(line)
                      for line in str(settings.get("machine_start_gcode") or "").splitlines())
    if not gcode.layers:
        return ["Its G-code has no layers, so it isn't a Bambu Studio print."]
    if in_settings and gcode.bambu_start:
        return []
    where = ("its settings or its G-code" if not in_settings and not gcode.bambu_start
             else "its settings" if not in_settings else "the G-code it would run")
    return [f"Its start G-code isn't Bambu's {model.key} start G-code (no ';===== machine: {model.key}' line in "
            f"{where}), so the {model.key}'s own heating, cleaning and levelling steps can't be relied on."]


def _slice_info(z: zipfile.ZipFile, plate: int) -> tuple[list[int] | None, str]:
    """Which of the project's filaments (by index) the plate prints with, None if the file doesn't
    say, and the printer's model id if it gives one."""
    try:
        root = ET.fromstring(z.read("Metadata/slice_info.config"))
    except (KeyError, ET.ParseError):
        return None, ""
    for p in root.findall("plate"):
        meta = {m.get("key"): m.get("value") for m in p.findall("metadata")}
        if meta.get("index", str(plate)) == str(plate):
            ids = [int(f.get("id")) - 1 for f in p.findall("filament") if (f.get("id") or "").isdigit()]
            # ids count from 1; 0 gives -1, which names no filament
            return ids or None, meta.get("printer_model_id") or ""
    return None, ""


def _resolve(settings: dict, filaments: list) -> list:
    """The filaments the plate prints with, as the planning uses them: slice_info's, with the colour from the project
    settings' filament_colour where slice_info has none; or, when slice_info lists none, the project's one filament.
    [] when the file doesn't say. The start and the dashboard's plan both come through here, so they agree."""
    types = settings.get("filament_type")
    types = types if isinstance(types, list) else [types] if types else []
    if not filaments:
        if len(types) != 1:
            return []
        filaments = [ams.Filament(0, str(types[0] or "").strip())]
    return [ams.Filament(f.index, f.type, f.color or _colour(settings, f.index), f.grams) for f in filaments]


def plate_filaments(path: Path, plate: int = 1) -> tuple[list, int | None]:
    """(the filaments plate `plate` prints with, how many filaments the project has), read as the start reads them,
    for the dashboard's proposal of slots. ([], None) when the file can't be read."""
    try:
        with zipfile.ZipFile(path) as z:
            settings = json.loads(z.read("Metadata/project_settings.config"))
            found = ams.plate_filaments(z, plate)
    except (OSError, KeyError, ValueError, zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError):
        return [], None
    if not isinstance(settings, dict):
        return [], None
    types = settings.get("filament_type")
    return _resolve(settings, found), (len(types) if isinstance(types, list) else 1 if types else None) or None


def _filaments(settings: dict, state: dict, used: list[int] | None, filaments: list, gcode: Gcode, model: PrinterModel,
               slots: list[str] | None) -> tuple[ams.Plan | None, list[str]]:
    """The plan for the plate's filaments and what is wrong with them. Without an AMS (the A1, or a P1S that reports
    none) this is today's check against the external spool, word for word."""
    types = settings.get("filament_type")
    types = types if isinstance(types, list) else [types] if types else []
    count = len(types) or None
    filaments = _resolve(settings, filaments)
    if not (model.ams and st.has_ams(state)):
        if slots is not None and not filaments:
            return None, ["It doesn't say which filament it prints with, so the slots you named can't be checked."]
        chosen = ams.choose(filaments, state, model, slots, count) if filaments else None
        if slots is not None and chosen is not None and chosen.problems:
            return chosen, chosen.problems       # a slot this printer can't take; the file's own checks would only repeat it
        return chosen, _filament(settings, state, used, gcode)
    if not filaments:
        return None, ["It doesn't say which filament it prints with."]
    # Slots are matched on slice_info's types and temperatures are judged on the project settings': they must agree.
    contradictions = []
    for f in filaments:
        kind = str(_value(settings, "filament_type", f.index) or "").strip()
        if kind and f.type and kind.upper() != f.type.upper():
            contradictions.append(f"{f.label} is {f.type} in slice_info.config but {kind} in project_settings.config: "
                                  "the file contradicts itself, so slice it again.")
    chosen = ams.choose(filaments, state, model, slots, count)
    if chosen.ok and chosen.slots == [ams.EXT]:
        return chosen, contradictions + _filament(settings, state, [filaments[0].index], gcode)   # the external spool: as always
    if len(filaments) == 1:
        f = filaments[0]
        kind = str(_value(settings, "filament_type", f.index) or "").strip()
        return chosen, [*contradictions, *chosen.problems, *(_ranges(settings, kind, f.index, gcode) if kind
                                                             else ["It doesn't say what filament it was sliced for."])]
    return chosen, [*contradictions, *chosen.problems, *_multi(settings, filaments, gcode)]


def _colour(settings: dict, index: int) -> str | None:
    return ams.color_of(_value(settings, "filament_colour", index))


def _filament(settings: dict, state: dict, used: list[int] | None, gcode: Gcode) -> list[str]:
    """One filament, printed from the external spool: the check start_print has always made."""
    types = settings.get("filament_type")
    types = types if isinstance(types, list) else [types] if types else []
    if used is None:
        if len(types) != 1:
            return ["It doesn't say which filament it prints with."]
        used = [0]
    if len(used) > 1:
        return [ams.too_many_for_external(len(used))]
    index = used[0]
    kind = str(_value(settings, "filament_type", index) or "").strip()
    if not kind:
        return ["It doesn't say what filament it was sliced for."]
    return ams.external_problems(kind, st.spool(state)) + _ranges(settings, kind, index, gcode)


def _unknown_type(kind: str, several: bool = False) -> str:
    more = (", and its flush range to FLUSH_RANGES (a plate that changes filament also needs how hot a flush may be)"
            if several else "")
    return (f"No safe temperature ranges are set here for {kind} (only for "
            f"{', '.join(NOZZLE_RANGES)}), so it isn't started. To allow {kind}, add its "
            f"nozzle and bed ranges to NOZZLE_RANGES and BED_RANGES{more} in printer_control/preflight.py.")


def _ranges(settings: dict, kind: str, index: int, gcode: Gcode) -> list[str]:
    """One filament's nozzle and bed temperatures, in its settings and in the G-code, against its type's ranges."""
    if kind.upper() not in NOZZLE_RANGES or kind.upper() not in BED_RANGES:
        return [_unknown_type(kind)]
    low, high = NOZZLE_RANGES[kind.upper()]
    temps = [(f"its settings ({key})", _number(_value(settings, key, index)))
             for key in ("nozzle_temperature_initial_layer", "nozzle_temperature")]
    if gcode.layers:
        temps.append(("its G-code, when the first layer starts", gcode.first_layer))
        temps += [("its G-code, later in the print", c) for c in dict.fromkeys(gcode.later)]
    problems = []
    for where, c in temps:
        if c is None:
            problems.append(f"No nozzle temperature found in {where}.")
        elif not low <= c <= high:
            problems.append(f"It prints {kind} at {c:g} °C ({where}); {kind} needs {low}-{high} °C.")
    return problems + _bed(settings, kind, index, gcode)


def _multi(settings: dict, filaments: list, gcode: Gcode) -> list[str]:
    """A plate that changes filament: every filament against its own type, the G-code too. Each printing set point is
    judged against the filament selected when it was set (T<n>; before any select, the plate's first filament); a
    filament change's flush (see FLUSH_RANGES) runs hotter and has its own limit, but the temperature the flush leaves
    the nozzle at is a printing one. The bed is one for the whole plate, so it must suit every filament."""
    kinds = [str(_value(settings, "filament_type", f.index) or f.type).strip() for f in filaments]
    unknown = list(dict.fromkeys(k for k in kinds if k.upper() not in NOZZLE_RANGES or k.upper() not in BED_RANGES
                                 or k.upper() not in FLUSH_RANGES))
    if unknown:
        return [_unknown_type(k, several=True) for k in unknown]
    problems = []
    for f, kind in zip(filaments, kinds):
        low, high = NOZZLE_RANGES[kind.upper()]
        for key in ("nozzle_temperature_initial_layer", "nozzle_temperature"):
            c = _number(_value(settings, key, f.index))
            if c is None:
                problems.append(f"No nozzle temperature found in its settings ({key}) for {f.label}.")
            elif not low <= c <= high:
                problems.append(f"{f.label} prints {kind} at {c:g} °C (its settings ({key})); {kind} needs {low}-{high} °C.")
    names = " and ".join(dict.fromkeys(k.upper() for k in kinds))
    if gcode.layers:
        by_index = {f.index: (f, kind) for f, kind in zip(filaments, kinds)}
        first = (filaments[0], kinds[0])
        entries = [(gcode.first_filament, gcode.first_layer, "its G-code, when the first layer starts")]
        entries += [(i, c, "its G-code, later in the print" if how == "later" else "its G-code, after a filament change")
                    for i, c, how in gcode.printing_by]
        unused = set()
        for index, c, where in dict.fromkeys(entries):
            if c is None:
                problems.append(f"No nozzle temperature found in {where}.")
                continue
            if index is not None and index not in by_index:
                if index not in unused:
                    unused.add(index)
                    problems.append(f"Its G-code selects filament {index + 1}, which this plate doesn't use.")
                continue
            f, kind = by_index[index] if index is not None else first
            low, high = NOZZLE_RANGES[kind.upper()]
            if not low <= c <= high:
                problems.append(f"{f.label} prints {kind} at {c:g} °C ({where}); {kind} needs {low}-{high} °C.")
        if gcode.unclosed_flush:
            problems.append("Its G-code starts a flush (\"; FLUSH_START\") that is still open when printing goes on, so "
                            "the temperatures after it can't be told from the flush's and can't be checked.")
        flush_low = min(NOZZLE_RANGES[k.upper()][0] for k in kinds)
        flush_high = max(FLUSH_RANGES[k.upper()][1] for k in kinds)
        for c in dict.fromkeys(gcode.flush):
            if not flush_low <= c <= flush_high:
                problems.append(f"Its G-code flushes the nozzle at {c:g} °C for a filament change, but {names} flush at "
                                f"{flush_low}-{flush_high} °C at most (Bambu's own flush temperatures).")
    return problems + _shared_bed(settings, filaments, kinds, gcode)


def _shared_bed(settings: dict, filaments: list, kinds: list, gcode: Gcode) -> list[str]:
    """One bed for the whole plate: it must sit in every used type's range (their intersection), each filament's own
    bed temperature in the settings must too (one bed can't be 55 °C for one and 70 °C for another), and the G-code
    must hold the bed at one of the settings' temperatures. PLA and PETG share 60-70 °C only, so Studio's usual
    55 °C for PLA and 70 °C for PETG is refused."""
    plate = str(settings.get("curr_bed_type") or "")
    key = PLATE_KEYS.get(plate)
    if key is None:
        return []                       # _plate already said what is wrong with the plate
    types = list(dict.fromkeys(k.upper() for k in kinds))
    names = " and ".join(types)
    low = max(BED_RANGES[k][0] for k in types)
    high = min(BED_RANGES[k][1] for k in types)
    if low > high:
        return [f"{names} need different beds ({'; '.join(f'{k} {BED_RANGES[k][0]}-{BED_RANGES[k][1]} °C' for k in types)}: "
                "no bed temperature suits both), so they can't be printed on one plate."]
    problems, firsts = [], []
    for f, kind in zip(filaments, kinds):
        first = _number(_value(settings, f"{key}_temp_initial_layer", f.index))
        later = _number(_value(settings, f"{key}_temp", f.index))
        if first is None:
            problems.append(f"It doesn't say its bed temperature for the {plate} ({f.label}).")
        else:
            firsts.append(first)
        for k, c in ((f"{key}_temp_initial_layer", first), (f"{key}_temp", later)):
            if c is not None and not low <= c <= high:
                problems.append(f"{f.label} wants the bed at {c:g} °C (its settings ({k})), but one bed has to suit {names} "
                                f"({low}-{high} °C): they need different beds.")
    if gcode.layers:
        heated = gcode.bed_first_layer
        if heated is None:
            problems.append("Its G-code sets no bed temperature before the first layer.")
        else:
            if firsts and all(abs(heated - c) > 0.5 for c in firsts):
                problems.append(f"Its G-code holds the bed at {heated:g} °C when the first layer starts, but its settings give "
                                f"{', '.join(f'{c:g}' for c in dict.fromkeys(firsts))} °C for the {plate}.")
        for where, c in [("its G-code, when the first layer starts", heated),
                         *[("its G-code, later in the print", c) for c in dict.fromkeys(gcode.bed_later)]]:
            if c is not None and not low <= c <= high:
                problems.append(f"It heats the bed to {c:g} °C ({where}); {names} together need {low}-{high} °C on the bed"
                                + (": they need different beds." if len(types) > 1 else "."))
    return problems


def _bed(settings: dict, kind: str, index: int, gcode: Gcode) -> list[str]:
    """The bed when the first layer starts must be what the settings give for the plate, and
    sane for the filament, as must any change after it and the settings' later-layer temperature."""
    plate = str(settings.get("curr_bed_type") or "")
    key = PLATE_KEYS.get(plate)
    if key is None:
        return []                       # _plate already said what is wrong with the plate
    low, high = BED_RANGES[kind.upper()]
    first = _number(_value(settings, f"{key}_temp_initial_layer", index))
    later = _number(_value(settings, f"{key}_temp", index))
    problems = [] if first is not None else [f"It doesn't say its bed temperature for the {plate}."]
    temps = [(f"its settings ({key}_temp_initial_layer)", first), (f"its settings ({key}_temp)", later)]
    if gcode.layers:
        heated = gcode.bed_first_layer
        if heated is None:
            problems.append("Its G-code sets no bed temperature before the first layer.")
        elif first is not None and abs(heated - first) > 0.5:
            problems.append(f"Its G-code holds the bed at {heated:g} °C when the first layer starts, but "
                            f"its settings give {first:g} °C for the {plate}.")
        temps.append(("its G-code, when the first layer starts", heated))
        temps += [("its G-code, later in the print", c) for c in dict.fromkeys(gcode.bed_later)]
    for where, c in temps:
        if c is not None and not low <= c <= high:
            problems.append(f"It heats the bed to {c:g} °C ({where}); {kind} needs {low}-{high} °C on the bed.")
    return problems
