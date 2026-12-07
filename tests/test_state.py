import pytest

from printer_control import state

FULL = {"gcode_state": "RUNNING", "nozzle_temper": 219.96, "nozzle_target_temper": 220,
        "bed_temper": 60.03, "bed_target_temper": 60, "mc_percent": 42, "mc_remaining_time": 17,
        "layer_num": 30, "total_layer_num": 80, "subtask_name": "benchy", "spd_lvl": 2,
        "print_error": 0, "hms": [], "lights_report": [{"node": "chamber_light", "mode": "on"}],
        "ipcam": {"resolution": "1080p", "timelapse": "disable"}}


def test_delta_updates_only_the_fields_it_carries():
    s = state.merge(dict(FULL), {"mc_percent": 43, "nozzle_temper": 221.0})
    assert s["mc_percent"] == 43 and s["nozzle_temper"] == 221.0
    assert s["gcode_state"] == "RUNNING" and s["subtask_name"] == "benchy"


def test_nested_delta_keeps_sibling_fields():
    s = state.merge({"ipcam": dict(FULL["ipcam"])}, {"ipcam": {"timelapse": "enable"}})
    assert s["ipcam"] == {"resolution": "1080p", "timelapse": "enable"}


def test_lists_are_replaced_not_appended():
    s = state.merge({"hms": [{"attr": 1, "code": 2}]}, {"hms": []})
    assert s["hms"] == []


LAST_JOB = ("mc_percent", "mc_remaining_time", "layer_num", "total_layer_num")


def test_a_new_job_drops_the_last_jobs_progress():
    done = {**FULL, "gcode_state": "FINISH", "mc_percent": 100, "mc_remaining_time": 0, "layer_num": 80,
            "print_error": 50364435}
    s = state.merge(dict(done), {"gcode_state": "PREPARE", "subtask_name": "bracket"})
    assert not any(k in s for k in (*LAST_JOB, "print_error"))
    assert s["gcode_state"] == "PREPARE" and s["subtask_name"] == "bracket" and s["nozzle_temper"] == 219.96
    summary = state.summarize(s)
    assert summary["progress_percent"] is None and summary["layer"] is None and summary["total_layers"] is None


def test_another_job_name_starts_a_new_job():
    s = state.merge(dict(FULL), {"subtask_name": "other"})
    assert not any(k in s for k in LAST_JOB)


def fold(start: dict, *deltas: dict) -> dict:
    """The state after the printer's deltas arrive one by one, the way the A1 sends them."""
    s = dict(start)
    for delta in deltas:
        state.merge(s, delta)
    return s


def test_gcode_file_changes_within_a_job_keep_its_progress():
    # The A1 reports gcode_file "" at times ("" after a failed print), a path, or a name.
    for delta in ({"gcode_file": "/sdcard/benchy.gcode.3mf"}, {"gcode_file": "benchy.gcode.3mf"}, {"gcode_file": ""}):
        s = fold({**FULL, "gcode_file": "benchy.gcode.3mf"}, delta)
        assert (s["mc_percent"], s["layer_num"], s["total_layer_num"], s["mc_remaining_time"]) == (42, 30, 80, 17), delta


def test_an_error_that_ends_a_print_stays_in_the_status():
    s = fold({**FULL, "gcode_file": "benchy.gcode.3mf"},
             {"print_error": 50364435}, {"gcode_state": "FAILED"}, {"gcode_file": ""}, {"subtask_name": ""})
    summary = state.summarize(s)
    assert summary["failed"] and summary["print_error_code"] == "0300_8013"
    s = fold({**FULL, "hms": [{"attr": 0x03000100, "code": 0x00010007}]}, {"gcode_state": "FAILED"}, {"subtask_name": ""})
    assert state.summarize(s)["alerts"] == ["HMS_0300_0100_0001_0007"]


def test_the_next_job_preparing_clears_the_old_error():
    s = fold({**FULL, "gcode_state": "FAILED", "print_error": 50364435}, {"gcode_state": "PREPARE"})
    assert state.summarize(s)["print_error_code"] is None


