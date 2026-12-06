"""The running job's toolpaths in a compact form, for the dashboard's live 3D viewer.

The G-code inside the sliced `.3mf` is about 8 MB. The browser gets a thin "shell" (outer walls
of every layer, enough to draw the part rising) once, and the full detail of one layer when asked.
Coordinates are integers in hundredths of a millimetre, which keeps the JSON small and exact.

Times are estimates for pacing the dashboard's simulated nozzle (the printer doesn't report where
its nozzle is): each move from rest to rest at its feedrate and the file's acceleration, then all
scaled so the whole print matches the slicer's own estimate, which models the machine better.
"""
import gzip
import hashlib
import io
import json
import math
import re
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from . import job

UNIT = 0.01                 # mm per stored integer
MIN_STEP = 5                # drop a point closer than 0.05 mm to the last kept one
MAX_DEVIATION = 2           # drop a middle point within 0.02 mm of the line between its neighbours
ARC_STEP_MM, ARC_STEP_DEG = 0.5, 10
MOVES = {"G0", "G1", "G2", "G3"}
TYPES = {"Outer wall": 0, "Overhang wall": 0, "Floating vertical shell": 0, "Inner wall": 1,
         "Top surface": 2, "Bottom surface": 2, "Sparse infill": 3, "Internal solid infill": 3,
         "Gap infill": 3, "Bridge": 3}
OTHER = 4                   # support, custom, anything the slicer adds later
DEFAULT_ACCEL = 5000.0      # mm/s2 until the file sets one with M204
BED_MM = 256                # the A1's and P1S's bed; the expected picture is the whole bed
EXPECTED_PX_PER_MM = 2
# colour of each path type in the expected picture (outer wall, inner wall, top/bottom, infill, other)
EXPECTED_COLORS = {0: (255, 255, 255), 1: (170, 190, 220), 2: (120, 200, 140), 3: (110, 110, 140), 4: (200, 150, 90)}


@dataclass
class Layer:
    z: float = 0.0
    paths: list = field(default_factory=list)     # [(type_code, [x0, y0, x1, y1, ...]), ...]
    times: list = field(default_factory=list)     # [(travel to the path, printing it), ...] in ms
    ms: int = 0                                   # the whole layer, including what follows its last path
    raw: list = field(default_factory=list, repr=False)    # the same in seconds, before scaling
    tail: float = 0.0                                       # seconds after the last path (retract, wipe)


def move_time(dist: float, speed: float, accel: float) -> float:
    """Seconds for one move that starts and ends at rest: speeding up, cruising, slowing down, or
    a triangle when it is too short to reach `speed` (mm/s)."""
    if dist <= 0 or speed <= 0:
        return 0.0
    if dist >= speed * speed / accel:
        return dist / speed + speed / accel
    return 2 * math.sqrt(dist / accel)


def slicer_seconds(text: str) -> int:
    """A slicer header time such as '1h 56m 39s' in seconds; 0 if it has none."""
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(n) * units[u] for n, u in re.findall(r"(\d+)\s*([dhms])", text))


def _simplify(points: list) -> list:
    """`points` is [(x, y), ...] in integers. Close neighbours go first, then middle points that
    sit on the line between their neighbours. The first and last point always stay."""
    kept = [points[0]]
    for p in points[1:-1]:
        if abs(p[0] - kept[-1][0]) + abs(p[1] - kept[-1][1]) >= MIN_STEP \
                and math.hypot(p[0] - kept[-1][0], p[1] - kept[-1][1]) >= MIN_STEP:
            kept.append(p)
    kept.append(points[-1])
    if len(kept) > 2 and math.hypot(kept[-1][0] - kept[-2][0], kept[-1][1] - kept[-2][1]) < MIN_STEP:
        del kept[-2]                       # a stub at the end: the end point wins
    out = [kept[0]]
    for i in range(1, len(kept) - 1):
        (ax, ay), (bx, by), (cx, cy) = out[-1], kept[i], kept[i + 1]
        length = math.hypot(cx - ax, cy - ay)
        off = abs((cx - ax) * (ay - by) - (ax - bx) * (cy - ay)) / length if length else math.hypot(bx - ax, by - ay)
        if off > MAX_DEVIATION:
            out.append(kept[i])
    out.append(kept[-1])
    return out


