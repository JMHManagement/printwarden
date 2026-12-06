"""The dashboard's print-manager routes: records, controls, new jobs, notifications."""
import io
import zipfile

import pytest
from starlette.testclient import TestClient

from printer_control import dashboard
from printer_control.journal import Journal
from printer_control.library import Library
from printer_control.push import Push
from printer_control.remote import hash_password
from tests.test_controls_push import browser
from tests.test_dashboard import FakePrinter, H, PIN
from ziputil import put


class Printer(FakePrinter):
    def __init__(self):
        super().__init__()
        self.lines, self.speeds = [], []

    def snapshot_state(self, max_age=30):
        return super().snapshot_state()

    def gcode(self, line): self.lines.append(line)
    def set_speed(self, level): self.speeds.append(level)


def sliced_3mf(path):
    with zipfile.ZipFile(path, "w") as z:
        put(z, "Metadata/plate_1.png", b"\x89PNG s")
        put(z, "Metadata/slice_info.config", '<config><plate><metadata key="index" value="1"/>'
                   '<metadata key="weight" value="12.5"/><metadata key="prediction" value="600"/></plate></config>')
        put(z, "Metadata/plate_1.gcode", "; HEADER_BLOCK_START\n; total layer number: 1\n; HEADER_BLOCK_END\n"
                   "M73 P0 R10\n;LAYER_CHANGE\n;Z:0.2\n;TYPE:Outer wall\nG1 X10 Y10\nG1 X20 Y10 E1\n")


@pytest.fixture
def setup(tmp_path):
    printer = Printer()
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    calls = []
    (tmp_path / "sliced").mkdir()
    sliced_3mf(tmp_path / "sliced" / "part.gcode.3mf")
    tools = {
        "list_models": lambda: {"models": ["part.stl"], "sliced": ["part.gcode.3mf"]},
        "list_print_profiles": lambda: {"filaments": ["Generic PETG"], "qualities": ["0.20mm Standard"]},
        "fetch_model": lambda url: calls.append(("fetch", url)) or ("Failed: not a file" if "bad" in url else "Downloaded: x.stl."),
        "slice_model": lambda **kw: calls.append(("slice", kw)) or {"filename": "part.gcode.3mf", "grams": 12.5, "minutes": 10},
        "send_to_printer": lambda name: calls.append(("send", name)) or f"{name} is on the printer.",
    }
    lib = Library(tmp_path / "library.json")
    journal = Journal(tmp_path / "journal", lambda: {}, {})
    devices = Push(tmp_path / "push.json", post=lambda *a: 201)
    app = dashboard.build_app(printer, {}, auth, dashboard.History(printer), journal=journal, work=tmp_path,
                              library=lib, push=devices, tools=tools, secure_url="https://printer.example.ts.net:8443")
    with TestClient(app) as client:
        yield client, printer, calls, lib, devices, tmp_path


def sign_in(client):
    assert client.post("/api/login", json={"pin": PIN}, headers=H).status_code == 200


GUARDED = ["/api/settings", "/api/spools", "/api/maintenance", "/api/queue", "/api/speed", "/api/fan",
           "/api/preheat", "/api/cooldown", "/api/models/fetch", "/api/slice", "/api/send", "/api/push",
           "/api/models/upload?name=a.stl"]


def test_every_change_needs_sign_in_and_the_header(setup):
    client, printer, calls, *_ = setup
    for path in GUARDED:
        assert client.post(path, headers=H, json={}).status_code == 401, path
    sign_in(client)
    for path in GUARDED:
        assert client.post(path, json={}).status_code == 400, path
    assert calls == [] and printer.lines == [] and printer.speeds == []


def test_status_explains_alerts_and_shows_the_fan(setup):
    client, printer, *_ = setup
    printer.state.update(cooling_fan_speed="15", hms=[{"attr": 0x03000100, "code": 0x00010001}])
    s = client.get("/api/status").json()["status"]
    assert s["fan_percent"] == 100 and s["alerts_info"][0]["url"].endswith("0300_0100_0001_0001")


