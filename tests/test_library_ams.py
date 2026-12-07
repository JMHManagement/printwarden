"""Spools on an AMS: the slot each spool sits in, per-slot deduction, warnings and cost."""
import json

import pytest

from printer_control.bambu import PrinterError
from printer_control.library import Library


@pytest.fixture
def lib(tmp_path):
    clock = {"now": 1_000_000.0}
    return Library(tmp_path / "library.json", now=lambda: clock["now"])


def add(lib, name, **kw):
    lib.spool({"action": "add", "name": name, "total_g": 1000, **kw})
    return lib.last_added


def two_filament_job(i=1, result="finished", progress=100, name="duo"):
    return {"id": str(i), "name": name, "started": 1_000_005, "ended": 1_003_600, "result": result,
            "grams": 30.0, "progress": progress, "material": "PLA",
            "filaments": [{"index": 0, "type": "PLA", "color": "#FF0000", "grams": 20.0},
                          {"index": 1, "type": "PLA", "color": "#FFFFFF", "grams": 10.0}]}


# ---------- the slot field and old records ----------

def test_a_record_saved_before_slots_existed_reads_as_ext_or_nothing(tmp_path):
    path = tmp_path / "library.json"
    path.write_text(json.dumps({"spools": [
        {"id": "s1", "material": "PLA", "total_g": 1000, "remaining_g": 800.0, "loaded": True},
        {"id": "s2", "material": "PETG", "total_g": 1000, "remaining_g": 500.0, "loaded": False}]}))
    lib = Library(path)
    assert lib.get("s1")["slot"] == "Ext" and lib.get("s2")["slot"] is None
    assert lib.loaded()["id"] == "s1" and lib.get("s1")["remaining_g"] == 800.0      # nothing lost
    assert lib.on_printer() == {"Ext": lib.get("s1")}


def test_a_new_spool_has_a_slot_field_and_the_first_one_is_on_the_external_holder(lib):
    first, second = add(lib, "a"), add(lib, "b")
    assert lib.get(first)["slot"] == "Ext" and lib.get(first)["loaded"] is True
    assert lib.get(second)["slot"] is None and lib.get(second)["loaded"] is False


def test_the_load_action_still_means_the_external_holder(lib):
    a, b = add(lib, "a"), add(lib, "b")
    lib.spool({"action": "load", "id": b})
    assert lib.loaded()["id"] == b and lib.get(b)["slot"] == "Ext" and lib.get(a)["slot"] is None
    assert lib.get(a)["loaded"] is False


def test_slots_survive_a_restart_and_the_view_only_gains_fields(lib, tmp_path):
    a, b = add(lib, "a"), add(lib, "b")
    lib.put_in_slot(b, "C3")
    again = Library(lib.path)
    assert again.get(b)["slot"] == "C3" and again.get(a)["slot"] == "Ext"
    assert again.on_printer() == {"C3": again.get(b), "Ext": again.get(a)}
    view = again.view([])
    assert {"settings", "spools", "tasks", "hours", "queue", "stats", "costs"} <= set(view)
    assert view["spools"][1]["slot"] == "C3" and view["on_printer"] == {"C3": b, "Ext": a}


# ---------- put_in_slot ----------

def test_put_in_slot_moves_a_spool_and_empties_its_old_slot(lib):
    a = add(lib, "a")
    lib.put_in_slot(a, "A1")
    assert lib.get(a)["slot"] == "A1" and lib.loaded() is None and lib.get(a)["loaded"] is False
    lib.put_in_slot(a, "B4")
    assert lib.on_printer() == {"B4": lib.get(a)}


def test_a_slot_holds_one_spool(lib):
    a, b = add(lib, "a"), add(lib, "b")
    lib.put_in_slot(a, "A2")
    lib.put_in_slot(b, "A2")
    assert lib.get(b)["slot"] == "A2" and lib.get(a)["slot"] is None
    lib.put_in_slot(a, "Ext")
    lib.put_in_slot(b, "Ext")
    assert lib.loaded()["id"] == b and lib.get(a)["slot"] is None and lib.get(a)["loaded"] is False


def test_none_takes_a_spool_off_the_printer(lib):
    a = add(lib, "a")
    lib.put_in_slot(a, "D1")
    lib.put_in_slot(a, None)
    assert lib.get(a)["slot"] is None and lib.on_printer() == {}


