"""Edits a model that is already on the server: list its parts, cut it with a plane, delete parts,
and draw a preview so the owner can see the result before anything is sliced.

Everything works on the model as it sits on the plate (a 3MF's build transforms are applied), measured
from the model's own lowest corner, so "height 30" means 30 mm above the bottom of the model. Results are
always written as a NEW plain 3MF (one object per part); the original is never touched. Cutting uses
manifold3d, which caps the cut so the result is watertight; it needs a closed input mesh, which is
repaired first if it can be.
"""
import io
import math
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

import numpy as np

from .bambu import PrinterError

MAX_XML = 300 * 1024 * 1024
UNITS = {"millimeter": 1.0, "centimeter": 10.0, "meter": 1000.0, "inch": 25.4, "foot": 304.8, "micron": 0.001}
AXES = {"x": (1.0, 0.0, 0.0), "y": (0.0, 1.0, 0.0), "z": (0.0, 0.0, 1.0)}
PLATE_MM = 256.0

_FONTS = {      # whatever the machine has (DejaVu on a server, Segoe or Arial on Windows), else Pillow's own
    "regular": ["DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "segoeui.ttf", "arial.ttf"],
    "bold": ["DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "segoeuib.ttf",
             "arialbd.ttf"],
}


def font(size: int, weight: str = "regular"):
    from PIL import ImageFont
    for name in _FONTS[weight]:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


@dataclass
class Part:
    name: str
    verts: np.ndarray          # (n, 3) in the placed frame, mm
    faces: np.ndarray          # (m, 3) int
    cut_face: bool = False     # per-part marker is not needed; the preview finds cut faces from the plane

    def bounds(self) -> np.ndarray:
        return np.array([self.verts.min(axis=0), self.verts.max(axis=0)])


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _matrix(text: str | None) -> tuple[np.ndarray, np.ndarray]:
    """3MF's 12 numbers: a 3x3 applied to row vectors, then a translation."""
    if not text:
        return np.eye(3), np.zeros(3)
    try:
        v = [float(x) for x in text.split()]
    except ValueError:
        raise PrinterError("The 3MF has a transform that can't be read.") from None
    if len(v) != 12:
        raise PrinterError("The 3MF has a transform that can't be read.")
    return np.array(v[:9]).reshape(3, 3), np.array(v[9:])


def _read_xml(z: zipfile.ZipFile, name: str) -> ET.Element:
    info = z.getinfo(name)
    if info.file_size > MAX_XML:
        raise PrinterError(f"{name} in the 3MF is too large to edit here.")
    return ET.fromstring(z.read(name))


def _objects(root: ET.Element) -> dict:
    """id -> ("mesh", verts, faces) or ("components", [(path, id, transform), ...]) for one model file."""
    out = {}
    for obj in root.iter():
        if _local(obj.tag) != "object":
            continue
        oid = obj.get("id")
        mesh = next((c for c in obj if _local(c.tag) == "mesh"), None)
        comps = next((c for c in obj if _local(c.tag) == "components"), None)
        if mesh is not None:
            verts = np.array([[float(v.get(k)) for k in "xyz"] for v in mesh.iter()
                              if _local(v.tag) == "vertex"], dtype=float)
            faces = np.array([[int(t.get(k)) for k in ("v1", "v2", "v3")] for t in mesh.iter()
                              if _local(t.tag) == "triangle"], dtype=np.int64)
            if len(verts) == 0 or len(faces) == 0 or faces.min() < 0 or faces.max() >= len(verts):
                raise PrinterError("The 3MF has a mesh with no or inconsistent triangles.")
            out[oid] = ("mesh", verts, faces, obj.get("name"))
        elif comps is not None:
            out[oid] = ("components", [(next((v for k, v in c.attrib.items() if _local(k) == "path"), None),
                                        c.get("objectid"), c.get("transform")) for c in comps], obj.get("name"))
    return out


def _bambu_names(z: zipfile.ZipFile) -> dict:
    """object id -> (object name, [part names]) from Bambu's model_settings.config, if the file has one."""
    try:
        root = _read_xml(z, "Metadata/model_settings.config")
    except (KeyError, ET.ParseError):
        return {}
    names = {}
    for obj in root.iter("object"):
        def meta(node):
            return next((m.get("value") for m in node.findall("metadata") if m.get("key") == "name"), None)
        names[obj.get("id")] = (meta(obj), [meta(p) or "" for p in obj.findall("part")])
    return names


def _load_3mf(path: Path) -> list[Part]:
    try:
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as e:
        raise PrinterError(f"{path.name} isn't a readable 3MF ({e}).") from None
    with z:
        try:
            main = _read_xml(z, "3D/3dmodel.model")
        except (KeyError, ET.ParseError) as e:
            raise PrinterError(f"{path.name} has no readable 3D/3dmodel.model ({e}).") from None
        unit = UNITS.get(main.get("unit", "millimeter"), 1.0)
        files = {"3D/3dmodel.model": _objects(main)}
        bambu = _bambu_names(z)

        def objects_of(file: str) -> dict:
            if file not in files:
                try:
                    files[file] = _objects(_read_xml(z, file))
                except (KeyError, ET.ParseError):
                    raise PrinterError(f"The 3MF refers to {file}, which isn't in it.") from None
            return files[file]

        def leaves(file, oid, depth=0):
            """[(verts, faces, matrix, translation, component index)] for an object, transforms applied."""
            if depth > 8:
                raise PrinterError("The 3MF nests its objects too deeply.")
            entry = objects_of(file).get(oid)
            if entry is None:
                raise PrinterError(f"The 3MF refers to an object ({oid}) it doesn't contain.")
            if entry[0] == "mesh":
                return [(entry[1], entry[2])]
            found = []
            for cpath, cid, ctransform in entry[1]:
                m, t = _matrix(ctransform)
                for v, f in leaves(cpath.lstrip("/") if cpath else file, cid, depth + 1):
                    found.append((v @ m + t, f))
            return found

        parts: list[Part] = []
        build = next((n for n in main.iter() if _local(n.tag) == "build"), None)
        items = [i for i in (build if build is not None else []) if _local(i.tag) == "item"]
        if not items:
            raise PrinterError(f"{path.name} has nothing on its build plate.")
        for item in items:
            if item.get("printable") == "0":
                continue
            oid = item.get("objectid")
            m, t = _matrix(item.get("transform"))
            obj_name, part_names = bambu.get(oid, (None, []))
            obj_name = obj_name or files["3D/3dmodel.model"].get(oid, (None, None, None))[-1] or f"object {oid}"
            sub = leaves("3D/3dmodel.model", oid)
            for k, (v, f) in enumerate(sub):
                name = part_names[k] if len(part_names) == len(sub) and part_names[k] else \
                    (obj_name if len(sub) == 1 else f"{obj_name} / part {k + 1}")
                parts.append(Part(name, (v @ m + t) * unit, f))
    return parts


def load_parts(path: Path) -> list[Part]:
    """The parts of a model file as placed, in mm, moved so the whole model's lowest corner is 0,0,0."""
    import trimesh
    suffix = path.suffix.lower()
    if suffix == ".3mf":
        parts = _load_3mf(path)
    elif suffix in (".stl", ".obj"):
        try:
            mesh = trimesh.load(str(path), file_type=suffix[1:], force="mesh", process=False)
        except Exception as e:
            raise PrinterError(f"Couldn't read {path.name}: {e}") from None
        if len(getattr(mesh, "faces", [])) == 0:
            raise PrinterError(f"{path.name} has no triangles.")
        parts = [Part(path.stem, np.asarray(mesh.vertices, dtype=float), np.asarray(mesh.faces, dtype=np.int64))]
    else:
        raise PrinterError(f"Can't edit {suffix or 'that'} files here (only .3mf, .stl, .obj); STEP files have to be "
                           "converted to a mesh first.")
    low = np.min([p.verts.min(axis=0) for p in parts], axis=0)
    for p in parts:
        p.verts = p.verts - low
    return parts


def _extent(parts: list[Part]) -> np.ndarray:
    return np.array([np.min([p.verts.min(axis=0) for p in parts], axis=0),
                     np.max([p.verts.max(axis=0) for p in parts], axis=0)])


def _manifold(part: Part):
    """A manifold3d solid for a part, repairing small holes and flipped faces first."""
    import manifold3d as m
    import trimesh
    mesh = trimesh.Trimesh(part.verts, part.faces, process=True)       # merges vertices that coincide
    mesh.update_faces(mesh.nondegenerate_faces())
    mesh.remove_unreferenced_vertices()
    if not mesh.is_watertight:
        trimesh.repair.fix_inversion(mesh)
        trimesh.repair.fill_holes(mesh)
    if not mesh.is_watertight or not mesh.is_winding_consistent:
        trimesh.repair.fix_normals(mesh)
    solid = m.Manifold(m.Mesh(np.asarray(mesh.vertices, dtype=np.float32), np.asarray(mesh.faces, dtype=np.uint32)))
    if solid.status() != m.Error.NoError or solid.is_empty():
        raise PrinterError(f"'{part.name}' isn't a closed solid and couldn't be repaired ({solid.status().name}), "
                           "so it can't be cut cleanly.")
    return solid


def _from_manifold(solid, name: str) -> Part:
    mesh = solid.to_mesh()
    return Part(name, np.asarray(mesh.vert_properties, dtype=float)[:, :3], np.asarray(mesh.tri_verts, dtype=np.int64))


def parse_axis(axis) -> np.ndarray:
    """'x'/'y'/'z' or a [x, y, z] direction, as a unit vector."""
    if isinstance(axis, str) and axis.strip().lower() in AXES:
        return np.array(AXES[axis.strip().lower()])
    try:
        v = np.array([float(c) for c in (re.split(r"[,\s]+", axis.strip()) if isinstance(axis, str) else axis)], dtype=float)
    except (TypeError, ValueError):
        v = np.zeros(0)
    if v.shape != (3,) or not np.isfinite(v).all() or np.linalg.norm(v) < 1e-9:
        raise PrinterError("axis must be 'x', 'y', 'z' or a direction like '0,1,1'.")
    return v / np.linalg.norm(v)


def describe(parts: list[Part]) -> dict:
    """Sizes and positions of the parts (mm, from the model's lowest corner) plus the cross-section area
    along each axis, which shows where slots, necks and stacked features are."""
    ext = _extent(parts)
    out = {"size_mm": [round(float(x), 2) for x in ext[1] - ext[0]],
           "parts": [{"index": i, "name": p.name, "triangles": int(len(p.faces)),
                      "min_mm": [round(float(x), 2) for x in p.bounds()[0]],
                      "max_mm": [round(float(x), 2) for x in p.bounds()[1]]} for i, p in enumerate(parts)]}
    try:
        sections = {}
        for k, letter in enumerate("xyz"):
            # roll the axes (an even permutation, so solids stay right-way-out) to slice along `letter` at z
            order = [(k + 1) % 3, (k + 2) % 3, k]
            solids = [_manifold(Part(p.name, p.verts[:, order], p.faces)) for p in parts]
            lo, hi = float(ext[0][k]), float(ext[1][k])
            sections[letter] = [[round(lo + (hi - lo) * (i + 0.5) / 20, 1),
                                 round(sum(s.slice(lo + (hi - lo) * (i + 0.5) / 20).area() for s in solids))]
                                for i in range(20)]
    except PrinterError:
        return out
    out["cross_section_mm2"] = sections
    out["note"] = ("cross_section_mm2: for each axis, [position_mm, area_mm2] at 20 even steps; a dip is a "
                   "gap between stacked features.")
    return out


def cut(parts: list[Part], axis, at_mm: float | None = None, fraction: float | None = None, keep: str = "upper",
        only: list[int] | None = None, lay_flat: bool = False) -> tuple[list[Part], dict]:
    """Cut the model with a plane perpendicular to `axis`, keep one side, and cap the cut. The plane is
    at_mm (or fraction of the model's extent) along the axis from the model's lowest point along it."""
    if keep not in ("upper", "lower"):
        raise PrinterError("keep must be 'upper' (the side the axis points to) or 'lower'.")
    if (at_mm is None) == (fraction is None):
        raise PrinterError("Give exactly one of at_mm or fraction.")
    n = parse_axis(axis)
    corners = np.array([[x, y, z] for x in _extent(parts)[:, 0] for y in _extent(parts)[:, 1] for z in _extent(parts)[:, 2]])
    proj = corners @ n
    lo, hi = float(proj.min()), float(proj.max())
    if fraction is not None:
        if not 0 < fraction < 1:
            raise PrinterError("fraction must be between 0 and 1 (exclusive).")
        at_mm = fraction * (hi - lo)
    if not 0 < at_mm < hi - lo:
        raise PrinterError(f"The cut position {at_mm:g} mm is outside the model, which spans 0 to {hi - lo:g} mm "
                           "along that axis.")
    offset = lo + at_mm
    if only is not None:
        bad = [i for i in only if not 0 <= i < len(parts)]
        if bad:
            raise PrinterError(f"There is no part {bad[0]}; the model has parts 0 to {len(parts) - 1}.")
    result: list[Part] = []
    removed = 0
    for i, part in enumerate(parts):
        if only is not None and i not in only:
            result.append(part)
            continue
        solid = _manifold(part)
        upper, lower = solid.split_by_plane([float(c) for c in n], float(offset))
        kept = upper if keep == "upper" else lower
        if kept.is_empty() or kept.volume() < 1e-6:
            removed += 1
            continue
        result.append(_from_manifold(kept, part.name))
    if not result:
        raise PrinterError("That cut removes the whole model.")
    info = {"plane_normal": [round(float(c), 4) for c in n], "plane_offset": float(offset), "keep": keep,
            "parts_removed_entirely": removed}
    if lay_flat:
        # the cut face looks along -n when the upper side is kept, +n when the lower is
        face = -n if keep == "upper" else n
        result = _rotate_to_down(result, face)
        info["plane_normal"] = [0.0, 0.0, 1.0] if keep == "upper" else [0.0, 0.0, -1.0]
        info["plane_offset"] = 0.0
    return result, info


def _rotate_to_down(parts: list[Part], face: np.ndarray) -> list[Part]:
    """Turn the model so `face` (a direction) points straight down and the model sits on z = 0."""
    down = np.array([0.0, 0.0, -1.0])
    v = np.cross(face, down)
    c = float(face @ down)
    if np.linalg.norm(v) < 1e-9:
        R = np.eye(3) if c > 0 else np.diag([1.0, -1.0, -1.0])
    else:
        vx = np.array([[0, -v[2], v[1]], [v[2], 0, -v[0]], [-v[1], v[0], 0]])
        R = np.eye(3) + vx + vx @ vx * (1 / (1 + c))
    moved = [Part(p.name, p.verts @ R.T, p.faces) for p in parts]
    low = np.min([p.verts.min(axis=0) for p in moved], axis=0)
    for p in moved:
        p.verts = p.verts - low
    return moved


def delete_parts(parts: list[Part], indexes: list[int]) -> list[Part]:
    bad = [i for i in indexes if not 0 <= i < len(parts)]
    if bad:
        raise PrinterError(f"There is no part {bad[0]}; the model has parts 0 to {len(parts) - 1}.")
    if not indexes:
        raise PrinterError("Say which parts to delete.")
    left = [p for i, p in enumerate(parts) if i not in set(indexes)]
    if not left:
        raise PrinterError("That would delete every part.")
    low = np.min([p.verts.min(axis=0) for p in left], axis=0)
    return [Part(p.name, p.verts - low, p.faces) for p in left]


def facts(parts: list[Part]) -> dict:
    """Size, volume and whether every part is a closed solid, for the answer after an edit."""
    import trimesh
    ext = _extent(parts)
    closed, volume = True, 0.0
    for p in parts:
        mesh = trimesh.Trimesh(p.verts, p.faces, process=True)
        closed = closed and bool(mesh.is_watertight)
        volume += abs(float(mesh.volume))
    return {"size_mm": [round(float(x), 2) for x in ext[1] - ext[0]], "parts": len(parts),
            "volume_cm3": round(volume / 1000, 2), "watertight": closed,
            "fits_plate": bool(max(ext[1][0] - ext[0][0], ext[1][1] - ext[0][1]) <= PLATE_MM)}


def write_3mf(parts: list[Part], path: Path) -> None:
    """A plain 3MF with one object per part, centred on the plate and sitting on it."""
    ext = _extent(parts)
    shift = np.array([PLATE_MM / 2 - (ext[0][0] + ext[1][0]) / 2, PLATE_MM / 2 - (ext[0][1] + ext[1][1]) / 2, -ext[0][2]])
    out = io.StringIO()
    out.write('<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xml:lang="en-US" '
              'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources>')
    for i, p in enumerate(parts, 1):
        name = re.sub(r'[<>&"]', "_", p.name)[:80]
        out.write(f'<object id="{i}" name="{name}" type="model"><mesh><vertices>')
        for x, y, z in p.verts + shift:
            out.write(f'<vertex x="{x:.5f}" y="{y:.5f}" z="{z:.5f}"/>')
        out.write("</vertices><triangles>")
        for a, b, c in p.faces:
            out.write(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>')
        out.write("</triangles></mesh></object>")
    out.write("</resources><build>")
    for i in range(1, len(parts) + 1):
        out.write(f'<item objectid="{i}"/>')
    out.write("</build></model>")
    types = ('<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/'
             'content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
             'relationships+xml"/><Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-'
             '3dmodel+xml"/></Types>')
    rels = ('<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/'
            '2006/relationships"><Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/'
            '3dmanufacturing/2013/01/3dmodel"/></Relationships>')
    tmp = path.with_suffix(path.suffix + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", types)
        z.writestr("_rels/.rels", rels)
        z.writestr("3D/3dmodel.model", out.getvalue())
    tmp.replace(path)


# ---------- preview ----------

VIEWS = (("front", 0, 90), ("side", 90, 90), ("top", 0, 0), ("angle", 35, 62))   # (name, azimuth, elevation)
TILE = 480


def _view_matrix(az: float, el: float) -> np.ndarray:
    """Rows: screen x, screen y (up), depth (towards the viewer). Azimuth turns about z; elevation 90 = from the side."""
    a, e = math.radians(az), math.radians(el)
    # camera direction (from the model to the eye): starts at -y (front), swings by azimuth, rises by elevation
    eye = np.array([math.sin(a) * math.sin(e), -math.cos(a) * math.sin(e), math.cos(e)])
    eye /= np.linalg.norm(eye)
    up = np.array([0.0, 0.0, 1.0]) if abs(eye[2]) < 0.99 else np.array([0.0, 1.0, 0.0])
    right = np.cross(up, eye)
    right /= np.linalg.norm(right)
    true_up = np.cross(eye, right)
    return np.array([right, true_up, eye])


def preview(parts: list[Part], title: str = "", plane: tuple | None = None) -> bytes:
    """A PNG with the model seen from four angles (front, side, top, 3/4), the cut face in orange,
    and a small axis key (X red, Y green, Z blue) so positions in the answers can be matched."""
    from PIL import Image, ImageDraw
    ext = _extent(parts)
    centre = (ext[0] + ext[1]) / 2
    radius = float(np.linalg.norm(ext[1] - ext[0])) / 2 or 1.0
    ss = 2
    sheet = Image.new("RGB", (TILE * 2, TILE * 2 + 44), (24, 27, 34))
    sd = ImageDraw.Draw(sheet)
    sd.text((14, 12), _fit_title(title, ext), fill=(236, 238, 242), font=font(18, "bold"))
    for k, (label, az, el) in enumerate(VIEWS):
        M = _view_matrix(az, el)
        tile = Image.new("RGB", (TILE * ss, TILE * ss), (32, 36, 45))
        d = ImageDraw.Draw(tile)
        scale = TILE * ss * 0.42 / radius
        faces_all, depth_all, shade_all, cut_all = [], [], [], []
        for p in parts:
            v = (p.verts - centre) @ M.T
            tri = v[p.faces]                                      # (m, 3, 3)
            nrm = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
            ln = np.linalg.norm(nrm, axis=1)
            ln[ln == 0] = 1
            nrm = nrm / ln[:, None]
            facing = nrm[:, 2]                                    # >0: towards the viewer
            light = np.clip(facing * 0.75 + nrm[:, 1] * 0.25 + nrm[:, 0] * 0.1, 0, 1)
            cutmask = np.zeros(len(tri), bool)
            if plane is not None:
                n, off = np.asarray(plane[0], float), float(plane[1])
                d0 = p.verts[p.faces] @ n - off
                cutmask = (np.abs(d0) < 1e-3).all(axis=1)
            keep = facing > -0.02
            faces_all.append(tri[keep]), depth_all.append(tri[keep][:, :, 2].mean(axis=1))
            shade_all.append(light[keep]), cut_all.append(cutmask[keep])
        tri = np.concatenate(faces_all)
        order = np.argsort(np.concatenate(depth_all))
        shade, cutmask = np.concatenate(shade_all), np.concatenate(cut_all)
        cx = cy = TILE * ss / 2
        xy = np.stack([cx + tri[:, :, 0] * scale, cy - tri[:, :, 1] * scale], axis=2)
        for i in order:
            s = 0.28 + 0.72 * shade[i]
            col = (int(255 * s), int(140 * s), int(40 * s)) if cutmask[i] else (int(150 * s), int(178 * s), int(215 * s))
            d.polygon([tuple(pt) for pt in xy[i]], fill=col)
        tile = tile.resize((TILE, TILE), Image.LANCZOS)
        td = ImageDraw.Draw(tile)
        td.text((10, 8), label, fill=(154, 161, 175), font=font(15))
        for axis, colour, txt in ((0, (229, 72, 77), "X"), (1, (48, 164, 108), "Y"), (2, (80, 130, 235), "Z")):
            vec = M[:2, axis]
            x1, y1 = 40 + vec[0] * 26, TILE - 40 - vec[1] * 26
            td.line((40, TILE - 40, x1, y1), fill=colour, width=3)
            td.text((x1 + 3, y1 - 8), txt, fill=colour, font=font(13, "bold"))
        sheet.paste(tile, ((k % 2) * TILE, 44 + (k // 2) * TILE))
    buf = io.BytesIO()
    sheet.save(buf, "PNG")
    return buf.getvalue()


def _fit_title(title: str, ext: np.ndarray) -> str:
    size = ext[1] - ext[0]
    return f"{title}  -  {size[0]:.1f} x {size[1]:.1f} x {size[2]:.1f} mm (X x Y x Z)"[:110]
