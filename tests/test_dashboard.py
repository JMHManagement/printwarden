"""The dashboard and the shared camera feed, with a fake printer."""
import contextlib
import threading
import time

import pytest
from starlette.testclient import TestClient

from printer_control import camera, dashboard
from printer_control.bambu import PrinterError
from printer_control.remote import hash_password

PIN = "493817"
LONG = "correct horse battery"
H = {"x-requested-with": "dashboard"}
FULL = {"gcode_state": "RUNNING", "nozzle_temper": 220.0, "nozzle_target_temper": 220,
        "bed_temper": 60.0, "bed_target_temper": 60, "mc_percent": 40, "wifi_signal": "-50dBm"}


class FakePrinter:
    def __init__(self):
        self.state, self.calls, self.offline = dict(FULL), [], False
        self.layer_seconds = None

    def seconds_into_layer(self):
        return self.layer_seconds

    def snapshot_state(self):
        if self.offline:
            raise PrinterError("No status from the printer. Is it on and on Wi-Fi?")
        return dict(self.state)

    def pause(self): self.calls.append("pause")
    def resume(self): self.calls.append("resume")
    def set_light(self, on): self.calls.append(("light", on))

    def stop(self):
        raise PrinterError("The printer didn't answer 'stop'.")


class FakeFeed:
    def frame(self): return b"\xff\xd8jpeg\xff\xd9"
    def peek(self): return b"\xff\xd8jpeg\xff\xd9", 1


@pytest.fixture
def setup():
    stored = {"hash": hash_password(PIN), "connector": ""}
    clock = {"now": 1_000_000.0}
    printer = FakePrinter()
    auth = dashboard.Auth(lambda: stored["hash"], lambda h: stored.update(hash=h), b"k" * 32,
                          now=lambda: clock["now"])
    restarted = []
    app = dashboard.build_app(printer, {"printer": FakeFeed()}, auth, dashboard.History(printer),
                              connector_ready=lambda: bool(stored["connector"]),
                              set_connector_hash=lambda h: (stored.update(connector=h), restarted.append(1)),
                              public_url=lambda: stored.get("url", ""),
                              set_public_url=lambda u: (stored.update(url=u), restarted.append("url")))
    with TestClient(app) as client:
        yield client, printer, stored, clock, restarted


def sign_in(client, pin=PIN):
    return client.post("/api/login", json={"pin": pin}, headers=H)


# ---------- looking is open ----------

def test_status_and_camera_need_no_sign_in(setup):
    client, *_ = setup
    body = client.get("/api/status").json()
    assert body["online"] and body["status"]["state"] == "RUNNING" and body["status"]["progress_percent"] == 40
    assert body["auth"] == {"pin_set": True, "signed_in": False, "connector_ready": False}
    assert body["cameras"] == ["printer"]
    assert client.get("/camera/printer.jpg").content.startswith(b"\xff\xd8")
    assert client.get("/camera/garage.jpg").status_code == 404
    assert "<html" in client.get("/").text.lower()


def test_status_says_how_long_the_current_layer_has_run(setup):
    client, printer, *_ = setup
    assert client.get("/api/status").json()["status"]["seconds_into_layer"] is None
    printer.layer_seconds = 12.5
    assert client.get("/api/status").json()["status"]["seconds_into_layer"] == 12.5


def test_offline_printer_is_reported_not_faked(setup):
    client, printer, *_ = setup
    printer.offline = True
    body = client.get("/api/status").json()
    assert body["online"] is False and "No status" in body["error"] and "status" not in body


# ---------- changing things needs the password ----------

def test_buttons_refuse_without_sign_in(setup):
    client, printer, *_ = setup
    for path in ("/api/pause", "/api/resume", "/api/stop", "/api/light"):
        assert client.post(path, headers=H, json={}).status_code == 401
    assert printer.calls == []


def test_sign_in_then_buttons_work(setup):
    client, printer, *_ = setup
    assert sign_in(client).status_code == 200
    assert client.get("/api/status").json()["auth"]["signed_in"] is True
    assert client.post("/api/pause", headers=H).json()["message"] == "Paused."
    assert client.post("/api/light", headers=H, json={"on": False}).status_code == 200
    assert printer.calls == ["pause", ("light", False)]


