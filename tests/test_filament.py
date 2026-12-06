"""Spool facts from a label: cleaning, the Bambu profile and printer setting, temperature fitting, and the
shared add / set-on-printer core."""
import json

import pytest

from printer_control import filament as fil, library, slicer
from printer_control.bambu import PrinterError


@pytest.fixture(autouse=True)
def no_studio(tmp_path, monkeypatch):
    """Bambu Studio's profiles are not on this machine: use an empty folder unless a test fills it."""
    monkeypatch.setattr(slicer, "PROFILES", tmp_path / "no-profiles")


# ---------- normalise ----------

@pytest.mark.parametrize("raw,kind", [
    ("PLA", "PLA"), ("pla+", "PLA"), ("PLA Plus", "PLA"), ("Silk PLA", "PLA"), ("PLA+ Bone White", "PLA"),
    ("PETG", "PETG"), ("petg-cf", "PETG-CF"), ("PETG HF", "PETG"), ("PLA-CF", "PLA-CF"), ("PLA Carbon Fiber", "PLA-CF"),
    ("TPU 95A", "TPU"), ("ABS", "ABS"), ("ABS+", "ABS"), ("ASA", "ASA"), ("Nylon", "Other"), ("", "Other"),
    (None, "Other"), ("plastic", "Other")])
def test_material_spellings_map_to_a_known_type(raw, kind):
    assert fil.material_type(raw) == kind
    assert fil.material_type(raw) in library.MATERIALS


def test_normalise_cleans_a_label_into_spool_fields():
    out = fil.normalise({"material": "PLA+", "color_name": "Bone White", "color_hex": "e3dac9", "brand": " Inland ",
                         "weight_g": 1000, "diameter_mm": 1.75, "nozzle_min": "190", "nozzle_max": 230.0,
                         "bed_min": 50, "bed_max": 60})
    assert out == {"material": "PLA", "color": "#E3DAC9", "color_name": "Bone White", "brand": "Inland",
                   "name": "PLA+ Bone White", "total_g": 1000.0, "diameter_mm": 1.75,
                   "nozzle_min": 190, "nozzle_max": 230, "bed_min": 50, "bed_max": 60}


def test_normalise_defaults_for_a_bare_label():
    out = fil.normalise({"material": "PETG"})
    assert out["color"] == "#888888" and out["total_g"] == 1000.0 and out["diameter_mm"] == 1.75
    assert out["name"] == "PETG" and out["brand"] == "" and out["color_name"] == ""
    assert out["nozzle_min"] is out["nozzle_max"] is out["bed_min"] is out["bed_max"] is None
    assert fil.normalise({"material": "PLA", "color_name": "Bone White"})["name"] == "PLA Bone White"
    assert fil.normalise({"material": "PLA", "name": "Mine"})["name"] == "Mine"
    assert fil.normalise({"material": "Nylon"})["material"] == "Other"


@pytest.mark.parametrize("raw,color", [("#abc", "#AABBCC"), ("A1B2C3", "#A1B2C3"), ("#12345678", "#123456"),
                                       ("blue", "#888888"), ("", "#888888"), (None, "#888888")])
def test_colours_are_made_into_hash_rrggbb(raw, color):
    assert fil.normalise({"material": "PLA", "color": raw})["color"] == color


def test_zero_means_not_printed_on_the_label():
    out = fil.normalise({"material": "PLA", "weight_g": 0, "nozzle_min": 0, "nozzle_max": 0, "bed_min": 0,
                         "bed_max": 0, "diameter_mm": 0})
    assert out["total_g"] == 1000.0 and out["diameter_mm"] == 1.75 and out["nozzle_min"] is None


@pytest.mark.parametrize("bad", [{"diameter_mm": 2.85}, {"diameter_mm": "x"}, {"nozzle_min": 100, "nozzle_max": 230},
                                 {"nozzle_min": 250, "nozzle_max": 200}, {"nozzle_min": 200},
                                 {"bed_min": 70, "bed_max": 60}, {"bed_min": 50, "bed_max": 200},
                                 {"weight_g": -5}, {"weight_g": "heavy"}])