def test_controls(setup):
    client, printer, *_ = setup
    sign_in(client)
    assert client.post("/api/speed", headers=H, json={"speed": "ludicrous"}).json()["message"] == "Speed set to ludicrous."
    assert client.post("/api/fan", headers=H, json={"percent": 100}).status_code == 200
    r = client.post("/api/preheat", headers=H, json={"material": "PLA"})          # the fake is printing
    assert r.status_code == 502 and "idle" in r.json()["error"]
    assert printer.speeds == [4] and printer.lines == ["M106 P1 S255"]


def test_library_round_trip(setup):
    client, *_ = setup
    sign_in(client)
    assert client.post("/api/spools", headers=H, json={"action": "add", "material": "PETG", "total_g": 1000}).status_code == 200
    assert client.post("/api/settings", headers=H, json={"cost_per_kg": 22}).status_code == 200
    view = client.get("/api/library").json()
    assert view["spools"][0]["loaded"] and view["settings"]["cost_per_kg"] == 22 and view["tasks"]
    task = view["tasks"][0]["id"]
    assert client.post("/api/maintenance", headers=H, json={"action": "done", "id": task}).status_code == 200
    r = client.post("/api/spools", headers=H, json={"action": "add", "total_g": "x"})
    assert r.status_code == 502 and "number" in r.json()["error"]


def test_upload_is_named_safely_and_capped(setup, monkeypatch):
    client, printer, calls, lib, devices, tmp = setup
    sign_in(client)
    r = client.post("/api/models/upload?name=../../evil.stl", headers=H, content=b"solid x")
    assert r.status_code == 200 and (tmp / "models" / "evil.stl").read_bytes() == b"solid x"
    assert client.post("/api/models/upload?name=x.exe", headers=H, content=b"x").status_code == 400
    assert client.post("/api/models/upload?name=e.stl", headers=H, content=b"").status_code == 400
    import printer_control.models as models
    monkeypatch.setattr(models, "MAX_BYTES", 10)
    r = client.post("/api/models/upload?name=big.stl", headers=H, content=b"x" * 11)
    assert r.status_code == 400 and not (tmp / "models" / "big.stl").exists()
    assert not list((tmp / "models").glob(".*part"))


def test_new_job_flow(setup):
    client, printer, calls, lib, *_ = setup
    sign_in(client)
    assert client.get("/api/models").json()["profiles"]["filaments"] == ["Generic PETG"]
    r = client.post("/api/models/fetch", headers=H, json={"url": "https://x/bad.stl"})
    assert r.status_code == 502 and "not a file" in r.json()["error"]
    lib.spool({"action": "add", "total_g": 1000, "remaining_g": 5})
    r = client.post("/api/slice", headers=H, json={"model": "part.stl", "filament": "Generic PETG", "evil": 1})
    body = r.json()
    assert r.status_code == 200 and body["grams"] == 12.5 and "5 g" in body["spool_warning"]
    assert calls[-1] == ("slice", {"model": "part.stl", "filament": "Generic PETG"})
    info = client.get("/api/sliced", params={"name": "part.gcode.3mf"}).json()
    assert info["grams"] == 12.5 and info["seconds"] == 600
    assert client.get("/api/sliced/thumb", params={"name": "part.gcode.3mf"}).content == b"\x89PNG s"
    assert client.get("/api/sliced/toolpath", params={"name": "part.gcode.3mf"}).status_code == 200
    assert client.get("/api/sliced", params={"name": "../library.json"}).status_code == 404
    assert client.post("/api/send", headers=H, json={"sliced_file": "part.gcode.3mf"}).json()["ok"]


