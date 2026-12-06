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
