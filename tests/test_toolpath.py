"""The G-code parser behind the live 3D viewer, and the cache that serves it."""
import gzip
import json
import math
import os
import zipfile

from printer_control import toolpath
from test_job import threemf
from ziputil import put

HEAD = "G90\nM83\nG1 X5 Y5 E5\n"      # start-up purge: must be ignored


def gcode(*layers: str) -> list:
    """Lines of a file: a start block, then each given layer body behind its CHANGE_LAYER."""
    text = HEAD
    for i, body in enumerate(layers, 1):
        text += f"; CHANGE_LAYER\n; Z_HEIGHT: {i * 0.2:.2f}\n{body}\n"
    return text.splitlines()


SQUARE = """; FEATURE: Outer wall
G1 X10 Y10 F3000
G1 X20 Y10 E.5
G1 X20 Y20 E.5
G1 X10 Y20 E.5"""


def test_layers_are_split_and_numbered_and_the_start_block_ignored():
    layers = toolpath.parse(gcode(SQUARE, SQUARE.replace("X20", "X30")))
    assert [l.z for l in layers] == [0.2, 0.4]
    assert layers[0].paths == [(0, [1000, 1000, 2000, 1000, 2000, 2000, 1000, 2000])]
    assert layers[1].paths[0][1][2] == 3000


def test_no_layers_gives_nothing():
    assert toolpath.parse(["G1 X1 Y1 E1", "; nothing"]) == []


def test_trailing_comments_are_ignored():
    body = """; FEATURE: Inner wall
G1 X10 Y10 F9000 ; E9 would extrude
G1 X20 Y10 E.5 ; the first one"""
    (layer,) = toolpath.parse(gcode(body))
    assert [p for _, p in layer.paths] == [[1000, 1000, 2000, 1000]]


def test_a_path_starts_at_the_position_the_nozzle_travelled_to():
    body = """; FEATURE: Inner wall
G1 X10 Y10 F9000
G1 X20 Y10 E.5
G1 X40 Y10 F9000
G1 X50 Y10 E.5
G1 X50 Y20 E-.2
G1 X50 Y30 E.5"""
    (layer,) = toolpath.parse(gcode(body))
    assert [p for _, p in layer.paths] == [[1000, 1000, 2000, 1000], [4000, 1000, 5000, 1000],
                                           [5000, 2000, 5000, 3000]]


def test_wipe_is_not_printing_but_position_is_tracked():
    body = """; FEATURE: Outer wall
G1 X10 Y10 F9000
G1 X20 Y10 E.5
; WIPE_START
G1 X25 Y10 E.1
G1 X25 Y15 E.1
; WIPE_END
G1 X30 Y15 E.5"""
    (layer,) = toolpath.parse(gcode(body))
    assert [p for _, p in layer.paths] == [[1000, 1000, 2000, 1000], [2500, 1500, 3000, 1500]]


def test_features_map_to_type_codes():
    names = {"Outer wall": 0, "Overhang wall": 0, "Floating vertical shell": 0, "Inner wall": 1,
             "Top surface": 2, "Bottom surface": 2, "Sparse infill": 3, "Internal solid infill": 3,
             "Gap infill": 3, "Bridge": 3, "Support": 4, "Support interface": 4, "Custom": 4,
             "Something new": 4}
    body = ""
    for i, name in enumerate(names):
        body += f"; FEATURE: {name}\nG1 X{i * 10} Y0 F9000\nG1 X{i * 10 + 5} Y0 E.2\n"
    (layer,) = toolpath.parse(gcode(body))
    assert [t for t, _ in layer.paths] == list(names.values())


def test_a_feature_change_starts_a_new_path_even_without_travel():
    body = """; FEATURE: Inner wall
G1 X0 Y0 F9000
G1 X10 Y0 E.2
; FEATURE: Outer wall
G1 X20 Y0 E.2"""
    (layer,) = toolpath.parse(gcode(body))
    assert layer.paths == [(1, [0, 0, 1000, 0]), (0, [1000, 0, 2000, 0])]


def arc_points(flat):
    return list(zip(flat[0::2], flat[1::2]))


def test_an_extruding_arc_becomes_points_on_the_circle_ending_at_the_target():
    for cmd, end in (("G2", (10, 0)), ("G3", (-10, 0))):
        body = f"""; FEATURE: Outer wall
G1 X0 Y10 F9000
{cmd} X{end[0]} Y{end[1]} I0 J-10 E1.5"""
        # centre is (0,0); start (0,10) radius 10; a half circle either way round
        (layer,) = toolpath.parse(gcode(body))
        (kind, flat), = layer.paths
        pts = arc_points(flat)
        assert len(pts) >= 3
        assert pts[0] == (0, 1000) and pts[-1] == (end[0] * 100, end[1] * 100)
        assert all(abs(math.hypot(x, y) / 100 - 10) <= 0.02 for x, y in pts)
        # direction: G2 is clockwise (x grows first from the top), G3 the other way
        assert (pts[1][0] > 0) == (cmd == "G2")