def test_normalise_refuses_nonsense_in_plain_words(bad):
    with pytest.raises(PrinterError):
        fil.normalise({"material": "PLA", **bad})


def test_the_a1_takes_only_175_filament():
    with pytest.raises(PrinterError, match="1.75"):
        fil.normalise({"material": "PLA", "diameter_mm": 2.85})
    assert fil.normalise({"material": "PLA", "diameter_mm": 1.76})["diameter_mm"] == 1.75    # label rounding


# ---------- profile_for ----------

@pytest.mark.parametrize("material,profile,idx", [
    ("PLA", "Generic PLA", "GFL99"), ("PETG", "Generic PETG", "GFG99"), ("TPU", "Generic TPU", "GFU99"),
    ("ABS", "Generic ABS", "GFB99"), ("ASA", "Generic ASA", "GFB98"), ("PLA-CF", "Generic PLA-CF", "GFL98"),
    ("PETG-CF", "Generic PETG-CF", "GFG98")])
def test_generic_profiles_and_ids_without_bambu_studio(material, profile, idx):
    assert fil.profile_for(material) == {"profile": profile, "tray_info_idx": idx}
    assert fil.profile_for(material, "Inland") == {"profile": profile, "tray_info_idx": idx}


def test_a_bambu_spool_uses_the_bambu_profile_and_other_gets_nothing():
    assert fil.profile_for("PLA", "Bambu Lab")["profile"] == "Bambu PLA Basic"
    assert fil.profile_for("PLA", "bambu lab")["profile"] == "Bambu PLA Basic"
    assert fil.profile_for("Other") == {"profile": None, "tray_info_idx": None}
    assert fil.profile_for("Nylon") == {"profile": None, "tray_info_idx": None}


def test_the_id_comes_from_bambu_studios_own_profile_when_it_is_installed(tmp_path, monkeypatch):
    folder = tmp_path / "BBL" / "filament"
    folder.mkdir(parents=True)
    (folder / "fdm_base.json").write_text(json.dumps({"name": "fdm_base", "filament_id": "BASE"}))
    (folder / "Generic PLA @BBL A1.json").write_text(json.dumps({"name": "Generic PLA", "inherits": "fdm_base",
                                                               "filament_id": "GFL99"}))
    (folder / "Generic PETG @BBL A1.json").write_text(json.dumps({"name": "Generic PETG", "filament_id": "GFG77"}))
    monkeypatch.setattr(slicer, "PROFILES", tmp_path / "BBL")
    assert fil.profile_for("PETG")["tray_info_idx"] == "GFG77"          # the file beats the fixed table
    assert fil.profile_for("PLA")["tray_info_idx"] == "GFL99"
    assert fil.profile_for("TPU")["tray_info_idx"] == "GFU99"           # no file for it: the table


# ---------- printer_setting ----------

def test_printer_setting_for_a_normalised_spool():
    spool = fil.normalise({"material": "PETG", "color": "#00AE42", "nozzle_min": 230, "nozzle_max": 250})
    assert fil.printer_setting(spool) == {"tray_type": "PETG", "color": "#00AE42", "nozzle_min": 230,
                                          "nozzle_max": 250, "tray_info_idx": "GFG99"}


def test_a_stored_spool_with_an_old_material_string_and_no_temps_still_maps_to_pla():
    stored = {"id": "sddf6780d", "material": "PLA+", "brand": "Inland", "name": "PLA+ Bone White",
              "color": "#E3DAC9", "total_g": 1000, "remaining_g": 800.0, "price_per_kg": 15, "loaded": True}
    setting = fil.printer_setting(stored)
    assert setting == {"tray_type": "PLA", "color": "#E3DAC9", "nozzle_min": 190, "nozzle_max": 230,
                       "tray_info_idx": "GFL99"}


def test_printer_setting_refuses_other():
    with pytest.raises(PrinterError, match="Other"):
        fil.printer_setting({"material": "Other", "color": "#FFFFFF"})


# ---------- fit_temps ----------

