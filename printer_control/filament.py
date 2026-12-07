"""What a spool's label says, made into a spool record, a printer setting and a slicing profile.

The same code serves the dashboard's "Scan a spool" and the connector's add_spool: facts go through
`normalise`, `add_spool` stores them (and can set the printer), `set_spool_on_printer` does the same for
a spool already on the shelf. Stored spools can hold old free text ("PLA+"), so anything that reads one
runs its material through `material_type` first: the printer and the slicer only know the real types.
"""
import re

from . import preflight, printers, slicer
from .bambu import FILAMENT_NOZZLE, PrinterError
from .library import slot_label

DIAMETER_MM = 1.75               # the A1 takes nothing else
BUSY = ("RUNNING", "PAUSE", "PREPARE")

# Bambu Studio's filament_id for each generic profile, which is also the printer's tray_info_idx. Checked
# against Studio 02.09's profiles (the Generic PLA-CF and PETG-CF @BBL A1 files exist too). Used only when
# those files aren't installed; the id read from the profile wins.
GENERIC_IDS = {"PLA": "GFL99", "PETG": "GFG99", "TPU": "GFU99", "ABS": "GFB99", "ASA": "GFB98",
               "PLA-CF": "GFL98", "PETG-CF": "GFG98"}
# Bambu's own filaments, for a spool whose brand is Bambu Lab: (profile name, filament_id). Unverified
# against a real install; if the profile isn't found the generic one is used.
BAMBU = {"PLA": ("Bambu PLA Basic", "GFA00"), "PETG": ("Bambu PETG Basic", "GFG00"), "TPU": ("Bambu TPU 95A", "GFU01"),
         "ABS": ("Bambu ABS", "GFB00"), "ASA": ("Bambu ASA", "GFB01"), "PLA-CF": ("Bambu PLA-CF", "GFA50"),
         "PETG-CF": ("Bambu PETG-CF", "GFG50")}

# The plate each bed type heats: Bambu Studio's keys, each with an "_initial_layer" twin (all five checked
# in Studio 02.09's fdm_filament_common.json, which also has filament_type).
BED_KEYS = {"Textured PEI Plate": "textured_plate_temp", "Cool Plate": "cool_plate_temp",
            "Engineering Plate": "eng_plate_temp", "High Temp Plate": "hot_plate_temp",
            "Supertack Plate": "supertack_plate_temp"}


def material_type(text) -> str:
    """The library material a label or stored spool means: "PLA+", "PLA Plus" and "Silk PLA" are PLA,
    "petg-cf" is PETG-CF; anything unknown is "Other"."""
    tokens = re.findall(r"[a-z0-9]+", str(text or "").lower())
    carbon = "cf" in tokens or "carbon" in tokens
    for token in tokens:
        if token.endswith("cf") and len(token) > 2:
            token, carbon = token[:-2], True
        if token in ("pla", "petg"):
            return f"{token.upper()}-CF" if carbon else token.upper()
        if token in ("tpu", "flex", "flexible"):
            return "TPU"
        if token in ("abs", "asa"):
            return token.upper()
    return "Other"


def _color(value) -> str:
    text = str(value or "").strip().lstrip("#")
    if re.fullmatch(r"[0-9A-Fa-f]{3}", text):
        text = "".join(c * 2 for c in text)
    if re.fullmatch(r"[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", text):
        return "#" + text[:6].upper()
    return "#888888"


def _blank(value) -> bool:
    return value is None or value == "" or value == 0


def _whole(value, low: int, high: int, what: str):
    if _blank(value):
        return None
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        raise PrinterError(f"{what} must be a number.") from None
    if not low <= number <= high:
        raise PrinterError(f"{what} must be from {low} to {high}.")
    return number


def _range(facts: dict, lo: str, hi: str, low: int, high: int, what: str) -> tuple:
    a = _whole(facts.get(lo), low, high, f"The lowest {what} temperature")
    b = _whole(facts.get(hi), low, high, f"The highest {what} temperature")
    if (a is None) != (b is None):
        raise PrinterError(f"Give both the lowest and the highest {what} temperature, or neither.")
    if a is not None and a > b:
        raise PrinterError(f"The lowest {what} temperature can't be above the highest.")
    return a, b


