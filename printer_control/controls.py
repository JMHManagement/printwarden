"""The dashboard's printer controls beyond pause/resume/stop: speed level, part-cooling fan,
preheat and cooldown. Each one checks the printer's state first and builds its own G-code from
fixed numbers, so nothing typed on the page reaches the printer as G-code."""
from .bambu import PrinterError
from .preflight import BED_RANGES, NOZZLE_RANGES
from .state import ACTIVE_STATES, READY_STATES, SPEED_NAMES, in_use

SPEED_LEVELS = {name: level for level, name in SPEED_NAMES.items()}
# Preheat targets, each inside preflight's safe ranges for the material on the Textured PEI Plate.
PRESETS = {"PLA": (220, 55), "PETG": (250, 70), "TPU": (225, 35)}
for _m, (_n, _b) in PRESETS.items():       # a preset outside the checked ranges is a bug here
    assert NOZZLE_RANGES[_m][0] <= _n <= NOZZLE_RANGES[_m][1] and BED_RANGES[_m][0] <= _b <= BED_RANGES[_m][1]


def fan_percent(state: dict) -> int | None:
    """The part-cooling fan as a percentage. The A1 reports it in steps of 0-15."""
    raw = state.get("cooling_fan_speed")
    try:
        return round(int(raw) / 15 * 100)
    except (TypeError, ValueError):
        return None


def set_speed(printer, name: str) -> str:
    level = SPEED_LEVELS.get(str(name).lower())
    if level is None:
        raise PrinterError(f"Unknown speed {name!r}: use {', '.join(SPEED_LEVELS)}.")
    if printer.snapshot_state(max_age=5).get("gcode_state") not in ("RUNNING", "PAUSE", "PREPARE"):
        raise PrinterError("Speed can only be changed during a print.")
    printer.set_speed(level)
    return f"Speed set to {SPEED_NAMES[level]}."


def set_fan(printer, percent) -> str:
    try:
        percent = int(percent)
    except (TypeError, ValueError):
        raise PrinterError("The fan speed must be a number from 0 to 100.") from None
    if not 0 <= percent <= 100:
        raise PrinterError("The fan speed must be from 0 to 100.")
    printer.gcode(f"M106 P1 S{round(percent * 255 / 100)}")
    return f"Part fan set to {percent} %."


def _idle(printer) -> None:
    gcode_state = printer.snapshot_state(max_age=5).get("gcode_state")
    if gcode_state not in READY_STATES:
        raise PrinterError(f"Only while the printer is idle (it is {gcode_state or 'in an unknown state'}).")


def preheat(printer, material: str) -> str:
    material = str(material).upper()
    if material not in PRESETS:
        raise PrinterError(f"No preheat preset for {material!r}: use {', '.join(PRESETS)}.")
    _idle(printer)
    nozzle, bed = PRESETS[material]
    printer.gcode(f"M140 S{bed}")
    printer.gcode(f"M104 S{nozzle}")
    return f"Heating for {material}: nozzle {nozzle} °C, bed {bed} °C."


def cooldown(printer) -> str:
    _idle(printer)
    printer.gcode("M104 S0")
    printer.gcode("M140 S0")
    return "Heaters off."


# ---------- files on the printer's card ----------
FILE_KINDS = (".gcode.3mf", ".3mf", ".gcode")      # the printable kinds; .gcode.3mf before .3mf
NAME_PUNCTUATION = " ._-()+&[]#@!'"


def _file_name(name) -> str:
    """A plain name of a printable file, or ValueError. No paths, quotes, commas or line breaks."""
    name = str(name or "")
    ok = (0 < len(name) <= 100 and name == name.strip() and name[0] not in ".-"
          and all(c.isalnum() or c in NAME_PUNCTUATION for c in name)
          and name.lower().endswith(FILE_KINDS) and len(name) > len(_kind(name)))
    if not ok:
        raise ValueError(f"{name[:40]!r} isn't a plain printable file name (letters, digits, spaces and "
                         "._-()+&[]#@!' only, ending in .3mf, .gcode or .gcode.3mf).")
    return name


def _kind(name: str) -> str:
    return next((k for k in FILE_KINDS if name.lower().endswith(k)), "")


def _on_card(printer, name: str) -> list:
    files = printer.list_files()
    if name not in files:
        raise ValueError(f"{name!r} isn't on the printer's card.")
    return files


def _not_printing(printer, files: list, *names: str) -> None:
    """Refuse while the printer is busy with any of `names` (compared without regard to capitals,
    as the card's file system does), or with a job that can't be matched to a file on the card at
    all: then nothing says which file is the running one."""
    state = printer.snapshot_state(max_age=1)
    if state.get("gcode_state") not in ACTIVE_STATES:
        return
    same = {n.casefold() for n in names}
    mine = [f for f in files if f.casefold() in same] or list(names)
    if any(in_use(state, f) for f in mine):
        raise PrinterError(f"{names[0]} is printing, about to print or paused: wait until it is done.")
    if not any(in_use(state, f) for f in files):
        raise PrinterError("The printer is busy with a job that can't be matched to a file on its card, "
                           "so files can't be changed now. Wait until it is done.")


def delete_file(printer, name: str) -> str:
    """Delete a file on the card. Never the one being printed, and only a file the printer lists."""
    name = _file_name(name)
    files = _on_card(printer, name)
    _not_printing(printer, files, name)
    printer.delete_file(name)
    return f"Deleted {name} from the printer."


def rename_file(printer, old: str, new: str) -> str:
    """Rename a file on the card, keeping its kind (a sliced .gcode.3mf stays one) and never over
    another file or the one being printed."""
    old, new = _file_name(old), _file_name(new)
    if _kind(old).lower() != _kind(new).lower():
        raise ValueError(f"The new name must end in {_kind(old)} like the old one.")
    files = _on_card(printer, old)
    if new.casefold() in {f.casefold() for f in files}:
        if new.casefold() == old.casefold():
            raise ValueError("That is the same name apart from capital letters: choose another.")
        raise ValueError(f"{new!r} already exists on the printer (the card ignores capitals).")
    _not_printing(printer, files, old, new)
    printer.rename_file(old, new)
    return f"Renamed {old} to {new}."