PROFILE = {"name": "Generic PLA", "filament_type": ["PLA"],
           "nozzle_temperature": ["220"], "nozzle_temperature_initial_layer": ["225"],
           "textured_plate_temp": ["60"], "textured_plate_temp_initial_layer": ["65"],
           "cool_plate_temp": ["35"], "cool_plate_temp_initial_layer": ["35"],
           "eng_plate_temp": ["0"], "eng_plate_temp_initial_layer": ["0"],
           "hot_plate_temp": ["55"], "hot_plate_temp_initial_layer": ["55"],
           "supertack_plate_temp": ["45"], "supertack_plate_temp_initial_layer": ["45"]}


def test_temperatures_inside_the_spools_range_are_untouched():
    spool = {"material": "PLA", "nozzle_min": 190, "nozzle_max": 230, "bed_min": 50, "bed_max": 70}
    out, notes = fil.fit_temps(PROFILE, spool, "Textured PEI Plate")
    assert out == PROFILE and notes == []


def test_temperatures_outside_are_clamped_and_keep_their_list_of_strings_shape():
    spool = {"material": "PLA", "nozzle_min": 190, "nozzle_max": 215, "bed_min": 50, "bed_max": 62}
    out, notes = fil.fit_temps(PROFILE, spool, "Textured PEI Plate")
    assert out["nozzle_temperature"] == ["215"] and out["nozzle_temperature_initial_layer"] == ["215"]
    assert out["textured_plate_temp"] == ["60"] and out["textured_plate_temp_initial_layer"] == ["62"]
    assert out["cool_plate_temp"] == ["35"]            # another plate's keys are left alone
    assert PROFILE["nozzle_temperature"] == ["220"]    # the input is not changed
    assert len(notes) == 3 and all(isinstance(n, str) for n in notes)
    assert "215" in notes[0] and "220" in notes[0]


@pytest.mark.parametrize("bed,key", [("Textured PEI Plate", "textured_plate_temp"), ("Cool Plate", "cool_plate_temp"),
                                     ("Engineering Plate", "eng_plate_temp"), ("High Temp Plate", "hot_plate_temp"),
                                     ("Supertack Plate", "supertack_plate_temp")])
def test_each_bed_type_clamps_its_own_keys(bed, key):
    spool = {"material": "PLA", "bed_min": 80, "bed_max": 90}
    out, _ = fil.fit_temps(PROFILE, spool, bed)
    assert out[key] == ["80"] and out[key + "_initial_layer"] == ["80"]
    changed = {k for k in PROFILE if out[k] != PROFILE[k]}
    assert changed == {key, key + "_initial_layer"}


def test_a_different_material_or_no_ranges_changes_nothing():
    spool = {"material": "PETG", "nozzle_min": 250, "nozzle_max": 260}
    assert fil.fit_temps(PROFILE, spool, "Cool Plate") == (PROFILE, [])
    assert fil.fit_temps(PROFILE, {"material": "PLA"}, "Cool Plate") == (PROFILE, [])


def test_an_old_pla_plus_spool_counts_as_pla_for_slicing():
    spool = {"material": "PLA+", "nozzle_min": 190, "nozzle_max": 210}
    out, notes = fil.fit_temps(PROFILE, spool, "Textured PEI Plate")
    assert out["nozzle_temperature"] == ["210"] and notes


def test_a_scalar_value_stays_a_scalar():
    out, _ = fil.fit_temps({"filament_type": "PLA", "nozzle_temperature": "250"},
                           {"material": "PLA", "nozzle_min": 190, "nozzle_max": 230}, "Cool Plate")
    assert out["nozzle_temperature"] == "230"


# ---------- slice_temps: requested temperatures ----------

def test_requested_temperatures_replace_the_profile_and_the_spool_range_does_not_undo_them():
    spool = {"material": "PLA+", "nozzle_min": 205, "nozzle_max": 225, "bed_min": 50, "bed_max": 62}
    over, notes, used = fil.slice_temps(PROFILE, spool, "Textured PEI Plate", nozzle_temp=210)
    assert over == {"nozzle_temperature": ["210"], "nozzle_temperature_initial_layer": ["210"],
                    "textured_plate_temp_initial_layer": ["62"]}       # the bed is still clamped: it wasn't requested
    assert used == {"nozzle_c": "210", "nozzle_first_layer_c": "210", "bed_c": "60", "bed_first_layer_c": "62"}
    assert not any("nozzle" in n and "range of 205" in n for n in notes)