def normalise(facts: dict) -> dict:
    """What a label says (a reader's answer or the owner's words), cleaned into spool fields. `color_hex`
    and `weight_g` are accepted for `color` and `total_g`. A blank or 0 means the label doesn't say."""
    raw_material = " ".join(str(facts.get("material") or "").split())[:20]
    material = material_type(raw_material)
    color_name = " ".join(str(facts.get("color_name") or "").split())[:40]
    diameter = facts.get("diameter_mm")
    if not _blank(diameter):
        try:
            diameter = float(diameter)
        except (TypeError, ValueError):
            raise PrinterError("The filament diameter must be a number.") from None
        if abs(diameter - DIAMETER_MM) > 0.05:
            raise PrinterError(f"This spool is {diameter:g} mm filament, and the printer takes 1.75 mm only.")
    weight = facts.get("total_g", facts.get("weight_g"))
    try:
        total = 1000.0 if _blank(weight) else float(weight)
    except (TypeError, ValueError):
        raise PrinterError("The spool's weight must be a number.") from None
    if not 1 <= total <= 10000:
        raise PrinterError("The spool's weight must be from 1 to 10000 g.")
    nozzle_min, nozzle_max = _range(facts, "nozzle_min", "nozzle_max", 150, 350, "nozzle")
    bed_min, bed_max = _range(facts, "bed_min", "bed_max", 0, 120, "bed")
    name = " ".join(str(facts.get("name") or "").split())[:60] or \
        " ".join(x for x in (raw_material or material, color_name) if x)[:60]
    return {"material": material, "color": _color(facts.get("color", facts.get("color_hex"))),
            "color_name": color_name, "brand": " ".join(str(facts.get("brand") or "").split())[:40],
            "name": name, "total_g": total, "diameter_mm": DIAMETER_MM,
            "nozzle_min": nozzle_min, "nozzle_max": nozzle_max, "bed_min": bed_min, "bed_max": bed_max}


def profile_for(material: str, brand: str = "", model=printers.A1) -> dict:
    """The Bambu Studio filament profile to slice a spool with, and the printer's tray_info_idx for it
    (Studio's own filament_id when its profiles are installed, else the fixed table). "Other" has
    neither: nothing is known to slice or set for it."""
    kind = material_type(material)
    if kind == "Other":
        return {"profile": None, "tray_info_idx": None}
    generic = (f"Generic {kind}", GENERIC_IDS[kind])
    wanted = BAMBU[kind] if " ".join(str(brand).lower().split()) == "bambu lab" else generic
    if not slicer.PROFILES.is_dir():
        return {"profile": wanted[0], "tray_info_idx": wanted[1]}
    for name, fallback in (wanted, generic):
        try:
            flat = slicer.flatten("filament", slicer.filament_profile(name, slicer.NOZZLE, model), slicer.load_profile)
        except (PrinterError, OSError, ValueError, KeyError):
            continue
        return {"profile": name, "tray_info_idx": str(flat.get("filament_id") or fallback)}
    return {"profile": generic[0], "tray_info_idx": generic[1]}


def printer_setting(spool: dict, model=printers.A1) -> dict:
    """What to send the printer for this spool: the arguments of Printer.set_external_filament. Works
    on a stored spool too (its material may be old free text, and it may have no temperatures)."""
    kind = material_type(spool.get("material"))
    if kind == "Other":
        raise PrinterError("The printer can only be set for a known type (PLA, PETG, TPU, ABS, ASA, PLA-CF "
                           "or PETG-CF), and this spool's is Other. Set it on the printer's screen.")
    low, high = FILAMENT_NOZZLE[kind]
    return {"tray_type": kind, "color": _color(spool.get("color")),
            "nozzle_min": spool.get("nozzle_min") or low, "nozzle_max": spool.get("nozzle_max") or high,
            "tray_info_idx": profile_for(kind, spool.get("brand") or "", model)["tray_info_idx"]}