def test_slot_labels_are_checked_and_tidied(lib):
    a = add(lib, "a")
    lib.put_in_slot(a, "a3")
    lib.put_in_slot(a, " ext ")
    assert lib.get(a)["slot"] == "Ext"
    for bad in ("E1", "A5", "A0", "AA", "A", "1", "external", 7):
        with pytest.raises(PrinterError, match="A1"):
            lib.put_in_slot(a, bad)
    with pytest.raises(PrinterError, match="No such spool"):
        lib.put_in_slot("nope", "A1")
    assert lib.get(a)["slot"] == "Ext"                  # a refusal changes nothing


def test_the_slot_action_and_a_slot_on_add(lib):
    a = add(lib, "a")
    lib.spool({"action": "slot", "id": a, "slot": "B2"})
    assert lib.get(a)["slot"] == "B2"
    lib.spool({"action": "slot", "id": a, "slot": None})
    assert lib.get(a)["slot"] is None
    c = add(lib, "c", slot="C1")
    assert lib.get(c)["slot"] == "C1" and lib.loaded() is None


# ---------- deduction per slot ----------

def setup_two(lib, price_a=0, price_b=0):
    red = add(lib, "red", price_per_kg=price_a)
    white = add(lib, "white", price_per_kg=price_b)
    ext = add(lib, "ext")
    lib.put_in_slot(red, "A2")
    lib.put_in_slot(white, "A1")
    lib.put_in_slot(ext, "Ext")
    return red, white, ext


def test_a_two_filament_job_is_deducted_from_each_slots_spool_once(lib):
    red, white, ext = setup_two(lib)
    lib.started("duo.gcode.3mf", ["A2", "A1"])
    job = two_filament_job()
    lib.job_ended(job)
    lib.job_ended(job)
    assert lib.get(red)["remaining_g"] == 980.0 and lib.get(white)["remaining_g"] == 990.0
    assert lib.get(ext)["remaining_g"] == 1000                       # the external spool was not touched
    assert Library(lib.path).used["1"]["grams"] == 30.0


def test_a_job_stopped_at_40_percent_takes_40_percent_from_each_spool(lib):
    red, white, _ = setup_two(lib)
    lib.started("duo.gcode.3mf", ["A2", "A1"])
    lib.job_ended(two_filament_job(result="failed", progress=40))
    assert lib.get(red)["remaining_g"] == 992.0 and lib.get(white)["remaining_g"] == 996.0


def test_the_deduction_survives_a_restart_and_is_not_repeated(lib):
    red, white, _ = setup_two(lib)
    lib.started("duo.gcode.3mf", ["A2", "A1"])
    lib.job_ended(two_filament_job())
    again = Library(lib.path)
    again.job_ended(two_filament_job())
    assert again.get(red)["remaining_g"] == 980.0 and again.get(white)["remaining_g"] == 990.0


def test_one_filament_from_an_ams_slot_comes_off_that_slots_spool(lib):
    red, _, ext = setup_two(lib)
    lib.started("solo.gcode.3mf", ["A2"])
    lib.job_ended({"id": "5", "name": "solo", "result": "finished", "grams": 12.0, "progress": 100,
                   "started": 1_000_000 - 100, "ended": 1_000_000})
    assert lib.get(red)["remaining_g"] == 988.0 and lib.get(ext)["remaining_g"] == 1000


def test_without_a_slot_record_the_loaded_spool_pays_as_before(lib):
    red, white, ext = setup_two(lib)
    lib.job_ended(two_filament_job(name="screen-start"))
    assert lib.get(ext)["remaining_g"] == 970.0                      # total grams, the external spool
    assert lib.get(red)["remaining_g"] == 1000 and lib.get(white)["remaining_g"] == 1000


def test_a_start_without_slots_clears_an_old_plan_for_that_file(lib):
    red, white, ext = setup_two(lib)
    lib.started("duo.gcode.3mf", ["A2", "A1"])
    lib.started("duo.gcode.3mf")
    lib.job_ended(two_filament_job())
    assert lib.get(ext)["remaining_g"] == 970.0 and lib.get(red)["remaining_g"] == 1000


def test_a_plan_is_used_by_one_job_only(lib):
    red, white, ext = setup_two(lib)
    lib.started("duo.gcode.3mf", ["A2", "A1"])
    lib.job_ended(two_filament_job(1))
    lib.job_ended(two_filament_job(2))                               # a later start from the printer's screen
    assert lib.get(red)["remaining_g"] == 980.0 and lib.get(ext)["remaining_g"] == 970.0


