"""What is being printed, read from the sliced file the printer keeps on its SD card.

The watcher gives this to Claude so it knows what to look for: two 10 mm black parts on a dark
bed look like an empty bed unless you know that is all there is supposed to be.

A sliced `.3mf` is a zip. The slicer puts in it each part's name, footprint on the bed and
height, the filament type and colour, planned pauses, and small preview pictures.
"""
import json
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from . import printers
from .bambu import PrinterError

BED_MM = 256            # the A1's and P1S's bed is 256 x 256 mm; x runs left to right, y front to back
RETRY_SECONDS = 120     # how long to wait before looking for a missing file again
MAX_PREVIEW = 2 * 1024 * 1024
# Basic colour names, matched by nearest RGB, so Claude reads "green", not "#00AE42".
COLORS = {"black": (0, 0, 0), "white": (255, 255, 255), "grey": (128, 128, 128), "red": (200, 30, 30),
          "orange": (240, 130, 20), "yellow": (240, 220, 40), "green": (30, 160, 60), "blue": (30, 70, 200),
          "purple": (120, 50, 160), "pink": (240, 130, 180), "brown": (120, 75, 40), "beige": (220, 200, 160)}
DARK_LUMA = 60          # filament darker than this (0-255) is hard to see on the dark textured plate


@dataclass
class Part:
    name: str
    bbox: tuple | None = None       # (x0, y0, x1, y1) in mm on the bed
    height: float | None = None     # mm


@dataclass
class Job:
    parts: list = field(default_factory=list)
    filament: str = ""
    color: str = ""                 # "#RRGGBB"
    bed: str = ""
    total_layers: int | None = None
    layer_height: float | None = None
    supports: bool = False
    pause_layers: list = field(default_factory=list)
    brim: str = ""                  # "none", "auto" or the slicer's brim type; "" when unknown
    ironing: bool | None = None
    by_object: bool | None = None   # parts printed one after another rather than layer by layer
    tower: bool | None = None       # prime/wipe tower
    previews: dict = field(default_factory=dict)   # {"angled" | "top-down": PNG bytes}
    minutes: float | None = None    # the slicer's estimated print time


def _header(z: zipfile.ZipFile, plate: int) -> dict:
    """The `; key: value` lines at the top of the G-code. Only the start is read; the file can
    be tens of megabytes."""
    try:
        with z.open(f"Metadata/plate_{plate}.gcode") as f:
            head = f.read(8192).decode("utf-8", "replace")
    except KeyError:
        return {}
    pairs = (line[1:].split(":", 1) for line in head.splitlines() if line.startswith(";") and ":" in line)
    return {k.strip(): v.strip() for k, v in pairs}


def _numbers(text: str | None) -> list:
    try:
        return [float(x) for x in (text or "").split(",") if x.strip()]
    except ValueError:
        return []


def read(path: Path, plate: int = 1) -> Job | None:
    """Everything the file says about the job; None if it isn't a sliced file at all. Missing
    pieces are left empty rather than failing: any hint is better than none."""
    try:
        z = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile):
        return None
    with z:
        names = set(z.namelist())
        job = Job()
        header = _header(z, plate)
        heights = dict(zip(header.get("model label id", "").split(","),
                           _numbers(header.get("object max height"))))
        if header.get("total layer number", "").isdigit():
            job.total_layers = int(header["total layer number"])

        height_by_name, filaments = {}, 1
        if "Metadata/slice_info.config" in names:
            try:
                root = ET.fromstring(z.read("Metadata/slice_info.config"))
            except ET.ParseError:
                root = None
            for p in (root.findall("plate") if root is not None else []):
                meta = {m.get("key"): m.get("value") for m in p.findall("metadata")}
                if meta.get("index", str(plate)) != str(plate):
                    continue
                job.supports = meta.get("support_used") == "true"
                try:
                    job.minutes = round(float(meta["prediction"]) / 60, 1)
                except (KeyError, TypeError, ValueError):
                    pass
                for o in p.findall("object"):
                    height_by_name[o.get("name")] = heights.get(o.get("identify_id"))
                filaments = max(1, len(p.findall("filament")))
                filament = p.find("filament")
                if filament is not None:
                    job.filament, job.color = filament.get("type", ""), filament.get("color", "").upper()
                job.pause_layers = [int(x.get("layer")) for x in p.iter("pause")
                                    if (x.get("layer") or "").isdigit()]

        boxes = {}
        if f"Metadata/plate_{plate}.json" in names:
            try:
                data = json.loads(z.read(f"Metadata/plate_{plate}.json"))
            except ValueError:
                data = {}
            job.bed = data.get("bed_type", "")
            for o in data.get("bbox_objects", []):
                if len(o.get("bbox", [])) == 4:
                    boxes[o.get("name")] = tuple(float(v) for v in o["bbox"])
                job.layer_height = job.layer_height or o.get("layer_height")
        if job.layer_height:
            job.layer_height = round(float(job.layer_height), 3)

        _settings(z, names, job, filaments)
        job.parts = [Part(name, boxes.get(name), height_by_name.get(name))
                     for name in dict.fromkeys([*height_by_name, *boxes])]
        for label, member in (("angled", f"Metadata/plate_{plate}.png"), ("top-down", f"Metadata/top_{plate}.png")):
            if member in names and z.getinfo(member).file_size <= MAX_PREVIEW:
                job.previews[label] = z.read(member)
        return job