def test_a_full_circle_arc_has_many_points():
    body = """; FEATURE: Outer wall
G1 X0 Y10 F9000
G2 X0 Y10 I0 J-10 E3"""
    (layer,) = toolpath.parse(gcode(body))
    pts = arc_points(layer.paths[0][1])
    assert len(pts) >= 8 and pts[0] == pts[-1]


def test_near_duplicate_and_collinear_points_are_dropped_but_ends_kept():
    body = """; FEATURE: Outer wall
G1 X0 Y0 F9000
G1 X5 Y0 E.1
G1 X5.03 Y0.01 E.01
G1 X10 Y0.01 E.1
G1 X15 Y0 E.1
G1 X20 Y5 E.1
G1 X20.02 Y5.01 E.01"""
    (layer,) = toolpath.parse(gcode(body))
    flat = layer.paths[0][1]
    assert flat[:2] == [0, 0] and flat[-2:] == [2002, 501]
    assert arc_points(flat) == [(0, 0), (1500, 0), (2000, 500), (2002, 501)] or \
        arc_points(flat)[:2] == [(0, 0), (1500, 0)]
    assert len(flat) // 2 <= 4


def test_integer_units_of_a_hundredth_of_a_millimetre():
    body = """; FEATURE: Outer wall
G1 X1.234 Y2.344 F9000
G1 X3.456 Y2.344 E.1"""
    (layer,) = toolpath.parse(gcode(body))
    assert layer.paths[0][1] == [123, 234, 346, 234]
    assert all(isinstance(v, int) for v in layer.paths[0][1])


def test_nothing_after_the_last_layer_is_read():
    lines = gcode(SQUARE) + ["; EXECUTABLE_BLOCK_END", "G1 X100 Y100 F9000", "G1 X120 Y100 E1"]
    (layer,) = toolpath.parse(lines)
    assert len(layer.paths) == 1


def test_a_path_of_one_point_is_dropped():
    body = """; FEATURE: Outer wall
G1 X1 Y1 F9000
G1 X1.01 Y1 E.01"""
    (layer,) = toolpath.parse(gcode(body))
    assert layer.paths == []


# ---------- time: what the dashboard's nozzle is paced by ----------

TIMED = """M204 S1000
; FEATURE: Outer wall
G1 X10 Y10 F12000
G1 X20 Y10 E.5 F6000
G1 X20 Y20 E.5
G1 X40 Y20 F12000
G1 X50 Y20 E.5 F6000"""
# At 1000 mm/s2 a move starts and ends at rest: 10 mm at 100 mm/s takes 0.1 s cruising plus 0.1 s
# speeding up and slowing down (0.2 s); the 20 mm travel at 200 mm/s never reaches its speed and
# takes 2 * sqrt(20 / 1000) = 0.283 s. The first travel starts from an unknown position: no time.


def test_each_path_knows_its_travel_and_print_time_in_milliseconds():
    (layer,) = toolpath.parse(gcode(TIMED))
    assert layer.times == [(0, 400), (283, 200)]
    assert layer.ms == 883


def test_retraction_and_wipe_after_the_last_path_stay_in_the_layer():
    body = """M204 S1000
; FEATURE: Outer wall
G1 X10 Y10 F6000
G1 X20 Y10 E.5
G1 E-.8 F1800
; WIPE_START
G1 X25 Y10 E-.2 F6000
; WIPE_END"""
    # retract 0.8 mm at 30 mm/s: 2 * sqrt(0.8 / 1000) = 0.057 s; wipe 5 mm: 2 * sqrt(5 / 1000) = 0.141 s
    (layer,) = toolpath.parse(gcode(body))
    assert layer.times == [(0, 200)]
    assert layer.ms == 398


def test_a_dropped_path_hands_its_time_to_the_next_one():
    body = """M204 S1000
; FEATURE: Outer wall
G1 X1 Y1 F6000
G1 X1.01 Y1 E.01
G1 X10 Y1 F6000
G1 X20 Y1 E.5"""
    (layer,) = toolpath.parse(gcode(body))
    assert len(layer.times) == 1 and layer.times[0][1] == 200
    assert layer.ms == sum(layer.times[0]) and layer.times[0][0] > 0


def test_times_are_scaled_to_the_slicers_own_estimate():
    # the plain sum is 883 ms; the slicer, which knows the machine better, says 2 s for the model
    lines = ["; model printing time: 2s; total estimated time: 9s"] + gcode(TIMED)
    (layer,) = toolpath.parse(lines)
    assert abs(layer.ms - 2000) <= 2
    assert layer.times[1] == (round(283 * 2000 / 883), round(200 * 2000 / 883))


