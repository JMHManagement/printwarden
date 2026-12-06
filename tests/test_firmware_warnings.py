"""The firmware warnings: on the dashboard's health panel (with the supervisor that reads the version) and in
the setup page's connection test. The boundaries and the version request are in test_firmware.py."""
import pytest

from printer_control import health, setup
from printer_control.printers import A1, P1S
from test_health import FakeFeed, FakePrinter as HealthPrinter, FakeWatch


class Versioned(HealthPrinter):
    def __init__(self, model, version):
        super().__init__("IDLE")
        self.model, self.version = model, version

    def known_firmware(self):
        return self.version


def health_of(printer):
    return health.Health(printer, {"printer": FakeFeed()}, FakeWatch(), now=lambda: 1010.0).snapshot()


def test_health_warns_about_firmware_above_the_boundary_and_says_nothing_otherwise():
    got = health_of(Versioned(P1S, "01.08.02.00"))
    assert got["level"] == "warn" and "01.08.02.00" in got["summary"]
    assert got["firmware"]["ok"] is False and got["firmware"]["version"] == "01.08.02.00"
    assert got["firmware"]["text"] == ("01.08.02.00: may refuse start, pause and stop; last version without this: "
                                       "01.08.01.00. See docs/firmware.md")
    assert "last version without this: 01.04.00.00" in health_of(Versioned(A1, "01.05.00.00"))["firmware"]["text"]
    got = health_of(Versioned(P1S, "01.08.01.00"))
    assert got["level"] == "ok" and got["firmware"] == {"ok": True, "version": "01.08.01.00", "text": "01.08.01.00"}
    got = health_of(Versioned(A1, None))                 # not read (yet): nothing to say
    assert got["level"] == "ok" and got["firmware"]["ok"] is None and got["firmware"]["version"] is None
    got = health_of(HealthPrinter("IDLE"))               # a printer object that cannot say at all
    assert got["level"] == "ok" and got["firmware"]["version"] is None


def test_the_supervisor_asks_for_the_version_while_it_is_unknown_but_not_on_every_pass():
    class Asked(Versioned):
        asked = 0

        def read_firmware(self, timeout=6.0):
            self.asked += 1
            return self.version

    p = Asked(A1, None)
    now = [1000.0]
    sup = health.Supervisor(health.Health(p, {}, None, now=lambda: 1010.0), lambda t: None, now=lambda: now[0])
    sup.check()
    assert p.asked == 1
    sup.check()
    now[0] += 10
    sup.check()
    assert p.asked == 1                            # unknown still, but not retried straight away
    now[0] += health.FIRMWARE_RETRY
    sup.check()
    assert p.asked == 2
    p.version = "01.04.00.00"                      # now it is known: never asked again
    now[0] += health.FIRMWARE_RETRY
    sup.check()
    sup.check()
    assert p.asked == 2


def test_the_supervisor_gives_up_after_a_few_tries_on_a_printer_that_never_answers():
    class Asked(Versioned):
        asked = 0

        def read_firmware(self, timeout=6.0):
            self.asked += 1

    p = Asked(A1, None)
    now = [1000.0]
    sup = health.Supervisor(health.Health(p, {}, None, now=lambda: 1010.0), lambda t: None, now=lambda: now[0])
    for _ in range(health.FIRMWARE_TRIES + 3):
        sup.check()
        now[0] += health.FIRMWARE_RETRY
    assert p.asked == health.FIRMWARE_TRIES


def test_the_supervisor_does_not_ask_a_printer_that_has_not_reported_yet():
    class Asked(Versioned):
        asked = 0

        def read_firmware(self, timeout=6.0):
            self.asked += 1

    p = Asked(A1, None)
    p.last_report = 0.0
    health.Supervisor(health.Health(p, {}, None, now=lambda: 1010.0), lambda t: None, now=lambda: 1000.0).check()
    assert p.asked == 0


# ---------- the setup page's connection test ----------

class SetupPrinter:
    version = "01.08.02.00"

    def __init__(self, ip, serial, code, *a):
        self.closed = False

    def connect(self):
        pass

    def snapshot_state(self, max_age=30, timeout=8):
        return {"gcode_state": "IDLE"}

    def read_firmware(self, timeout=6.0):
        return self.version

    def close(self):
        self.closed = True


def test_the_connection_test_warns_when_the_firmware_is_above_the_boundary():
    got = setup.test_connection("10.0.0.50", "01P00A123456789", "12345678", printer_class=SetupPrinter)
    assert got["ok"] is True and got["firmware"] == "01.08.02.00"
    assert "Connected" in got["message"] and "01.08.02.00" in got["message"] and "Developer Mode" in got["message"]


def test_the_connection_test_stays_quiet_for_firmware_that_works_or_cannot_be_read():
    SetupPrinter.version = "01.08.01.00"
    try:
        got = setup.test_connection("10.0.0.50", "01P00A123456789", "12345678", printer_class=SetupPrinter)
        assert got["message"].startswith("Connected.") and "Developer Mode" not in got["message"]
        assert got["firmware"] == "01.08.01.00"
        SetupPrinter.version = None
        got = setup.test_connection("10.0.0.50", "01P00A123456789", "12345678", printer_class=SetupPrinter)
        assert got["ok"] is True and "Developer Mode" not in got["message"] and got["firmware"] is None
        got = setup.test_connection("10.0.0.50", "039A00123456789", "12345678", printer_class=SetupPrinter)
        assert got["ok"] is True                       # an A1 with no readable version
    finally:
        SetupPrinter.version = "01.08.02.00"


def test_the_a1_boundary_is_used_for_an_a1_serial_number():
    SetupPrinter.version = "01.05.00.00"
    try:
        got = setup.test_connection("10.0.0.50", "039A00123456789", "12345678", printer_class=SetupPrinter)
        assert "01.04.00.00" in got["message"] and "01.05.00.00" in got["message"]
    finally:
        SetupPrinter.version = "01.08.02.00"
