"""First-run setup: find the printer, test the connection, write config.toml, start the service."""
import ipaddress
import os
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from printer_control import config, discover, setup
from printer_control.bambu import PrinterError

NOTIFY = b"""NOTIFY * HTTP/1.1\r
HOST: 239.255.255.250:1990\r
Server: UPnP/1.0\r
Location: 10.0.0.50\r
NT: urn:bambulab-com:device:3dprinter:1\r
NTS: ssdp:alive\r
USN: 039A00123456789\r
Cache-Control: max-age=1800\r
DevModel.bambu.com: N2S\r
DevName.bambu.com: My A1\r
DevSignal.bambu.com: -32\r
DevConnect.bambu.com: lan\r
DevBind.bambu.com: free\r
DevVersion.bambu.com: 01.04.00.00\r
\r
"""


# ---------- discovery ----------

def test_a_bambu_announcement_gives_the_ip_serial_name_model_and_firmware():
    assert discover.parse_ssdp(NOTIFY) == {"ip": "10.0.0.50", "serial": "039A00123456789", "name": "My A1",
                                           "model": "N2S", "firmware": "01.04.00.00", "found": "announcement"}


@pytest.mark.parametrize("packet", [b"", b"garbage", b"NOTIFY * HTTP/1.1\r\nLocation: 10.0.0.9\r\nNT: urn:other:device\r\n\r\n",
                                    NOTIFY.replace(b"10.0.0.50", b"not-an-ip"), NOTIFY.replace(b"10.0.0.50", b"8.8.8.8"),
                                    b"\xff\xfe\x00"])
def test_other_devices_and_nonsense_are_ignored_and_only_lan_addresses_are_accepted(packet):
    assert discover.parse_ssdp(packet) is None


def test_the_lan_scan_finds_hosts_with_the_printers_mqtt_port_open_and_reads_the_serial_from_its_certificate():
    open_hosts = {"10.0.0.50", "10.0.0.77"}
    asked = []
    found = discover.scan_lan("10.0.0.10", connect=lambda ip, port: asked.append(ip) or (ip in open_hosts and port == 8883),
                              serial_of=lambda ip: "039A00123456789" if ip == "10.0.0.50" else None)
    assert sorted((p["ip"], p["serial"]) for p in found) == [("10.0.0.50", "039A00123456789"), ("10.0.0.77", None)]
    assert "10.0.0.10" not in asked and len(asked) == 253 and all(f["found"] == "scan" for f in found)


def test_a_scan_never_leaves_the_local_network_or_runs_on_a_public_address():
    assert discover.scan_lan("8.8.8.8", connect=lambda *a: True, serial_of=lambda ip: None) == []
    assert discover.scan_lan("not-an-ip", connect=lambda *a: True, serial_of=lambda ip: None) == []


def test_find_merges_announcements_and_the_scan_without_listing_a_printer_twice():
    seen = discover.find(listen=lambda seconds: [discover.parse_ssdp(NOTIFY)], local="10.0.0.10",
                         connect=lambda ip, port: ip in ("10.0.0.50", "10.0.0.60"), serial_of=lambda ip: None)
    assert [(p["ip"], p["name"]) for p in seen] == [("10.0.0.50", "My A1"), ("10.0.0.60", "")]


def test_find_survives_a_listener_that_fails():
    def boom(seconds):
        raise OSError("no multicast here")
    seen = discover.find(listen=boom, local="10.0.0.10", connect=lambda ip, port: ip == "10.0.0.60",
                         serial_of=lambda ip: None)
    assert [p["ip"] for p in seen] == ["10.0.0.60"]


# ---------- the fields ----------

GOOD = {"printer_ip": "10.0.0.50", "printer_serial": "039A00123456789", "access_code": "12345678"}


def test_good_fields_pass_and_are_tidied():
    got = setup.validate({**GOOD, "printer_ip": " 10.0.0.50 ", "access_code": " 12345678 ",
                          "anthropic_api_key": " sk-ant-abc123 ", "webcam_device": "/dev/video0"})
    assert got["printer_ip"] == "10.0.0.50" and got["access_code"] == "12345678"
    assert got["anthropic_api_key"] == "sk-ant-abc123" and got["webcam_device"] == "/dev/video0"
    assert set(setup.validate(GOOD)) == {"printer_ip", "printer_serial", "access_code", "printer_model"}      # optional ones stay out


