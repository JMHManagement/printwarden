"""The printer models this program knows, in one table.

Each value comes from Bambu Studio's own files (checked in Studio 02.09.00.74): `printers/<id>.json`
(model id, serial prefix, what the printer can do), `profiles/BBL/machine/Bambu Lab <name>.json` and the
machine profiles' start G-code templates (the first line of the start G-code, the nozzles). Where a model
differs from the A1 the difference is a field here, so the safety checks (preflight.py), slicing
(slicer.py) and the start command (bambu.py) all read one place.

A new model is a new row, but only after its values are read from Bambu's files and it has been tried on
the hardware: see docs/development.md.
"""
import re
from dataclasses import dataclass


class UnknownModel(ValueError):
    """A printer_model setting that isn't one of the supported models, or contradicts the serial number."""


# Bambu Studio's curr_bed_type values (PrintConfig.cpp). Neither model's machine model JSON
# ("Bambu Lab A1.json", "Bambu Lab P1S.json") has a not_support_bed_type, so both offer all five.
# The first is the plate the printer ships with ("default_bed_type"), and the default here.
BED_TYPES = ("Textured PEI Plate", "Cool Plate", "Engineering Plate", "High Temp Plate", "Supertack Plate")
NOZZLES = (0.2, 0.4, 0.6, 0.8)          # both models' machine model JSON: "nozzle_diameter": "0.4;0.2;0.6;0.8"


@dataclass(frozen=True)
class PrinterModel:
    key: str                  # the `printer_model` setting
    name: str                 # Bambu's display name, and `printer_model` in a sliced file's project settings
    model_id: str             # Bambu's model id: printers/<id>.json, the SSDP DevModel, slice_info's printer_model_id
    serial_prefix: str        # first characters of the serial number (`sn_prefix` in printers/<id>.json)
    start_gcode: re.Pattern   # the first line of Bambu's start G-code for it; the other models' must not match
    machine: str              # the machine profile's name, {n} = the nozzle in mm
    process_suffix: str       # what follows a quality's name in Bambu's file names (0.4 mm nozzle)
    filament_by_suffix: bool  # filament files are "<name><suffix>" (A1); else found by the machines they list
    nozzles: tuple = NOZZLES
    bed_types: tuple = BED_TYPES
    camera: str = "jpeg-6000"  # liveview "local" in printers/<id>.json: JPEG frames over TLS on port 6000
    flow_calibration: bool = True    # printers/<id>.json support_flow_calibration; the start command's flow_cali
    # Whether the model takes an AMS (the four-slot Automatic Material System): printers/<id>.json `use_ams_type`
    # "generic" and `support_ams_humidity` (C12, the P1S: both). The A1's use_ams_type is "f1", the AMS lite, a
    # different unit this program doesn't support, so the A1 stays False.
    ams: bool = False
    # What the failure watcher's prompts say about the machine (watcher.prompt_for): what it looks like and
    # how it moves, where the built-in camera sits, and the sentence about the plate that goes with the
    # slicer file's description of the job. The A1's are the words its prompt was tuned on, so don't reword them.
    machine_description: str = ""
    camera_view: str = ""
    bed_note: str = ""
    # Bambu's "authorization control" makes the printer refuse start, pause and stop from other software unless
    # it is in LAN-only mode with Developer Mode on. `auth_firmware` is the first firmware that has it;
    # `last_open_firmware` is the version to go back to for software like this to work in normal (cloud) mode.
    # The A1's boundary is what this program was tested against (01.04.00.00 works; 01.05+ asks for the
    # control). The P1S's comes from Bambu forum reports (01.08.02.00 introduced it), not from Bambu or from
    # a P1S here: check it against Bambu's release notes before relying on it.
    last_open_firmware: str = ""
    auth_firmware: str = ""
    # The owner's own notes about their room (config `watch_room_notes`), for the watcher's prompts only; empty
    # in the table. connect() and the judges make their copy with with_room_notes().
    room_notes: str = ""

    def machine_name(self, nozzle: float) -> str:
        return self.machine.format(n=f"{nozzle:g}")


