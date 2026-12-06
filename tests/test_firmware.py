"""Firmware: where authorization control starts on each model, the refusal message that follows from it, and
reading the version from the printer (one documented request)."""
import pytest

from printer_control import bambu, printers
from printer_control.bambu import PrinterError
from printer_control.printers import A1, P1S
from test_bambu_tools import make, echo


# ---------- the table and the comparison ----------

def test_each_model_says_which_firmware_is_the_last_without_authorization_control():
    assert (A1.last_open_firmware, A1.auth_firmware) == ("01.04.00.00", "01.05.00.00")
    assert (P1S.last_open_firmware, P1S.auth_firmware) == ("01.08.01.00", "01.08.02.00")


@pytest.mark.parametrize("model, version, newer", [
    (A1, "01.04.00.00", False), (A1, "01.03.00.00", False), (A1, "01.04.99.00", False),
    (A1, "01.05.00.00", True), (A1, "01.06.01.00", True), (A1, "02.00.00.00", True),
    (P1S, "01.08.01.00", False), (P1S, "01.08.00.00", False), (P1S, "01.08.02.00", True),
    (P1S, "01.09.00.00", True), (P1S, "01.10.00.00", True),            # numbers, not text: 10 is after 9
    (A1, " 01.05.00.00 ", True),
    (A1, "", None), (A1, None, None), (A1, "garbage", None), (P1S, "01.08", None), (P1S, "1.8.2.0.4", None),
])
def test_the_reported_firmware_is_above_the_boundary_or_unknown(model, version, newer):
    assert printers.has_authorization_control(model, version) is newer


# ---------- the refusal message ----------

def test_the_refusal_message_offers_the_downgrade_and_developer_mode_for_the_model():
    a1, p1s = bambu.authorization_help(A1), bambu.authorization_help(P1S)
    for text in (a1, p1s):
        assert "SD card" in text and "Firmware update from SD card" in text
        assert "LAN-only" in text and "Developer Mode" in text and "Bambu Handy" in text and "cloud" in text
        assert text.index("(a)") < text.index("01.") < text.index("(b)") < text.index("LAN-only")
    assert "01.04.00.00" in a1 and "01.08.01.00" not in a1
    assert "01.08.01.00" in p1s and "01.04.00.00" not in p1s
    assert len(a1) < 700


@pytest.mark.parametrize("model, version", [(A1, "01.04.00.00"), (P1S, "01.08.01.00")])
def test_a_refused_command_gets_the_message_for_its_printer_model(model, version):
    p = make(echo(result="failed", err_code=84033543))
    p.model = model
    with pytest.raises(PrinterError) as e:
        p.pause()
    assert version in str(e.value) and "authorization control" in str(e.value)


# ---------- reading the version ----------

def version_reply(version="01.08.02.00", result="success", extra=()):
    def answer(message):
        (section, body), = message.items()
        if (section, body["command"]) != ("info", "get_version"):
            return None
        modules = [{"name": "esp32", "sw_ver": "00.00.00.1"}, *extra, {"name": "ota", "sw_ver": version, "hw_ver": "OTA"}]
        return {"info": {**body, "module": modules, "result": result}}
    return answer


def test_the_firmware_version_is_the_ota_modules_in_the_get_version_reply_and_is_asked_for_once():
    p = make(version_reply("01.08.02.00"))
    assert p.known_firmware() is None
    assert p.read_firmware() == "01.08.02.00"
    assert p._client.sent == [{"info": {"sequence_id": p._client.sent[0]["info"]["sequence_id"], "command": "get_version"}}]
    assert p.known_firmware() == "01.08.02.00"
    assert p.read_firmware() == "01.08.02.00" and len(p._client.sent) == 1      # cached: no second request


@pytest.mark.parametrize("answer", [lambda m: None, version_reply(result="failed"),
                                    lambda m: {"info": {**m["info"], "module": [{"name": "esp32", "sw_ver": "1"}]}},
                                    lambda m: {"info": {**m["info"], "module": "nope"}},
                                    lambda m: {"info": {**m["info"], "module": [{"name": "ota", "sw_ver": 5}]}}],
                         ids=["silent", "refused", "no ota", "bad module", "bad version"])
def test_a_version_that_cannot_be_read_is_none_and_never_raises(answer):
    p = make(answer)
    assert p.read_firmware(timeout=0.2) is None and p.known_firmware() is None


# ---------- warnings ----------

def test_the_warning_names_the_version_the_boundary_and_the_two_ways_out():
    text = bambu.firmware_warning(P1S, "01.08.02.00")
    assert "01.08.02.00" in text and "01.08.01.00" in text and "LAN-only" in text and "Developer Mode" in text
    assert bambu.firmware_warning(P1S, "01.08.01.00") is None
    assert bambu.firmware_warning(A1, "01.04.00.00") is None
    assert bambu.firmware_warning(A1, None) is None and bambu.firmware_warning(A1, "weird") is None