@pytest.mark.parametrize("bad", [{"printer_ip": ""}, {"printer_ip": "8.8.8.8"}, {"printer_ip": "printer.local"},
                                 {"printer_ip": "10.0.0.50; rm -rf"}, {"printer_serial": "short"},
                                 {"printer_serial": 'ABC"DEF012345678'}, {"access_code": ""}, {"access_code": "12 34"},
                                 {"access_code": 'a"b' * 3}, {"webcam_device": "video0"}, {"webcam_device": "/dev/../etc/passwd"},
                                 {"anthropic_api_key": 'sk"x'}, {"anthropic_api_key": "line\nbreak"}])
def test_bad_fields_are_refused_with_a_reason(bad):
    with pytest.raises(ValueError):
        setup.validate({**GOOD, **bad})


def test_the_config_file_is_written_so_the_service_can_read_it_and_only_the_owner_can(tmp_path):
    path = tmp_path / "config.toml"
    setup.write_config(path, setup.validate({**GOOD, "anthropic_api_key": "sk-ant-abc", "webcam_device": "/dev/video0"}))
    loaded = tomllib.loads(path.read_text(encoding="utf-8"))
    assert loaded["printer_ip"] == "10.0.0.50" and loaded["printer_serial"] == "039A00123456789"
    assert loaded["access_code"] == "12345678" and loaded["anthropic_api_key"] == "sk-ant-abc"
    cfg = config.load(path)
    assert cfg.printer_ip == "10.0.0.50" and cfg.webcam_device == "/dev/video0" and cfg.watch_enabled is True
    if os.name == "posix":
        assert (path.stat().st_mode & 0o777) == 0o600