def test_slicer_time_with_hours_and_minutes():
    assert toolpath.slicer_seconds("1h 56m 39s") == 6999
    assert toolpath.slicer_seconds("2d 1m") == 172860
    assert toolpath.slicer_seconds("nonsense") == 0


# ---------- the JSON shapes ----------

def mixed():
    body = SQUARE + """
; FEATURE: Sparse infill
G1 X12 Y12 F9000
G1 X18 Y18 E.3"""
    return toolpath.parse(gcode(body, "; FEATURE: Sparse infill\nG1 X50 Y60 F9000\nG1 X70 Y60 E.3"))


def test_shell_has_only_outer_walls_with_bounds_and_height():
    s = toolpath.shell(mixed())
    assert s["unit"] == 0.01 and s["total_layers"] == 2 and s["height"] == 0.4
    assert s["bounds"] == [1000, 1000, 2000, 2000]
    assert [{k: v for k, v in l.items() if k != "ms"} for l in s["layers"]] == [
        {"z": 0.2, "paths": [[1000, 1000, 2000, 1000, 2000, 2000, 1000, 2000]]}, {"z": 0.4, "paths": []}]
    assert [l["ms"] for l in s["layers"]] == [l.ms for l in mixed()]   # each layer's estimated time


def test_shell_bounds_fall_back_to_all_paths_when_no_outer_walls():
    s = toolpath.shell(toolpath.parse(gcode("; FEATURE: Sparse infill\nG1 X5 Y6 F9000\nG1 X7 Y9 E.2")))
    assert s["bounds"] == [500, 600, 700, 900]


def test_layer_detail_has_every_path_with_its_type_and_is_one_based():
    d = toolpath.layer_detail(mixed(), 1)
    assert d["layer"] == 1 and d["z"] == 0.2
    assert d["paths"][0] == [0, 1000, 1000, 2000, 1000, 2000, 2000, 1000, 2000]
    assert d["paths"][1] == [3, 1200, 1200, 1800, 1800]
    # [travel to the path, printing it] in ms for each path, and the whole layer
    assert len(d["times"]) == 2 and all(len(t) == 2 for t in d["times"])
    assert d["ms"] >= sum(a + b for a, b in d["times"]) > 0
    assert toolpath.layer_detail(mixed(), 0) is None and toolpath.layer_detail(mixed(), 3) is None


# ---------- the cache ----------

def write(path, body, **kw):
    path.write_bytes(threemf(**{"Metadata/plate_1.gcode": "\n".join(gcode(*body)), **kw}))


def test_toolpaths_parses_once_and_serves_compact_json_with_job_info(tmp_path):
    path = tmp_path / "current.3mf"
    write(path, [SQUARE, SQUARE])
    tp = toolpath.Toolpaths(path)
    etag, raw, gz = tp.shell_bytes()
    assert tp.shell_bytes()[1] is raw and tp.parses == 1
    body = json.loads(raw)
    assert b", " not in raw and b": " not in raw
    assert body["total_layers"] == 2 and body["pause_layers"] == [70]
    assert body["file"] == {"filament": "PETG", "color": "#000000"}
    assert json.loads(gzip.decompress(gz)) == body
    assert etag.startswith('"') and etag.endswith('"')


def test_layer_bytes_and_etags(tmp_path):
    path = tmp_path / "current.3mf"
    write(path, [SQUARE, SQUARE])
    tp = toolpath.Toolpaths(path)
    e1, raw, gz = tp.layer_bytes(1)
    e2, *_ = tp.layer_bytes(2)
    assert e1 != e2 and e1 != tp.shell_bytes()[0]
    assert json.loads(raw)["layer"] == 1 and json.loads(gzip.decompress(gz)) == json.loads(raw)
    assert tp.layer_bytes(3) is None and tp.layer_bytes(0) is None and tp.parses == 1


def test_a_changed_file_is_parsed_again(tmp_path):
    path = tmp_path / "current.3mf"
    write(path, [SQUARE])
    tp = toolpath.Toolpaths(path)
    first = tp.shell_bytes()
    write(path, [SQUARE, SQUARE])
    os.utime(path, ns=(1, 2_000_000_000))
    second = tp.shell_bytes()
    assert tp.parses == 2 and second[0] != first[0] and json.loads(second[1])["total_layers"] == 2


def test_missing_file_not_a_zip_and_no_gcode_give_none(tmp_path):
    tp = toolpath.Toolpaths(tmp_path / "current.3mf")
    assert tp.shell_bytes() is None and tp.layer_bytes(1) is None
    (tmp_path / "current.3mf").write_bytes(b"not a zip")
    assert tp.shell_bytes() is None
    (tmp_path / "current.3mf").write_bytes(threemf(**{"Metadata/plate_1.gcode": None}))
    os.utime(tmp_path / "current.3mf", ns=(1, 5_000_000_000))
    assert tp.shell_bytes() is None and tp.layer_bytes(1) is None