def test_push_subscribe_and_service_worker(setup):
    client, printer, calls, lib, devices, _ = setup
    assert client.get("/api/push/key").json() == {"key": devices.public,
                                                  "secure_url": "https://printer.example.ts.net:8443"}
    sw = client.get("/sw.js")
    assert sw.status_code == 200 and "showNotification" in sw.text and sw.headers["service-worker-allowed"] == "/"
    sign_in(client)
    _, sub = browser()
    assert client.post("/api/push", headers=H, json={"subscription": sub, "kinds": ["done"]}).status_code == 200
    assert client.get("/api/push/state", params={"endpoint": sub["endpoint"]}).json() == {"subscribed": True, "kinds": ["done"]}
    assert client.post("/api/push", headers=H, json={"action": "test", "subscription": sub}).json()["message"] == "Test sent."
    r = client.post("/api/push", headers=H, json={"subscription": {"endpoint": "http://x"}})
    assert r.status_code == 400
    client.post("/api/push", headers=H, json={"action": "off", "subscription": sub})
    assert devices.subs == []


def test_job_routes(setup):
    client, *_ = setup
    assert client.get("/api/jobs/nope").status_code == 404
    assert client.get("/api/jobs/nope/timelapse.mp4").status_code == 404


def test_lock_now_signs_this_browser_out(setup):
    client, *_ = setup
    sign_in(client)
    assert client.get("/api/status").json()["auth"]["signed_in"]
    assert client.post("/api/logout").status_code == 400
    assert client.post("/api/logout", headers=H).status_code == 200
    assert not client.get("/api/status").json()["auth"]["signed_in"]


def test_the_owner_marks_a_watcher_look_right_or_wrong(tmp_path):
    from printer_control.verdicts import VerdictDB
    from printer_control.watcher import Verdict
    printer = Printer()
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    journal = Journal(tmp_path / "journal", lambda: {}, {})
    db = VerdictDB(tmp_path / "verdicts")
    look_id = db.record(time=1000, trigger="scheduled", frames={"webcam": b"jpeg"}, status={"file": "x"},
                        detector_score=None, verdict=Verdict("failed", 0.9, "Spaghetti."))
    journal.record_look({"webcam": b"jpeg"}, look_id=look_id, at=1000)
    app = dashboard.build_app(printer, {}, auth, dashboard.History(printer), journal=journal, verdicts=db)
    with TestClient(app) as client:
        [look] = client.get("/api/looks").json()
        assert look["id"] == look_id and look["label"] is None
        url = f"/api/looks/{look_id}/label"
        assert client.post(url, headers=H, json={"label": "wrong"}).status_code == 401
        sign_in(client)
        assert client.post(url, headers=H, json={"label": "wrong", "note": "a brim"}).json()["ok"]
        assert client.get("/api/looks").json()[0]["label"] == "wrong" and db.get(look_id)["note"] == "a brim"
        assert client.post(url, headers=H, json={"label": "maybe"}).status_code == 400
        assert client.post(f"/api/looks/{look_id + 5}/label", headers=H, json={"label": "right"}).status_code == 404
        assert client.post(url, headers=H, json={"label": None}).json()["ok"]
        assert db.get(look_id)["label"] is None


def test_the_owner_can_delete_a_timelapse(tmp_path):
    printer = Printer()
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    journal = Journal(tmp_path / "journal", lambda: {}, {})
    gone = []
    journal.delete_timelapse = lambda job_id: gone.append(job_id) or job_id == "123"
    app = dashboard.build_app(printer, {}, auth, dashboard.History(printer), journal=journal)
    with TestClient(app) as client:
        assert client.post("/api/jobs/123/timelapse/delete", headers=H).status_code == 401
        sign_in(client)
        assert client.post("/api/jobs/123/timelapse/delete", headers=H).json()["ok"]
        assert client.post("/api/jobs/999/timelapse/delete", headers=H).status_code == 404
    assert gone == ["123", "999"]


