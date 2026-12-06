"""Spools, maintenance, queue, settings and stats."""
import pytest

from printer_control.bambu import PrinterError
from printer_control.library import Library


@pytest.fixture
def lib(tmp_path):
    clock = {"now": 1_000_000.0}
    return Library(tmp_path / "library.json", now=lambda: clock["now"]), clock, tmp_path


def job(i, result="finished", grams=20.0, progress=100, hours=1.0, material="PETG"):
    return {"id": str(i), "name": f"j{i}", "started": 1_000_000 - 7200, "ended": 1_000_000 - 7200 + hours * 3600,
            "result": result, "grams": grams, "progress": progress, "material": material}


def test_first_spool_is_loaded_and_jobs_deduct_from_it_once(lib):
    l, *_ = lib
    l.spool({"action": "add", "material": "PETG", "total_g": 1000, "price_per_kg": 25})
    s = l.loaded()
    l.job_ended(job(1))
    l.job_ended(job(1))
    assert s["remaining_g"] == 980.0


def test_unfinished_job_deducts_what_it_used(lib):
    l, *_ = lib
    l.spool({"action": "add", "total_g": 1000})
    l.job_ended(job(2, result="failed", grams=40, progress=25))
    assert l.loaded()["remaining_g"] == 990.0


def test_no_spool_or_no_grams_changes_nothing(lib):
    l, *_ = lib
    l.job_ended(job(3))
    l.spool({"action": "add", "total_g": 500})
    l.job_ended(job(4, grams=None))
    assert l.loaded()["remaining_g"] == 500


def test_loading_another_spool(lib):
    l, *_ = lib
    l.spool({"action": "add", "name": "a", "total_g": 1000})
    l.spool({"action": "add", "name": "b", "total_g": 1000})
    b = l.spools[1]
    l.spool({"action": "load", "id": b["id"]})
    assert l.loaded() is b and not l.spools[0]["loaded"]


def test_spool_warning(lib):
    l, *_ = lib
    assert l.spool_warning(100) is None
    l.spool({"action": "add", "total_g": 1000, "remaining_g": 60})
    assert "60 g" in l.spool_warning(100) and l.spool_warning(50) is None


def test_bad_spool_values_are_refused(lib):
    l, *_ = lib
    for body in ({"action": "add", "total_g": "lots"}, {"action": "add", "total_g": 0},
                 {"action": "add", "total_g": 100, "remaining_g": 200}, {"action": "update", "id": "nope"}):
        with pytest.raises(PrinterError):
            l.spool(body)


def test_text_is_trimmed(lib):
    l, *_ = lib
    l.spool({"action": "add", "name": "  x\n" * 50, "total_g": 1})
    assert "\n" not in l.spools[0]["name"] and len(l.spools[0]["name"]) <= 60


def test_maintenance_is_due_by_print_hours(lib):
    l, clock, _ = lib
    jobs = [job(i, hours=10) for i in range(3)]          # 30 h
    view = l.view(jobs)
    plate = next(t for t in view["tasks"] if "build plate" in t["name"])
    assert view["hours"] == 30.0 and plate["due"] and plate["since_h"] == 30.0
    l.task({"action": "done", "id": plate["id"]}, view["hours"])
    assert not next(t for t in l.view(jobs)["tasks"] if t["id"] == plate["id"])["due"]


def test_hours_offset_counts_the_printers_earlier_hours(lib):
    l, *_ = lib
    l.set_settings({"hours_offset": 150, "cost_per_kg": "18.5", "unknown": 1})
    assert l.view([])["hours"] == 150.0 and l.settings["cost_per_kg"] == 18.5 and "unknown" not in l.settings
    with pytest.raises(PrinterError):
        l.set_settings({"cost_per_kg": -1})


def test_no_price_means_no_cost(lib):
    l, *_ = lib
    assert l.job_cost(job(1)) is None and l.stats([job(1)])["cost"] == 0


def test_stats(lib):
    l, *_ = lib
    l.set_settings({"cost_per_kg": 20})
    jobs = [job(1), job(2, result="failed", progress=50), job(3, material="PLA", grams=10),
            {"id": "4", "name": "now", "started": 1_000_000 - 600, "ended": None, "result": None}]
    s = l.stats(jobs)
    assert s["jobs"] == 3 and s["finished"] == 2 and s["failed"] == 1 and s["success_rate"] == 0.667
    assert s["grams"] == {"PETG": 30.0, "PLA": 10.0} and s["cost"] == 0.8
    assert s["hours"] == round((3 * 3600 + 600) / 3600, 1)