def test_a_requested_temperature_outside_the_spools_range_but_safe_is_allowed_with_a_note():
    spool = {"material": "PLA", "nozzle_min": 205, "nozzle_max": 225, "bed_min": 50, "bed_max": 70}
    over, notes, used = fil.slice_temps(PROFILE, spool, "Textured PEI Plate", nozzle_temp=195, bed_temp=48)
    assert over["nozzle_temperature"] == ["195"] and over["nozzle_temperature_initial_layer"] == ["195"]
    assert over["textured_plate_temp"] == ["48"] and over["textured_plate_temp_initial_layer"] == ["48"]
    assert used["nozzle_c"] == "195" and used["bed_first_layer_c"] == "48"
    assert len(notes) == 2 and "195" in notes[0] and "205-225" in notes[0] and "48" in notes[1]


def test_requested_temperatures_without_a_spool_are_used_as_given_and_only_for_the_selected_plate():
    over, notes, used = fil.slice_temps(PROFILE, None, "Cool Plate", nozzle_temp=210, bed_temp=50)
    assert set(over) == {"nozzle_temperature", "nozzle_temperature_initial_layer", "cool_plate_temp",
                         "cool_plate_temp_initial_layer"} and notes == []
    assert used["bed_c"] == "50"


def test_temperatures_outside_the_preflight_safe_range_are_refused():
    for kwargs, text in (({"nozzle_temp": 250}, "nozzle_temp 250"), ({"nozzle_temp": 150}, "190-230"),
                         ({"bed_temp": 100}, "bed_temp 100")):
        with pytest.raises(PrinterError, match=text):
            fil.slice_temps(PROFILE, {"material": "PLA", "nozzle_min": 190, "nozzle_max": 250}, "Textured PEI Plate", **kwargs)
    with pytest.raises(PrinterError, match="whole number"):
        fil.slice_temps(PROFILE, None, "Textured PEI Plate", nozzle_temp=-5)
    with pytest.raises(PrinterError, match="No safe temperature ranges"):
        fil.slice_temps({**PROFILE, "filament_type": ["ABS"]}, None, "Textured PEI Plate", nozzle_temp=240)
    with pytest.raises(PrinterError, match="can't be checked"):
        fil.slice_temps(None, None, "Textured PEI Plate", nozzle_temp=210)


def test_no_request_keeps_the_old_behaviour_and_still_reports_the_temperatures_used():
    assert fil.slice_temps(PROFILE, None, "Textured PEI Plate") == (
        {}, [], {"nozzle_c": "220", "nozzle_first_layer_c": "225", "bed_c": "60", "bed_first_layer_c": "65"})
    assert fil.slice_temps(None, {"material": "PLA"}, "Textured PEI Plate") == ({}, [], None)


# ---------- the shared core: add a spool, set the printer ----------

class Printer:
    def __init__(self, state="IDLE", fail=None):
        self.state, self.set, self.fail = state, [], fail

    def snapshot_state(self, max_age=30):
        return {"gcode_state": self.state}

    def set_external_filament(self, **kw):
        if self.fail:
            raise PrinterError(self.fail)
        self.set.append(kw)
        return "Set the external spool to " + kw["tray_type"] + "."


@pytest.fixture
def lib(tmp_path):
    return library.Library(tmp_path / "library.json")


FACTS = {"material": "PLA+", "color_hex": "#E3DAC9", "color_name": "Bone White", "brand": "Inland"}


