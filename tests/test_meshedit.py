"""Cutting, deleting and previewing models on the server (meshedit.py and its chat tools)."""
import zipfile

import numpy as np
import pytest

from printer_control import meshedit as me, tools
from printer_control.bambu import PrinterError
from test_bambu_tools import Clock, FakePrinter, SimpleFeed
from ziputil import put

CORNERS = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)]
TRIS = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5),
        (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
PNG = b"\x89PNG"


def mesh_xml(oid, size):
    sx, sy, sz = size
    verts = "".join(f'<vertex x="{x * sx}" y="{y * sy}" z="{z * sz}"/>' for x, y, z in CORNERS)
    tris = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in TRIS)
    return f'<object id="{oid}" type="model"><mesh><vertices>{verts}</vertices><triangles>{tris}</triangles></mesh></object>'


def write_3mf(path, boxes, production=False):
    """Boxes (size, translation) as separate build items; production=True keeps the meshes in an
    external file reached through components, as Bambu / MakerWorld files do."""
    head = ('<?xml version="1.0"?><model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
            'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">')
    with zipfile.ZipFile(path, "w") as z:
        items, resources = "", ""
        for i, (size, at) in enumerate(boxes, 1):
            t = f'transform="1 0 0 0 1 0 0 0 1 {at[0]} {at[1]} {at[2]}"'
            if production:
                put(z, f"3D/Objects/o{i}.model", head + "<resources>" + mesh_xml(i, size) + "</resources></model>")
                resources += (f'<object id="{100 + i}" type="model"><components><component '
                              f'p:path="/3D/Objects/o{i}.model" objectid="{i}"/></components></object>')
                items += f'<item objectid="{100 + i}" {t}/>'
            else:
                resources += mesh_xml(i, size)
                items += f'<item objectid="{i}" {t}/>'
        put(z, "3D/3dmodel.model", f"{head}<resources>{resources}</resources><build>{items}</build></model>")


def box_parts(size=(10, 10, 10)):
    return [me.Part("box", np.array(CORNERS, float) * size, np.array(TRIS))]


def test_a_box_is_cut_capped_and_stays_watertight():
    parts, _ = me.cut(box_parts(), "z", at_mm=4, keep="upper")
    f = me.facts(parts)
    assert f["size_mm"] == [10, 10, 6] and f["watertight"] and f["volume_cm3"] == 0.6
    lower, _ = me.cut(box_parts(), "z", fraction=0.25, keep="lower")
    assert me.facts(lower)["size_mm"] == [10, 10, 2.5]


def test_a_slanted_axis_cut_keeps_a_closed_solid():
    parts, _ = me.cut(box_parts(), "1,1,0", fraction=0.5, keep="upper")
    f = me.facts(parts)
    assert f["watertight"] and f["volume_cm3"] == pytest.approx(0.5, abs=1e-3)


def test_lay_flat_puts_the_cut_face_on_the_bed():
    parts, _ = me.cut(box_parts(), "x", at_mm=3, keep="lower", lay_flat=True)
    v = parts[0].verts
    assert v[:, 2].min() == pytest.approx(0)
    assert me.facts(parts)["size_mm"] == pytest.approx([10, 10, 3])     # the 3 mm slab now lies on its cut face
    assert (np.abs(v[:, 2]) < 1e-6).sum() >= 4                           # the capped face is on z = 0
    up, _ = me.cut(box_parts(), "z", at_mm=4, keep="upper", lay_flat=True)
    assert me.facts(up)["size_mm"] == pytest.approx([10, 10, 6])


@pytest.mark.parametrize("bad", [dict(), dict(at_mm=1, fraction=0.5), dict(at_mm=0), dict(at_mm=10),
                                 dict(fraction=1.2), dict(at_mm=5, keep="middle"), dict(at_mm=5, only=[3])])
def test_bad_cuts_are_refused(bad):
    with pytest.raises(PrinterError):
        me.cut(box_parts(), "z", **bad)


