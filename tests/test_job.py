"""What the watcher learns about the job from the sliced file on the printer."""
import io
import json
import zipfile

from printer_control import job
from ziputil import put

SLICE_INFO = """<?xml version="1.0" encoding="UTF-8"?>
<config><plate>
  <metadata key="index" value="1"/>
  <metadata key="weight" value="2.80"/>
  <metadata key="support_used" value="false"/>
  <metadata key="prediction" value="1800"/>
  <object identify_id="106" name="nut_top" skipped="false" />
  <object identify_id="128" name="nut_bottom" skipped="false" />
  <filament id="1" type="PETG" color="#000000" used_g="2.80"/>
  <pause_list><pause index="1" layer="70" percent="76" remaining_time="7" /></pause_list>
</plate></config>"""

PLATE = {"bbox_objects": [
    {"bbox": [106.5, 121.7, 116.4, 131.4], "layer_height": 0.2, "name": "nut_top"},
    {"bbox": [142.0, 124.1, 152.4, 134.3], "layer_height": 0.2, "name": "nut_bottom"}],
    "bed_type": "textured_plate"}

GCODE = """; HEADER_BLOCK_START
; total layer number: 132
; model label id: 106,128
; object max height: 13.80,21.16
; max_z_height: 21.16
; HEADER_BLOCK_END
G1 X1 Y1
"""


def threemf(**replace) -> bytes:
    files = {"Metadata/slice_info.config": SLICE_INFO, "Metadata/plate_1.json": json.dumps(PLATE),
             "Metadata/plate_1.gcode": GCODE, "Metadata/plate_1.png": b"\x89PNG-plate",
             "Metadata/top_1.png": b"\x89PNG-top", **replace}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            if data is not None:
                put(z, name, data)
    return buf.getvalue()


def test_reads_parts_filament_and_previews(tmp_path):
    path = tmp_path / "a.3mf"
    path.write_bytes(threemf())
    info = job.read(path)
    assert [(p.name, p.height) for p in info.parts] == [("nut_top", 13.8), ("nut_bottom", 21.16)]
    assert info.parts[0].bbox == (106.5, 121.7, 116.4, 131.4)
    assert (info.filament, info.color, info.bed) == ("PETG", "#000000", "textured_plate")
    assert (info.total_layers, info.layer_height, info.supports, info.pause_layers) == (132, 0.2, False, [70])
    assert info.previews == {"angled": b"\x89PNG-plate", "top-down": b"\x89PNG-top"}


def test_reads_the_slicers_estimated_print_time(tmp_path):
    path = tmp_path / "a.3mf"
    path.write_bytes(threemf())
    assert job.read(path).minutes == 30
    path.write_bytes(threemf(**{"Metadata/slice_info.config": SLICE_INFO.replace('value="1800"', 'value="x"')}))
    assert job.read(path).minutes is None


def test_a_file_missing_pieces_still_gives_what_it_has(tmp_path):
    path = tmp_path / "a.3mf"
    path.write_bytes(threemf(**{"Metadata/plate_1.json": None, "Metadata/top_1.png": None,
                                "Metadata/plate_1.gcode": "G1 X1\n"}))
    info = job.read(path)
    assert [(p.name, p.bbox, p.height) for p in info.parts] == [("nut_top", None, None), ("nut_bottom", None, None)]
    assert info.filament == "PETG" and list(info.previews) == ["angled"]
    assert "nut_top" in job.expectation(info, layer=10)


def test_not_a_sliced_file_gives_none(tmp_path):
    path = tmp_path / "a.3mf"
    path.write_bytes(b"not a zip")
    assert job.read(path) is None


def test_expectation_says_how_small_how_tall_and_where(tmp_path):
    path = tmp_path / "a.3mf"
    path.write_bytes(threemf())
    text = job.expectation(job.read(path), layer=75)
    assert "nut_top" in text and "9.9 x 9.7 mm" in text
    assert "black" in text and "PETG" in text
    assert "about 15 mm" in text                      # layer 75 x 0.2 mm
    assert "finished" in text                          # nut_top (13.8 mm) is already done
    assert "4% of the bed's width" in text
    assert "44% from the left" in text and "49% from the front" in text
    assert "layer 70" in text


def test_expectation_before_any_layer_is_known(tmp_path):
    path = tmp_path / "a.3mf"
    path.write_bytes(threemf())
    assert "nut_top" in job.expectation(job.read(path), layer=None)


# ---------- finding the file on the printer ----------

class FakeDownloads:
    def __init__(self, have: dict):
        self.have, self.asked = have, []

    def __call__(self, remote, local):
        self.asked.append(remote)
        if remote not in self.have:
            raise job.PrinterError("no such file")
        local.write_bytes(self.have[remote])


def test_lookup_finds_a_handy_job_in_the_cache_folder_and_fetches_it_once(tmp_path):
    downloads = FakeDownloads({"cache/coupon.3mf": threemf()})
    lookup = job.Lookup(downloads, tmp_path)
    state = {"subtask_name": "coupon", "gcode_file": "/data/Metadata/plate_1.gcode"}
    assert lookup(state).parts[0].name == "nut_top"
    asked = len(downloads.asked)
    assert lookup(state).parts[0].name == "nut_top" and len(downloads.asked) == asked