def _settings(z: zipfile.ZipFile, names: set, job: Job, filaments: int) -> None:
    """Brim, ironing, print order and prime tower, from the slicer's project settings."""
    if "Metadata/project_settings.config" not in names:
        return
    try:
        data = json.loads(z.read("Metadata/project_settings.config"))
    except ValueError:
        return

    def get(key):
        value = data.get(key)
        return str((value[0] if value else "") if isinstance(value, list) else value or "")
    if "brim_type" in data:
        job.brim = {"no_brim": "none", "auto_brim": "auto"}.get(get("brim_type"), get("brim_type").replace("_", " "))
    if "ironing_type" in data:
        job.ironing = get("ironing_type") not in ("no ironing", "none", "")
    if "print_sequence" in data:
        job.by_object = get("print_sequence") == "by object"
    if "enable_prime_tower" in data:
        # Bambu Studio builds the tower only when the plate uses more than one filament.
        job.tower = get("enable_prime_tower") in ("1", "true") and filaments > 1


def _rgb(code: str):
    code = (code or "").lstrip("#")
    try:
        return tuple(int(code[i:i + 2], 16) for i in (0, 2, 4)) if len(code) >= 6 else None
    except ValueError:
        return None


def _color(code: str) -> str:
    """The nearest basic colour name for "#RRGGBB"."""
    rgb = _rgb(code)
    if rgb is None:
        return code or ""
    return min(COLORS, key=lambda name: sum((a - b) ** 2 for a, b in zip(COLORS[name], rgb)))


def _mm(value: float) -> str:
    return f"{value:.1f}" if value < 10 else f"{value:.0f}"


def _region(x: float, y: float) -> str:
    """Thirds of the bed in words: "back left", "centre", "front middle"..."""
    across = ("left", "middle", "right")[min(2, max(0, int(x / BED_MM * 3)))]
    depth = ("front", "middle", "back")[min(2, max(0, int(y / BED_MM * 3)))]
    return "centre" if across == depth == "middle" else f"{depth} {across}"


def _visibility(p: Part, now: float | None) -> str:
    """How easy the part should be to see, worked out here so Claude doesn't have to."""
    if now is not None and now < 1:
        return " A thin film so far: it may be invisible in the pictures."
    if p.bbox:
        x0, y0, x1, y1 = p.bbox
        widest = max(x1 - x0, y1 - y0)
        if widest < 20:
            return " It is small: easy to miss, and not finding it means nothing."
        if widest >= 30 and now is not None and now >= 5:
            return " Large enough that it cannot be overlooked in a clear view."
    return ""