def test_a_reprint_of_the_same_file_starts_over():
    done = {**FULL, "gcode_state": "FINISH", "mc_percent": 100, "layer_num": 80, "mc_remaining_time": 0}
    s = fold(done, {"gcode_state": "PREPARE"})                # same subtask_name: only PREPARE says so
    assert not any(k in s for k in LAST_JOB)
    s = fold(s, {"gcode_state": "RUNNING", "mc_percent": 1, "layer_num": 1})
    assert s["mc_percent"] == 1 and "total_layer_num" not in s   # not resent: the printer must be asked
    assert state.starts_new_job(done, {"gcode_state": "PREPARE"})
    assert not state.starts_new_job(s, {"gcode_state": "RUNNING"})


def test_a_report_that_starts_a_job_refills_it_only_if_it_carries_the_progress():
    assert state.refills_job({**FULL, "gcode_state": "PREPARE"})
    assert not state.refills_job({"gcode_state": "PREPARE", "nozzle_temper": 30.0, "mc_percent": 0})


def test_the_same_job_keeps_its_progress():
    s = state.merge(dict(FULL), {"subtask_name": "benchy", "mc_percent": 43})
    assert s["mc_percent"] == 43 and s["layer_num"] == 30
    s = state.merge({**FULL, "gcode_state": "PREPARE"}, {"gcode_state": "PREPARE", "mc_percent": 1})
    assert s["layer_num"] == 30                     # already preparing: not a new start


def test_the_new_jobs_own_values_survive_the_drop():
    s = state.merge({**FULL, "gcode_state": "IDLE"},
                    {"gcode_state": "PREPARE", "subtask_name": "b", "mc_percent": 0, "total_layer_num": 120})
    assert s["mc_percent"] == 0 and s["total_layer_num"] == 120 and "layer_num" not in s


def test_summary_says_finished_or_failed():
    finished = state.summarize({**FULL, "gcode_state": "FINISH"})
    assert finished["finished"] and not finished["failed"] and finished["ready_for_new_print"]
    failed = state.summarize({**FULL, "gcode_state": "FAILED", "print_error": 50364435})
    assert failed["failed"] and not failed["finished"] and failed["ready_for_new_print"]
    assert failed["print_error"] == 50364435 and failed["print_error_code"] == "0300_8013"
    running = state.summarize(FULL)
    assert not running["finished"] and not running["failed"]


def test_summary_names_the_filament_on_the_external_spool():
    s = state.summarize({**FULL, "vt_tray": {"id": "254", "tray_type": "PETG", "tray_color": "00ae42FF"}})
    assert s["filament"] == {"type": "PETG", "color": "#00AE42"}
    assert state.summarize({**FULL, "vt_tray": {"tray_type": "", "tray_color": "00000000"}})["filament"] is None
    assert state.summarize(FULL)["filament"] is None
    assert state.summarize({"vt_tray": {"tray_type": "PLA", "tray_color": "00000000"}})["filament"] == \
        {"type": "PLA", "color": None}


def test_job_name_drops_only_the_gcode_3mf_ending():
    assert state.job_name("v1.2_bracket.gcode.3mf") == "v1.2_bracket"
    assert state.job_name("part.GCODE.3MF") == "part"


def test_which_job_the_printer_is_on():
    preparing = {"gcode_state": "PREPARE", "subtask_name": "v1.2_bracket"}
    assert state.job_started(preparing, "v1.2_bracket.gcode.3mf")
    assert not state.job_started(preparing, "v1.gcode.3mf")
    assert not state.job_started({**preparing, "gcode_state": "IDLE"}, "v1.2_bracket.gcode.3mf")
    assert state.job_started({"gcode_state": "RUNNING", "gcode_file": "/sdcard/part.gcode.3mf"}, "part.gcode.3mf")
    assert state.in_use({**preparing, "gcode_state": "PAUSE"}, "v1.2_bracket.gcode.3mf")
    assert not state.in_use({**preparing, "gcode_state": "FINISH"}, "v1.2_bracket.gcode.3mf")


def test_delta_is_not_mistaken_for_a_full_report():
    assert state.is_full_report(FULL)
    assert not state.is_full_report({"mc_percent": 43})
    assert not state.is_full_report({"gcode_state": "RUNNING"})