def test_a_plan_that_does_not_fit_the_jobs_filaments_deducts_nothing(lib):
    red, white, ext = setup_two(lib)
    lib.started("duo.gcode.3mf", ["A2"])                             # one slot for a two-filament job
    lib.job_ended(two_filament_job())
    assert [lib.get(i)["remaining_g"] for i in (red, white, ext)] == [1000, 1000, 1000]
    assert "1" not in lib.used


def test_an_empty_slot_is_skipped_and_the_other_filament_still_counts(lib):
    red, white, _ = setup_two(lib)
    lib.put_in_slot(white, None)
    lib.started("duo.gcode.3mf", ["A2", "A1"])
    lib.job_ended(two_filament_job())
    assert lib.get(red)["remaining_g"] == 980.0 and lib.used["1"]["grams"] == 20.0


# ---------- warnings ----------

def test_spool_warning_without_slots_is_unchanged(lib):
    assert lib.spool_warning(100) is None
    add(lib, "a", remaining_g=60)
    assert "60 g" in lib.spool_warning(100) and lib.spool_warning(50) is None


def test_spool_warning_names_each_slot_that_is_short(lib):
    red, white, _ = setup_two(lib)
    lib.spool({"action": "update", "id": red, "remaining_g": 15})
    lib.spool({"action": "update", "id": white, "remaining_g": 500})
    warning = lib.spool_warning([20.0, 10.0], ["A2", "A1"])
    assert "A2" in warning and "20 g" in warning and "15 g" in warning and "A1" not in warning
    assert lib.spool_warning([10.0, 10.0], ["A2", "A1"]) is None


def test_spool_warning_accepts_the_slice_facts_filament_list(lib):
    red, white, _ = setup_two(lib)
    lib.spool({"action": "update", "id": white, "remaining_g": 5})
    warning = lib.spool_warning(two_filament_job()["filaments"], ["A2", "A1"])
    assert "A1" in warning and "A2" not in warning


def test_spool_warning_for_one_slot_takes_the_total_and_for_ext_matches_today(lib):
    red, _, ext = setup_two(lib)
    lib.spool({"action": "update", "id": red, "remaining_g": 30})
    assert "A2" in lib.spool_warning(50.0, ["A2"])
    lib.spool({"action": "update", "id": ext, "remaining_g": 60})
    assert lib.spool_warning(100, ["Ext"]) == lib.spool_warning(100)
    assert lib.spool_warning(None, ["A2"]) is None
    assert lib.spool_warning(500.0, ["A2", "A1"]) is None           # one total can't be split between slots


def test_an_empty_slot_gives_no_warning(lib):
    assert lib.spool_warning([5.0], ["C4"]) is None


# ---------- stats and cost ----------

def test_a_two_spool_job_costs_each_spools_own_price(lib):
    red, white, _ = setup_two(lib, price_a=20, price_b=40)
    lib.set_settings({"cost_per_kg": 99})
    lib.started("duo.gcode.3mf", ["A2", "A1"])
    job = two_filament_job()
    lib.job_ended(job)
    assert lib.job_cost(job) == round(20 / 1000 * 20 + 10 / 1000 * 40, 2) == 0.8
    stats = lib.stats([job])
    assert stats["cost"] == 0.8 and stats["grams"] == {"PLA": 30.0}
    assert lib.view([job])["costs"]["1"] == 0.8


def test_a_spool_without_a_price_falls_back_to_the_default_in_a_multi_spool_job(lib):
    setup_two(lib, price_a=0, price_b=40)
    lib.set_settings({"cost_per_kg": 10})
    lib.started("duo.gcode.3mf", ["A2", "A1"])
    job = two_filament_job()
    lib.job_ended(job)
    assert lib.job_cost(job) == round(20 / 1000 * 10 + 10 / 1000 * 40, 2)


def test_a_running_slot_job_is_costed_from_the_planned_slots(lib):
    setup_two(lib, price_a=20, price_b=40)
    lib.started("duo.gcode.3mf", ["A2", "A1"])
    running = {**two_filament_job(), "ended": None, "result": None}
    assert lib.job_cost(running) == 0.8


