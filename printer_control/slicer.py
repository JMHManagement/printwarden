"""Slices models with Bambu Studio's command line, using its own built-in profiles for the printer model
(printers.py: the A1 by default, or the P1S).

Bambu Studio's command line wants complete settings files, but the profiles it ships are layered
(each says which parent it `inherits` from and which template files it `include`s). `flatten`
resolves those layers into one complete file per printer / quality / filament. Verified with
Bambu Studio 02.09.01.70 on the server (no display needed; it only fails to draw a thumbnail).
"""
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import printers, procutil
from .bambu import PrinterError
from .printers import A1, PrinterModel
from .procutil import no_window

LINUX_STUDIO = Path("/opt/bambu-studio/squashfs-root")     # where the server install unpacks the AppImage


def studio_command(root: Path, platform: str = sys.platform) -> Path:
    """The program inside a Bambu Studio folder: bambu-studio.exe in a Windows install, AppRun in an unpacked AppImage."""
    return root / ("bambu-studio.exe" if platform == "win32" else "AppRun")


def studio_candidates(platform: str = sys.platform, env=os.environ, home: Path | None = None) -> list[Path]:
    """Where Bambu Studio's folder (the one with its program and resources/profiles) is usually found, best first.
    PRINTWARDEN_STUDIO names it explicitly. On Linux it has to be an unpacked AppImage (`./Bambu_Studio*.AppImage
    --appimage-extract` makes a squashfs-root folder): the profiles are inside the AppImage and can't be read from it."""
    home = home or Path.home()
    found = [Path(env["PRINTWARDEN_STUDIO"])] if env.get("PRINTWARDEN_STUDIO") else []
    if platform == "win32":
        for var, default in (("ProgramFiles", "C:/Program Files"), ("ProgramW6432", ""), ("ProgramFiles(x86)", ""),
                             ("LOCALAPPDATA", "")):
            base = env.get(var) or default
            if base:
                found.append(Path(base) / ("Programs" if var == "LOCALAPPDATA" else "") / "Bambu Studio")
    else:
        found += [LINUX_STUDIO, Path("/opt/BambuStudio/squashfs-root"), home / "bambu-studio" / "squashfs-root",
                  home / "BambuStudio" / "squashfs-root", home / ".local" / "share" / "bambu-studio" / "squashfs-root",
                  home / ".local" / "share" / "printwarden" / "bambu-studio" / "squashfs-root"]
    return found


def find_studio(platform: str = sys.platform, env=os.environ, home: Path | None = None, exists=Path.is_file) -> Path | None:
    """The first candidate folder that holds Bambu Studio's program, or None."""
    for root in studio_candidates(platform, env, home):
        if exists(studio_command(root, platform)):
            return root
    return None


STUDIO = find_studio() or LINUX_STUDIO          # found once, when the program starts
# The most memory (GB) one Bambu Studio run, with everything it starts, may use before it is stopped (config.toml
# `slicer_memory_gb`): a number, 0 for no cap, or "auto" (the default: half this computer's memory, worked out when a
# slice runs, 8 GB if that can't be read). A two-filament slice once used all of a 64 GB PC's memory and its page file
# and took the PC down, so the cap is on by default. Windows only: elsewhere procutil.run_capped is a plain run.
memory_gb: float | str = procutil.AUTO


def configure(gb) -> None:
    """Set the memory cap from the config at start-up: a number of GB (0 = no cap) or "auto"; anything else is auto."""
    global memory_gb
    memory_gb = procutil.normalize_memory_setting(gb)
PROFILES = STUDIO / "resources" / "profiles" / "BBL"
STUDIO_URL = "https://bambulab.com/en/download/studio"


def studio_missing_message(platform: str = sys.platform) -> str:
    """What to say when slicing is asked for and Bambu Studio isn't here: everything else works without it."""
    how = ("Install it from " + STUDIO_URL + " (the default folder is found by itself), then restart PrintWarden."
           if platform == "win32" else
           "Download its AppImage from " + STUDIO_URL + ", unpack it (`./Bambu_Studio*.AppImage --appimage-extract`) "
           "into ~/bambu-studio so that ~/bambu-studio/squashfs-root exists, then restart PrintWarden "
           "(or set PRINTWARDEN_STUDIO to the squashfs-root folder).")
    return ("Slicing needs Bambu Studio, which isn't installed on this computer. " + how +
            " Everything else works without it; or slice in Bambu Studio yourself and upload the .gcode.3mf with New job.")