def test_printer_failure_reaches_the_page(setup):
    client, *_ = setup
    sign_in(client)
    r = client.post("/api/stop", headers=H)
    assert r.status_code == 502 and "didn't answer" in r.json()["error"]


def test_cross_site_post_is_refused_even_when_signed_in(setup):
    client, printer, *_ = setup
    sign_in(client)
    assert client.post("/api/pause").status_code == 400  # no custom header: could be a forged form
    assert printer.calls == []


def test_wrong_password_and_lockout(setup):
    client, _, _, clock, _ = setup
    for _ in range(5):
        assert sign_in(client, "000001").status_code == 401
    assert sign_in(client).status_code == 429  # locked, even with the right password
    clock["now"] += dashboard.LOCKOUT_SECONDS + 1
    assert sign_in(client).status_code == 200


def test_forged_and_expired_cookies_are_refused(setup):
    client, printer, _, clock, _ = setup
    client.cookies.set(dashboard.COOKIE, f"{int(clock['now']) + 9999}.{'0' * 64}")
    assert client.post("/api/pause", headers=H).status_code == 401
    client.cookies.clear()
    sign_in(client)
    clock["now"] += dashboard.SESSION_TTL + 1
    assert client.post("/api/pause", headers=H).status_code == 401
    assert printer.calls == []


def test_changing_the_password_signs_everyone_out(setup):
    client, _, stored, *_ = setup
    sign_in(client)
    stored["hash"] = hash_password("271828")
    assert client.post("/api/pause", headers=H).status_code == 401


# ---------- first-run password ----------

def test_first_run_sets_a_pin_once(setup):
    client, _, stored, _, restarted = setup
    stored["hash"] = ""
    assert client.get("/api/status").json()["auth"]["pin_set"] is False
    assert sign_in(client).status_code == 401  # nothing to sign in against yet
    for bad in ("12345", "1234567", "abcdef", "12 456", "111111", "123456", "654321", ""):
        assert client.post("/api/set-pin", json={"pin": bad}, headers=H).status_code == 400, bad
    assert stored["hash"] == ""
    assert client.post("/api/set-pin", json={"pin": PIN}, headers=H).status_code == 200
    assert stored["hash"].startswith("scrypt$") and restarted == []  # no restart needed for the PIN
    assert client.post("/api/pause", headers=H).status_code == 200  # setting it signs you in
    # a second visitor can't replace it
    assert client.post("/api/set-pin", json={"pin": "271828"}, headers=H).status_code == 403


# ---------- the claude.ai connector keeps its own long password ----------

def test_connector_password_needs_sign_in_and_length(setup):
    client, printer, stored, _, restarted = setup
    post = lambda pw: client.post("/api/connector-password", json={"password": pw}, headers=H)
    assert post(LONG).status_code == 401 and stored["connector"] == ""
    sign_in(client)
    assert post("short").status_code == 400
    assert post(PIN).status_code == 400            # the PIN is not good enough for the public side
    assert post("123456789012").status_code == 400  # nor is a longer run of digits
    assert stored["connector"] == "" and restarted == []
    printer.state["gcode_state"] = "RUNNING"
    assert post(LONG).status_code == 409           # a restart would interrupt the watcher: only when idle
    assert stored["connector"] == "" and restarted == []
    printer.state["gcode_state"] = "IDLE"
    assert post(LONG).status_code == 200
    assert stored["connector"].startswith("scrypt$") and restarted == [1]
    assert client.get("/api/status").json()["auth"]["connector_ready"] is True
    assert stored["hash"] != stored["connector"]  # the PIN itself is untouched
    assert sign_in(client).status_code == 200


@pytest.mark.parametrize("url", ["", "http://my-pc.ts.net", "https://my-pc.ts.net/", "https://my-pc.ts.net/mcp",
                                 "my-pc.ts.net", "https://", "https://my pc.ts.net", 'https://my-pc.ts.net"x',
                                 "https://user:pw@my-pc.ts.net", "https://my-pc.ts.net?a=1", "https://my-pc.ts.net:notaport"])
def test_the_connector_address_must_be_a_bare_https_address(setup, url):
    client, printer, stored, _, restarted = setup
    sign_in(client)
    printer.state["gcode_state"] = "IDLE"
    r = client.post("/api/connector-address", json={"public_url": url}, headers=H)
    assert r.status_code == 400 and r.json()["error"]
    assert "url" not in stored and restarted == []


