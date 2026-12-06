"""Printer controls, Web Push and the error-code text."""
import json
import struct

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from printer_control import controls, hms, push
from printer_control.bambu import PrinterError


class Printer:
    def __init__(self, state="IDLE"):
        self.state, self.lines, self.speeds = {"gcode_state": state}, [], []

    def snapshot_state(self, max_age=30):
        return dict(self.state)

    def gcode(self, line):
        self.lines.append(line)

    def set_speed(self, level):
        self.speeds.append(level)


# ---------- controls ----------

def test_speed_only_during_a_print():
    p = Printer("IDLE")
    with pytest.raises(PrinterError):
        controls.set_speed(p, "sport")
    p.state["gcode_state"] = "RUNNING"
    assert controls.set_speed(p, "Sport") == "Speed set to sport." and p.speeds == [3]
    with pytest.raises(PrinterError):
        controls.set_speed(p, "warp")


def test_fan_builds_its_own_gcode():
    p = Printer("RUNNING")
    controls.set_fan(p, 50)
    assert p.lines == ["M106 P1 S128"]
    for bad in (-1, 101, "M104 S300", None):
        with pytest.raises(PrinterError):
            controls.set_fan(p, bad)
    assert p.lines == ["M106 P1 S128"]


def test_preheat_and_cooldown_only_when_idle():
    p = Printer("RUNNING")
    for call in (lambda: controls.preheat(p, "PLA"), lambda: controls.cooldown(p)):
        with pytest.raises(PrinterError):
            call()
    assert p.lines == []
    p.state["gcode_state"] = "FINISH"
    controls.preheat(p, "petg")
    controls.cooldown(p)
    assert p.lines == ["M140 S70", "M104 S250", "M104 S0", "M140 S0"]
    with pytest.raises(PrinterError):
        controls.preheat(p, "ABS")


def test_fan_percent():
    assert controls.fan_percent({"cooling_fan_speed": "15"}) == 100
    assert controls.fan_percent({"cooling_fan_speed": "0"}) == 0
    assert controls.fan_percent({}) is None


# ---------- web push ----------

def browser():
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = b"0123456789abcdef"
    return key, {"endpoint": "https://web.push.apple.com/abc", "keys": {"p256dh": push.b64(public), "auth": push.b64(auth)}}


def decrypt(body: bytes, key, sub) -> bytes:
    """The browser's side of RFC 8291."""
    salt, rs, idlen = body[:16], struct.unpack(">I", body[16:20])[0], body[20]
    as_public, data = body[21:21 + idlen], body[21 + idlen:]
    assert rs == 4096 and idlen == 65
    secret = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
    ua_public = push.unb64(sub["keys"]["p256dh"])
    ikm = push._hkdf(push.unb64(sub["keys"]["auth"]), secret, b"WebPush: info\x00" + ua_public + as_public, 32)
    cek = push._hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = push._hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    plain = AESGCM(cek).decrypt(nonce, data, None)
    assert plain.endswith(b"\x02")
    return plain[:-1]


def test_push_is_encrypted_for_the_browser_and_signed(tmp_path):
    sent = []
    p = push.Push(tmp_path / "push.json", post=lambda url, body, headers: sent.append((url, body, headers)) or 201)
    key, sub = browser()
    p.subscribe(sub)
    assert p.send("done", "Print finished", "bracket · 1 h 2 min") == 1
    url, body, headers = sent[0]
    message = json.loads(decrypt(body, key, sub))
    assert message["title"] == "Print finished" and url == sub["endpoint"]
    token = headers["Authorization"].split("t=")[1].split(",")[0]
    public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), push.unb64(p.public))
    claims = jwt.decode(token, public, algorithms=["ES256"], audience="https://web.push.apple.com")
    assert claims["sub"] == push.CONTACT and headers["Content-Encoding"] == "aes128gcm"