def _sweep(x0, y0, x1, y1, i, j, clockwise) -> float:
    """The signed angle an arc turns through, around the centre (x0 + i, y0 + j)."""
    cx, cy = x0 + i, y0 + j
    sweep = math.atan2(y1 - cy, x1 - cx) - math.atan2(y0 - cy, x0 - cx)
    if clockwise and sweep >= 0:
        sweep -= 2 * math.pi
    elif not clockwise and sweep <= 0:
        sweep += 2 * math.pi
    return sweep


def _arc(x0, y0, x1, y1, i, j, clockwise) -> list:
    """Points along an arc from (x0, y0) to (x1, y1) around the centre (x0 + i, y0 + j), the last
    one exactly the end point. Few segments: about every 0.5 mm or 10 degrees, whichever is fewer."""
    cx, cy = x0 + i, y0 + j
    radius = math.hypot(i, j)
    a0 = math.atan2(y0 - cy, x0 - cx)
    sweep = _sweep(x0, y0, x1, y1, i, j, clockwise)
    n = max(2, min(math.ceil(abs(sweep) * radius / ARC_STEP_MM),
                   math.ceil(math.degrees(abs(sweep)) / ARC_STEP_DEG)))
    pts = [(cx + radius * math.cos(a0 + sweep * k / n), cy + radius * math.sin(a0 + sweep * k / n))
           for k in range(1, n)]
    return pts + [(x1, y1)]


def parse(lines) -> list:
    """Layers with their extruded paths and estimated times. `lines` is any iterable of text lines,
    read one at a time."""
    layers: list[Layer] = []
    layer = None
    x = y = None                    # where the nozzle is, mm
    z = 0.0
    feed, accel = 0.0, DEFAULT_ACCEL     # mm/min, mm/s2
    slicer = 0                      # the slicer's estimate for the model, seconds
    code = OTHER
    wiping = False
    points: list = []               # the open path, mm
    path_code = OTHER
    path_time = [0.0, 0.0]          # the open path: travel to it, printing it (seconds)
    pending = 0.0                   # seconds since the last kept path ended: travel, retract, wipe

    def close():
        nonlocal points, pending
        if len(points) >= 2:
            ints = _simplify([(round(px * 100), round(py * 100)) for px, py in points])
            if len(ints) > 2 or math.hypot(ints[0][0] - ints[1][0], ints[0][1] - ints[1][1]) >= MIN_STEP:
                layer.paths.append((path_code, [v for p in ints for v in p]))
                layer.raw.append(tuple(path_time))
                points = []
                return
        if points:                  # too small to draw: its time goes to whatever comes next
            pending += path_time[0] + path_time[1]
        points = []

    for line in lines:
        if line.startswith(";"):
            if line.startswith("; CHANGE_LAYER"):
                if layer is not None:
                    close()
                    layer.tail, pending = pending, 0.0
                layer = Layer()
                layers.append(layer)
                wiping = False
            elif line.startswith("; model printing time:"):
                slicer = slicer_seconds(line[22:].split(";")[0])
            elif layer is None:
                continue
            elif line.startswith("; Z_HEIGHT:"):
                layer.z = float(line[11:])
            elif line.startswith("; FEATURE:"):
                close()
                code = TYPES.get(line[10:].strip(), OTHER)
            elif line.startswith("; WIPE_START"):
                close()
                wiping = True
            elif line.startswith("; WIPE_END"):
                wiping = False
            elif line.startswith("; EXECUTABLE_BLOCK_END"):
                break
            continue
        if line.startswith("M204 "):                 # acceleration for the moves that follow
            for t in line.split(";", 1)[0].split()[1:]:
                if t[0] == "S" and float(t[1:]) > 0:
                    accel = float(t[1:])
            continue
        if layer is None or not line or line[0] != "G":
            continue
        tokens = line.split(";", 1)[0].split()
        if not tokens or tokens[0] not in MOVES:
            continue
        nx, ny, nz, e, i, j = x, y, z, 0.0, 0.0, 0.0
        for t in tokens[1:]:
            c = t[0]
            if c == "X":
                nx = float(t[1:])
            elif c == "Y":
                ny = float(t[1:])
            elif c == "Z":
                nz = float(t[1:])
            elif c == "E":
                e = float(t[1:])
            elif c == "F":
                feed = float(t[1:])
            elif c == "I":
                i = float(t[1:])
            elif c == "J":
                j = float(t[1:])
        arc = tokens[0] in ("G2", "G3")
        moved = (nx, ny) != (x, y) or arc           # a full circle ends where it began
        if x is None or nx is None:
            dist = 0.0                               # from an unknown position: not timed
        elif arc:
            dist = abs(_sweep(x, y, nx, ny, i, j, tokens[0] == "G2")) * math.hypot(i, j)
        else:
            dist = math.sqrt((nx - x) ** 2 + (ny - y) ** 2 + (nz - z) ** 2)
        seconds = move_time(dist or abs(e), feed / 60, accel)   # no motion: a retract or prime
        if e > 0 and moved and not wiping and x is not None:
            if not points or path_code != code:
                close()
                points, path_code = [(x, y)], code
                path_time, pending = [pending, 0.0], 0.0
            if arc:
                points.extend(_arc(x, y, nx, ny, i, j, tokens[0] == "G2"))
            else:
                points.append((nx, ny))
            path_time[1] += seconds
        else:
            if moved:
                close()              # a travel, a wipe or a retract-and-move ends the path
            pending += seconds
        x, y, z = nx, ny, nz
    if layer is not None:
        close()
        layer.tail = pending
    # Scale to the slicer's own estimate for the whole model, when the file has one.
    total = sum(sum(a + b for a, b in l.raw) + l.tail for l in layers)
    scale = 1000 * (slicer / total if slicer and total else 1.0)
    for l in layers:
        l.times = [(round(a * scale), round(b * scale)) for a, b in l.raw]
        l.ms = sum(a + b for a, b in l.times) + round(l.tail * scale)
    return layers