def expectation(job: Job, layer: int | None, spool: dict | None = None, model=printers.A1) -> str:
    """Plain sentences for Claude: what should be on the bed right now, how big it is, and how
    easy it is to see. `spool` is the filament the printer reports loaded ({"type", "color"}); it
    wins over the file's, which often keeps the slicer profile's default colour. `model` is the
    printer (printers.py): it says how the plate moves."""
    lines = []
    color = (spool or {}).get("color") or job.color
    material = " ".join(x for x in (_color(color), (spool or {}).get("type") or job.filament) if x)
    intro = f"{len(job.parts) or 'An unknown number of'} part(s)"
    if material:
        intro += f" in {material}"
    if job.bed:
        intro += f" on the {job.bed.replace('_', ' ')}"
    lines.append(intro + f" (the plate is {BED_MM} x {BED_MM} mm).")
    rgb = _rgb(color)
    if rgb and 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2] < DARK_LUMA \
            and (not job.bed or "textured" in job.bed.lower()):
        lines.append("Dark filament on this dark plate is low contrast: expect a region without speckle and "
                     "with highlights along its edges, not an obvious object.")

    done = layer * job.layer_height if layer and job.layer_height else None
    if done is not None:
        phase = ("first layers" if done < 1 else
                 "final layers" if job.total_layers and layer >= job.total_layers - 3 else "in progress")
        of = f" of {job.total_layers}" if job.total_layers else ""
        lines.append(f"Layer {layer}{of}: {phase}. The print should be about {_mm(done)} mm tall now, so the "
                     f"nozzle should be working about {_mm(done)} mm above the plate.")
    for p in job.parts:
        text, now = f"- {p.name}:", None
        if p.bbox:
            x0, y0, x1, y1 = p.bbox
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            text += (f" footprint {x1 - x0:.1f} x {y1 - y0:.1f} mm ({(x1 - x0) / BED_MM:.0%} of the bed's "
                     f"width), {_region(cx, cy)} of the plate (centred {cx / BED_MM:.0%} from the left edge "
                     f"and {cy / BED_MM:.0%} from the front edge).")
        if p.height:
            if done is None:
                text += f" {p.height:g} mm tall when finished."
            elif done >= p.height:
                now = p.height
                text += f" {p.height:g} mm tall, already finished; the nozzle no longer visits it."
            else:
                now = done
                text += f" About {_mm(done)} mm tall now, {p.height:g} mm when finished, still printing."
        lines.append(text + _visibility(p, now))

    extras = [f"Supports: {'yes, meant to be there' if job.supports else 'none'}."]
    if job.brim:
        extras.append({"none": "Brim: none.",
                       "auto": "Brim: automatic (the slicer may add a thin flat brim around small or tall "
                               "parts)."}.get(job.brim, f"Brim: {job.brim}."))
    if job.tower is not None:
        extras.append(f"Prime tower: {'yes' if job.tower else 'none'}.")
    if job.ironing:
        extras.append("Top surfaces are ironed: the nozzle passes slowly over them adding almost nothing.")
    if job.by_object is not None:
        extras.append("Printed one part after another, so some parts may not have started yet."
                      if job.by_object else "Printed layer by layer, all parts together.")
    lines.append(" ".join(extras))
    for pause in job.pause_layers:
        when = "" if not layer else " (already passed)" if pause <= layer else f" (in {pause - layer} layers)"
        lines.append(f"The owner planned a pause at layer {pause}{when}, for example to drop in a nut or "
                     "magnet; the toolhead parks and waits there.")
    lines.append(model.bed_note)
    return "\n".join(lines)


class Lookup:
    """Finds and reads the running job's file, once per job. `download(remote, local)` copies a
    file off the printer and raises PrinterError if it isn't there."""

    def __init__(self, download, folder: Path, now=time.time):
        self.download, self.folder, self.now = download, Path(folder), now
        self._name, self._job, self._tried = None, None, 0.0
        self._layer, self._started = None, None      # to tell a reprint under the same name from the same job

    @staticmethod
    def candidates(state: dict) -> list:
        """Where the file may be: jobs sent from Bambu's apps land in cache/, files Claude
        uploads sit at the top of the card."""
        name, gcode_file = state.get("subtask_name") or "", state.get("gcode_file") or ""
        found = [gcode_file.lstrip("/")] if gcode_file.endswith(".3mf") else []
        if name:
            found += [f"cache/{name}.3mf", f"{name}.gcode.3mf", f"cache/{name}.gcode.3mf", f"{name}.3mf"]
        return list(dict.fromkeys(found))

    def __call__(self, state: dict) -> Job | None:
        name = state.get("subtask_name") or state.get("gcode_file")
        if not name:
            return None
        layer, started = state.get("layer_num"), state.get("gcode_start_time") or None
        reprint = ((isinstance(layer, int) and isinstance(self._layer, int) and layer < self._layer)
                   or (started and self._started and started != self._started))
        if isinstance(layer, int):
            self._layer = layer
        self._started = started or self._started
        if name != self._name or reprint:
            self._name, self._job, self._tried = name, None, 0.0
        if self._job is None and self.now() - self._tried >= RETRY_SECONDS:
            self._tried = self.now()
            self.folder.mkdir(parents=True, exist_ok=True)
            local = self.folder / "current.3mf"
            for remote in self.candidates(state):
                try:
                    self.download(remote, local)
                except PrinterError:
                    continue
                self._job = read(local)
                if self._job is not None:
                    break
        return self._job