def test_adding_a_spool_stores_it_and_can_mark_it_loaded_and_set_the_printer(lib):
    lib.spool({"action": "add", "name": "old", "total_g": 1000})
    p = Printer()
    message = fil.add_spool(lib, p, FACTS, loaded=True, set_printer=True)
    assert "Spool added" in message and "Set the external spool to PLA" in message
    new = lib.loaded()
    assert new["name"] == "PLA+ Bone White" and new["material"] == "PLA" and new["color"] == "#E3DAC9"
    assert p.set == [{"tray_type": "PLA", "color": "#E3DAC9", "nozzle_min": 190, "nozzle_max": 230,
                      "tray_info_idx": "GFL99"}]


def test_a_spool_added_to_the_shelf_does_not_touch_the_printer(lib):
    lib.spool({"action": "add", "total_g": 1000})
    p = Printer()
    fil.add_spool(lib, p, FACTS)
    assert len(lib.spools) == 2 and not lib.spools[1]["loaded"] and p.set == []


def test_setting_the_printer_needs_the_spool_loaded_and_the_printer_idle(lib):
    p = Printer()
    with pytest.raises(PrinterError, match="loaded"):
        fil.add_spool(lib, p, FACTS, loaded=False, set_printer=True)
    for busy in ("RUNNING", "PAUSE", "PREPARE"):
        with pytest.raises(PrinterError, match="print is running"):
            fil.add_spool(lib, Printer(busy), FACTS, loaded=True, set_printer=True)
    assert lib.spools == []                       # nothing was added by a refused request
    assert fil.add_spool(lib, Printer("FINISH"), FACTS, loaded=True, set_printer=True)


def test_a_printer_that_cannot_be_reached_for_the_idle_check_still_gets_the_spool_added(lib):
    class Offline(Printer):
        def snapshot_state(self, max_age=30):
            raise PrinterError("No status from the printer. Is it on and on Wi-Fi?")
    message = fil.add_spool(lib, Offline(), FACTS, loaded=True, set_printer=True)
    assert len(lib.spools) == 1 and message.startswith("Spool added. The printer was not set: No status")


def test_only_a_running_print_is_the_busy_refusal(lib):
    with pytest.raises(fil.PrinterBusy):
        fil.add_spool(lib, Printer("RUNNING"), FACTS, loaded=True, set_printer=True)
    assert issubclass(fil.PrinterBusy, PrinterError) and lib.spools == []


def test_a_failed_printer_step_keeps_the_spool_and_says_so(lib):
    message = fil.add_spool(lib, Printer(fail="The printer didn't answer."), FACTS, loaded=True, set_printer=True)
    assert len(lib.spools) == 1 and "Spool added" in message
    assert "printer was not set" in message and "didn't answer" in message


def test_other_material_adds_but_never_sets_the_printer(lib):
    p = Printer()
    message = fil.add_spool(lib, p, {"material": "Nylon"}, loaded=True, set_printer=True)
    assert len(lib.spools) == 1 and p.set == [] and "printer was not set" in message


def test_set_spool_on_printer_uses_the_stored_spool_and_marks_it_loaded(lib):
    lib.spool({"action": "add", "name": "a", "total_g": 1000})
    lib.spools.append({"id": "sddf6780d", "material": "PLA+", "brand": "Inland", "name": "PLA+ Bone White",
                       "color": "#E3DAC9", "total_g": 1000, "remaining_g": 800.0, "price_per_kg": 15, "loaded": False})
    p = Printer()
    message = fil.set_spool_on_printer(lib, p, "sddf6780d")
    assert "PLA" in message and lib.loaded()["id"] == "sddf6780d"
    assert p.set[0]["tray_type"] == "PLA" and p.set[0]["tray_info_idx"] == "GFL99"
    assert lib.spools[1]["material"] == "PLA+"                    # the stored record is not rewritten


def test_set_spool_on_printer_refusals(lib):
    lib.spool({"action": "add", "total_g": 1000})
    sid = lib.spools[0]["id"]
    with pytest.raises(PrinterError, match="No such spool"):
        fil.set_spool_on_printer(lib, Printer(), "nope")
    with pytest.raises(PrinterError, match="print is running"):
        fil.set_spool_on_printer(lib, Printer("RUNNING"), sid)
    broken = Printer(fail="The printer refused.")
    with pytest.raises(PrinterError, match="refused"):
        fil.set_spool_on_printer(lib, broken, sid)