def fit_temps(profile: dict, spool: dict, bed_type: str, keep: frozenset = frozenset()) -> tuple[dict, list]:
    """The flattened filament profile with its temperatures moved into the spool's printed ranges, and a
    plain note for each one moved. Only when the spool's type is the profile's: a PLA spool's range
    says nothing about a PETG slice. Values already in range are untouched; Bambu's list-of-strings
    shape is kept. Keys in `keep` (explicitly requested temperatures) are never moved."""
    kind = profile.get("filament_type")
    if material_type(kind[0] if isinstance(kind, list) and kind else kind) != material_type(spool.get("material")):
        return profile, []
    out, notes = dict(profile), []
    plate = BED_KEYS.get(bed_type)
    for keys, low, high, what in (
            (("nozzle_temperature", "nozzle_temperature_initial_layer"), spool.get("nozzle_min"),
             spool.get("nozzle_max"), "nozzle"),
            ((plate, f"{plate}_initial_layer") if plate else (), spool.get("bed_min"), spool.get("bed_max"), "bed")):
        if low is None or high is None:
            continue
        for key in keys:
            if key not in out or key in keep:
                continue
            value = out[key]
            items = value if isinstance(value, list) else [value]
            fitted = []
            for item in items:
                try:
                    number = float(item)
                except (TypeError, ValueError):
                    fitted.append(item)
                    continue
                clamped = min(max(number, low), high)
                fitted.append(item if clamped == number else str(int(clamped)))
            if fitted != items:
                out[key] = fitted if isinstance(value, list) else fitted[0]
                notes.append(f"{key.replace('_', ' ')} {', '.join(map(str, items))} -> {', '.join(fitted)} "
                             f"to stay inside the spool's {what} range of {low}-{high} C.")
    return out, notes


def _first(value):
    return value[0] if isinstance(value, list) and value else value


def slice_temps(profile: dict | None, spool: dict | None, bed_type: str, nozzle_temp: int = 0,
                bed_temp: int = 0) -> tuple[dict, list, dict | None]:
    """(filament-profile overrides, notes, temperatures used) for one slice.

    A requested nozzle_temp / bed_temp (0 = the profile's own) replaces the profile's keys and is refused
    outside preflight's hard range for the filament type, so a file start_print would reject is never made.
    Outside the loaded spool's printed range but inside that hard range it is allowed, and a note says so.
    The spool's range then moves only what was not requested. `used` is what the slice will print at."""
    requested = {"nozzle": nozzle_temp, "bed": bed_temp}
    if (nozzle_temp or bed_temp) and profile is None:
        raise PrinterError("Couldn't read the filament profile, so the requested temperatures can't be checked.")
    if profile is None:
        return {}, [], None
    overrides = slicer.temperature_overrides(profile, nozzle_temp, bed_temp, bed_type)   # validates the ints too
    notes: list = []
    kind = str(_first(profile.get("filament_type")) or "").upper()
    if overrides:
        ranges = {"nozzle": preflight.NOZZLE_RANGES.get(kind), "bed": preflight.BED_RANGES.get(kind)}
        for what, value in requested.items():
            if not value:
                continue
            if ranges[what] is None:
                raise PrinterError(f"No safe temperature ranges are set for {kind or 'this filament'}, so "
                                   f"{what}_temp can't be set. Nothing was sliced.")
            low, high = ranges[what]
            if not low <= value <= high:
                raise PrinterError(f"{what}_temp {value} C is outside the safe range for {kind} ({low}-{high} C), "
                                   "which start_print requires. Nothing was sliced.")
    same = bool(spool) and material_type(_first(profile.get("filament_type"))) == material_type(spool.get("material"))
    if same:
        for what, value in requested.items():
            low, high = spool.get(f"{what}_min"), spool.get(f"{what}_max")
            if value and low is not None and high is not None and not low <= value <= high:
                notes.append(f"{what} {value} C is outside the loaded spool's printed range of {low}-{high} C; "
                             "used as requested (inside the safe range for the type).")
    if spool:
        fitted, fit_notes = fit_temps({**profile, **overrides}, spool, bed_type, frozenset(overrides))
        overrides = {**{k: v for k, v in fitted.items() if profile.get(k) != v and k not in overrides}, **overrides}
        notes += fit_notes
    final = {**profile, **overrides}
    plate = slicer.BED_TEMP_KEYS.get(bed_type)
    used = {"nozzle_c": _first(final.get("nozzle_temperature")),
            "nozzle_first_layer_c": _first(final.get("nozzle_temperature_initial_layer")),
            "bed_c": _first(final.get(plate)) if plate else None,
            "bed_first_layer_c": _first(final.get(f"{plate}_initial_layer")) if plate else None}
    return overrides, notes, used