def test_the_connector_address_is_saved_and_restarts_only_when_idle_and_signed_in(setup):
    client, printer, stored, _, restarted = setup
    good = {"public_url": "https://my-pc.tail1234.ts.net"}
    assert client.post("/api/connector-address", json=good, headers=H).status_code == 401
    sign_in(client)
    printer.state["gcode_state"] = "RUNNING"
    assert client.post("/api/connector-address", json=good, headers=H).status_code == 409
    assert "url" not in stored
    printer.state["gcode_state"] = "IDLE"
    r = client.post("/api/connector-address", json=good, headers=H)
    assert r.status_code == 200 and "restarts" in r.json()["message"]
    assert stored["url"] == "https://my-pc.tail1234.ts.net" and restarted == ["url"]
    assert client.get("/api/status").json()["auth"]["public_url"] == "https://my-pc.tail1234.ts.net"


@pytest.mark.parametrize("typed, saved", [
    ("https://My-PC.Tail1234.TS.net", "https://my-pc.tail1234.ts.net"),
    ("HTTPS://my-pc.tail1234.ts.net", "https://my-pc.tail1234.ts.net"),
    ("https://my-pc.tail1234.ts.net:443", "https://my-pc.tail1234.ts.net"),
    ("https://My-PC.ts.net:443", "https://my-pc.ts.net"),
    ("https://my-pc.ts.net:8443", "https://my-pc.ts.net:8443"),
    ("https://[::1]:443", "https://[::1]"),
])
def test_the_connector_address_is_saved_the_way_the_host_check_compares_it(setup, typed, saved):
    """The MCP host check compares the netloc exactly, and browsers send a lowercase host with no default port."""
    client, printer, stored, _, restarted = setup
    sign_in(client)
    printer.state["gcode_state"] = "IDLE"
    assert client.post("/api/connector-address", json={"public_url": typed}, headers=H).status_code == 200
    assert stored["url"] == saved and restarted == ["url"]


def test_the_saved_address_is_only_shown_to_a_signed_in_browser(setup):
    client, _, stored, *_ = setup
    stored["url"] = "https://my-pc.tail1234.ts.net"
    assert "public_url" not in client.get("/api/status").json()["auth"]
    sign_in(client)
    assert client.get("/api/status").json()["auth"]["public_url"] == "https://my-pc.tail1234.ts.net"


def test_the_address_is_written_to_config_toml_as_a_plain_line(tmp_path):
    from printer_control import config
    path = tmp_path / "config.toml"
    path.write_text('printer_ip = "10.0.0.5"' + chr(10), encoding="utf-8")
    config.save_value("public_url", "https://my-pc.tail1234.ts.net", path)
    assert config.load(path).public_url == "https://my-pc.tail1234.ts.net" and config.load(path).printer_ip == "10.0.0.5"


def test_home_screen_app_files_are_served(setup):
    client, *_ = setup
    assert client.get("/manifest.webmanifest").json()["display"] == "standalone"
    assert client.get("/icon-180.png").content.startswith(b"\x89PNG")
    page = client.get("/").text
    assert "apple-touch-icon" in page and "apple-mobile-web-app-capable" in page


def test_page_is_never_cached(setup):
    """A home-screen web app can keep showing a stale copy of the page. (Files under /static/
    keep their week-long cache, so a changed static file needs a new name.)"""
    client, *_ = setup
    assert client.get("/").headers["cache-control"] == "no-store"


# ---------- webcam stream splitting ----------

def chunks(data, size):
    parts = [data[i:i + size] for i in range(0, len(data), size)]
    return lambda n: parts.pop(0) if parts else b""


A, B = b"\xff\xd8aaaa\xff\xd9", b"\xff\xd8bbbbbb\xff\xd9"


@pytest.mark.parametrize("size", [1, 3, 5, 1000])
def test_jpegs_are_cut_out_of_the_stream_whatever_the_chunking(size):
    nxt = camera.JpegSplitter(chunks(b"junk" + A + B + A, size))
    assert [nxt(), nxt(), nxt()] == [A, B, A]


def test_webcam_stream_ending_is_an_error_not_a_half_picture():
    nxt = camera.JpegSplitter(chunks(A + B[:5], 4))
    assert nxt() == A
    with pytest.raises(PrinterError, match="stopped sending"):
        nxt()


# ---------- watcher switch ----------