NOZZLE = 0.4                                  # mm: the nozzle assumed when the printer can't be asked
# Bambu ships profiles for these nozzles, on both models. Each has its own machine profile ("Bambu Lab A1
# 0.6 nozzle", which inherits the 0.4's start/end G-code and so is the real one), quality presets named
# "<layer>mm <name><suffix> <n> nozzle" (the 0.4's have no nozzle in the name; the suffix is the model's
# process_suffix: " @BBL A1", or " @BBL X1C" for the P1S) and a Standard preset that is the default quality
# for that nozzle (checked in Studio 02.09: the same four for the A1 and the P1S).
DEFAULT_QUALITY = {0.2: "0.10mm Standard", 0.4: "0.20mm Standard", 0.6: "0.30mm Standard",
                   0.8: "0.40mm Standard"}
MODEL_TYPES = (".stl", ".3mf", ".step", ".stp", ".obj")
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
META = ("name", "type", "instantiation", "setting_id", "filament_id", "from")

# The settings Claude may change per print, each with the values Bambu Studio accepts.
SUPPORTS = {"off": {"enable_support": "0"},
            "on": {"enable_support": "1", "support_type": "tree(auto)"},
            "buildplate_only": {"enable_support": "1", "support_type": "tree(auto)",
                                "support_on_build_plate_only": "1"}}
SUPPORTS.update({
    "normal": {"enable_support": "1", "support_type": "normal(auto)"},
    "normal_buildplate_only": {"enable_support": "1", "support_type": "normal(auto)",
                               "support_on_build_plate_only": "1"}})
BRIMS = {"auto": "auto_brim", "none": "no_brim", "outer": "outer_only"}
# The plates Bambu Studio offers (curr_bed_type values), all of them on both models (printers.py). The
# first is the plate on the printer, and the default.
BED_TYPES = printers.BED_TYPES
DEFAULT_BED = BED_TYPES[0]


def check_nozzle(fitted: float | None, model: PrinterModel = A1) -> float:
    """The nozzle to slice for: what the printer reports, if Bambu has profiles for the model with it.
    Refuses any other size. None (the printer couldn't be asked) gives the 0.4 and start_print checks
    the file against the printer."""
    if fitted is None:
        return NOZZLE
    for known in model.nozzles:
        if abs(fitted - known) <= 0.001:
            return known
    raise PrinterError(f"The printer reports a {fitted:g} mm nozzle, but Bambu Studio has {model.key} profiles "
                       f"only for {', '.join(f'{n:g}' for n in model.nozzles)} mm. Not sliced.")


def machine_name(nozzle: float = NOZZLE, model: PrinterModel = A1) -> str:
    return model.machine_name(nozzle)


def suffix(nozzle: float = NOZZLE, model: PrinterModel = A1) -> str:
    """What follows a quality or filament name in Bambu's file names for this nozzle."""
    base = model.process_suffix
    return base if abs(nozzle - NOZZLE) < 0.001 else f"{base} {nozzle:g} nozzle"


def default_quality(nozzle: float = NOZZLE, model: PrinterModel = A1) -> str:
    return DEFAULT_QUALITY[nozzle]


def safe_name(name: str) -> str:
    """A filename that can't climb out of its folder or confuse a shell or the printer."""
    cleaned = SAFE_NAME.sub("_", Path(name.replace("\\", "/")).name).strip("._")
    if not cleaned:
        raise PrinterError("That file name has no usable characters.")
    return cleaned[:120]


def flatten(kind: str, name: str, load, _seen: tuple = ()) -> dict:
    """One complete settings dict for a layered profile. `load(kind, name)` returns a profile's
    JSON. Order: parent first, then included templates, then the profile's own values on top."""
    if name in _seen:
        raise PrinterError(f"Profile {name!r} inherits from itself.")
    data = load(kind, name)
    merged = flatten(kind, data["inherits"], load, (*_seen, name)) if data.get("inherits") else {}
    for template in data.get("include") or []:
        merged.update({k: v for k, v in load(kind, template).items() if k not in META})
    merged.update(data)
    merged.pop("inherits", None)
    merged.pop("include", None)
    return merged


def load_profile(kind: str, name: str) -> dict:
    path = PROFILES / kind / f"{name}.json"
    if not path.is_file():
        raise PrinterError(f"Bambu Studio has no {kind} profile called {name!r}.")
    return json.loads(path.read_text(encoding="utf-8"))