def test_the_owner_can_delete_and_rename_printer_files_from_the_dashboard(tmp_path):
    from tests.test_controls_push import CardPrinter
    printer = CardPrinter(files=("a.3mf", "b.3mf"))
    printer.download_calls = []
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    listed = []
    app = dashboard.build_app(printer, {}, auth, dashboard.History(printer),
                              list_files=lambda: listed.append(1) or [{"name": f} for f in printer.files])
    with TestClient(app) as client:
        assert client.post("/api/files/delete", headers=H, json={"name": "a.3mf"}).status_code == 401
        sign_in(client)
        assert client.get("/api/files").json()[0]["name"] == "a.3mf"
        assert client.post("/api/files/delete", headers=H, json={"name": "a.3mf"}).json()["ok"]
        assert printer.deleted == ["a.3mf"]
        assert client.post("/api/files/rename", headers=H, json={"name": "b.3mf", "new": "c.3mf"}).json()["ok"]
        assert printer.renamed == [("b.3mf", "c.3mf")]
        assert client.post("/api/files/delete", headers=H, json={"name": "../x"}).status_code == 400
        assert client.post("/api/files/delete", headers=H, json={}).status_code == 400


def test_deleting_or_renaming_a_file_makes_the_server_forget_its_own_copy_of_that_name(tmp_path):
    from tests.test_controls_push import CardPrinter
    printer = CardPrinter(files=("a.gcode.3mf", "b.gcode.3mf"))
    forgotten = []
    def send_to_printer(name): ...
    send_to_printer.forget_sent = lambda *names: forgotten.extend(names)
    (tmp_path / "sliced").mkdir()
    (tmp_path / "sliced" / "a.gcode.3mf").write_bytes(b"local a")
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    downloads = []
    def download(remote, local):
        downloads.append(remote)
        local.write_bytes(b"not a 3mf")
    app = dashboard.build_app(printer, {}, auth, dashboard.History(printer), work=tmp_path, download=download,
                              list_files=lambda: [{"name": f} for f in printer.files],
                              tools={"send_to_printer": send_to_printer})
    with TestClient(app) as client:
        sign_in(client)
        assert client.post("/api/files/rename", headers=H, json={"name": "b.gcode.3mf", "new": "c.gcode.3mf"}).json()["ok"]
        assert forgotten == ["b.gcode.3mf", "c.gcode.3mf"]
        assert client.post("/api/files/delete", headers=H, json={"name": "a.gcode.3mf"}).json()["ok"]
        assert forgotten[-1] == "a.gcode.3mf"
        # the local sliced copy is no longer trusted as that name's picture: it is fetched from the card
        client.get("/api/files/thumb", params={"name": "a.gcode.3mf"})
        assert downloads == ["a.gcode.3mf"]


def test_health_is_open_to_look_at_and_says_what_is_wrong():
    from tests.test_controls_push import CardPrinter
    printer = CardPrinter()
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    snap = {"level": "bad", "summary": "The watcher has stopped checking.", "printer": {"ok": True},
            "cameras": {}, "watcher": {"ok": False}}
    app = dashboard.build_app(printer, {}, auth, dashboard.History(printer),
                              health=type("H", (), {"snapshot": lambda self: snap})())
    with TestClient(app) as client:
        assert client.get("/api/health").json()["summary"] == "The watcher has stopped checking."
    plain = dashboard.build_app(printer, {}, auth, dashboard.History(printer))
    with TestClient(plain) as client:
        assert client.get("/api/health").json() == {"level": "ok", "summary": "", "missing": True}


def test_the_scorecard_is_its_own_endpoint_and_open_to_look_at(tmp_path):
    from printer_control.verdicts import VerdictDB
    from tests.test_controls_push import CardPrinter
    printer = CardPrinter()
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    app = dashboard.build_app(printer, {}, auth, dashboard.History(printer), verdicts=VerdictDB(tmp_path / "v"))
    with TestClient(app) as client:
        sc = client.get("/api/scorecard").json()
        assert sc["looks"] == 0 and sc["accuracy"] is None
    plain = dashboard.build_app(printer, {}, auth, dashboard.History(printer))
    with TestClient(plain) as client:
        assert client.get("/api/scorecard").json() == {"missing": True}


def backup_app(tmp_path, state="FINISH", restarts=None):
    from tests.test_controls_push import CardPrinter
    printer = CardPrinter(state)
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    work = tmp_path / "data"
    (work / "journal").mkdir(parents=True)
    (work / "library.json").write_text('{"settings": {"currency": "$"}, "spools": [], "tasks": []}')
    app = dashboard.build_app(printer, {}, auth, dashboard.History(printer), work=work,
                              restart=lambda: (restarts if restarts is not None else []).append(1))
    return app, work