# Bambu's A1 start G-code begins ";===== machine: A1 ====". The A1 mini's reads "machine: A1 mini", so a
# plain "contains ';===== machine: A1'" would let the A1 mini's through.
A1 = PrinterModel(
    key="A1", name="Bambu Lab A1", model_id="N2S", serial_prefix="039",
    start_gcode=re.compile(r";===== machine: A1 =+\s*$"),
    machine="Bambu Lab A1 {n} nozzle", process_suffix=" @BBL A1", filament_by_suffix=True,
    last_open_firmware="01.04.00.00", auth_firmware="01.05.00.00",
    machine_description="The A1 has an open frame. The bed slides front to back. The toolhead (a white box with a round orange-and-black dial on its face, a grey lower part with an orange warning label, and the nozzle underneath) slides left and right on a horizontal gantry, and the gantry rises as the print grows. The nozzle is therefore always at the top of whatever is being printed. The plate is textured PEI: dark, speckled brown, gold and black, and it glitters under <<lamp>>. There is one spool and no wipe tower unless the job description says so.",
    camera_view="low, almost level with the plate, wide-angle and soft. The plate is a thin dark wedge and parts are seen from the side. This is the best view for height, for anything sticking up or hanging in the air, and for the gap between the nozzle and the part. It is poor for position on the plate.",
    bed_note=("Positions are on the plate. The plate moves front to back, so a part's place in the picture "
              "shifts between shots."))

# The P1S's reads ";===== machine: P1S-0.4 ====" (the nozzle is part of it: Studio 02.09's "Bambu Lab P1S <n>
# nozzle template machine_start_gcode.json"). The optional "-<nozzle>" lets a file from a Studio that wrote
# plain "P1S" through; the P1P's reads "P1P-0.4" and never matches. Its quality presets are the X1 Carbon's
# ("0.20mm Standard @BBL X1C"), shared with the P1P and X1, so a preset counts only if it lists the P1S's
# machine as compatible; filaments are found the same way (no common suffix: "Generic PLA",
# "Generic PLA @0.2 nozzle", "Bambu PLA Basic @BBL P1S 0.4 nozzle"). printers/C12.json says the P1S has no
# flow calibration.
P1S = PrinterModel(
    key="P1S", name="Bambu Lab P1S", model_id="C12", serial_prefix="01P",
    start_gcode=re.compile(r";===== machine: P1S(?:-\d(?:\.\d)?)? =+\s*$"),
    machine="Bambu Lab P1S {n} nozzle", process_suffix=" @BBL X1C", filament_by_suffix=False,
    flow_calibration=False, ams=True, last_open_firmware="01.08.01.00", auth_firmware="01.08.02.00",
    machine_description=(
        "The P1S is an enclosed CoreXY printer: a box with a glass door at the front and a glass lid, so every "
        "picture is taken inside the box or through glass. The bed moves only up and down: it never slides "
        "forward and back or sideways, and it lowers a little with every layer. The toolhead (the nozzle with its "
        "fan housing) moves left and right and front to back on the gantry, at one fixed height, so the nozzle is "
        "always at the top of whatever is being printed, and the gap between the nozzle and the plate grows as the "
        "part gets taller. An auxiliary part-cooling fan sits on the left side of the chamber. The plate is usually "
        "textured PEI: dark and speckled. There is one spool and no wipe tower unless the job description says so."),
    camera_view=(
        "the built-in camera sits in the front-left upper corner inside the chamber, looking down across the "
        "bed toward the back right. The plate is seen from above at an angle, so near parts look larger and the "
        "back of the plate looks compressed; the whole plate and the toolhead are usually in view. This is the best "
        "view for where things are on the plate, for plastic lying where it should not be, and for where the "
        "toolhead is. It is poor for height: judge how tall the part is by comparing it with the nozzle."),
    bed_note=("Positions are on the plate. The plate never moves sideways or front to back, so a part keeps its "
              "place in the picture; it only sinks lower as the bed lowers with each layer."))

MODELS = {m.key: m for m in (A1, P1S)}