def test_bad_axes_are_refused():
    for axis in ("w", "0,0,0", "1,2"):
        with pytest.raises(PrinterError):
            me.parse_axis(axis)


def test_an_open_mesh_that_cannot_be_repaired_is_refused_plainly():
    part = me.Part("sheet", np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [5, 5, 5], [6, 5, 5], [5, 6, 5]], float),
                   np.array([[0, 1, 2], [3, 4, 5]]))
    with pytest.raises(PrinterError, match="closed solid"):
        me.cut([part], "z", at_mm=2.5)


def test_a_3mf_with_components_and_transforms_loads_in_the_placed_frame(tmp_path):
    path = tmp_path / "m.3mf"
    write_3mf(path, [((10, 10, 10), (100, 50, 20)), ((5, 5, 5), (130, 50, 20))], production=True)
    parts = me.load_parts(path)
    assert len(parts) == 2
    assert np.allclose(me.describe(parts)["size_mm"], [35, 10, 10])
    assert parts[0].bounds()[0].tolist() == [0, 0, 0]                    # moved so the model's lowest corner is 0


def test_delete_parts_and_write_round_trip(tmp_path):
    path = tmp_path / "m.3mf"
    write_3mf(path, [((10, 10, 10), (0, 0, 0)), ((5, 5, 5), (30, 0, 0))])
    parts = me.load_parts(path)
    left = me.delete_parts(parts, [0])
    assert len(left) == 1 and me.facts(left)["size_mm"] == pytest.approx([5, 5, 5])
    for bad in ([], [5], [0, 1]):
        with pytest.raises(PrinterError):
            me.delete_parts(parts, bad)
    out = tmp_path / "out.3mf"
    me.write_3mf(left, out)
    back = me.load_parts(out)
    assert me.facts(back)["watertight"] and me.facts(back)["size_mm"] == pytest.approx([5, 5, 5])


def test_cross_sections_show_a_gap_between_stacked_boxes(tmp_path):
    path = tmp_path / "m.3mf"
    write_3mf(path, [((10, 10, 10), (0, 0, 0)), ((10, 10, 10), (0, 0, 20))])
    areas = [a for _, a in me.describe(me.load_parts(path))["cross_section_mm2"]["z"]]
    assert areas[0] == 100 and areas[-1] == 100 and 0 in areas


def test_the_preview_is_a_png():
    png = me.preview(box_parts(), "box", ([0, 0, 1], 5))
    assert png[:4] == PNG and len(png) > 2000


# ---------- the chat tools ----------

def test_the_tools_list_cut_delete_and_never_touch_the_original(tmp_path):
    clock = Clock()
    folder = tmp_path / "models"
    folder.mkdir()
    write_3mf(folder / "stack.3mf", [((10, 10, 10), (0, 0, 0)), ((10, 10, 10), (0, 0, 20))])
    t = {f.__name__: f for f in tools.build(FakePrinter(), {"printer": SimpleFeed()}, tmp_path,
                                            sleep=clock.sleep, clock=clock)}
    before = (folder / "stack.3mf").read_bytes()
    listing = t["list_model_parts"]("stack.3mf")
    assert [p["name"] for p in listing["parts"]] == ["object 1", "object 2"]
    text, image = t["cut_model"]("stack.3mf", axis="z", at_mm=15, keep="upper", lay_flat=True)
    assert "stack-cut.3mf" in text and image.data[:4] == PNG
    assert (folder / "stack-cut.3mf").is_file() and (folder / "stack-cut.3mf.preview.png").is_file()
    assert "stack-cut-2.3mf" in t["cut_model"]("stack.3mf", at_mm=15)[0]      # a second cut never overwrites the first
    assert "top_only.3mf" in t["delete_model_parts"]("stack.3mf", "0", name="top only")[0]
    assert (folder / "stack.3mf").read_bytes() == before
    assert t["cut_model"]("missing.3mf", at_mm=1).startswith("Failed:")
    assert t["cut_model"]("stack.3mf", at_mm=500).startswith("Failed:")
    assert t["preview_model"]("stack.3mf")[1].data[:4] == PNG