# --- the expected picture for the judge: the toolpath up to a layer, seen from above ----------

def expected_layers():
    """Three layers of a square at the front left of the bed (x 20-60 mm, y 10-50 mm); layer 3 adds
    a second square at the back right and some infill."""
    def sq(x0, y0, x1, y1):
        return [x0 * 100, y0 * 100, x1 * 100, y0 * 100, x1 * 100, y1 * 100, x0 * 100, y1 * 100, x0 * 100, y0 * 100]
    base = [(0, sq(20, 10, 60, 50))]
    return [toolpath.Layer(z=0.2, paths=base), toolpath.Layer(z=0.4, paths=base),
            toolpath.Layer(z=0.6, paths=base + [(0, sq(200, 200, 240, 240)), (3, sq(30, 20, 50, 40))])]


def expected_img(n):
    import io
    from PIL import Image
    return Image.open(io.BytesIO(toolpath.render_expected(expected_layers(), n))).convert("RGB")


def lit(img, x_mm, y_mm):
    """The pixel at a bed position (front of the bed at the bottom of the picture)."""
    k = toolpath.EXPECTED_PX_PER_MM
    return img.getpixel((round(x_mm * k), round((toolpath.BED_MM - y_mm) * k)))


def test_the_expected_picture_is_a_square_png_of_the_bed_with_the_front_at_the_bottom():
    img = expected_img(1)
    side = round(toolpath.BED_MM * toolpath.EXPECTED_PX_PER_MM)
    assert img.size == (side, side)
    assert lit(img, 20, 30) == (255, 255, 255)              # the part's left wall, front left, is drawn white
    assert lit(img, 20, 230) == lit(img, 140, 140)          # nothing at the back left: the front is at the bottom


def test_layers_after_the_current_one_are_not_drawn():
    assert lit(expected_img(2), 220, 240) == lit(expected_img(2), 140, 140)
    assert lit(expected_img(3), 220, 240) != lit(expected_img(3), 140, 140)


def test_only_the_current_layer_shows_its_infill_and_older_layers_are_dimmer():
    assert lit(expected_img(3), 40, 20) != lit(expected_img(2), 40, 20)        # infill edge, layer 3 only
    # the wall of layer 1 as an older layer (picture 3 draws it dim, then layer 3's own on top)
    dim_only = toolpath.render_expected([toolpath.Layer(z=0.2, paths=[(0, expected_layers()[0].paths[0][1])]),
                                         toolpath.Layer(z=0.4, paths=[])], 2)
    import io
    from PIL import Image
    older = Image.open(io.BytesIO(dim_only)).convert("RGB")
    assert 0 < sum(lit(older, 20, 30)) < 765 and sum(lit(expected_img(1), 20, 30)) == 765


def test_a_layer_past_the_end_gives_nothing():
    assert toolpath.render_expected(expected_layers(), 4) is None and toolpath.render_expected(expected_layers(), 0) is None


def sliced_file(tmp_path, layers=3):
    gcode = "; HEADER_BLOCK_START\n; total layer number: %d\n; HEADER_BLOCK_END\n" % layers
    for n in range(layers):
        gcode += (f"; CHANGE_LAYER\n; Z_HEIGHT: {(n + 1) * 0.2:.2f}\n; FEATURE: Outer wall\n"
                  "G1 X20 Y10 F3000\nG1 X60 Y10 E1\nG1 X60 Y50 E1\n")
    path = tmp_path / "current.3mf"
    with zipfile.ZipFile(path, "w") as z:
        put(z, "Metadata/plate_1.gcode", gcode)
    return path


def test_expected_png_comes_from_the_running_jobs_file_and_is_cached(tmp_path):
    tp = toolpath.Toolpaths(sliced_file(tmp_path))
    first = tp.expected_png(2, total_layers=3)
    assert first.startswith(b"\x89PNG") and tp.expected_png(2, total_layers=3) is first


def test_expected_png_is_none_without_a_file_or_for_a_different_job_or_a_bad_layer(tmp_path):
    assert toolpath.Toolpaths(tmp_path / "none.3mf").expected_png(2, 3) is None
    tp = toolpath.Toolpaths(sliced_file(tmp_path))
    assert tp.expected_png(2, total_layers=50) is None      # the file is another job's
    assert tp.expected_png(9, total_layers=3) is None and tp.expected_png(None, 3) is None


def test_expected_png_needs_the_printers_layer_count_so_a_stale_file_is_never_trusted(tmp_path):
    tp = toolpath.Toolpaths(sliced_file(tmp_path))
    assert tp.expected_png(2, total_layers=None) is None and tp.expected_png(2, total_layers=0) is None
