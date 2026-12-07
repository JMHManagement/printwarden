"""The dashboard's journal: job history, snapshots during a print, and the watcher's photos."""
import io
import json
import zipfile

import subprocess

import pytest

from printer_control.journal import KEEP_LOOKS, MAX_FRAMES, MAX_LAYER_FRAMES, MIN_FRAME_GAP, Journal, plate_png, slice_facts
from ziputil import put

JPEG = b"\xff\xd8jpeg\xff\xd9"
PNG = b"\x89PNG plate"


class Feed:
    def __init__(self):
        self.calls, self.dead = 0, False

    def frame(self, *args):
        self.calls += 1
        if self.dead:
            raise OSError("camera gone")
        return JPEG


def three_mf(path, png=PNG):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        if png:
            put(z, "Metadata/plate_1.png", png)
        put(z, "Metadata/plate_1.gcode", ";\n")
    path.write_bytes(buf.getvalue())
    return path


@pytest.fixture
def book(tmp_path):
    clock = {"now": 1_000_000.0}
    state = {}
    feed = Feed()
    entries = []
    (tmp_path / "sliced").mkdir()
    j = Journal(tmp_path / "journal", lambda: dict(state), {"webcam": feed}, job_file=tmp_path / "current.3mf",
                sliced=tmp_path / "sliced", entered_since=lambda n: list(entries), now=lambda: clock["now"])
    return j, state, clock, feed, entries, tmp_path


def run(state, **kw):
    state.clear()
    state.update({"subtask_name": "bracket", "mc_percent": 0, "total_layer_num": 50,
                  "vt_tray": {"tray_type": "PLA", "tray_color": "FFFFFFFF"}, **kw})


def test_a_job_is_recorded_from_start_to_finish(book):
    j, state, clock, feed, _, tmp = book
    three_mf(tmp / "sliced" / "bracket.gcode.3mf")
    run(state, gcode_state="PREPARE")
    j.tick()
    job = j.history()["jobs"][0]
    assert job["name"] == "bracket" and job["ended"] is None and job["partial"] is False
    assert job["plate"] and j.media_file(job["plate"]).read_bytes() == PNG
    clock["now"] += 3600
    run(state, gcode_state="FINISH")
    j.tick()
    job = j.history()["jobs"][0]
    assert job["result"] == "finished" and job["ended"] - job["started"] == 3600
    assert j.media_file(job["photo"]).read_bytes() == JPEG
    j.tick()                                         # FINISH stays on the screen: no second entry
    assert len(j.history()["jobs"]) == 1


def test_failed_job_keeps_its_error_code(book):
    j, state, clock, *_ = book
    run(state, gcode_state="RUNNING")
    j.tick()
    run(state, gcode_state="FAILED", print_error=0x0300_8013)
    j.tick()
    job = j.history()["jobs"][0]
    assert job["result"] == "failed" and job["error"] == "0300_8013"


def test_a_job_first_seen_well_under_way_is_marked_partial(book):
    j, state, *_ = book
    run(state, gcode_state="RUNNING", mc_percent=40)
    j.tick()
    assert j.history()["jobs"][0]["partial"] is True


def test_next_job_before_the_end_was_seen_uses_the_printers_record(book):
    j, state, clock, feed, entries, _ = book
    run(state, gcode_state="RUNNING")
    j.tick()
    entries.append({"n": 1, "state": "FINISH", "job": "bracket"})
    run(state, gcode_state="PREPARE", subtask_name="hook")
    j.tick()
    jobs = j.history()["jobs"]
    assert [x["name"] for x in jobs] == ["hook", "bracket"]
    assert jobs[1]["result"] == "finished" and jobs[0]["ended"] is None


