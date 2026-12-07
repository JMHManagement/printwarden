"""Setting a spool on an AMS slot (or the external holder) through the shared filament core."""
import pytest

from printer_control import filament as fil, library, slicer
from printer_control.bambu import PrinterError


@pytest.fixture(autouse=True)
def no_studio(tmp_path, monkeypatch):
    monkeypatch.setattr(slicer, "PROFILES", tmp_path / "no-profiles")


@pytest.fixture
def lib(tmp_path):
    return library.Library(tmp_path / "library.json")


class AmsPrinter:
    """A printer with set_tray_filament only, as the AMS-aware Printer will be."""
    def __init__(self, state="IDLE"):
        self.state, self.calls = state, []

    def snapshot_state(self, max_age=30):
        return {"gcode_state": self.state}

    def set_tray_filament(self, slot, tray_type, color, nozzle_min=None, nozzle_max=None, tray_info_idx="",
                          settle=1.0):
        self.calls.append((slot, tray_type, color, nozzle_min, nozzle_max, tray_info_idx))
        return f"Set {slot} to {tray_type}."


class OldPrinter:
    """A fake with only the old method: the external spool must still work on it."""
    def __init__(self):
        self.set = []

    def snapshot_state(self, max_age=30):
        return {"gcode_state": "IDLE"}

    def set_external_filament(self, **kw):
        self.set.append(kw)
        return "Set the external spool to " + kw["tray_type"] + "."


def shelf(lib, name="red"):
    lib.spool({"action": "add", "name": "first", "total_g": 1000})
    lib.spool({"action": "add", "name": name, "material": "PLA", "color": "#FF0000", "total_g": 1000})
    return lib.last_added


def test_a_spool_goes_into_an_ams_slot_and_the_slot_is_recorded(lib):
    sid = shelf(lib)
    p = AmsPrinter()
    message = fil.set_spool_on_printer(lib, p, sid, "A2")
    assert p.calls == [("A2", "PLA", "#FF0000", 190, 230, "GFL99")]
    assert lib.get(sid)["slot"] == "A2" and "A2" in message and "Set A2 to PLA." in message
    assert lib.loaded()["name"] == "first"                      # the external spool is not disturbed


def test_ext_behaves_as_before_on_a_printer_with_only_the_old_method(lib):
    sid = shelf(lib)
    p = OldPrinter()
    message = fil.set_spool_on_printer(lib, p, sid)
    assert p.set == [{"tray_type": "PLA", "color": "#FF0000", "nozzle_min": 190, "nozzle_max": 230,
                      "tray_info_idx": "GFL99"}]
    assert lib.loaded()["id"] == sid and message.startswith("red is now the loaded spool.")


def test_ext_on_an_ams_aware_printer_uses_set_tray_filament_with_ext(lib):
    sid = shelf(lib)
    p = AmsPrinter()
    fil.set_spool_on_printer(lib, p, sid, "Ext")
    assert p.calls[0][0] == "Ext" and lib.loaded()["id"] == sid


def test_an_ams_slot_needs_a_printer_that_can_set_one(lib):
    sid = shelf(lib)
    with pytest.raises(PrinterError, match="AMS"):
        fil.set_spool_on_printer(lib, OldPrinter(), sid, "A1")
    assert lib.get(sid)["slot"] is None


@pytest.mark.parametrize("bad", ["E1", "A5", "A0", "A", "AMS", "", "1A", 3])
def test_a_bad_slot_label_is_refused_before_anything_changes(lib, bad):
    sid = shelf(lib)
    p = AmsPrinter()
    with pytest.raises(PrinterError, match="A1"):
        fil.set_spool_on_printer(lib, p, sid, bad)
    with pytest.raises(PrinterError, match="A1"):
        fil.add_spool(lib, p, {"material": "PLA"}, loaded=True, set_printer=True, slot=bad)
    assert p.calls == [] and len(lib.spools) == 2


def test_a_lowercase_slot_label_is_accepted(lib):
    sid = shelf(lib)
    p = AmsPrinter()
    fil.set_spool_on_printer(lib, p, sid, "b3")
    assert p.calls[0][0] == "B3" and lib.get(sid)["slot"] == "B3"


def test_a_busy_printer_refuses_a_slot_change_too(lib):
    sid = shelf(lib)
    with pytest.raises(fil.PrinterBusy):
        fil.set_spool_on_printer(lib, AmsPrinter("RUNNING"), sid, "A1")
    assert lib.get(sid)["slot"] is None


def test_a_failed_slot_step_leaves_the_record_alone(lib):
    sid = shelf(lib)

    class Refusing(AmsPrinter):
        def set_tray_filament(self, *a, **k):
            raise PrinterError("The printer refused.")
    with pytest.raises(PrinterError, match="refused"):
        fil.set_spool_on_printer(lib, Refusing(), sid, "A1")
    assert lib.get(sid)["slot"] is None


def test_add_spool_to_a_slot_sets_that_slot_and_records_it(lib):
    lib.spool({"action": "add", "name": "first", "total_g": 1000})
    p = AmsPrinter()
    message = fil.add_spool(lib, p, {"material": "PETG", "color_hex": "#00AE42"}, loaded=True, set_printer=True,
                            slot="C4")
    new = lib.get(lib.last_added)
    assert new["slot"] == "C4" and new["loaded"] is False and lib.loaded()["name"] == "first"
    assert p.calls[0][:3] == ("C4", "PETG", "#00AE42") and "Spool added" in message and "Set C4 to PETG." in message


def test_add_spool_to_a_slot_without_touching_the_printer(lib):
    p = AmsPrinter()
    fil.add_spool(lib, p, {"material": "PLA"}, loaded=True, slot="A1")
    assert p.calls == [] and lib.get(lib.last_added)["slot"] == "A1" and lib.loaded() is None


def test_add_spool_on_the_shelf_with_a_slot_argument_is_just_shelved(lib):
    lib.spool({"action": "add", "name": "first", "total_g": 1000})
    p = AmsPrinter()
    fil.add_spool(lib, p, {"material": "PLA"}, loaded=False, slot="A1")
    assert lib.get(lib.last_added)["slot"] is None and p.calls == []


def test_a_failed_slot_step_still_adds_the_spool_in_that_slot_as_the_old_path_does(lib):
    class Refusing(AmsPrinter):
        def set_tray_filament(self, *a, **k):
            raise PrinterError("The printer refused.")
    message = fil.add_spool(lib, Refusing(), {"material": "PLA"}, loaded=True, set_printer=True, slot="A3")
    assert "printer was not set" in message and lib.get(lib.last_added)["slot"] == "A3"