def test_single_spool_numbers_are_unchanged(lib):
    lib.spool({"action": "add", "total_g": 1000, "price_per_kg": 30})
    job = {"id": "1", "name": "x", "started": 1, "ended": 2, "result": "finished", "grams": 100, "progress": 100,
           "material": "PETG"}
    lib.job_ended(job)
    assert lib.job_cost(job) == 3.0 and lib.stats([job])["cost"] == 3.0
    assert "parts" not in lib.used["1"]


# ---------- review fixes: a plan is used up by the job it belongs to ----------

def test_a_cancelled_job_still_uses_up_its_plan(lib):
    red, white, ext = setup_two(lib)
    lib.started("duo.gcode.3mf", ["A1"])
    lib.job_ended({"id": "7", "name": "duo", "result": "failed", "grams": 50.0, "progress": 0,
                   "started": 1_000_005, "ended": 1_000_060})          # stopped at 0%: nothing deducted
    assert lib.plans == {}
    lib.job_ended({"id": "8", "name": "duo", "result": "finished", "grams": 50.0, "progress": 100,
                   "started": 1_090_000, "ended": 1_093_600})          # next day, from the printer's screen
    assert lib.get(ext)["remaining_g"] == 950.0 and lib.get(red)["remaining_g"] == 1000


def test_a_job_with_no_grams_still_uses_up_its_plan(lib):
    red, white, ext = setup_two(lib)
    lib.started("duo.gcode.3mf", ["A1"])
    lib.job_ended({"id": "7", "name": "duo", "result": "finished", "grams": None, "progress": 100,
                   "started": 1_000_005, "ended": 1_000_060})
    assert lib.plans == {} and Library(lib.path).plans == {}
    lib.job_ended({"id": "8", "name": "duo", "result": "finished", "grams": 50.0, "progress": 100,
                   "started": 1_090_000, "ended": 1_093_600})
    assert lib.get(ext)["remaining_g"] == 950.0 and lib.get(red)["remaining_g"] == 1000


def test_a_plan_made_after_a_job_began_is_left_for_the_job_that_follows(lib):
    red, white, ext = setup_two(lib)
    lib.started("duo.gcode.3mf", ["A1"])
    lib.job_ended({"id": "6", "name": "duo", "result": "finished", "grams": 10.0, "progress": 100,
                   "started": 1_000_000 - 7200, "ended": 1_000_000 - 3600})   # an older job of the same file
    assert "duo" in lib.plans


# ---------- plan_slots ----------

def test_plan_slots_records_a_plan_and_leaves_the_queue_alone(lib):
    lib.queue_change({"action": "add", "name": "duo.gcode.3mf"})
    lib.plan_slots("duo.gcode.3mf", ["A2", "A1"])
    assert [q["name"] for q in lib.queue] == ["duo.gcode.3mf"]
    assert Library(lib.path).plans["duo"]["slots"] == ["A2", "A1"]


def test_ext_alone_or_none_stores_no_plan_and_clears_an_old_one(lib):
    lib.plan_slots("duo.gcode.3mf", ["A2"])
    lib.plan_slots("duo.gcode.3mf", ["Ext"])
    assert lib.plans == {}
    lib.plan_slots("duo.gcode.3mf", ["a1"])
    lib.plan_slots("duo.gcode.3mf", None)
    assert lib.plans == {}
    lib.started("duo.gcode.3mf", ["Ext"])
    assert lib.plans == {}


def test_an_external_start_keeps_todays_deduction_path_exactly(lib):
    red, white, ext = setup_two(lib)
    lib.started("solo.gcode.3mf", ["Ext"])
    lib.job_ended({"id": "5", "name": "solo", "result": "finished", "grams": 12.0, "progress": 100,
                   "started": 1_000_005, "ended": 1_000_100})
    assert lib.get(ext)["remaining_g"] == 988.0 and lib.used["5"] == {"spool": ext, "grams": 12.0}


def test_started_still_takes_the_queue_entry_out_and_records_the_plan(lib):
    lib.queue_change({"action": "add", "name": "duo.gcode.3mf"})
    lib.queue_change({"action": "add", "name": "other.gcode.3mf"})
    lib.started("duo.gcode.3mf", ["A2", "A1"])
    assert [q["name"] for q in lib.queue] == ["other.gcode.3mf"]
    assert lib.plans["duo"]["slots"] == ["A2", "A1"]
    assert Library(lib.path).queue[0]["name"] == "other.gcode.3mf"