def with_room_notes(model: PrinterModel, notes: str) -> PrinterModel:
    """This model carrying the owner's room notes (config `watch_room_notes`, see watcher.room_slots)."""
    import dataclasses
    return dataclasses.replace(model, room_notes=notes or "") if notes else model


FIRMWARE = re.compile(r"\d+(?:\.\d+){3}")        # Bambu's four-part version, e.g. 01.08.02.00


def _firmware_key(version) -> tuple | None:
    version = version.strip() if isinstance(version, str) else ""
    return tuple(int(n) for n in version.split(".")) if FIRMWARE.fullmatch(version) else None


def has_authorization_control(model: PrinterModel, version) -> bool | None:
    """Whether firmware `version` is at or past the model's first firmware with authorization control (so it
    may refuse start, pause and stop from other software); None when the version is missing or not a Bambu
    version number. Compared as numbers: 01.10 is after 01.9."""
    have, boundary = _firmware_key(version), _firmware_key(model.auth_firmware)
    return None if have is None or boundary is None else have >= boundary


def by_model_id(model_id: str) -> PrinterModel | None:
    """The model whose Bambu id this is (what a printer announces as its DevModel), else None."""
    return next((m for m in MODELS.values() if m.model_id == (model_id or "").strip().upper()), None)


def by_serial(serial: str) -> PrinterModel | None:
    """The model a serial number's prefix names, else None (a model not in the table, or no serial)."""
    serial = (serial or "").strip().upper()
    return next((m for m in MODELS.values() if serial.startswith(m.serial_prefix)), None)


# Serial prefixes (sn_prefix in printers/<id>.json, from Bambu Studio 02.09) of Bambu models PrintWarden does not support, only to name them in a refusal.
OTHER_BAMBU_MODELS = {"030": "A1 mini", "01S": "P1P", "00M": "X1C", "00W": "X1", "03W": "X1E", "094": "H2D", "093": "H2S", "22E": "P2S"}


def unsupported(serial: str) -> str | None:
    """A warning when a serial number's prefix names no model in the table (an A1 mini, P1P, X1 Carbon...), else
    None. The model setting falls back to the A1 for a serial it can't place, which would run the A1's checks on
    a printer with a different bed and start G-code; so setup says so instead. A missing serial is not a warning
    (it is asked for separately)."""
    if not (serial or "").strip() or by_serial(serial) is not None:
        return None
    names = " and ".join(MODELS)
    other = next((name for prefix, name in OTHER_BAMBU_MODELS.items() if serial.strip().upper().startswith(prefix)), None)
    what = f"Bambu Lab {other}, which" if other else "printer"
    return (f"This looks like a {what} PrintWarden doesn't support yet (only {names}): its serial number "
            f"starts with {serial.strip()[:3].upper()}, and the {names} start with "
            + " and ".join(m.serial_prefix for m in MODELS.values()) + ".")


def detect(model_id: str = "", serial: str = "") -> PrinterModel | None:
    """What a printer announced about itself (SSDP DevModel, serial number) names: the id first, then the
    serial prefix; None if neither is a model in the table."""
    return by_model_id(model_id) or by_serial(serial)


def choose(configured: str = "", serial: str = "") -> PrinterModel:
    """The model to use. The `printer_model` setting wins; with none, the serial number's prefix if it is
    a known model, else the A1 (every config from before this setting existed was an A1). A setting that
    names a model the serial number contradicts is refused: running the A1's checks on a P1S, or the
    reverse, is what the file checks exist to prevent."""
    configured = (configured or "").strip()
    if configured:
        model = next((m for m in MODELS.values() if m.key.lower() == configured.lower()), None)
        if model is None:
            raise UnknownModel(f"printer_model is {configured!r}, but only {' and '.join(MODELS)} are supported.")
        seen = by_serial(serial)
        if seen is not None and seen is not model:
            raise UnknownModel(f"printer_model is {model.key}, but the serial number looks like a {seen.key}'s. "
                               "Fix printer_model in config.toml (or the serial number), then start again.")
        return model
    return by_serial(serial) or A1