def test_watcher_status_is_open_but_the_switch_needs_sign_in():
    from printer_control import state as st, watcher
    printer = FakePrinter()
    watch = watcher.Watcher(printer, lambda: {}, st.summarize)
    stored = {"hash": hash_password(PIN)}
    auth = dashboard.Auth(lambda: stored["hash"], lambda h: None, b"k" * 32)
    app = dashboard.build_app(printer, {"printer": FakeFeed()}, auth, dashboard.History(printer), watch=watch)
    with TestClient(app) as client:
        assert client.get("/api/watcher").json()["enabled"] is True
        assert client.post("/api/watcher", json={"enabled": False}, headers=H).status_code == 401
        assert watch.enabled is True
        sign_in(client)
        assert client.post("/api/watcher", json={"enabled": False}, headers=H).status_code == 200
        assert watch.enabled is False and client.get("/api/watcher").json()["enabled"] is False


# ---------- temperature history ----------

def test_history_samples_only_real_readings():
    printer = FakePrinter()
    history = dashboard.History(printer, keep=3)
    printer.state = {}
    history.sample()
    assert list(history.samples) == []
    printer.state = dict(FULL)
    for _ in range(5):
        history.sample()
    assert len(history.samples) == 3 and history.samples[-1][1:] == [220.0, 220, 60.0, 60]


# ---------- shared camera feed ----------

class Stream:
    """A fake camera: each read returns the next numbered frame, or fails when told to."""
    def __init__(self):
        self.opens, self.closes, self.n, self.fail = 0, 0, 0, False

    @contextlib.contextmanager
    def open(self):
        if self.fail:
            raise PrinterError("camera down")
        self.opens += 1
        try:
            yield "recv"
        finally:
            self.closes += 1

    def read(self, recv):
        time.sleep(0.01)
        if self.fail:
            raise PrinterError("camera down")
        self.n += 1
        return f"frame{self.n}".encode()


def make_feed(stream, **kw):
    return camera.CameraFeed(stream.open, read_frame=stream.read, retry_delay=0.02, **kw)


def test_many_viewers_share_one_camera_connection():
    stream = Stream()
    feed = make_feed(stream)
    got = []
    threads = [threading.Thread(target=lambda: got.append(feed.frame())) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(got) == 8 and all(g.startswith(b"frame") for g in got)
    assert stream.opens == 1


def test_feed_closes_when_nobody_is_watching_and_reopens_on_demand():
    stream = Stream()
    feed = make_feed(stream, idle_after=0.1)
    feed.frame()
    time.sleep(0.4)
    assert stream.closes == 1 and feed._thread is None
    first = stream.n
    assert feed.frame(max_age=0.05) != f"frame{first}".encode()  # a new picture, not the old one
    assert stream.opens == 2


def test_dead_camera_raises_instead_of_serving_an_old_frame():
    stream = Stream()
    feed = make_feed(stream)
    feed.frame()
    stream.fail = True
    time.sleep(0.1)
    with pytest.raises(PrinterError, match="camera down"):
        feed.frame(max_age=0.05, timeout=0.3)
    stream.fail = False
    assert feed.frame(max_age=0.5, timeout=2).startswith(b"frame")  # recovers by itself


def test_parallel_pin_guesses_cannot_outrun_the_lockout():
    import threading
    stored = {"hash": hash_password(PIN)}
    auth = dashboard.Auth(lambda: stored["hash"], lambda h: None, b"k" * 32)
    checked, gate = [], threading.Barrier(12)
    orig = dashboard.check_password

    def slow(password, hashed):
        checked.append(password)
        threading.Event().wait(0.05)               # a real scrypt takes time: everyone is "in flight" at once
        return orig(password, hashed)
    dashboard.check_password = slow
    try:
        results = []
        def guess(p):
            gate.wait()
            results.append(auth.login(p))
        threads = [threading.Thread(target=guess, args=(f"00000{i}",)) for i in range(12)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    finally:
        dashboard.check_password = orig
    assert len(checked) <= dashboard.MAX_FAILURES and True not in results   # the rest are refused unchecked


def test_the_settings_page_shows_the_version_and_no_placeholder_is_left(setup):
    from printer_control import __version__
    client, *_ = setup
    page = client.get("/").text
    assert f"PrintWarden {__version__}" in page and "__VERSION__" not in page and "__PRINTER__" not in page