def test_without_a_layer_number_frames_come_every_few_minutes_while_printing_only(book):
    j, state, clock, feed, *_ = book
    run(state, gcode_state="RUNNING")
    for _ in range(5):
        j.tick()
        clock["now"] += 130
    snaps = j.history()["current"]["snaps"]
    assert len(snaps) == 5 and all(j.media_file(s["file"]) for s in snaps) and snaps[0]["layer"] is None
    calls = feed.calls
    run(state, gcode_state="PAUSE")
    clock["now"] += 1000
    j.tick()
    assert feed.calls == calls
    assert "snaps" not in j.history()["jobs"][0] and j.history()["jobs"][0]["frames"] == 5


def test_with_a_layer_number_there_is_one_frame_per_layer_not_per_minute(book):
    j, state, clock, feed, *_ = book
    for layer in (1, 1, 1, 2, 2, 3, 4, 4):
        run(state, gcode_state="RUNNING", layer_num=layer)
        j.tick()
        clock["now"] += 20
    assert [s["layer"] for s in j.history()["current"]["snaps"]] == [1, 2, 3, 4]
    clock["now"] += 5000                         # a very long layer still gives no extra frames
    j.tick()
    assert len(j.history()["current"]["snaps"]) == 4


def test_layers_that_change_faster_than_the_gap_are_not_all_photographed(book):
    j, state, clock, *_ = book
    for layer in range(1, 11):
        run(state, gcode_state="RUNNING", layer_num=layer)
        j.tick()
        clock["now"] += 1
    snaps = j.history()["current"]["snaps"]
    assert 1 < len(snaps) < 10 and all(b["time"] - a["time"] >= MIN_FRAME_GAP for a, b in zip(snaps, snaps[1:]))


def test_a_tall_print_takes_every_nth_layer_to_stay_under_the_frame_cap(book):
    j, state, clock, *_ = book
    total = MAX_LAYER_FRAMES * 3 + 1             # 901 layers: every 4th
    for layer in range(1, 30):
        run(state, gcode_state="RUNNING", layer_num=layer, total_layer_num=total)
        j.tick()
        clock["now"] += 20
    assert [s["layer"] for s in j.history()["current"]["snaps"]] == [1, 5, 9, 13, 17, 21, 25, 29]


def test_frames_are_shrunk_but_a_picture_that_is_not_an_image_is_kept_as_it_is(book):
    from PIL import Image
    j, state, clock, feed, *_ = book
    big = io.BytesIO()
    Image.new("RGB", (2000, 1500), (200, 100, 50)).save(big, "JPEG")
    feed.frame = lambda *a: big.getvalue()
    run(state, gcode_state="RUNNING", layer_num=1)
    j.tick()
    stored = j.media_file(j.history()["current"]["snaps"][0]["file"]).read_bytes()
    assert Image.open(io.BytesIO(stored)).size == (960, 720) and len(stored) < len(big.getvalue())
    feed.frame = lambda *a: JPEG
    run(state, gcode_state="RUNNING", layer_num=2)
    clock["now"] += 20
    j.tick()
    assert j.media_file(j.history()["current"]["snaps"][1]["file"]).read_bytes() == JPEG


def test_a_long_print_thins_its_frames_and_slows_down(book):
    j, state, clock, *_ = book
    run(state, gcode_state="RUNNING")
    for _ in range(MAX_FRAMES + 1):
        j.tick()
        clock["now"] += 121
    cur = j.history()["current"]
    assert MAX_FRAMES // 2 <= len(cur["snaps"]) <= MAX_FRAMES // 2 + 2 and cur["gap"] == 2
    assert len(list(j.media.glob("snap-*"))) == len(cur["snaps"])
    before = len(cur["snaps"])
    clock["now"] += 100                      # 221 s since the last frame: under the doubled gap
    j.tick()
    assert len(j.history()["current"]["snaps"]) == before