def test_push_respects_each_devices_choices_and_drops_gone_ones(tmp_path):
    answers = {"https://a.example/1": 201, "https://b.example/2": 410}
    p = push.Push(tmp_path / "push.json", post=lambda url, body, headers: answers[url])
    for url, kinds in (("https://a.example/1", ["done"]), ("https://b.example/2", None)):
        _, sub = browser()
        sub["endpoint"] = url
        p.subscribe(sub, kinds)
    assert p.send("paused", "t", "b") == 0                # a only wants "done"; b is gone
    assert [s["endpoint"] for s in p.subs] == ["https://a.example/1"]
    again = push.Push(tmp_path / "push.json")              # the key and devices survive a restart
    assert again.public == p.public and len(again.subs) == 1


def test_bad_subscriptions_are_refused(tmp_path):
    p = push.Push(tmp_path / "push.json")
    _, sub = browser()
    for bad in ({**sub, "endpoint": "http://x/1"}, {**sub, "endpoint": "file:///etc"},
                {**sub, "keys": {"p256dh": "short", "auth": sub["keys"]["auth"]}}, {}):
        with pytest.raises(ValueError):
            p.subscribe(bad)


class Watch:
    def __init__(self):
        self.events = []


def test_notifier_tells_each_thing_once(tmp_path):
    said = []
    p = push.Push(tmp_path / "push.json")
    p.send = lambda kind, title, body, tag="", url="/": said.append((kind, title, body))
    state = {"gcode_state": "RUNNING", "subtask_name": "shelf", "layer_num": 8, "total_layer_num": 40}
    w = Watch()
    n = push.Notifier(p, lambda: dict(state), w, pause_layers=lambda: [10], describe=lambda c: f"text {c}")
    n.tick()
    n.tick()
    assert said == [("filament", "Filament change soon", "shelf: the planned pause at layer 10 is 2 layer(s) away.")]
    state.update(gcode_state="PAUSE", layer_num=10)
    n.tick()
    n.tick()
    assert said[-1] == ("paused", "Print paused", "shelf: planned pause (filament change)") and len(said) == 2
    state.update(gcode_state="RUNNING", hms=[{"attr": 0x03000100, "code": 0x00010001}])
    w.events.append({"time": 10**10, "kind": "paused", "text": "Spaghetti twice."})
    n.tick()
    n.tick()
    assert ("alerts", "Printer alert", "text HMS_0300_0100_0001_0001") in said
    assert ("watcher", "Watcher paused your print", "Spaghetti twice.") in said and len(said) == 4
    n.job_ended({"name": "shelf", "result": "finished", "started": 100, "ended": 3820})
    assert said[-1] == ("done", "Print finished", "shelf · 1 h 2 min")


def test_watcher_events_from_before_the_notifier_started_are_not_sent(tmp_path):
    said = []
    p = push.Push(tmp_path / "push.json")
    p.send = lambda *a, **k: said.append(a)
    w = Watch()
    w.events.append({"time": 5, "kind": "paused", "text": "old"})
    push.Notifier(p, lambda: {"gcode_state": "IDLE"}, w).tick()
    assert said == []


# ---------- error codes ----------

def test_hms_text_and_link():
    found = hms.explain("HMS_0300_0100_0001_0001")
    assert found["url"].endswith("0300_0100_0001_0001") and found["code"] == "HMS_0300_0100_0001_0001"
    assert hms.explain("0300_8013")["text"].startswith("Task paused")
    assert hms.explain(None) is None
    assert hms.describe("0300_8013").endswith("(0300_8013)")
    assert hms.describe("FFFF_FFFF") == "Printer code FFFF_FFFF"


# ---------- files on the printer's card: delete and rename ----------

class CardPrinter(Printer):
    def __init__(self, state="IDLE", files=("bracket.gcode.3mf", "old.3mf", "notes.txt"), **extra):
        super().__init__(state)
        self.state.update(extra)
        self.files, self.deleted, self.renamed = list(files), [], []

    def list_files(self, folder=""):
        return list(self.files)

    def delete_file(self, name):
        self.deleted.append(name)

    def rename_file(self, old, new):
        self.renamed.append((old, new))