def test_summary_reads_a_running_print():
    s = state.summarize(FULL)
    assert s["state"] == "RUNNING" and s["printing"] and not s["ready_for_new_print"]
    assert s["file"] == "benchy" and s["progress_percent"] == 42 and s["minutes_remaining"] == 17
    assert s["nozzle_temp"] == 220.0 and s["bed_temp"] == 60.0 and s["speed"] == "standard"
    assert s["light"] == "on" and s["alerts"] == []


def test_summary_of_unknown_state_guesses_nothing():
    s = state.summarize({})
    assert s["state"] is None and not s["printing"] and not s["ready_for_new_print"]
    assert s["nozzle_temp"] is None and s["progress_percent"] is None


def test_hms_code_format_matches_bambu_wiki():
    # attr 0x0300_0100, code 0x0001_0007 -> HMS_0300_0100_0001_0007
    assert state.hms_codes({"hms": [{"attr": 0x03000100, "code": 0x00010007}]}) == ["HMS_0300_0100_0001_0007"]


def test_a_malformed_alert_is_skipped_not_fatal():
    hms = [{"attr": "junk", "code": 1}, "not even a dict", {"attr": 0x03000100, "code": 0x00010007}]
    assert state.hms_codes({"hms": hms}) == ["HMS_0300_0100_0001_0007"]
    assert state.summarize({"hms": hms})["alerts"] == ["HMS_0300_0100_0001_0007"]


def test_print_error_is_shown_the_way_the_printer_writes_it():
    assert state.summarize({"print_error": 50364435})["print_error_code"] == "0300_8013"
    assert state.summarize({"print_error": 0})["print_error_code"] is None


# ---------- how long the printer has been on its layer ----------

def clock_at(times):
    """A LayerClock whose monotonic clock reads from times[0], so tests can move time."""
    return state.LayerClock(now=lambda: times[0])


def test_layer_start_is_unknown_until_a_change_is_seen():
    t = [100.0]
    c = clock_at(t)
    assert c.seconds() is None                      # nothing heard yet
    c.observe(30, "RUNNING")                        # the service started mid-layer
    t[0] = 110.0
    c.observe(30, "RUNNING")
    assert c.seconds() is None                      # when layer 30 began is not known
    t[0] = 112.0
    c.observe(31, "RUNNING")                        # a change seen as it happens
    t[0] = 120.5
    assert c.seconds() == 8.5


def test_time_paused_does_not_count():
    t = [0.0]
    c = clock_at(t)
    c.observe(5, "RUNNING")
    t[0] = 1.0
    c.observe(6, "RUNNING")
    t[0] = 11.0
    c.observe(6, "PAUSE")
    t[0] = 71.0
    assert c.seconds() == 10.0                      # held while paused
    c.observe(6, "RUNNING")
    t[0] = 75.0
    assert c.seconds() == 14.0


def test_a_layer_that_starts_paused_waits_at_zero():
    t = [0.0]
    c = clock_at(t)
    c.observe(69, "RUNNING")
    t[0] = 2.0
    c.observe(70, "PAUSE")                          # a planned pause at the layer change
    t[0] = 300.0
    assert c.seconds() == 0.0
    c.observe(70, "RUNNING")
    t[0] = 303.0
    assert c.seconds() == 3.0


def test_a_change_after_silence_cannot_be_timed():
    t = [0.0]
    c = clock_at(t)
    c.observe(10, "RUNNING")
    t[0] = 1.0
    c.observe(11, "RUNNING")
    t[0] = 1.0 + state.LayerClock.GAP + 5          # no reports for a while (Wi-Fi, reconnect)
    c.observe(14, "RUNNING")
    assert c.seconds() is None
    t[0] += 1
    c.observe(15, "RUNNING")
    t[0] += 2
    assert c.seconds() == 2.0


def test_can_start_only_when_idle_and_healthy():
    assert state.can_start({"gcode_state": "IDLE"}) == (True, "")
    assert state.can_start({"gcode_state": "FINISH"})[0]
    assert not state.can_start({"gcode_state": "RUNNING"})[0]
    assert not state.can_start({"gcode_state": "PAUSE"})[0]
    assert not state.can_start({})[0]
    ok, why = state.can_start({"gcode_state": "IDLE", "hms": [{"attr": 0x03000100, "code": 0x00010007}]})
    assert not ok and "HMS_0300_0100_0001_0007" in why