def test_old_jobs_lose_their_frames_when_over_the_disk_budget_but_the_running_job_never_does(book):
    j, state, clock, feed, entries, tmp = book
    j.frame_budget = 4500
    feed.frame = lambda *a: b"x" * 1000
    for i in range(4):
        for layer in (1, 2):
            run(state, gcode_state="RUNNING", subtask_name=f"job{i}", layer_num=layer)
            j.tick()
            clock["now"] += 20
        if i < 3:
            run(state, gcode_state="FINISH", subtask_name=f"job{i}")
            j.tick()
            clock["now"] += 20
    jobs = {x["name"]: x for x in j.history()["jobs"]}
    assert jobs["job3"]["ended"] is None and len(j.history()["current"]["snaps"]) == 2     # running: untouched
    assert jobs["job2"]["frames"] == 2 and jobs["job1"]["frames"] == 0 and jobs["job0"]["frames"] == 0
    assert len(list(j.media.glob("snap-*"))) == sum(len(x["snaps"]) for x in j.jobs)
    assert jobs["job0"]["photo"] and j.media_file(jobs["job0"]["photo"])                   # the end photo stays


def test_the_running_job_alone_over_budget_keeps_its_frames(book):
    j, state, clock, feed, *_ = book
    j.frame_budget = 10
    feed.frame = lambda *a: b"x" * 1000
    for layer in (1, 2, 3):
        run(state, gcode_state="RUNNING", layer_num=layer)
        j.tick()
        clock["now"] += 20
    assert len(j.history()["current"]["snaps"]) == 3


def test_a_timelapse_can_be_deleted_and_the_job_stays(book):
    j, state, clock, *_ = book
    for layer in (1, 2, 3):
        run(state, gcode_state="RUNNING", layer_num=layer)
        j.tick()
        clock["now"] += 20
    run(state, gcode_state="FINISH")
    j.tick()
    job_id = j.history()["jobs"][0]["id"]

    def fake_ffmpeg(cmd, **kw):
        open(cmd[-1], "wb").write(b"mp4")
        return type("R", (), {"returncode": 0})()
    assert j.timelapse(job_id, run=fake_ffmpeg) is not None
    assert j.delete_timelapse(job_id) is True
    job = j.history()["jobs"][0]
    assert job["frames"] == 0 and job["photo"] and j.media_file(job["photo"])
    assert not list(j.media.glob("snap-*")) and not list(j.media.glob("timelapse-*"))
    assert j.delete_timelapse("nope") is False


def test_the_video_frame_rate_follows_the_frame_count(book):
    j, state, clock, *_ = book
    rates = {}

    def fake_ffmpeg(cmd, **kw):
        rates[len(rates)] = cmd[cmd.index("-r") + 1]
        open(cmd[-1], "wb").write(b"mp4")
        return type("R", (), {"returncode": 0})()
    for layer in range(1, 31):
        run(state, gcode_state="RUNNING", layer_num=layer)
        j.tick()
        clock["now"] += 20
    job_id = j.history()["current"]["id"]
    j.timelapse(job_id, run=fake_ffmpeg)                  # 30 frames: slow end of the range
    assert rates[0] == "8"
    assert j.timelapse(job_id, fps=24, run=fake_ffmpeg) is not None and rates[1] == "24"
    assert Journal.frame_rate(300) == 20 and Journal.frame_rate(900) == 30 and Journal.frame_rate(5) == 8


def test_progress_and_speed_are_traced(book):
    j, state, clock, *_ = book
    for pct in (10, 20, 30):
        run(state, gcode_state="RUNNING", mc_percent=pct, layer_num=pct, spd_lvl=2)
        j.tick()
        clock["now"] += 61
    assert [t[1:] for t in j.history()["current"]["trace"]] == [[10, 10, 2], [20, 20, 2], [30, 30, 2]]


def test_end_listeners_hear_once(book):
    j, state, clock, *_ = book
    heard = []
    j.on_end.append(heard.append)
    j.on_end.insert(0, lambda job: 1 / 0)          # a broken listener doesn't stop the rest
    run(state, gcode_state="RUNNING")
    j.tick()
    run(state, gcode_state="FINISH")
    j.tick()
    j.tick()
    assert [h["result"] for h in heard] == ["finished"]


