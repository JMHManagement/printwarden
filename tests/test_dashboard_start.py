"""The dashboard's file list, thumbnails, history and start-print routes."""
import io
import zipfile

import pytest
from starlette.testclient import TestClient

from printer_control import dashboard
from printer_control.bambu import PrinterError
from printer_control.journal import Journal
from printer_control.remote import hash_password
from tests.test_dashboard import FakePrinter, H, PIN
from ziputil import put

JPEG = b"\xff\xd8jpeg\xff\xd9"


class Feed:
    def frame(self, *args): return JPEG
    def peek(self): return JPEG, 1


def three_mf(png=b"\x89PNG plate"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        put(z, "Metadata/plate_1.png", png)
    return buf.getvalue()


@pytest.fixture
def setup(tmp_path):
    printer = FakePrinter()
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    calls = {"start": [], "download": [], "list": 0}
    files = [{"name": "hook.gcode.3mf", "can_start": True}, {"name": "old.gcode", "can_start": False}]
    result = {"start": "Started hook.gcode.3mf.", "list": None}

    def list_files():
        calls["list"] += 1
        return result["list"] or files

    def start_print(name, bed_is_clear, **options):
        calls["start"].append((name, bed_is_clear))
        calls.setdefault("options", []).append(options)
        return result["start"]

    def download(remote, local):
        calls["download"].append(remote)
        local.write_bytes(three_mf())

    journal = Journal(tmp_path / "journal", lambda: {}, {"webcam": Feed()})
    watch = type("W", (), {"events": [], "status": lambda self: {}})()
    app = dashboard.build_app(printer, {"printer": Feed(), "webcam": Feed()}, auth, dashboard.History(printer),
                              watch=watch, journal=journal, list_files=list_files, start_print=start_print,
                              download=download, work=tmp_path)
    with TestClient(app) as client:
        yield client, calls, result, journal, tmp_path, watch


def sign_in(client):
    assert client.post("/api/login", json={"pin": PIN}, headers=H).status_code == 200


def check(client):
    r = client.post("/api/bed-check", headers=H)
    assert r.status_code == 200
    return r.json()


def test_file_list_is_open_and_cached(setup):
    client, calls, *_ = setup
    assert client.get("/api/files").json()[0] == {"name": "hook.gcode.3mf", "can_start": True}
    client.get("/api/files")
    assert calls["list"] == 1


def test_file_list_failure_is_reported(setup):
    client, calls, result, *_ = setup
    result["list"] = "Failed: File transfer to the printer failed: timeout."
    r = client.get("/api/files")
    assert r.status_code == 502 and "timeout" in r.json()["error"]


def test_thumbnail_downloaded_once_then_cached(setup):
    client, calls, *_ = setup
    for _ in range(2):
        r = client.get("/api/files/thumb", params={"name": "hook.gcode.3mf"})
        assert r.status_code == 200 and r.content == b"\x89PNG plate"
    assert calls["download"] == ["hook.gcode.3mf"]


def test_thumbnail_prefers_the_servers_own_sliced_copy(setup):
    client, calls, result, journal, tmp, _ = setup
    (tmp / "sliced").mkdir()
    (tmp / "sliced" / "hook.gcode.3mf").write_bytes(three_mf(b"\x89PNG local"))
    assert client.get("/api/files/thumb", params={"name": "hook.gcode.3mf"}).content == b"\x89PNG local"
    assert calls["download"] == []


def test_thumbnail_only_for_files_the_card_lists(setup):
    client, calls, *_ = setup
    for name in ("../config.toml", "/etc/passwd", "cache/x.3mf", ""):
        assert client.get("/api/files/thumb", params={"name": name}).status_code == 404
    assert calls["download"] == []


def test_start_needs_sign_in_and_the_header(setup):
    client, calls, *_ = setup
    assert client.post("/api/bed-check", headers=H).status_code == 401
    assert client.post("/api/start", headers=H, json={"filename": "hook.gcode.3mf"}).status_code == 401
    sign_in(client)
    assert client.post("/api/start", json={"filename": "hook.gcode.3mf"}).status_code == 400
    assert calls["start"] == []


def test_start_needs_a_fresh_bed_photo_and_the_confirmation(setup):
    client, calls, *_ = setup
    sign_in(client)
    seen = check(client)
    assert {p["camera"] for p in seen["photos"]} == {"printer", "webcam"}
    assert all(client.get("/journal/" + p["file"]).content == JPEG for p in seen["photos"])
    assert client.post("/api/start", headers=H, json={"filename": "hook.gcode.3mf", "token": seen["token"]}
                       ).status_code == 400                          # not confirmed
    assert client.post("/api/start", headers=H, json={"filename": "hook.gcode.3mf", "token": "made-up",
                                                      "bed_is_clear": True}).status_code == 409
    assert calls["start"] == []


def test_start_runs_the_tools_checks_once_per_photo(setup):
    client, calls, *_ = setup
    sign_in(client)
    token = check(client)["token"]
    body = {"filename": "hook.gcode.3mf", "token": token, "bed_is_clear": True}
    r = client.post("/api/start", headers=H, json=body)
    assert r.status_code == 200 and r.json()["message"].startswith("Started")
    assert calls["start"] == [("hook.gcode.3mf", True)]
    assert client.post("/api/start", headers=H, json=body).status_code == 409    # token used up
    assert len(calls["start"]) == 1


def test_old_bed_photo_is_refused(setup, monkeypatch):
    client, calls, *_ = setup
    sign_in(client)
    token = check(client)["token"]
    real = dashboard.time.time
    monkeypatch.setattr(dashboard.time, "time", lambda: real() + dashboard.BED_CHECK_SECONDS + 1)
    r = client.post("/api/start", headers=H, json={"filename": "hook.gcode.3mf", "token": token, "bed_is_clear": True})
    assert r.status_code == 409 and "too old" in r.json()["error"]
    assert calls["start"] == []


def test_refusal_from_the_checks_reaches_the_page(setup):
    client, calls, result, *_ = setup
    result["start"] = "Not started. The file was sliced for PLA but the spool is PETG."
    sign_in(client)
    r = client.post("/api/start", headers=H, json={"filename": "hook.gcode.3mf", "token": check(client)["token"],
                                                   "bed_is_clear": True})
    assert r.status_code == 422 and "spool is PETG" in r.json()["error"]


def test_confirmed_photo_is_kept_with_the_started_job(setup):
    client, calls, result, journal, *_ = setup
    sign_in(client)
    seen = check(client)
    client.post("/api/start", headers=H, json={"filename": "hook.gcode.3mf", "token": seen["token"], "bed_is_clear": True})
    webcam = next(p["file"] for p in seen["photos"] if p["camera"] == "webcam")
    assert journal._pending_bed[0] == webcam


def test_history_and_looks(setup):
    client, calls, result, journal, tmp, watch = setup
    journal.record_look({"webcam": JPEG})
    watch.events.append({"time": journal.looks[0]["time"], "kind": "ok", "text": "fine"})
    looks = client.get("/api/looks").json()
    assert looks[0]["verdict"] == "ok" and client.get("/journal/" + looks[0]["photos"][0]["file"]).content == JPEG
    assert client.get("/api/history").json() == {"jobs": [], "current": None}
    assert client.get("/journal/..%2Fjournal.json").status_code == 404


def test_without_a_journal_the_routes_answer_empty(tmp_path):
    printer = FakePrinter()
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    app = dashboard.build_app(printer, {}, auth, dashboard.History(printer))
    with TestClient(app) as client:
        assert client.get("/api/history").json() == {"jobs": [], "current": None}
        assert client.get("/api/looks").json() == []
        assert client.get("/api/files").status_code == 404
        assert client.get("/journal/x.jpg").status_code == 404


@pytest.fixture
def camera_setup(setup, tmp_path):
    """The same app with a camera bed check whose answer the test chooses."""
    client, calls, result, journal, _tmp, watch = setup
    answer = {"v": None, "raise": False, "seen": []}

    def bed_judge(frames):
        import time as _time
        _time.sleep(answer.get("sleep", 0))
        answer["seen"].append(sorted(frames))
        if answer["raise"]:
            raise RuntimeError("API down")
        return answer["v"]
    printer = FakePrinter()
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    files = [{"name": "hook.gcode.3mf", "can_start": True}]
    app = dashboard.build_app(printer, {"printer": Feed(), "webcam": Feed()}, auth, dashboard.History(printer),
                              watch=watch, journal=journal, list_files=lambda: files,
                              start_print=lambda n, c, **o: calls["start"].append((n, c)) or "Started.",
                              download=lambda r, l: l.write_bytes(three_mf()), work=tmp_path / "cam", bed_judge=bed_judge)
    with TestClient(app) as c2:
        sign_in(c2)
        yield c2, calls, answer


def verdict(empty, conf, what=""):
    from printer_control.watcher import BedVerdict
    return BedVerdict(empty, conf, what)


def test_the_bed_photo_comes_with_what_the_camera_thinks(camera_setup):
    client, calls, answer = camera_setup
    answer["v"] = verdict(False, 0.9, "a part at the front left")
    got = check(client)
    assert got["camera_check"] == {"empty": False, "confidence": 0.9, "what": "a part at the front left"}
    assert answer["seen"] == [["printer", "webcam"]]
    answer["v"] = None
    assert check(client)["camera_check"] is None
    answer["raise"] = True
    assert check(client)["camera_check"] is None                       # a broken check never blocks the sheet


def test_a_bed_the_camera_is_sure_is_occupied_needs_an_explicit_override_to_start(camera_setup):
    client, calls, answer = camera_setup
    answer["v"] = verdict(False, 0.9, "a printed part, centre")
    token = check(client)["token"]
    refused = client.post("/api/start", headers=H, json={"filename": "hook.gcode.3mf", "token": token, "bed_is_clear": True})
    assert refused.status_code == 409 and "printed part, centre" in refused.json()["error"] and calls["start"] == []
    token = check(client)["token"]
    ok = client.post("/api/start", headers=H, json={"filename": "hook.gcode.3mf", "token": token, "bed_is_clear": True,
                                                    "bed_override": True})
    assert ok.status_code == 200 and calls["start"] == [("hook.gcode.3mf", True)]


@pytest.mark.parametrize("v", [None, verdict(True, 0.9), verdict(False, 0.5, "maybe something"), verdict(True, 0.2)])
def test_an_empty_unsure_or_unavailable_camera_answer_never_stands_in_the_way(camera_setup, v):
    client, calls, answer = camera_setup
    answer["v"] = v
    token = check(client)["token"]
    ok = client.post("/api/start", headers=H, json={"filename": "hook.gcode.3mf", "token": token, "bed_is_clear": True})
    assert ok.status_code == 200 and calls["start"] == [("hook.gcode.3mf", True)]


def test_a_slow_camera_judge_does_not_hold_up_the_sheet_and_the_token_is_fresh(camera_setup, monkeypatch):
    import time as _t
    from printer_control import watcher
    client, calls, answer = camera_setup
    monkeypatch.setattr(watcher, "BED_JUDGE_SECONDS", 0.3)
    answer["v"], answer["sleep"] = verdict(False, 0.9, "never seen"), 2
    start = _t.time()
    got = check(client)
    assert _t.time() - start < 1.5 and got["camera_check"] is None
    ok = client.post("/api/start", headers=H, json={"filename": "hook.gcode.3mf", "token": got["token"], "bed_is_clear": True})
    assert ok.status_code == 200



def test_the_start_sheets_switches_reach_the_start_leveling_on_and_the_rest_off_unless_chosen(setup):
    client, calls, result, journal, tmp, watch = setup
    sign_in(client)
    for body, expected in (({}, {"bed_leveling": True, "flow_calibration": False, "timelapse": False}),
                           ({"bed_leveling": False, "timelapse": True},
                            {"bed_leveling": False, "flow_calibration": False, "timelapse": True}),
                           ({"bed_leveling": "false", "flow_calibration": 1, "timelapse": "yes"},
                            {"bed_leveling": True, "flow_calibration": False, "timelapse": False})):
        token = check(client)["token"]
        r = client.post("/api/start", headers=H, json={"filename": "hook.gcode.3mf", "token": token,
                                                       "bed_is_clear": True, **body})
        assert r.status_code == 200
        assert calls["options"][-1] == expected
