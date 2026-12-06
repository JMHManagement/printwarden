"""The dashboard's spool scan: a label photo to a draft, then add (and set the printer), and set the printer
from a spool already on the shelf."""
import pytest
from starlette.testclient import TestClient

from printer_control import dashboard
from printer_control.bambu import PrinterError
from printer_control.library import Library
from printer_control.remote import hash_password
from tests.test_dashboard import FakePrinter, H, PIN

JPEG = b"\xff\xd8" + b"x" * 200 + b"\xff\xd9"
FACTS = {"material": "PLA+", "color_name": "Bone White", "color_hex": "#E3DAC9", "brand": "Inland",
         "weight_g": 1000, "diameter_mm": 1.75, "nozzle_min": 190, "nozzle_max": 230, "bed_min": None, "bed_max": None}


class Printer(FakePrinter):
    def __init__(self):
        super().__init__()
        self.state["gcode_state"] = "IDLE"
        self.sets, self.fail = [], None

    def snapshot_state(self, max_age=30):
        return super().snapshot_state()

    def set_external_filament(self, **kw):
        if self.fail:
            raise PrinterError(self.fail)
        self.sets.append(kw)
        return "Set the external spool to " + kw["tray_type"] + "."


def app(tmp_path, reader):
    printer = Printer()
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    lib = Library(tmp_path / "library.json")
    built = dashboard.build_app(printer, {}, auth, dashboard.History(printer), library=lib, label_reader=reader)
    return TestClient(built), printer, lib


@pytest.fixture
def setup(tmp_path):
    seen = []
    client, printer, lib = app(tmp_path, lambda photo: seen.append(photo) or dict(FACTS))
    with client:
        yield client, printer, lib, seen


def sign_in(client):
    assert client.post("/api/login", json={"pin": PIN}, headers=H).status_code == 200


ROUTES = ["/api/spool/scan", "/api/spool/add", "/api/spool/set_printer"]


def test_every_spool_route_needs_sign_in_and_the_header(setup):
    client, printer, lib, seen = setup
    for path in ROUTES:
        assert client.post(path, headers=H, content=JPEG).status_code == 401, path
    sign_in(client)
    for path in ROUTES:
        assert client.post(path, content=JPEG).status_code == 400, path
    assert seen == [] and printer.sets == [] and lib.spools == []


def test_a_photo_becomes_a_draft_for_the_owner_to_check(setup):
    client, _, lib, seen = setup
    sign_in(client)
    r = client.post("/api/spool/scan", headers=H, content=JPEG)
    assert r.status_code == 200 and seen == [JPEG]
    draft = r.json()["draft"]
    assert draft["material"] == "PLA" and draft["color"] == "#E3DAC9" and draft["name"] == "PLA+ Bone White"
    assert draft["nozzle_min"] == 190 and draft["bed_min"] is None and draft["brand"] == "Inland"
    assert lib.spools == []                                     # a scan alone saves nothing


def test_scan_errors_say_what_to_do(setup, tmp_path):
    client, *_ = setup
    sign_in(client)
    assert client.post("/api/spool/scan", headers=H, content=b"").status_code == 400
    r = client.post("/api/spool/scan", headers=H, content=b"not an image at all")
    assert r.status_code == 400 and "photo" in r.json()["error"]
    big = JPEG + b"0" * (10 * 1024 * 1024)
    r = client.post("/api/spool/scan", headers=H, content=big)
    assert r.status_code == 400 and "10 MB" in r.json()["error"]


def test_no_reader_a_failing_reader_and_an_unreadable_label(tmp_path):
    client, *_ = app(tmp_path, None)
    with client:
        sign_in(client)
        r = client.post("/api/spool/scan", headers=H, content=JPEG)
        assert r.status_code == 400 and "No label reader" in r.json()["error"] and "by hand" in r.json()["error"]
    for reader, words in ((lambda p: None, "no answer"), (lambda p: 1 / 0, "Couldn't read"),
                          (lambda p: {**FACTS, "diameter_mm": 2.85}, "1.75")):
        client, *_ = app(tmp_path, reader)
        with client:
            sign_in(client)
            r = client.post("/api/spool/scan", headers=H, content=JPEG)
            assert r.status_code in (422, 502) and words in r.json()["error"]