def test_timelapse_is_made_once_per_frame_count(book):
    j, state, clock, *_ = book
    run(state, gcode_state="RUNNING")
    for _ in range(3):
        j.tick()
        clock["now"] += 130
    calls = []

    def fake_ffmpeg(cmd, **kw):
        calls.append(cmd)
        open(cmd[-1], "wb").write(b"mp4")
        return type("R", (), {"returncode": 0})()
    job_id = j.history()["current"]["id"]
    assert j.timelapse(job_id, run=fake_ffmpeg).read_bytes() == b"mp4"
    assert j.timelapse(job_id, run=fake_ffmpeg) is not None and len(calls) == 1
    assert j.timelapse("nope", run=fake_ffmpeg) is None


def test_slice_facts(tmp_path):
    f = tmp_path / "x.3mf"
    with zipfile.ZipFile(f, "w") as z:
        put(z, "Metadata/slice_info.config", '<config><plate><metadata key="index" value="1"/>'
                   '<metadata key="prediction" value="4688"/><metadata key="weight" value="20.90"/>'
                   '<filament id="1" type="PETG" used_g="20.90"/></plate></config>')
    assert slice_facts(f) == {"grams": 20.9, "seconds": 4688, "material": "PETG"}
    assert slice_facts(tmp_path / "missing.3mf") == {}


def test_a_dead_camera_costs_only_the_picture(book):
    j, state, clock, feed, *_ = book
    feed.dead = True
    run(state, gcode_state="RUNNING")
    j.tick()
    run(state, gcode_state="FINISH")
    j.tick()
    job = j.history()["jobs"][0]
    assert job["result"] == "finished" and job["photo"] is None


def test_survives_a_restart_mid_job(book):
    j, state, clock, feed, entries, tmp = book
    run(state, gcode_state="RUNNING")
    j.tick()
    again = Journal(tmp / "journal", lambda: dict(state), {"webcam": feed}, now=lambda: clock["now"])
    assert again.current and again.current["name"] == "bracket"
    run(state, gcode_state="FINISH")
    again.tick()
    assert len(again.history()["jobs"]) == 1 and again.history()["jobs"][0]["result"] == "finished"


def test_thumbnail_from_the_running_jobs_file_only_if_fetched_for_this_job(book):
    j, state, clock, feed, entries, tmp = book
    three_mf(tmp / "current.3mf")                     # left over from before this job
    clock["now"] = (tmp / "current.3mf").stat().st_mtime + 3600
    run(state, gcode_state="RUNNING")
    j.tick()
    assert j.history()["jobs"][0]["plate"] is None
    clock["now"] = (tmp / "current.3mf").stat().st_mtime - 1
    three_mf(tmp / "current.3mf", b"\x89PNG new")     # the watcher fetched this job's file
    j.current["started"] = int(clock["now"])
    j.tick()
    assert j.media_file(j.history()["jobs"][0]["plate"]).read_bytes() == b"\x89PNG new"


def test_watcher_looks_get_their_verdicts(book):
    j, state, clock, *_ = book
    j.record_look({"webcam (shot 1 of 2)": JPEG, "webcam (shot 2 of 2)": JPEG})
    clock["now"] += 300
    j.record_look({"webcam (shot 1 of 2)": JPEG})
    t0 = 1_000_000
    events = [{"time": t0 + 20, "kind": "ok", "text": "fine"},
              {"time": t0 + 100, "kind": "setting", "text": "switched"},
              {"time": t0 + 330, "kind": "failed", "text": "spaghetti"}]
    looks = j.timeline(events)
    assert [(l["verdict"], l["text"], len(l["photos"])) for l in looks] == [("failed", "spaghetti", 1),
                                                                              ("ok", "fine", 2)]
    assert all(j.media_file(p["file"]) for l in looks for p in l["photos"])


def test_look_without_a_verdict_says_so(book):
    j, *_ = book
    j.record_look({"webcam": JPEG})
    assert j.timeline([])[0]["verdict"] is None


