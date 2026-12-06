"""Where the printer model enters the running service: startup and the dashboard."""
import pytest

from printer_control import bambu
from printer_control.printers import A1, P1S


# ---------- starting up, and what the dashboard says ----------

def test_the_service_connects_as_the_configured_model(monkeypatch):
    import dataclasses

    from printer_control import __main__ as entry, config

    class Quiet(bambu.Printer):
        def connect(self):
            pass
    monkeypatch.setattr(entry, "Printer", Quiet)
    cfg = config.Config(printer_ip="10.0.0.9", printer_serial="01P00A123456789", access_code="12345678", printer_model="P1S")
    assert entry.connect(cfg).model is P1S
    assert entry.connect(dataclasses.replace(cfg, printer_model="")).model is P1S           # the serial says so
    old = config.Config(printer_ip="10.0.0.9", printer_serial="03W00X123456789", access_code="12345678")
    assert entry.connect(old).model is A1                                                    # a config from before the setting
    with pytest.raises(SystemExit, match="looks like a P1S"):
        entry.connect(dataclasses.replace(cfg, printer_model="A1"))
    with pytest.raises(SystemExit, match="X1C"):
        entry.connect(dataclasses.replace(cfg, printer_model="X1C"))


def test_the_dashboard_names_the_model_and_hides_flow_calibration_where_there_is_none():
    from starlette.testclient import TestClient

    from printer_control import dashboard
    from test_dashboard import FakeFeed, FakePrinter as DashPrinter

    def build(model):
        fake = DashPrinter()
        if model is not None:
            fake.model = model
        auth = dashboard.Auth(lambda: "", lambda h: None, b"k" * 32)
        return TestClient(dashboard.build_app(fake, {"printer": FakeFeed()}, auth, dashboard.History(fake)))

    with build(P1S) as client:
        status = client.get("/api/status").json()["status"]
        page = client.get("/").text
    assert status["printer_model"] == "P1S" and status["flow_calibration"] is False
    assert "<title>P1S</title>" in page and "__PRINTER__" not in page
    with build(None) as client:                                    # a printer with no model: the A1
        status = client.get("/api/status").json()["status"]
        assert "<title>A1</title>" in client.get("/").text
    assert status["printer_model"] == "A1" and status["flow_calibration"] is True