def test_a_backup_can_be_downloaded_only_when_signed_in(tmp_path):
    import io
    import zipfile
    app, work = backup_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/backup").status_code == 401
        sign_in(client)
        r = client.get("/api/backup")
        assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
        assert "printwarden-backup" in r.headers["content-disposition"]
        assert "library.json" in zipfile.ZipFile(io.BytesIO(r.content)).namelist()
        assert client.get("/api/backup?pictures=1").status_code == 200


def test_a_restore_needs_sign_in_and_an_idle_printer_and_restarts_the_service(tmp_path):
    import io
    import zipfile
    restarts = []
    app, work = backup_app(tmp_path, restarts=restarts)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        put(z, "manifest.json", '{"app": "printwarden", "format": 1, "includes_pictures": false}')
        put(z, "library.json", '{"settings": {"currency": "EUR"}, "spools": [], "tasks": []}')
    with TestClient(app) as client:
        assert client.post("/api/restore", headers=H, content=buf.getvalue()).status_code == 401
        sign_in(client)
        assert client.post("/api/restore", headers=H, content=b"nonsense").status_code == 400
        assert restarts == []
        ok = client.post("/api/restore", headers=H, content=buf.getvalue())
        assert ok.status_code == 200 and ok.json()["ok"] and restarts == [1]
        assert '"EUR"' in (work / "library.json").read_text()
    busy, _ = backup_app(tmp_path / "busy", state="RUNNING", restarts=restarts)
    with TestClient(busy) as client:
        sign_in(client)
        r = client.post("/api/restore", headers=H, content=buf.getvalue())
        assert r.status_code == 409 and "print" in r.json()["error"].lower() and restarts == [1]


def test_check_now_is_a_guarded_request_to_the_watcher(tmp_path):
    from tests.test_controls_push import CardPrinter
    printer = CardPrinter("RUNNING")
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    asked = []
    watch = type("W", (), {"events": [], "status": lambda self: {}, "enabled": True,
                           "request_look": lambda self: asked.append(1) or bool(len(asked) == 1)})()
    app = dashboard.build_app(printer, {}, auth, dashboard.History(printer), watch=watch)
    with TestClient(app) as client:
        assert client.post("/api/watcher/check", headers=H).status_code == 401
        sign_in(client)
        assert "look" in client.post("/api/watcher/check", headers=H).json()["message"].lower()
        refused = client.post("/api/watcher/check", headers=H)
        assert refused.status_code == 409 and "nothing" in refused.json()["error"].lower()


def test_a_print_that_starts_while_the_backup_is_uploaded_stops_the_restore(tmp_path):
    import io
    import zipfile
    from tests.test_controls_push import CardPrinter
    calls = []

    class Printer(CardPrinter):
        def snapshot_state(self, max_age=30):
            calls.append(1)
            self.state["gcode_state"] = "FINISH" if len(calls) == 1 else "RUNNING"    # a print begins meanwhile
            return dict(self.state)
    printer = Printer("FINISH")
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    work = tmp_path / "data"
    (work / "journal").mkdir(parents=True)
    (work / "library.json").write_text('{"settings": {"currency": "$"}, "spools": [], "tasks": []}')
    restarts = []
    app = dashboard.build_app(printer, {}, auth, dashboard.History(printer), work=work, restart=lambda: restarts.append(1))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        put(z, "manifest.json", '{"app": "printwarden", "format": 1, "includes_pictures": false}')
        put(z, "library.json", '{"settings": {"currency": "EUR"}, "spools": [], "tasks": []}')
    with TestClient(app) as client:
        sign_in(client)
        r = client.post("/api/restore", headers=H, content=buf.getvalue())
    assert r.status_code == 409 and restarts == []
    assert '"$"' in (work / "library.json").read_text()
    assert not list(work.glob(".restore-*"))
