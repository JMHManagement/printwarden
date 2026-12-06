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

from . import state as st
from .printers import A1, PrinterModel

# Sane temperatures (°C) while printing, per filament type; a type not listed is not started.
NOZZLE_RANGES = {"PLA": (190, 230), "PETG": (230, 270), "TPU": (200, 240)}
BED_RANGES = {"PLA": (45, 70), "PETG": (60, 90), "TPU": (25, 55)}
# Where a plate's bed temperatures are in the project settings: <key>_temp_initial_layer for the
# first layer, <key>_temp after it (Bambu Studio's names; bed_type_to_gcode_string in PrintConfig.hpp).
PLATE_KEYS = {"Cool Plate": "cool_plate", "Engineering Plate": "eng_plate", "High Temp Plate": "hot_plate",
              "Textured PEI Plate": "textured_plate", "Supertack Plate": "supertack_plate"}
# Temperature commands however they are written: m104, M104S220, M109 R220 (wait, heating or
# cooling), N10 M104 S220*45 (a line number, and a checksum after the *).
SETPOINT = re.compile(r"\s*(?:N\d+\s*)?M(104|109|140|190)(?!\d)(.*)", re.IGNORECASE)
PARAM = re.compile(r"([A-Za-z])\s*(-?\d+(?:\.\d*)?|-?\.\d+)")


@dataclass
class Gcode:
    bambu_start: bool = False           # Bambu's start G-code for the model runs before the first layer
    layers: bool = False                # it has layers at all ("; CHANGE_LAYER")
    first_layer: float | None = None    # nozzle setpoint (°C) when the first layer starts
    later: list = field(default_factory=list)       # nozzle setpoints changed to while printing
    bed_first_layer: float | None = None            # bed setpoint (°C) when the first layer starts
    bed_later: list = field(default_factory=list)   # bed setpoints changed to while printing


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
    runs it. `lines` is any iterable of text lines, read one at a time (the file can be tens of MB)."""
    g = Gcode()
    nozzle = bed = None
    for line in lines:
        if line.startswith(";"):
            if line.startswith("; CHANGE_LAYER"):
                if not g.layers:
                    g.layers, g.first_layer, g.bed_first_layer = True, nozzle, bed
            elif line.startswith(("; MACHINE_END_GCODE_START", "; EXECUTABLE_BLOCK_END")):
                break
            elif not g.layers and model.start_gcode.match(line):
                g.bambu_start = True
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
            nozzle = value
            if g.layers:
                g.later.append(value)
    return g


def check(path: Path, state: dict, plate: int = 1, *, model: PrinterModel) -> list[str]:
    """Why this file must not be started on this model of printer in this state; empty if nothing is
    wrong. Each reason is a sentence for the user. `model` has no default: a file must never be
    checked against the wrong printer by leaving it out."""
    try:
        z = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile):
        return ["It isn't a sliced 3MF file (not a zip)."]
    try:
        with z:
            try:
                settings = json.loads(z.read("Metadata/project_settings.config"))
            except KeyError:
                return ["It has no Metadata/project_settings.config, so it isn't a file Bambu Studio sliced."]
            except ValueError:
                settings = None
            if not isinstance(settings, dict):
                return ["Its Metadata/project_settings.config can't be read."]
            if f"Metadata/plate_{plate}.gcode" not in z.namelist():
                return [f"It has no G-code for plate {plate}."]
            with z.open(f"Metadata/plate_{plate}.gcode") as f:
                gcode = scan(io.TextIOWrapper(f, encoding="utf-8", errors="replace"), model)
            used, model_id = _slice_info(z, plate)
    # RuntimeError: a password-protected member
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, OSError) as e:
        return [f"It is damaged or protected and can't be read ({e})."]
    return [*_printer(settings, model_id, model), *_nozzle(settings, state), *_plate(settings, model),
            *_start_gcode(settings, gcode, model), *_filament(settings, state, used, gcode)]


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


def _filament(settings: dict, state: dict, used: list[int] | None, gcode: Gcode) -> list[str]:
    types = settings.get("filament_type")
    types = types if isinstance(types, list) else [types] if types else []
    if used is None:
        if len(types) != 1:
            return ["It doesn't say which filament it prints with."]
        used = [0]
    if len(used) > 1:
        return [f"It prints with {len(used)} filaments, but only the one on the external spool is used "
                "(an AMS isn't supported)."]
    index = used[0]
    kind = str(_value(settings, "filament_type", index) or "").strip()
    if not kind:
        return ["It doesn't say what filament it was sliced for."]
    problems = []
    spool = st.spool(state)
    if spool is None:
        problems.append("The printer doesn't say what filament is on the external spool, so the file "
                        "can't be checked against it. Set the spool's filament on the printer's screen "
                        "or in Bambu Handy, then try again.")
    elif spool["type"].upper() != kind.upper():
        problems.append(f"It was sliced for {kind}, but the external spool is set to {spool['type']}.")
    if kind.upper() not in NOZZLE_RANGES or kind.upper() not in BED_RANGES:
        problems.append(f"No safe temperature ranges are set here for {kind} (only for "
                        f"{', '.join(NOZZLE_RANGES)}), so it isn't started. To allow {kind}, add its "
                        "nozzle and bed ranges to NOZZLE_RANGES and BED_RANGES in printer_control/preflight.py.")
        return problems
    low, high = NOZZLE_RANGES[kind.upper()]
    temps = [(f"its settings ({key})", _number(_value(settings, key, index)))
             for key in ("nozzle_temperature_initial_layer", "nozzle_temperature")]
    if gcode.layers:
        temps.append(("its G-code, when the first layer starts", gcode.first_layer))
        temps += [("its G-code, later in the print", c) for c in dict.fromkeys(gcode.later)]
    for where, c in temps:
        if c is None:
            problems.append(f"No nozzle temperature found in {where}.")
        elif not low <= c <= high:
            problems.append(f"It prints {kind} at {c:g} °C ({where}); {kind} needs {low}-{high} °C.")
    return problems + _bed(settings, kind, index, gcode)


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