def test_old_looks_are_deleted(book):
    j, state, clock, *_ = book
    for _ in range(KEEP_LOOKS + 2):
        j.record_look({"webcam": JPEG})
        clock["now"] += 1
    assert len(j.timeline([])) == KEEP_LOOKS and len(list(j.media.glob("look-*"))) == KEEP_LOOKS


def test_confirmed_bed_photo_goes_with_the_job_it_started(book):
    j, state, clock, *_ = book
    run(state, gcode_state="RUNNING")                 # an earlier job, still in the list
    j.tick()
    run(state, gcode_state="FINISH")
    j.tick()
    photo = j.record_bed(JPEG)
    j.started_with(photo)
    run(state, gcode_state="PREPARE", subtask_name="hook")
    j.tick()
    jobs = j.history()["jobs"]
    assert jobs[0]["bed"] == photo and jobs[1]["bed"] is None


def test_media_names_are_plain_file_names_only(book):
    j, *_ = book
    for bad in ("../journal.json", "..", ".hidden", "a/b.jpg", "a\\b.jpg", "missing.jpg"):
        assert j.media_file(bad) is None


def test_plate_png_handles_bad_files(tmp_path):
    assert plate_png(tmp_path / "missing.3mf") is None
    (tmp_path / "bad.3mf").write_bytes(b"not a zip")
    assert plate_png(tmp_path / "bad.3mf") is None
    assert plate_png(three_mf(tmp_path / "none.3mf", png=None)) is None


def test_journal_file_is_valid_json(book):
    j, state, *_ = book
    run(state, gcode_state="RUNNING")
    j.tick()
    assert json.loads((j.folder / "journal.json").read_text())["jobs"][0]["name"] == "bracket"


def test_a_look_carries_its_verdict_database_id_and_the_time_it_was_taken(book):
    j, *_ = book
    j.record_look({"webcam": JPEG}, look_id=7, at=123)
    j.record_look({"webcam": JPEG})
    looks = j.timeline([])
    assert (looks[1]["id"], looks[1]["time"]) == (7, 123) and looks[0].get("id") is None


def test_a_timelapse_deleted_while_its_video_is_being_made_leaves_nothing_behind(book):
    j, state, clock, *_ = book
    for layer in (1, 2, 3):
        run(state, gcode_state="RUNNING", layer_num=layer)
        j.tick()
        clock["now"] += 20
    run(state, gcode_state="FINISH")
    j.tick()
    job_id = j.history()["jobs"][0]["id"]

    def ffmpeg_while_the_owner_deletes(cmd, **kw):
        j.delete_timelapse(job_id)
        open(cmd[-1], "wb").write(b"mp4")
        return type("R", (), {"returncode": 0})()
    assert j.timelapse(job_id, run=ffmpeg_while_the_owner_deletes) is None
    assert not list(j.media.glob("timelapse-*")) and not list(j.media.glob("snap-*"))


def test_no_frames_are_taken_while_there_is_no_job_name_to_keep_them_for(book):
    j, state, clock, feed, *_ = book
    for layer in (4, 5, 6):
        state.clear()
        state.update({"gcode_state": "RUNNING", "layer_num": layer, "total_layer_num": 50})
        j.tick()
        clock["now"] += 20
    assert feed.calls == 0 and j.history()["current"] is None


@pytest.mark.parametrize("boom", [FileNotFoundError("ffmpeg"), subprocess.TimeoutExpired("ffmpeg", 300)])
def test_a_missing_or_stuck_encoder_means_no_video_not_a_crash(book, boom):
    j, state, clock, *_ = book
    for layer in (1, 2, 3):
        run(state, gcode_state="RUNNING", layer_num=layer)
        j.tick()
        clock["now"] += 20
    run(state, gcode_state="FINISH")
    j.tick()
    job_id = j.history()["jobs"][0]["id"]

    def broken(cmd, **kw):
        raise boom
    assert j.timelapse(job_id, run=broken) is None