class PrinterBusy(PrinterError):
    """A print is running: the printer's filament must not be changed."""


def _check_idle(printer) -> None:
    if printer.snapshot_state().get("gcode_state") in BUSY:
        raise PrinterBusy("A print is running, so the printer's filament can't be changed now. "
                           "Wait until it has finished.")


def _set_printer(printer, spool: dict, slot: str = "Ext") -> str:
    """Send the spool's facts to the printer's `slot`. The external spool also works on a printer object
    that only has the older set_external_filament (the A1's, and test fakes)."""
    setting = printer_setting(spool, getattr(printer, "model", printers.A1))
    if hasattr(printer, "set_tray_filament"):
        return printer.set_tray_filament(slot, **setting)
    if slot == "Ext":
        return printer.set_external_filament(**setting)
    raise PrinterError("This printer can't set an AMS slot from here. Set it on the printer's screen.")


def add_spool(lib, printer, facts: dict, loaded: bool = False, set_printer: bool = False,
              slot: str = "Ext") -> str:
    """Add a spool from label facts. With `set_printer` (only for a spool going on now) the printer's
    `slot` (the external spool, or an AMS slot "A1".."D4") is set too; if that step fails, or the
    printer can't be reached to check it is idle, the spool is still added and the message says the
    printer wasn't set. `loaded` means "going on the printer now": the spool is then recorded in `slot`.
    A running print (PrinterBusy) refuses the whole request: nothing is changed."""
    slot = slot_label(slot)
    if set_printer and not loaded:
        raise PrinterError("Setting the printer is for the spool going on it now: mark it as loaded now too.")
    spool = normalise(facts)
    unreachable = ""
    if set_printer:
        try:
            _check_idle(printer)
        except PrinterBusy:
            raise
        except PrinterError as e:       # can't tell whether it is printing: add the spool, leave the printer
            unreachable, set_printer = str(e), False
    where = {} if slot == "Ext" else {"slot": slot if loaded else None}    # an AMS spool is not "the loaded one"
    lib.spool({"action": "add", **{k: v for k, v in spool.items() if v is not None}, "loaded": loaded, **where})
    message = "Spool added."
    if unreachable:
        message += f" The printer was not set: {unreachable}"
    if set_printer:
        try:
            message += " " + _set_printer(printer, spool, slot)
        except PrinterError as e:
            message += f" The printer was not set: {e}"
    return message


def set_spool_on_printer(lib, printer, spool_id: str, slot: str = "Ext") -> str:
    """Set the printer's `slot` (the external spool, or an AMS slot "A1".."D4") from a stored spool, and
    record that spool as being there. The stored record's facts are left as they are."""
    slot = slot_label(slot)
    spool = lib.get(spool_id)
    if spool is None:
        raise PrinterError("No such spool.")
    _check_idle(printer)
    message = _set_printer(printer, spool, slot)
    name = spool.get("name") or spool.get("material")
    if slot == "Ext":
        lib.spool({"action": "load", "id": spool_id})
        return f"{name} is now the loaded spool. {message}"
    lib.put_in_slot(spool_id, slot)
    return f"{name} is now in {slot}. {message}"