# ---------- the AMS ----------
# Shapes: tests/fixtures/p1s_ams_pushall.json (OpenBambuAPI mqtt.md, ha-bambulab, Bambu Studio's DevFilaSystem.cpp).
import copy
import json
from pathlib import Path

AMS_FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "p1s_ams_pushall.json").read_text(encoding="utf-8"))


def ams_state(**changes) -> dict:
    s = copy.deepcopy({k: v for k, v in AMS_FIXTURE.items() if not k.startswith("_")})
    s.update(changes)
    return s


def tray(unit_state: dict, n: int, unit: int = 0) -> dict:
    return next(t for t in unit_state["ams"]["ams"][unit]["tray"] if t["id"] == str(n))


def test_a_partial_ams_delta_keeps_every_other_unit_tray_and_field():
    s = ams_state()
    state.merge(s, {"ams": {"ams": [{"id": "0", "tray": [{"id": "1", "remain": 40}]}], "tray_now": "1"}})
    assert tray(s, 1)["remain"] == 40 and tray(s, 1)["tray_type"] == "PLA" and tray(s, 1)["tray_color"] == "FFFFFFFF"
    assert tray(s, 0)["tray_color"] == "FF0000FF" and tray(s, 2)["tray_type"] == "PETG"
    assert s["ams"]["ams"][0]["humidity"] == "4" and s["ams"]["tray_now"] == "1"
    assert len(s["ams"]["ams"][0]["tray"]) == 4 and s["ams"]["tray_exist_bits"] == "7"


def test_a_delta_for_the_unit_alone_keeps_its_trays():
    s = ams_state()
    state.merge(s, {"ams": {"ams": [{"id": "0", "humidity": "2"}]}})
    assert s["ams"]["ams"][0]["humidity"] == "2" and tray(s, 0)["tray_type"] == "PLA"