def _lists(path: Path, machine: str) -> bool:
    """Whether a profile file names this machine among its compatible printers."""
    try:
        return machine in json.loads(path.read_text(encoding="utf-8")).get("compatible_printers", [])
    except (OSError, ValueError):
        return False


def _compatible_filaments(nozzle: float, model: PrinterModel) -> dict[str, list[str]]:
    """For a model whose filament files have no common suffix (the P1S: "Generic PLA", "Generic PLA @0.2
    nozzle", "Bambu PLA Basic @BBL P1S 0.4 nozzle"): each filament's name (the file name up to its first
    " @") and the files that list this nozzle's machine, the model's own ones first."""
    machine, found = model.machine_name(nozzle), {}
    for p in sorted((PROFILES / "filament").glob("*.json")):
        if _lists(p, machine):
            found.setdefault(p.stem.split(" @")[0], []).append(p.stem)
    for files in found.values():
        files.sort(key=lambda stem: (f" {model.key}" not in stem, stem))
    return found


def available(kind: str, nozzle: float = NOZZLE, model: PrinterModel = A1) -> list[str]:
    """Profile names usable on this printer with this nozzle, without the ' @BBL ...' suffix. The A1
    has a file per name and nozzle ("<name> @BBL A1 <n> nozzle"); a filament with no profile of its own for
    the nozzle counts if the base A1 one lists the nozzle's machine as compatible (Bambu's PETG and PLA do
    for 0.4, 0.6 and 0.8). The P1S borrows the X1 Carbon's quality presets, so a preset counts only if its
    file lists the P1S's machine, and its filaments are found by that too."""
    folder, tail = PROFILES / kind, suffix(nozzle, model)
    machine = model.machine_name(nozzle)
    if not model.filament_by_suffix and kind == "filament":
        return sorted(_compatible_filaments(nozzle, model))
    names = {p.stem[:-len(tail)] for p in folder.glob(f"*{tail}.json")
             if model.filament_by_suffix or _lists(p, machine)}
    base = model.process_suffix
    if kind == "filament" and tail != base:
        for p in folder.glob(f"*{base}.json"):
            if _lists(p, machine):
                names.add(p.stem[:-len(base)])
    return sorted(names)


def check_quality(quality: str, nozzle: float = NOZZLE, model: PrinterModel = A1) -> None:
    """Quality (layer height) must be one of Bambu's own profiles for the model and this nozzle, so a
    made-up name is refused with the real choices rather than failing inside Bambu Studio."""
    names = available("process", nozzle, model)
    if names and quality not in names:
        raise PrinterError(f"There is no quality profile {quality!r} for the {nozzle:g} mm nozzle. "
                           f"Choose one of: {', '.join(names)}.")


def filament_profile(filament: str, nozzle: float = NOZZLE, model: PrinterModel = A1) -> str:
    """The full profile name for a filament on this nozzle: its own nozzle-specific profile when
    Bambu has one (e.g. Generic PETG for 0.2), else the base one if it is compatible."""
    names = available("filament", nozzle, model)
    if names and filament not in names:
        raise PrinterError(f"There is no filament profile {filament!r} for the {nozzle:g} mm nozzle. See list_print_profiles.")
    if not model.filament_by_suffix:
        files = _compatible_filaments(nozzle, model).get(filament)
        return files[0] if files else filament
    own = filament + suffix(nozzle, model)
    return own if (PROFILES / "filament" / f"{own}.json").is_file() or not names else filament + model.process_suffix


FIRST_LAYER_LINE_MM = 0.45     # a typical first-layer line width, to turn path length into an area


def first_layer(path: Path, plate: int = 1) -> dict | None:
    """What the first layer of a sliced file puts on the bed, read from its G-code: its width and depth
    and about how much plate it touches (path length x line width, so a rough figure; curves count as
    chords). A small contact area on a tall part is what makes it come loose. None if unreadable."""
    import zipfile
    x = y = None
    length, layer = 0.0, 0
    lo_x = lo_y = 1e9
    hi_x = hi_y = -1e9
    try:
        with zipfile.ZipFile(path) as z, z.open(f"Metadata/plate_{plate or 1}.gcode") as f:
            for raw in f:
                line = raw.decode("utf-8", "replace")
                if line.startswith(";LAYER_CHANGE"):
                    layer += 1
                    if layer > 1:
                        break
                    continue
                if not line.startswith(("G1 ", "G0 ")):
                    continue
                words = {w[0]: w[1:] for w in line.split(";")[0].split()[1:] if len(w) > 1}
                try:
                    nx = float(words["X"]) if "X" in words else x
                    ny = float(words["Y"]) if "Y" in words else y
                    extruding = float(words.get("E", 0)) > 0
                except ValueError:
                    continue
                if layer == 1 and extruding and None not in (x, y, nx, ny):
                    length += ((nx - x) ** 2 + (ny - y) ** 2) ** 0.5
                    lo_x, hi_x = min(lo_x, x, nx), max(hi_x, x, nx)
                    lo_y, hi_y = min(lo_y, y, ny), max(hi_y, y, ny)
                x, y = nx, ny
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    if length <= 0:
        return None
    return {"width_mm": round(hi_x - lo_x, 1), "depth_mm": round(hi_y - lo_y, 1),
            "contact_area_mm2": round(length * FIRST_LAYER_LINE_MM)}