def test_a_listed_file_that_is_not_printing_can_be_deleted():
    p = CardPrinter()
    assert "bracket.gcode.3mf" in controls.delete_file(p, "bracket.gcode.3mf") and p.deleted == ["bracket.gcode.3mf"]


@pytest.mark.parametrize("name", ["", "../etc/passwd", "a/b.3mf", "a\\b.3mf", 'x".3mf', "x\n.3mf", "x,y.3mf", ".3mf",
                                  "notes.txt", "bracket", "a" * 200 + ".3mf", "bad;name.3mf", "-rf.3mf "])
def test_odd_names_are_refused_before_anything_reaches_the_printer(name):
    p = CardPrinter(files=(name, "bracket.gcode.3mf"))
    with pytest.raises(ValueError):
        controls.delete_file(p, name)
    assert p.deleted == []


def test_only_files_the_printer_lists_can_be_deleted():
    p = CardPrinter()
    with pytest.raises(ValueError, match="isn't on the printer"):
        controls.delete_file(p, "ghost.gcode.3mf")
    assert p.deleted == []


@pytest.mark.parametrize("state", ["RUNNING", "PAUSE", "PREPARE"])
def test_the_file_being_printed_cannot_be_deleted_or_renamed(state):
    p = CardPrinter(state, subtask_name="bracket")
    with pytest.raises(PrinterError, match="printing"):
        controls.delete_file(p, "bracket.gcode.3mf")
    with pytest.raises(PrinterError, match="printing"):
        controls.rename_file(p, "bracket.gcode.3mf", "other.gcode.3mf")
    assert p.deleted == [] and p.renamed == []
    assert "old.3mf" in controls.delete_file(p, "old.3mf")           # other files are fine mid-print


def test_a_file_can_be_renamed_keeping_its_kind_and_not_over_another_file():
    p = CardPrinter(files=("bracket.gcode.3mf", "old.3mf", "other.3mf"))
    assert "old.3mf" in controls.rename_file(p, "old.3mf", "new part.3mf") and p.renamed == [("old.3mf", "new part.3mf")]
    with pytest.raises(ValueError, match="already"):
        controls.rename_file(p, "old.3mf", "other.3mf")
    with pytest.raises(ValueError):
        controls.rename_file(p, "bracket.gcode.3mf", "bracket.3mf")   # a sliced file must stay .gcode.3mf
    with pytest.raises(ValueError):
        controls.rename_file(p, "old.3mf", "../x.3mf")
    assert len(p.renamed) == 1


def test_names_that_differ_only_in_capitals_count_as_the_same_file_on_the_card():
    p = CardPrinter(files=("bracket.gcode.3mf", "x.gcode.3mf"))
    with pytest.raises(ValueError, match="already"):
        controls.rename_file(p, "x.gcode.3mf", "Bracket.gcode.3mf")
    with pytest.raises(ValueError):
        controls.rename_file(p, "x.gcode.3mf", "X.gcode.3mf")          # same name apart from capitals
    assert p.renamed == []


def test_the_printing_file_is_protected_under_any_capitalisation():
    p = CardPrinter("RUNNING", files=("Bracket.gcode.3mf", "bracket.gcode.3mf"), subtask_name="bracket")
    for name in ("Bracket.gcode.3mf", "bracket.gcode.3mf"):
        with pytest.raises(PrinterError):
            controls.delete_file(p, name)
    assert p.deleted == []


def test_while_a_job_cannot_be_matched_to_a_file_no_file_is_touched():
    p = CardPrinter("RUNNING", files=("a.3mf", "b.3mf"), subtask_name="some Studio project")
    with pytest.raises(PrinterError, match="can't be matched"):
        controls.delete_file(p, "a.3mf")
    with pytest.raises(PrinterError, match="can't be matched"):
        controls.rename_file(p, "a.3mf", "c.3mf")
    assert p.deleted == [] and p.renamed == []