FORM = {"material": "PLA", "color": "#E3DAC9", "color_name": "Bone White", "brand": "Inland", "name": "PLA+ Bone White",
        "total_g": 1000, "nozzle_min": 190, "nozzle_max": 230, "bed_min": None, "bed_max": None}


def test_add_stores_the_spool_and_sets_the_printer_when_loaded(setup):
    client, printer, lib, _ = setup
    sign_in(client)
    r = client.post("/api/spool/add", headers=H, json={**FORM, "loaded": True, "set_printer": True})
    assert r.status_code == 200 and "Spool added" in r.json()["message"] and "Set the external spool" in r.json()["message"]
    assert lib.loaded()["name"] == "PLA+ Bone White" and lib.loaded()["nozzle_max"] == 230
    assert printer.sets == [{"tray_type": "PLA", "color": "#E3DAC9", "nozzle_min": 190, "nozzle_max": 230,
                             "tray_info_idx": "GFL99"}]


def test_add_without_set_printer_leaves_the_printer_alone(setup):
    client, printer, lib, _ = setup
    sign_in(client)
    assert client.post("/api/spool/add", headers=H, json={**FORM, "loaded": True}).status_code == 200
    assert client.post("/api/spool/add", headers=H, json=FORM).status_code == 200
    assert len(lib.spools) == 2 and printer.sets == []


def test_add_refuses_set_printer_while_printing_or_when_not_loaded(setup):
    client, printer, lib, _ = setup
    sign_in(client)
    r = client.post("/api/spool/add", headers=H, json={**FORM, "set_printer": True})
    assert r.status_code == 502 and "loaded" in r.json()["error"]
    printer.state["gcode_state"] = "PAUSE"
    r = client.post("/api/spool/add", headers=H, json={**FORM, "loaded": True, "set_printer": True})
    assert r.status_code == 502 and "print is running" in r.json()["error"]
    assert lib.spools == [] and printer.sets == []


def test_a_printer_that_fails_still_leaves_the_spool_added(setup):
    client, printer, lib, _ = setup
    sign_in(client)
    printer.fail = "The printer didn't answer."
    r = client.post("/api/spool/add", headers=H, json={**FORM, "loaded": True, "set_printer": True})
    assert r.status_code == 200 and "printer was not set" in r.json()["message"]
    assert len(lib.spools) == 1


def test_set_printer_from_an_existing_spool(setup):
    client, printer, lib, _ = setup
    sign_in(client)
    lib.spools.append({"id": "sddf6780d", "material": "PLA+", "brand": "Inland", "name": "PLA+ Bone White",
                       "color": "#E3DAC9", "total_g": 1000, "remaining_g": 800.0, "price_per_kg": 15, "loaded": False})
    r = client.post("/api/spool/set_printer", headers=H, json={"id": "sddf6780d"})
    assert r.status_code == 200 and lib.loaded()["id"] == "sddf6780d"
    assert printer.sets[0]["tray_type"] == "PLA" and printer.sets[0]["tray_info_idx"] == "GFL99"
    assert (printer.sets[0]["nozzle_min"], printer.sets[0]["nozzle_max"]) == (190, 230)
    assert client.post("/api/spool/set_printer", headers=H, json={"id": "nope"}).status_code == 502
    printer.state["gcode_state"] = "RUNNING"
    assert client.post("/api/spool/set_printer", headers=H, json={"id": "sddf6780d"}).status_code == 502


def test_the_page_has_the_scan_controls():
    page = dashboard.PAGE.read_text(encoding="utf-8")
    for needle in ('capture="environment"', "/api/spool/scan", "/api/spool/add", "/api/spool/set_printer", "Scan a spool",
               "shrinkPhoto", "1600", "image/jpeg", "0.85"):
        assert needle in page