def test_lookup_finds_a_file_claude_uploaded(tmp_path):
    downloads = FakeDownloads({"benchy.gcode.3mf": threemf()})
    assert job.Lookup(downloads, tmp_path)({"subtask_name": "benchy"}) is not None


def test_lookup_gives_none_when_the_file_is_not_there_and_does_not_hammer_the_printer(tmp_path):
    clock = [1000.0]
    downloads = FakeDownloads({})
    lookup = job.Lookup(downloads, tmp_path, now=lambda: clock[0])
    assert lookup({"subtask_name": "x"}) is None
    asked = len(downloads.asked)
    assert lookup({"subtask_name": "x"}) is None and len(downloads.asked) == asked
    clock[0] += job.RETRY_SECONDS + 1
    lookup({"subtask_name": "x"})
    assert len(downloads.asked) > asked


def test_lookup_starts_over_for_the_next_job(tmp_path):
    other = threemf(**{"Metadata/slice_info.config": SLICE_INFO.replace("PETG", "PLA")})
    lookup = job.Lookup(FakeDownloads({"cache/a.3mf": threemf(), "cache/b.3mf": other}), tmp_path)
    assert lookup({"subtask_name": "a"}).filament == "PETG"
    assert lookup({"subtask_name": "b"}).filament == "PLA"


def test_lookup_without_a_job_name(tmp_path):
    assert job.Lookup(FakeDownloads({}), tmp_path)({}) is None


# ---------- what the watcher is told (prompt redesign) ----------

SETTINGS = json.dumps({"brim_type": "auto_brim", "brim_width": "5", "skirt_loops": "0",
                       "enable_prime_tower": "1", "ironing_type": "no ironing",
                       "print_sequence": "by layer", "support_type": "tree(auto)"})


def test_reads_brim_ironing_order_and_tower_from_the_project_settings(tmp_path):
    path = tmp_path / "a.3mf"
    path.write_bytes(threemf(**{"Metadata/project_settings.config": SETTINGS}))
    info = job.read(path)
    assert (info.brim, info.ironing, info.by_object) == ("auto", False, False)
    # A prime tower is only built with more than one filament; this job has one.
    assert info.tower is False


def test_expectation_gives_each_parts_height_now_and_where_the_nozzle_should_be(tmp_path):
    path = tmp_path / "a.3mf"
    path.write_bytes(threemf())
    text = job.expectation(job.read(path), layer=40)          # 8 mm done
    assert "nut_top: " in text and "About 8.0 mm tall now, 13.8 mm when finished, still printing" in text
    assert "nozzle should be working about 8.0 mm above the plate" in text
    assert "centre of the plate" in text                       # region words, not just percentages
    assert job._region(20, 240) == "back left" and job._region(128, 10) == "front middle"
    assert "in 30 layers" in text                              # planned pause at layer 70


def test_expectation_states_absent_extras_too(tmp_path):
    path = tmp_path / "a.3mf"
    path.write_bytes(threemf(**{"Metadata/project_settings.config": SETTINGS}))
    text = job.expectation(job.read(path), layer=40)
    assert "Supports: none" in text and "Prime tower: none" in text and "Brim: automatic" in text


def test_expectation_warns_about_black_on_the_dark_plate_and_small_parts(tmp_path):
    path = tmp_path / "a.3mf"
    path.write_bytes(threemf())
    text = job.expectation(job.read(path), layer=40)
    assert "low contrast" in text and "small" in text
    assert "cannot be overlooked" not in text                  # 10 mm parts can be


def test_expectation_calls_a_large_tall_part_unmissable_and_a_first_layer_a_thin_film(tmp_path):
    info = job.Job(parts=[job.Part("box", (90, 90, 150, 140), 30.0)], filament="PLA", color="#FFFFFF",
                   bed="textured_plate", layer_height=0.2)
    assert "cannot be overlooked" in job.expectation(info, layer=40)
    assert "thin film" in job.expectation(info, layer=3)


def test_expectation_names_colours_and_trusts_the_loaded_spool_over_the_file(tmp_path):
    info = job.Job(parts=[job.Part("a", (0, 0, 10, 10), 5.0)], filament="PETG", color="#00AE42", layer_height=0.2)
    assert "green PETG" in job.expectation(info, layer=1)
    text = job.expectation(info, layer=1, spool={"type": "PETG", "color": "#000000"})
    assert "black PETG" in text and "green" not in text


def test_lookup_reads_the_file_again_when_the_same_name_is_printed_anew(tmp_path):
    old = threemf()
    new = threemf(**{"Metadata/slice_info.config": SLICE_INFO.replace("PETG", "PLA")})
    files = {"cache/a.3mf": old}
    lookup = job.Lookup(FakeDownloads(files), tmp_path)
    assert lookup({"subtask_name": "a", "layer_num": 80}).filament == "PETG"
    files["cache/a.3mf"] = new                                 # re-sliced, sent again under the same name
    assert lookup({"subtask_name": "a", "layer_num": 81}).filament == "PETG"     # same job: no new download
    assert lookup({"subtask_name": "a", "layer_num": 2}).filament == "PLA"       # layers went backwards: a new job
    files["cache/a.3mf"] = old
    assert lookup({"subtask_name": "a", "layer_num": 3, "gcode_start_time": "1"}).filament == "PLA"
    assert lookup({"subtask_name": "a", "layer_num": 4, "gcode_start_time": "2"}).filament == "PETG"  # new start time