def process_overrides(supports: str = "", infill_percent: int = 0, wall_loops: int = 0,
                      brim: str = "", bed_type: str = DEFAULT_BED, model: PrinterModel = A1) -> dict:
    """Turn the per-print choices into Bambu Studio settings. Empty / 0 means 'profile default'."""
    out: dict = {}
    if supports:
        if supports not in SUPPORTS:
            raise PrinterError(f"supports must be one of {sorted(SUPPORTS)}.")
        out.update(SUPPORTS[supports])
    if infill_percent:
        if not 5 <= infill_percent <= 100:
            raise PrinterError("infill_percent must be between 5 and 100.")
        out["sparse_infill_density"] = f"{infill_percent}%"
    if wall_loops:
        if not 1 <= wall_loops <= 10:
            raise PrinterError("wall_loops must be between 1 and 10.")
        out["wall_loops"] = str(wall_loops)
    if brim:
        if brim not in BRIMS:
            raise PrinterError(f"brim must be one of {sorted(BRIMS)}.")
        out["brim_type"] = BRIMS[brim]
    if bed_type not in model.bed_types:
        raise PrinterError(f"bed_type must be one of {list(model.bed_types)}.")
    out["curr_bed_type"] = bed_type
    return out


# The filament-profile key for each plate's bed temperature, each with an "_initial_layer" twin (all five
# checked in Studio 02.09's fdm_filament_common.json).
BED_TEMP_KEYS = {"Textured PEI Plate": "textured_plate_temp", "Cool Plate": "cool_plate_temp",
                 "Engineering Plate": "eng_plate_temp", "High Temp Plate": "hot_plate_temp",
                 "Supertack Plate": "supertack_plate_temp"}