# ---------- a multi-filament slice (AMS) ----------

TWO_FILAMENTS = ('<config><plate><metadata key="index" value="1"/><metadata key="prediction" value="3600"/>'
                 '<metadata key="weight" value="31.40"/>'
                 '<filament id="1" tray_info_idx="GFA00" type="PLA" color="#FF0000" used_m="6.1" used_g="20.40"/>'
                 '<filament id="3" tray_info_idx="GFG00" type="PETG" color="#FFFFFF" used_m="3.5" used_g="11.00"/>'
                 '</plate></config>')


def test_slice_facts_lists_each_filament_of_a_multi_filament_slice(tmp_path):
    f = tmp_path / "duo.3mf"
    with zipfile.ZipFile(f, "w") as z:
        put(z, "Metadata/slice_info.config", TWO_FILAMENTS)
    facts = slice_facts(f)
    assert facts["grams"] == 31.4 and facts["seconds"] == 3600 and facts["material"] == "PLA"    # the old keys
    assert facts["filaments"] == [{"index": 0, "type": "PLA", "color": "#FF0000", "grams": 20.4},
                                  {"index": 2, "type": "PETG", "color": "#FFFFFF", "grams": 11.0}]


def test_slice_facts_tolerates_a_filament_missing_its_details(tmp_path):
    f = tmp_path / "odd.3mf"
    with zipfile.ZipFile(f, "w") as z:
        put(z, "Metadata/slice_info.config",
            '<config><plate><metadata key="index" value="1"/><filament id="1" type="PLA" used_g="5"/>'
            '<filament type="PETG"/></plate></config>')
    assert slice_facts(f)["filaments"] == [{"index": 0, "type": "PLA", "color": None, "grams": 5.0},
                                           {"index": 1, "type": "PETG", "color": None, "grams": None}]


def test_a_job_keeps_the_per_filament_grams_for_the_library(book):
    j, state, clock, feed, _, tmp = book
    three_mf(tmp / "sliced" / "bracket.gcode.3mf")
    with zipfile.ZipFile(tmp / "sliced" / "bracket.gcode.3mf", "a") as z:
        put(z, "Metadata/slice_info.config", TWO_FILAMENTS)
    run(state, gcode_state="RUNNING")
    j.tick()
    job = j.history()["jobs"][0]
    assert job["grams"] == 31.4 and [f["grams"] for f in job["filaments"]] == [20.4, 11.0]
    assert j.job(job["id"])["filaments"][1]["type"] == "PETG"


def test_a_single_filament_job_has_no_filaments_key_so_its_record_is_unchanged(book):
    j, state, clock, feed, _, tmp = book
    three_mf(tmp / "sliced" / "bracket.gcode.3mf")
    with zipfile.ZipFile(tmp / "sliced" / "bracket.gcode.3mf", "a") as z:
        put(z, "Metadata/slice_info.config", '<config><plate><metadata key="index" value="1"/>'
            '<metadata key="weight" value="20.90"/><filament id="1" type="PETG" used_g="20.90"/></plate></config>')
    run(state, gcode_state="RUNNING")
    j.tick()
    job = j.history()["jobs"][0]
    assert job["grams"] == 20.9 and "filaments" not in job


def test_filaments_are_listed_in_filament_index_order_whatever_the_file_says(tmp_path):
    f = tmp_path / "shuffled.3mf"
    with zipfile.ZipFile(f, "w") as z:
        put(z, "Metadata/slice_info.config",
            '<config><plate><metadata key="index" value="1"/>'
            '<filament id="3" type="PETG" color="#FFFFFF" used_g="11.00"/>'
            '<filament id="1" type="PLA" color="#FF0000" used_g="20.40"/></plate></config>')
    assert [(x["index"], x["type"]) for x in slice_facts(f)["filaments"]] == [(0, "PLA"), (2, "PETG")]