def test_writing_the_config_keeps_the_other_settings_of_an_existing_one(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('printer_ip = "10.0.0.9"\nwatch_model = "claude-opus-5-5"\nwebhook_url = "https://hook.example/x"\n')
    setup.write_config(path, setup.validate(GOOD))
    loaded = tomllib.loads(path.read_text(encoding="utf-8"))
    assert loaded["printer_ip"] == "10.0.0.50" and loaded["webhook_url"] == "https://hook.example/x"
    assert loaded["watch_model"] == "claude-opus-5-5"


def test_an_old_config_with_retired_alert_settings_still_loads_and_says_so_once(tmp_path, caplog):
    path = tmp_path / "config.toml"
    lines = ['printer_ip = "10.0.0.9"', 'notify_url = "https://x"', 'notify_mention = "1"',
             'hue_bridge_ip = "10.0.0.2"', 'hue_username = "k"', 'alert_room = "Den"', 'alert_color = "#FF0000"']
    path.write_text(chr(10).join(lines) + chr(10))
    config._noted.clear()
    with caplog.at_level("WARNING", logger=config.log.name):
        cfg = config.load(path)
        config.load(path)
    assert cfg.printer_ip == "10.0.0.9"
    assert not any(hasattr(cfg, k) for k in config.RETIRED)
    noted = [r.getMessage() for r in caplog.records]
    assert len(noted) == len(config.RETIRED) and all("retired" in m for m in noted)


# ---------- testing the connection ----------

class FakePrinter:
    outcome = "ok"
    instances = []

    def __init__(self, ip, serial, code, *a):
        self.args = (ip, serial, code)
        self.closed = False
        FakePrinter.instances.append(self)

    def connect(self):
        pass

    def snapshot_state(self, max_age=30, timeout=8):
        if FakePrinter.outcome == "silent":
            raise PrinterError("No status from the printer. Is it on and on Wi-Fi?")
        return {"gcode_state": "IDLE", "nozzle_diameter": "0.4", "nozzle_temper": 22.0, "bed_temper": 23.0,
                "ver": "x"}

    def close(self):
        self.closed = True


def test_a_working_connection_reports_the_state_and_closes_its_own_connection():
    FakePrinter.outcome, FakePrinter.instances = "ok", []
    got = setup.test_connection("10.0.0.50", "039A00123456789", "12345678", printer_class=FakePrinter)
    assert got["ok"] is True and got["state"] == "IDLE" and "connected" in got["message"].lower()
    assert FakePrinter.instances[0].args == ("10.0.0.50", "039A00123456789", "12345678") and FakePrinter.instances[0].closed


def test_a_silent_printer_gets_a_message_that_says_what_to_check_and_never_raises():
    FakePrinter.outcome, FakePrinter.instances = "silent", []
    got = setup.test_connection("10.0.0.50", "039A00123456789", "12345678", printer_class=FakePrinter)
    assert got["ok"] is False and "access code" in got["message"].lower() and "serial" in got["message"].lower()
    assert FakePrinter.instances[0].closed


def test_a_connection_test_with_bad_fields_is_refused_before_connecting():
    FakePrinter.instances = []
    got = setup.test_connection("8.8.8.8", "x", "1", printer_class=FakePrinter)
    assert got["ok"] is False and FakePrinter.instances == []


def test_the_key_test_says_whether_the_key_was_accepted():
    ok = setup.test_key("sk-ant-abc", ask=lambda key: None)
    assert ok["ok"] is True
    def rejected(key):
        raise PermissionError("401")
    bad = setup.test_key("sk-ant-abc", ask=rejected)
    assert bad["ok"] is False and "rejected" in bad["message"].lower()
    assert setup.test_key("", ask=lambda key: None)["ok"] is False


def test_the_environment_check_names_what_is_missing_and_what_it_is_for():
    env = setup.environment(which=lambda n: None if n == "ffmpeg" else "/usr/bin/" + n, studio=Path("/nope"))
    by = {e["name"]: e for e in env}
    assert by["curl"]["ok"] is True and by["ffmpeg"]["ok"] is False and "timelapse" in by["ffmpeg"]["for"].lower()
    assert by["Bambu Studio"]["ok"] is False and "slic" in by["Bambu Studio"]["for"].lower()


# ---------- the setup page's own server ----------

@pytest.fixture
def app(tmp_path):
    state = {"done": 0}
    asked = {"find": 0}

    def find():
        asked["find"] += 1
        return [{"ip": "10.0.0.50", "serial": "039A00123456789", "name": "My A1", "model": "N2S", "firmware": "01.04.00.00",
                 "found": "announcement"}]
    FakePrinter.outcome = "ok"
    application = setup.build_app("sekret", tmp_path / "config.toml", find=find,
                                  tester=lambda ip, s, c: setup.test_connection(ip, s, c, printer_class=FakePrinter),
                                  key_tester=lambda key: {"ok": True, "message": "Key accepted."},
                                  env=lambda: [{"name": "curl", "ok": True, "for": "files"}],
                                  on_done=lambda: state.update(done=state["done"] + 1))
    with TestClient(application) as client:
        yield client, state, asked, tmp_path / "config.toml"


K = {"x-setup-key": "sekret"}


def test_the_page_is_served_and_needs_the_key_from_the_terminal_for_everything_else(app):
    client, state, asked, path = app
    page = client.get("/")
    assert page.status_code == 200 and "Find my printer" in page.text and "Access code" in page.text
    for method, url in (("get", "/api/setup/find"), ("post", "/api/setup/test"), ("post", "/api/setup/save"),
                        ("get", "/api/setup/env"), ("post", "/api/setup/test-key")):
        r = getattr(client, method)(url, json={}) if method == "post" else client.get(url)
        assert r.status_code == 401, url
        r = getattr(client, method)(url, json={}, headers={"x-setup-key": "wrong"}) if method == "post" else client.get(url, headers={"x-setup-key": "wrong"})
        assert r.status_code == 401, url
    assert asked["find"] == 0 and not path.exists() and state["done"] == 0


def test_finding_testing_and_saving_walk_through_to_a_written_config(app):
    client, state, asked, path = app
    found = client.get("/api/setup/find", headers=K).json()
    assert found["printers"][0]["ip"] == "10.0.0.50"
    assert client.get("/api/setup/env", headers=K).json()["tools"][0]["name"] == "curl"
    tested = client.post("/api/setup/test", headers=K, json=GOOD).json()
    assert tested["ok"] is True and tested["state"] == "IDLE"
    assert client.post("/api/setup/test-key", headers=K, json={"anthropic_api_key": "sk-ant-x"}).json()["ok"] is True
    saved = client.post("/api/setup/save", headers=K, json={**GOOD, "anthropic_api_key": "sk-ant-abc"})
    assert saved.status_code == 200 and saved.json()["ok"] is True
    assert config.load(path).access_code == "12345678" and config.load(path).anthropic_api_key == "sk-ant-abc"
    assert state["done"] == 1


def test_saving_bad_fields_is_refused_and_writes_nothing(app):
    client, state, asked, path = app
    r = client.post("/api/setup/save", headers=K, json={**GOOD, "printer_ip": "8.8.8.8"})
    assert r.status_code == 400 and "address" in r.json()["error"].lower()
    assert not path.exists() and state["done"] == 0


def test_setup_can_only_finish_once(app):
    client, state, asked, path = app
    assert client.post("/api/setup/save", headers=K, json=GOOD).status_code == 200
    again = client.post("/api/setup/save", headers=K, json={**GOOD, "access_code": "87654321"})
    assert again.status_code == 409 and config.load(path).access_code == "12345678" and state["done"] == 1


def test_a_failing_search_or_test_answers_with_a_message_not_a_crash(tmp_path):
    def find():
        raise OSError("no network")
    application = setup.build_app("k", tmp_path / "c.toml", find=find, tester=lambda *a: 1 / 0,
                                  key_tester=lambda k: 1 / 0, env=lambda: [], on_done=lambda: None)
    with TestClient(application) as client:
        h = {"x-setup-key": "k"}
        assert client.get("/api/setup/find", headers=h).json() == {"printers": [], "error": "The search failed: no network"}
        assert client.post("/api/setup/test", headers=h, json=GOOD).json()["ok"] is False
        assert client.post("/api/setup/test-key", headers=h, json={"anthropic_api_key": "x"}).json()["ok"] is False


# ---------- when the program starts ----------

@pytest.mark.parametrize("mode,exists,expect", [("", False, True), ("serve", False, True), ("setup", False, True),
                                                ("setup", True, True), ("", True, False), ("serve", True, False),
                                                ("status", False, False), ("snapshot", False, False),
                                                ("set-password", False, False)])
def test_setup_runs_when_there_is_no_config_or_it_is_asked_for_and_never_for_the_small_commands(mode, exists, expect, tmp_path):
    path = tmp_path / "config.toml"
    if exists:
        path.write_text('printer_ip = "10.0.0.50"')
    assert setup.needed(mode, path) is expect


def test_the_url_shown_in_the_terminal_carries_the_key():
    assert setup.url("10.0.0.10", 8080, "abc") == "http://10.0.0.10:8080/?key=abc"


def test_the_home_folder_can_be_pointed_at_a_volume():
    assert config.home({"PRINTWARDEN_HOME": str(Path("/srv/pw"))}) == Path("/srv/pw").resolve()
    assert config.home({}).name == "printer-control" or (config.home({}) / "printer_control").is_dir()


def test_a_real_printer_object_can_be_closed_even_when_it_never_connected():
    from printer_control.bambu import Printer
    Printer("10.0.0.50", "039A00123456789", "12345678").close()           # nothing to stop: no error
    p = Printer("10.0.0.50", "039A00123456789", "12345678")
    calls = []
    p._client = SimpleNamespace(loop_stop=lambda: calls.append("stop"), disconnect=lambda: calls.append("disc"))
    p.close()
    assert calls == ["disc", "stop"] and p._client is None


def test_a_scan_that_finds_nothing_tries_once_more_because_a_sleeping_printer_may_miss_the_first_packet():
    passes = {"n": 0}

    def connect(ip, port):
        if ip == "10.0.0.60":
            return passes["n"] >= 2                # answers only on the second pass over the network
        return False

    def listen(seconds):
        return []
    real = discover.scan_lan

    def counting(local, connect=connect, serial_of=lambda ip: None, workers=64):
        passes["n"] += 1
        return real(local, connect, serial_of, workers)
    old = discover.scan_lan
    discover.scan_lan = counting
    try:
        found = discover.find(listen=listen, local="10.0.0.10", connect=connect, serial_of=lambda ip: None)
    finally:
        discover.scan_lan = old
    assert [p["ip"] for p in found] == ["10.0.0.60"] and passes["n"] == 2


def test_a_scan_that_already_found_something_is_not_repeated():
    passes = {"n": 0}

    def connect(ip, port):
        passes["n"] += 1
        return ip == "10.0.0.60"
    discover.find(listen=lambda s: [], local="10.0.0.10", connect=connect, serial_of=lambda ip: None)
    assert passes["n"] == 253                      # one pass over the /24 only



# ---------- review fixes ----------

def test_one_bad_packet_does_not_throw_away_the_announcements_already_heard(monkeypatch):
    packets = iter([OSError("WSAECONNRESET"), (NOTIFY, ("10.0.0.50", 1990)), OSError("WSAEMSGSIZE"),
                    (NOTIFY.replace(b"10.0.0.50", b"10.0.0.51"), ("10.0.0.51", 1990)), "timeout"])

    class FakeSocket:
        def __init__(self, *a, **k):
            pass

        def setsockopt(self, *a):
            pass

        def bind(self, addr):
            pass

        def sendto(self, *a):
            pass

        def settimeout(self, t):
            pass

        def close(self):
            pass

        def recvfrom(self, n):
            assert n >= 65535
            item = next(packets)
            if item == "timeout":
                raise discover.socket.timeout()
            if isinstance(item, Exception):
                raise item
            return item
    monkeypatch.setattr(discover.socket, "socket", FakeSocket)
    monkeypatch.setattr(discover.socket, "inet_aton", lambda a: b"\x00\x00\x00\x00")
    got = discover.listen_ssdp(5)
    assert sorted(p["ip"] for p in got) == ["10.0.0.50", "10.0.0.51"]


def test_a_config_that_cannot_be_read_or_rewritten_is_never_overwritten_by_setup(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("this is = = not toml\npassword_hash = 'x'")
    with pytest.raises(ValueError, match="can't be read"):
        setup.write_config(path, setup.validate(GOOD))
    assert "password_hash" in path.read_text()
    path.write_text('printer_ip = "10.0.0.9"\n[table]\nx = 1\n')
    with pytest.raises(ValueError, match="by hand"):
        setup.write_config(path, setup.validate(GOOD))
    assert "[table]" in path.read_text()


def test_saving_over_an_unreadable_config_says_why_in_the_page(app):
    client, state, asked, path = app
    path.write_text("not = = toml")
    r = client.post("/api/setup/save", headers=K, json=GOOD)
    assert r.status_code == 409 and "by hand" in r.json()["error"].lower() and state["done"] == 0


def test_a_key_with_odd_characters_is_refused_not_a_server_error(app):
    client, *_ = app
    r = client.get("/api/setup/find", headers={"x-setup-key": b"caf\xe9"})
    assert r.status_code == 401


def test_setup_uses_the_dashboard_port_the_config_already_chose(tmp_path):
    path = tmp_path / "config.toml"
    assert setup.setup_port(path) == 8080
    path.write_text('dashboard_port = 9191\n')
    assert setup.setup_port(path) == 9191
    path.write_text("broken = = =")
    assert setup.setup_port(path) == 8080


def test_the_browser_is_only_opened_where_there_is_a_screen_and_a_terminal():
    assert setup.can_open_browser("win32", {}, True) is True
    assert setup.can_open_browser("darwin", {}, True) is True
    assert setup.can_open_browser("linux", {"DISPLAY": ":0"}, True) is True
    assert setup.can_open_browser("linux", {}, True) is False                  # over SSH, no display
    assert setup.can_open_browser("linux", {"DISPLAY": ":0"}, False) is False   # output redirected: a service
    assert setup.can_open_browser("win32", {}, False) is False


def test_inside_a_container_the_setup_link_also_offers_localhost():
    assert setup.links("172.17.0.2", 8080, "k", in_container=True) == ["http://localhost:8080/?key=k",
                                                                      "http://172.17.0.2:8080/?key=k"]
    assert setup.links("10.0.0.10", 8080, "k", in_container=False) == ["http://10.0.0.10:8080/?key=k"]


# ---------- the printer model ----------

P1S_SERIAL = "01P00A123456789"


def test_the_model_is_written_explicitly_and_defaults_from_the_serial_number():
    assert setup.validate(GOOD)["printer_model"] == "A1"
    assert setup.validate({**GOOD, "printer_serial": P1S_SERIAL})["printer_model"] == "P1S"
    assert setup.validate({**GOOD, "printer_serial": P1S_SERIAL, "printer_model": "p1s"})["printer_model"] == "P1S"
    assert setup.validate({**GOOD, "printer_model": " A1 "})["printer_model"] == "A1"


def test_a_model_that_is_unknown_or_contradicts_the_serial_is_refused():
    with pytest.raises(ValueError, match="X1C"):
        setup.validate({**GOOD, "printer_model": "X1C"})
    with pytest.raises(ValueError, match="looks like a P1S"):
        setup.validate({**GOOD, "printer_serial": P1S_SERIAL, "printer_model": "A1"})


def test_the_search_names_each_found_printers_model_from_its_announcement_or_serial(tmp_path):
    found = [{"ip": "10.0.0.50", "serial": "039A00123456789", "model": "C12", "name": "", "firmware": "", "found": "announcement"},
             {"ip": "10.0.0.51", "serial": P1S_SERIAL, "model": "", "name": "", "firmware": "", "found": "scan"},
             {"ip": "10.0.0.52", "serial": None, "model": "N2S", "name": "", "firmware": "", "found": "announcement"},
             {"ip": "10.0.0.53", "serial": None, "model": "", "name": "", "firmware": "", "found": "scan"}]
    application = setup.build_app("k", tmp_path / "c.toml", find=lambda: found, env=lambda: [])
    with TestClient(application) as client:
        printers = client.get("/api/setup/find", headers={"x-setup-key": "k"}).json()["printers"]
    assert [p["printer_model"] for p in printers] == ["P1S", "P1S", "A1", ""]


def test_the_page_offers_the_model_and_the_save_writes_it(app):
    client, state, asked, path = app
    page = client.get("/").text
    assert 'id="model"' in page and "P1S" in page and "not yet tested" in page
    assert '"01P": "P1S"' in page or '"01P":"P1S"' in page          # the serial prefixes, for choosing it as you type
    assert client.post("/api/setup/save", headers=K, json={**GOOD, "printer_serial": P1S_SERIAL, "printer_model": "P1S"}).status_code == 200
    assert config.load(path).printer_model == "P1S"


def test_the_page_shows_the_version(app):
    from printer_control import __version__
    client, *_ = app
    page = client.get("/").text
    assert f"PrintWarden {__version__}" in page and "__VERSION__" not in page


@pytest.mark.parametrize("serial", ["01S00A123456789", "00M00A123456789", "03000A123456789", "03W00X123456789"])
def test_a_serial_that_is_no_known_model_is_not_silently_taken_for_an_a1(serial):
    """P1P (01S), X1 Carbon (00M), A1 mini (030), X1E (03W): not supported, and the A1's checks must not run on them."""
    with pytest.raises(ValueError, match=r"doesn't support yet \(only A1 and P1S\)"):
        setup.validate({**GOOD, "printer_serial": serial})
    with pytest.raises(ValueError, match="doesn't support yet"):
        setup.validate({**GOOD, "printer_serial": serial, "printer_model": "A1"})     # nor when the A1 is picked by hand


def test_the_connection_test_says_so_before_connecting_to_an_unsupported_printer():
    FakePrinter.instances.clear()
    got = setup.test_connection("10.0.0.50", "01S00A123456789", "12345678", printer_class=FakePrinter)
    assert got["ok"] is False and "doesn't support yet (only A1 and P1S)" in got["message"]
    assert FakePrinter.instances == []


def test_a_missing_serial_still_falls_back_to_the_a1_in_the_model_table():
    from printer_control import printers
    assert printers.unsupported("") is None and printers.unsupported("039A00123456789") is None
    assert printers.choose("", "") is printers.A1


def test_the_webcam_section_says_linux_only_and_is_switched_off_on_windows(tmp_path):
    from starlette.testclient import TestClient
    on = {}
    for platform in ("win32", "linux"):
        application = setup.build_app("k", tmp_path / "c.toml", platform=platform, env=lambda: [])
        with TestClient(application) as client:
            on[platform] = client.get("/").text
    assert "if (true) { const s = $('camsec')" in on["win32"] and "if (false) { const s = $('camsec')" in on["linux"]
    assert "USB webcams aren't supported on Windows yet" in on["win32"]
    assert "Linux only for now" in on["linux"] and "__WINDOWS__" not in on["win32"] + on["linux"]


# ---------- a printer the discovery named ----------

ODD = "99X00A123456789"       # a serial prefix in nobody's table


def test_a_printer_that_announced_n2s_or_c12_is_accepted_whatever_its_serial_prefix():
    a1 = setup.validate({**GOOD, "printer_serial": ODD, "printer_dev_model": "N2S"})
    p1s = setup.validate({**GOOD, "printer_serial": ODD, "printer_dev_model": " c12 "})
    assert (a1["printer_model"], p1s["printer_model"]) == ("A1", "P1S") and "printer_dev_model" not in a1
    assert setup.validate({**GOOD, "printer_serial": "01S00A123456789", "printer_dev_model": "C12"})["printer_model"] == "P1S"
    assert setup.validate({**GOOD, "printer_serial": ODD, "printer_dev_model": "C12", "printer_model": "p1s"})["printer_model"] == "P1S"


def test_an_announced_model_that_the_chosen_model_contradicts_is_refused():
    with pytest.raises(ValueError, match="announced itself as a P1S"):
        setup.validate({**GOOD, "printer_serial": ODD, "printer_dev_model": "C12", "printer_model": "A1"})


def test_an_unknown_announcement_does_not_unlock_an_unknown_serial():
    for dev in ("", "C11", "BOGUS", None):                 # C11 is the P1P
        with pytest.raises(ValueError, match="doesn't support yet"):
            setup.validate({**GOOD, "printer_serial": ODD, "printer_dev_model": dev})


@pytest.mark.parametrize("serial, name", [("03000A123456789", "A1 mini"), ("01S00A123456789", "P1P"), ("00M00A123456789", "X1C"),
                                          ("00W00A123456789", "X1"), ("03W00A123456789", "X1E"), ("09400A123456789", "H2D"),
                                          ("09300A123456789", "H2S"), ("22E00A123456789", "P2S")])
def test_a_refusal_names_the_printer_its_serial_prefix_belongs_to(serial, name):
    with pytest.raises(ValueError) as why:
        setup.validate({**GOOD, "printer_serial": serial})
    assert f"This looks like a Bambu Lab {name}, which PrintWarden doesn't support yet (only A1 and P1S)" in str(why.value)


def test_a_refusal_for_an_unknown_prefix_stays_generic_and_the_table_is_labelled_with_its_source():
    from printer_control import printers
    with pytest.raises(ValueError, match=r"^This looks like a printer PrintWarden doesn't support yet \(only A1 and P1S\)"):
        setup.validate({**GOOD, "printer_serial": ODD})
    assert printers.OTHER_BAMBU_MODELS == {"030": "A1 mini", "01S": "P1P", "00M": "X1C", "00W": "X1", "03W": "X1E",
                                          "094": "H2D", "093": "H2S", "22E": "P2S"}
    assert not set(printers.OTHER_BAMBU_MODELS) & {m.serial_prefix for m in printers.MODELS.values()}
    assert "02.09" in open(printers.__file__, encoding="utf-8").read().split("OTHER_BAMBU_MODELS")[0].splitlines()[-1]


def test_the_connection_test_and_the_page_pass_the_announced_model_along(app):
    client, *_ = app
    FakePrinter.instances.clear()
    body = {"printer_ip": "10.0.0.50", "printer_serial": ODD, "access_code": "12345678"}
    assert client.post("/api/setup/test", headers=K, json=body).json()["ok"] is False          # refused before connecting
    assert FakePrinter.instances == []
    r = client.post("/api/setup/save", headers=K, json={**GOOD, "printer_serial": ODD, "printer_dev_model": "N2S"})
    assert r.status_code == 200
    page = client.get("/").text
    assert "printer_dev_model: devModel" in page and "devModel = p.model" in page
    assert "$('serial').oninput = () => { devModel = '';" in page          # typing another serial forgets the announcement


def test_the_announced_model_reaches_the_connection_tester_only_when_there_is_one(tmp_path):
    seen = []
    application = setup.build_app("sekret", tmp_path / "c.toml", find=lambda: [], key_tester=lambda k: {}, env=lambda: [],
                                  tester=lambda *a: seen.append(a) or {"ok": True, "message": "fine"})
    with TestClient(application) as client:
        base = {"printer_ip": "10.0.0.50", "printer_serial": ODD, "access_code": "12345678"}
        client.post("/api/setup/test", headers=K, json=base)
        client.post("/api/setup/test", headers=K, json={**base, "printer_dev_model": "C12"})
    assert seen == [("10.0.0.50", ODD, "12345678"), ("10.0.0.50", ODD, "12345678", "C12")]
    FakePrinter.outcome = "ok"
    FakePrinter.instances.clear()
    assert setup.test_connection("10.0.0.50", ODD, "12345678", "N2S", printer_class=FakePrinter)["ok"] is True