def temperature_overrides(profile: dict, nozzle_temp: int = 0, bed_temp: int = 0,
                          bed_type: str = DEFAULT_BED) -> dict:
    """The flattened filament profile's keys to replace for a requested nozzle and/or bed temperature
    (0 = leave the profile's own): both of the nozzle's keys, and the selected plate's two bed keys. The
    list-of-strings shape of Bambu's values is kept. Range checks against the filament are the caller's."""
    out: dict = {}
    for what, value in (("nozzle_temp", nozzle_temp), ("bed_temp", bed_temp)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise PrinterError(f"{what} must be a whole number of degrees C, or 0 for the profile's own.")
    if bed_type not in BED_TEMP_KEYS:
        raise PrinterError(f"bed_type must be one of {list(BED_TEMP_KEYS)}.")
    plate = BED_TEMP_KEYS[bed_type]
    for temp, keys in ((nozzle_temp, ("nozzle_temperature", "nozzle_temperature_initial_layer")),
                       (bed_temp, (plate, f"{plate}_initial_layer"))):
        if temp:
            for key in keys:
                out[key] = str(temp) if key in profile and not isinstance(profile[key], list) else [str(temp)]
    return out


@dataclass
class Sliced:
    filename: str
    minutes: int
    grams: float
    layer_height: float
    supports_used: bool
    size_mm: list
    warning: str

    def describe(self) -> dict:
        return {"file": self.filename, "print_time_minutes": self.minutes, "filament_grams": self.grams,
                "layer_height_mm": self.layer_height, "size_mm": self.size_mm,
                "supports": self.supports_used, "warning": self.warning or None}


def read_result(out_dir: Path, filename: str, supports_on: bool) -> Sliced:
    """Bambu Studio writes result.json next to its output; that file, not the exit code, says
    whether the slice worked."""
    result_file = out_dir / "result.json"
    if not result_file.is_file():
        raise PrinterError("Bambu Studio produced no result (it may have crashed).")
    result = json.loads(result_file.read_text(encoding="utf-8"))
    if result.get("return_code") != 0:
        raise PrinterError(f"Slicing failed: {result.get('error_string') or 'unknown error'}")
    plates = result.get("sliced_plates") or []
    if not plates or not (out_dir / filename).is_file():
        raise PrinterError("Slicing finished but produced no printable file.")
    plate = plates[0]
    boxes = [o["bbox"] for o in plate.get("objects", []) if "bbox" in o]
    size = [round(max(b[k] for b in boxes), 1) for k in ("width", "depth", "height")] if boxes else []
    return Sliced(filename=filename, minutes=round(plate.get("total_predication", 0) / 60),
                  grams=round(sum(f.get("total_used_g", 0) for f in plate.get("filaments", [])), 1),
                  layer_height=round(result.get("layer_height", 0), 2), supports_used=supports_on,
                  size_mm=size, warning=plate.get("warning_message", ""))


def slice_model(model: Path, out_dir: Path, quality: str, filament: str, overrides: dict,
                orient: bool = True, scale: float = 1.0, timeout: float = 900, run=None,
                plate: int = 0, nozzle: float = NOZZLE, filament_overrides: dict | None = None,
                printer_model: PrinterModel = A1, memory_gb: float | str | None = None) -> Sliced:
    """Slice one model file into `<name>.gcode.3mf` in out_dir. `plate` picks one plate of a project
    3MF (1, 2, ...); 0 slices the first. `printer_model` (printers.py) picks the machine, start G-code and presets. `filament_overrides` are filament settings that replace the
    profile's (temperatures: the requested ones, or the loaded spool's range); none leaves the profile
    as Bambu ships it. Studio runs under a memory cap of `memory_gb` GB (a number, or "auto"; default: the configured one, see above)
    and the wall-clock `timeout`; hitting either stops Studio and everything it started. `run` replaces the
    runner in tests."""
    if model.suffix.lower() not in MODEL_TYPES:
        raise PrinterError(f"Can't slice {model.suffix or 'that'} files; use one of {MODEL_TYPES}.")
    if not 0.05 <= scale <= 20:
        raise PrinterError("scale must be between 0.05 and 20.")
    if not PROFILES.is_dir():
        raise PrinterError(studio_missing_message())
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "result.json").unlink(missing_ok=True)  # never read a previous run's answer
    settings = {"machine": flatten("machine", machine_name(nozzle, printer_model), load_profile),
                "process": {**flatten("process", quality + suffix(nozzle, printer_model), load_profile), **overrides},
                "filament": {**flatten("filament", filament_profile(filament, nozzle, printer_model), load_profile),
                             **(filament_overrides or {})}}
    for kind, data in settings.items():
        (out_dir / f"{kind}.json").write_text(json.dumps(data), encoding="utf-8")
    if not 0 <= plate <= 64:
        raise PrinterError("plate must be a plate number of the file (1 or more).")
    filename = f"{safe_name(model.stem)}{f'-plate{plate}' if plate else ''}.gcode.3mf"
    # --datadir: the service may only write inside its own folder, not a home directory
    command = [str(studio_command(STUDIO)), "--datadir", str(out_dir.parent / "studio"),
               "--orient", "1" if orient else "0", "--arrange", "1",
               "--load-settings", f"{out_dir / 'machine.json'};{out_dir / 'process.json'}",
               "--load-filaments", str(out_dir / "filament.json"),
               "--slice", str(plate), "--debug", "1", "--outputdir", str(out_dir), "--export-3mf", filename]
    if scale != 1.0:
        command += ["--scale", str(scale)]
    cap = procutil.resolve_memory_gb(globals()["memory_gb"] if memory_gb is None else memory_gb)
    try:
        if run is None:
            procutil.run_capped([*command, str(model)], memory_gb=cap, capture_output=True, text=True,
                                timeout=timeout, **no_window())
        else:
            run([*command, str(model)], capture_output=True, text=True, timeout=timeout, **no_window())
    except procutil.MemoryCapExceeded as e:
        raise PrinterError(f"The slicer used more than {round(e.gb, 1):g} GB and was stopped, so nothing was sliced. "
                           "The model may be too complex for its settings; try a simpler one or one filament. "
                           "To allow more, raise slicer_memory_gb in config.toml.") from e
    except subprocess.TimeoutExpired as e:
        raise PrinterError("Slicing took too long and was stopped.") from e
    except OSError as e:
        raise PrinterError(f"Couldn't run Bambu Studio: {e}.") from e
    return read_result(out_dir, filename, overrides.get("enable_support") == "1")