def test_a_new_unit_is_added_beside_the_known_one():
    s = ams_state()
    state.merge(s, {"ams": {"ams": [{"id": "1", "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "000000FF"}]}]}})
    assert [u["id"] for u in s["ams"]["ams"]] == ["0", "1"] and tray(s, 2)["tray_type"] == "PETG"


def test_a_tray_with_only_its_id_empties_the_slot_for_good():
    s = ams_state()
    state.merge(s, {"ams": {"ams": [{"id": "0", "tray": [{"id": "0"}]}], "tray_exist_bits": "6"}})
    assert tray(s, 0) == {"id": "0"}                         # none of the old PLA is left behind
    state.merge(s, {"ams": {"ams": [{"id": "0", "tray": [{"id": "0", "tray_type": "ABS", "tray_color": "112233FF"}]}]}})
    assert tray(s, 0) == {"id": "0", "tray_type": "ABS", "tray_color": "112233FF"}


def test_a_full_tray_update_over_an_empty_slot_is_just_the_new_tray():
    s = ams_state()
    state.merge(s, {"ams": {"ams": [{"id": "0", "tray": [{"id": "3", "tray_type": "TPU", "tray_color": "000000FF"}]}]}})
    assert tray(s, 3) == {"id": "3", "tray_type": "TPU", "tray_color": "000000FF"}


def test_other_lists_are_still_replaced_whole():
    s = state.merge({"hms": [{"attr": 1, "code": 2}], "ams": {"ams": []}}, {"hms": [], "ams": {"ams": []}})
    assert s["hms"] == []


def test_the_slots_read_in_order_with_the_screens_names():
    slots = state.ams_slots(ams_state())
    assert [s["slot"] for s in slots] == ["A1", "A2", "A3", "A4"]
    a1, a2, a3, a4 = slots
    assert a1 == {"slot": "A1", "unit": 0, "tray": 0, "index": 0, "empty": False, "type": "PLA", "color": "#FF0000",
                  "name": "PLA Basic", "remain_percent": 80, "nozzle_min": 190, "nozzle_max": 230,
                  "tray_info_idx": "GFA00", "active": False}
    assert a3["type"] == "PETG" and a3["color"] == "#00AE42" and a3["remain_percent"] is None and a3["name"] is None
    assert a4["empty"] is True and a4["type"] is None and a4["color"] is None and a4["tray_info_idx"] == ""
    assert a2["index"] == 1 and a3["index"] == 2 and a4["index"] == 3


def test_an_alpha_of_zero_means_no_colour_was_set():
    s = ams_state()
    tray(s, 0)["tray_color"] = "00000000"
    assert state.ams_slots(s)[0]["color"] is None and state.ams_slots(s)[0]["type"] == "PLA"


def test_the_exist_bits_make_a_slot_empty_even_when_stale_tray_data_is_left():
    s = ams_state()
    s["ams"]["tray_exist_bits"] = "5"             # slot 2 (bit 1) has no spool
    slots = state.ams_slots(s)
    assert slots[1]["empty"] is True and slots[0]["empty"] is False and slots[2]["empty"] is False


def test_a_spool_with_no_type_set_is_loaded_but_has_no_type():
    s = ams_state()
    state.merge(s, {"ams": {"ams": [{"id": "0", "tray": [{"id": "3", "tray_type": "", "tray_color": "00000000"}]}],
                            "tray_exist_bits": "f"}})
    a4 = state.ams_slots(s)[3]
    assert a4["empty"] is False and a4["type"] is None


def test_a_second_unit_continues_the_slot_letters():
    s = ams_state()
    state.merge(s, {"ams": {"ams": [{"id": "1", "tray": [{"id": "2", "tray_type": "ABS", "tray_color": "111111FF"}]}],
                            "tray_exist_bits": "47"}})
    slots = {x["slot"]: x for x in state.ams_slots(s)}
    assert slots["B3"]["type"] == "ABS" and slots["B3"]["index"] == 6 and slots["B3"]["unit"] == 1 and slots["B3"]["tray"] == 2
    assert slots["B1"]["empty"] is True and [x["slot"] for x in state.ams_slots(s)][4:] == ["B1", "B2", "B3", "B4"]


@pytest.mark.parametrize("now,label,active", [("255", None, None), ("254", "Ext", None), ("0", "A1", "A1"),
                                              ("5", "B2", "B2"), (3, "A4", "A4"), ("16", None, None), ("junk", None, None)])
def test_the_loading_slot_comes_from_tray_now(now, label, active):
    s = ams_state()
    s["ams"]["tray_now"] = now
    assert state.active_slot(s) == label
    if label and label != "Ext" and label[0] == "A":
        assert [x["slot"] for x in state.ams_slots(s) if x["active"]] == [active]
    else:
        assert not any(x["active"] for x in state.ams_slots(s))


def test_no_tray_now_means_no_active_slot():
    s = ams_state()
    del s["ams"]["tray_now"]
    assert state.active_slot(s) is None and state.active_slot({}) is None


def test_the_unit_reads_its_humidity_and_temperature():
    s = ams_state()
    s["ams"]["ams"][0].update(humidity="3", humidity_raw="27", temp="24.5")
    (unit,) = state.ams_units(s)
    assert unit["unit"] == 0 and unit["name"] == "A" and unit["humidity_level"] == 3 and unit["humidity_percent"] == 27
    assert unit["temp_c"] == 24.5 and [x["slot"] for x in unit["slots"]] == ["A1", "A2", "A3", "A4"]
    plain = state.ams_units(ams_state())[0]                 # the P1S sends the level only
    assert plain["humidity_level"] == 4 and plain["humidity_percent"] is None and plain["temp_c"] == 0.0


@pytest.mark.parametrize("bad", ["", "x", "9", "0", None])
def test_a_humidity_level_that_is_not_1_to_5_is_unknown(bad):
    s = ams_state()
    s["ams"]["ams"][0]["humidity"] = bad
    assert state.ams_units(s)[0]["humidity_level"] is None


def test_has_ams_needs_a_reported_unit():
    assert state.has_ams(ams_state()) is True
    assert state.has_ams({"gcode_state": "IDLE"}) is False and state.has_ams({"ams": {}}) is False
    assert state.has_ams({"ams": {"ams": []}}) is False and state.has_ams({"ams": "x"}) is False
    assert state.has_ams({"ams": {"ams": [{"humidity": "4"}]}}) is False          # no unit id


def test_the_summary_carries_the_ams():
    info = state.summarize(ams_state())
    assert info["ams"]["active"] is None and [u["name"] for u in info["ams"]["units"]] == ["A"]
    assert info["ams"]["units"][0]["slots"][2]["type"] == "PETG"
    assert info["filament"] is None            # the external spool is reported as before


def test_an_a1_report_without_an_ams_has_none_in_its_summary():
    assert state.summarize(FULL)["ams"] is None
    assert "ams" in state.summarize(FULL)
    assert state.summarize({**FULL, "ams": {"tray_now": "255"}})["ams"] is None


def test_ams_readers_survive_garbage():
    for junk in ({"ams": {"ams": [None, 5, {"id": "x"}, {"id": "0", "tray": "no"}]}},
                 {"ams": {"ams": [{"id": "0", "tray": [None, {"id": "9"}, {"id": "q"}]}], "tray_exist_bits": "zz"}}):
        state.ams_slots(junk), state.ams_units(junk), state.active_slot(junk), state.summarize(junk)


def full_report(**changes) -> dict:
    return {"gcode_state": "IDLE", "nozzle_temper": 25.0, "mc_percent": 0, **changes}


def test_a_report_saying_no_unit_exists_removes_the_ams():
    """ams_exist_bits (a bit per unit: Bambu Studio's DevFilaSystem.cpp, ha-bambulab) comes with a full AMS report."""
    s = ams_state()
    state.merge(s, full_report(ams={"ams": [], "ams_exist_bits": "0"}))
    assert state.has_ams(s) is False and s["ams"]["ams"] == []


def test_a_report_whose_unit_bits_drop_a_unit_removes_that_unit_and_keeps_the_others():
    s = ams_state()
    state.merge(s, {"ams": {"ams": [{"id": "1", "tray": [{"id": "0", "tray_type": "ABS", "tray_color": "111111FF"}]}],
                            "tray_exist_bits": "17", "ams_exist_bits": "3"}})
    assert [u["id"] for u in s["ams"]["ams"]] == ["0", "1"]
    state.merge(s, full_report(ams={"ams": [{"id": "0", "tray": [{"id": "0"}]}], "ams_exist_bits": "1"}))
    assert [u["id"] for u in s["ams"]["ams"]] == ["0"] and tray(s, 2)["tray_type"] == "PETG"
    state.merge(s, {"ams": {"ams_exist_bits": "0"}})                # the bits alone say it too
    assert state.has_ams(s) is False


def test_a_delta_that_merely_carries_the_three_full_report_keys_does_not_wipe_the_ams():
    s = ams_state()
    state.merge(s, {"ams": {"ams": [{"id": "1", "tray": [{"id": "0", "tray_type": "ABS", "tray_color": "111111FF"}]}]}})
    state.merge(s, full_report(ams={"ams": [{"id": "0", "tray": [{"id": "1", "remain": 50}]}]}))
    assert [u["id"] for u in s["ams"]["ams"]] == ["0", "1"]
    assert tray(s, 1)["remain"] == 50 and tray(s, 0)["tray_type"] == "PLA" and tray(s, 2)["tray_type"] == "PETG"
    assert [x["slot"] for x in state.ams_slots(s)][:2] == ["A1", "A2"] and len(state.ams_slots(s)) == 8


def test_a_partial_report_with_no_ams_list_keeps_the_units():
    s = ams_state()
    state.merge(s, {"gcode_state": "RUNNING", "ams": {"tray_now": "1"}})
    assert state.has_ams(s)
    state.merge(s, {"ams": {"ams": []}})                    # a delta, not a full report: nothing to fold
    assert state.has_ams(s)


def test_units_and_trays_without_an_id_are_ignored_not_appended():
    s = ams_state()
    for _ in range(3):
        state.merge(s, {"ams": {"ams": [{"humidity": "2"}, {"id": "0", "tray": [{"remain": 5}]}]}})
    assert len(s["ams"]["ams"]) == 1 and len(s["ams"]["ams"][0]["tray"]) == 4
    state.merge(s, full_report(ams={"ams": [{"humidity": "2"}, {"id": "0"}]}))
    assert [u["id"] for u in s["ams"]["ams"]] == ["0"]


class NoAms:
    ams = False


def test_a_model_without_ams_support_reports_none_whatever_the_printer_sends():
    s = ams_state()
    assert state.summarize(s)["ams"] is not None and state.summarize(s, NoAms)["ams"] is None
    assert state.summarize(s, type("M", (), {"ams": True}))["ams"] is not None