def shell(layers: list) -> dict:
    """Outer walls only: the cheap picture of the whole part."""
    outer = [{"z": l.z, "ms": l.ms, "paths": [p for t, p in l.paths if t == 0]} for l in layers]
    chosen = [p for o in outer for p in o["paths"]] or [p for l in layers for _, p in l.paths]
    xs = [v for p in chosen for v in p[0::2]]
    ys = [v for p in chosen for v in p[1::2]]
    return {"unit": UNIT, "total_layers": len(layers),
            "bounds": [min(xs), min(ys), max(xs), max(ys)] if xs else [0, 0, 0, 0],
            "height": layers[-1].z if layers else 0, "layers": outer}


def layer_detail(layers: list, n: int) -> dict | None:
    """Every path of layer `n` (counting from 1, like the printer), each starting with its type code,
    with [travel to it, printing it] in ms for each path and the layer's estimated total."""
    if not 1 <= n <= len(layers):
        return None
    l = layers[n - 1]
    return {"layer": n, "z": l.z, "ms": l.ms, "paths": [[t, *p] for t, p in l.paths],
            "times": [list(t) for t in l.times]}


def render_expected(layers: list, n: int) -> bytes | None:
    """A PNG of what the print should look like once layer `n` (from 1) is being printed, seen
    from straight above: the bed, the earlier layers' outer walls dim, layer `n` bright with
    every path type in its own colour. Front of the bed at the bottom, left is left, like the
    webcam. For the judge only. None if there is no such layer."""
    from PIL import Image, ImageDraw
    if not 1 <= n <= len(layers):
        return None
    k, side = EXPECTED_PX_PER_MM, round(BED_MM * EXPECTED_PX_PER_MM)
    img = Image.new("RGB", (side, side), (24, 24, 28))
    d = ImageDraw.Draw(img)
    for mm in range(0, BED_MM + 1, 50):                           # a faint 50 mm grid
        d.line([(mm * k, 0), (mm * k, side)], fill=(40, 40, 46))
        d.line([(0, mm * k), (side, mm * k)], fill=(40, 40, 46))

    def xy(path):
        return [(round(x * UNIT * k), round(side - y * UNIT * k)) for x, y in zip(path[0::2], path[1::2])]

    step = max(1, (n - 1) // 20)             # every layer would only paint the same walls again
    for layer in layers[:n - 1][::step]:
        for kind, path in layer.paths:
            if kind == 0 and len(path) >= 4:
                d.line(xy(path), fill=(70, 80, 95), width=1)
    for kind, path in sorted(layers[n - 1].paths, key=lambda p: -p[0]):    # walls on top
        if len(path) >= 4:
            d.line(xy(path), fill=EXPECTED_COLORS.get(kind, EXPECTED_COLORS[4]), width=1)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def _dump(body: dict) -> tuple:
    raw = json.dumps(body, separators=(",", ":")).encode()
    return raw, gzip.compress(raw, 6, mtime=0)


def _tag(*parts) -> str:
    return '"' + hashlib.sha1("-".join(map(str, parts)).encode()).hexdigest()[:8] + '"'


class Toolpaths:
    """Parses the running job's `current.3mf` when first asked, and again when the file changes
    (a new job overwrites it). Requests run in threads and parsing takes a second or two, hence the lock."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.parses = 0
        self._lock = threading.Lock()
        self._key = None
        self._layers: list | None = None
        self._shell = None
        self._details: dict = {}
        self._expected = None           # ((file key, layer), png): the last picture made

    def _load(self):
        """The current file's key, re-parsing if it changed; None if there is nothing to show."""
        try:
            stat = self.path.stat()
        except OSError:
            self._key = self._layers = None
            return None
        key = (stat.st_mtime_ns, stat.st_size)
        if key != self._key:
            self._key, self._layers, self._shell, self._details, self._expected = key, None, None, {}, None
            try:
                with zipfile.ZipFile(self.path) as z, z.open("Metadata/plate_1.gcode") as f:
                    self._layers = parse(io.TextIOWrapper(f, encoding="utf-8", errors="replace"))
                self.parses += 1
            except (OSError, KeyError, zipfile.BadZipFile):
                self._layers = None
        return key if self._layers is not None else None

    def shell_bytes(self) -> tuple | None:
        """(etag, json, gzipped json), or None."""
        with self._lock:
            key = self._load()
            if key is None:
                return None
            if self._shell is None:
                body = shell(self._layers)
                info = job.read(self.path)
                body["pause_layers"] = list(info.pause_layers) if info else []
                body["file"] = {"filament": info.filament if info else "", "color": info.color if info else ""}
                self._shell = (_tag(*key), *_dump(body))
            return self._shell

    def layer_bytes(self, n: int) -> tuple | None:
        """One layer's detail, or None for no file or no such layer."""
        with self._lock:
            key = self._load()
            body = layer_detail(self._layers, n) if key else None
            if body is None:
                return None
            if n not in self._details:
                self._details[n] = (_tag(*key, n), *_dump(body))
            return self._details[n]

    def expected_png(self, layer, total_layers=None) -> bytes | None:
        """The expected picture at `layer` (see render_expected), or None when there is no file,
        no such layer, or the file is evidently another job's (its layer count differs from the
        `total_layers` the printer reports)."""
        if not isinstance(layer, int) or not total_layers:
            return None             # without the printer's layer count a stale file can't be told from this job's
        with self._lock:
            key = self._load()
            if key is None or len(self._layers) != total_layers:
                return None
            hit = self._expected
            if hit and hit[0] == (key, layer):
                return hit[1]
            png = render_expected(self._layers, layer)
            self._expected = ((key, layer), png) if png else None
            return png

    def layer_count(self) -> int | None:
        """How many layers the file has; None if there is no file. Tells a 404 for a missing
        layer from a 404 for a missing file."""
        with self._lock:
            return len(self._layers) if self._load() else None