def test_spool_price_sets_the_cost_of_what_it_printed(lib):
    l, *_ = lib
    l.spool({"action": "add", "total_g": 1000, "price_per_kg": 30})
    l.job_ended(job(1, grams=100))
    assert l.job_cost(job(1, grams=100)) == 3.0


def test_queue(lib):
    l, *_ = lib
    with pytest.raises(PrinterError):
        l.queue_change({"action": "add", "name": "x.gcode.3mf"}, card=["y.gcode.3mf"])
    with pytest.raises(PrinterError):
        l.queue_change({"action": "add", "name": "x.stl"})
    l.queue_change({"action": "add", "name": "a.gcode.3mf"})
    l.queue_change({"action": "add", "name": "b.gcode.3mf"})
    b = l.queue[1]
    l.queue_change({"action": "move", "id": b["id"], "to": 0})
    assert [q["name"] for q in l.queue] == ["b.gcode.3mf", "a.gcode.3mf"]
    l.started("b.gcode.3mf")
    assert [q["name"] for q in l.queue] == ["a.gcode.3mf"]


def test_everything_survives_a_restart(lib):
    l, clock, tmp = lib
    l.spool({"action": "add", "total_g": 1000})
    l.queue_change({"action": "add", "name": "a.gcode.3mf"})
    l.job_ended(job(1))
    again = Library(tmp / "library.json")
    assert again.loaded()["remaining_g"] == 980 and again.queue[0]["name"] == "a.gcode.3mf"
    again.job_ended(job(1))
    assert again.loaded()["remaining_g"] == 980          # not deducted twice across a restart


# ---------- what a spool's label says: temperatures, colour name, diameter ----------

def test_a_spool_can_store_its_label_facts_and_exposes_the_new_id(lib):
    l, *_ = lib
    assert l.spool({"action": "add", "material": "PLA", "color_name": "Bone White", "nozzle_min": 190,
                    "nozzle_max": 230, "bed_min": 50, "bed_max": 60, "diameter_mm": 1.75}) == "Spool added."
    s = l.spools[0]
    assert l.last_added == s["id"]
    assert (s["nozzle_min"], s["nozzle_max"], s["bed_min"], s["bed_max"]) == (190, 230, 50, 60)
    assert s["color_name"] == "Bone White" and s["diameter_mm"] == 1.75
    assert Library(l.path).spools[0]["nozzle_max"] == 230           # saved to disk


def test_a_spool_without_the_new_fields_keeps_working(lib):
    l, *_ = lib
    l.spool({"action": "add", "material": "PLA", "total_g": 1000})
    s = l.spools[0]
    assert "nozzle_min" not in s and "bed_max" not in s
    l.spool({"action": "update", "id": s["id"], "name": "x", "remaining_g": 900})
    assert l.spools[0]["name"] == "x" and "nozzle_min" not in l.spools[0]
    l.job_ended(job(7))
    assert l.spools[0]["remaining_g"] == 880.0


def test_label_fields_can_be_updated_and_cleared_and_are_checked(lib):
    l, *_ = lib
    l.spool({"action": "add", "material": "PETG"})
    sid = l.spools[0]["id"]
    l.spool({"action": "update", "id": sid, "nozzle_min": 220, "nozzle_max": 250})
    assert (l.spools[0]["nozzle_min"], l.spools[0]["nozzle_max"]) == (220, 250)
    l.spool({"action": "update", "id": sid, "nozzle_min": "", "nozzle_max": 0})
    assert "nozzle_min" not in l.spools[0] and "nozzle_max" not in l.spools[0]
    for bad in ({"nozzle_min": 400, "nozzle_max": 410}, {"bed_max": 300}, {"nozzle_min": 250, "nozzle_max": 200},
                {"diameter_mm": "wide"}, {"nozzle_min": "hot"}):
        with pytest.raises(PrinterError):
            l.spool({"action": "update", "id": sid, **bad})
        with pytest.raises(PrinterError):
            l.spool({"action": "add", **bad})


def test_find_returns_a_spool_by_id(lib):
    l, *_ = lib
    l.spool({"action": "add", "name": "a"})
    assert l.get(l.spools[0]["id"]) is l.spools[0] and l.get("nope") is None
