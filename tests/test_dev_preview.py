"""The dev preview's pretend print, which lets the dashboard's nozzle be watched without a printer.
It lives in tools/ only; the service never fakes a status."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import dev_preview  # noqa: E402

LIVE = {"online": False, "error": "No status", "auth": {"pin_set": True}, "cameras": ["printer"]}


def fake(layer=1, ms=(1000, 2000, 3000), ratio=1.0):
    t = [0.0]
    return dev_preview.FakePrint(list(ms), layer=layer, ratio=ratio, now=lambda: t[0]), t


def test_layers_follow_their_estimated_times():
    f, t = fake(ratio=1.5)
    assert (f.layer, f.seconds()) == (1, 0.0)
    t[0] = 1.4
    assert (f.layer, f.seconds()) == (1, 1.4)       # layer 1 takes 1000 ms * 1.5
    t[0] = 2.0
    assert (f.layer, f.seconds()) == (2, 0.5)


def test_a_pause_holds_the_layer_and_its_clock():
    f, t = fake()
    t[0] = 0.6
    f.pause()
    t[0] = 30.0
    assert (f.layer, f.seconds()) == (1, 0.6)
    assert f.apply(LIVE)["status"]["state"] == "PAUSE"
    f.resume()
    t[0] = 30.5
    assert (f.layer, f.seconds()) == (2, 0.1)


def test_forgetting_the_start_is_like_a_service_restart():
    f, t = fake()
    t[0] = 0.5
    f.forget()
    assert f.seconds() is None
    t[0] = 1.2
    assert (f.layer, f.seconds()) == (2, 0.2)       # the next change is timed again


def test_next_jumps_to_the_following_layer_now():
    f, t = fake()
    t[0] = 0.2
    f.next()
    assert (f.layer, f.seconds()) == (2, 0.0)


def test_the_print_finishes_after_its_last_layer():
    f, t = fake(layer=3)
    t[0] = 3.5
    s = f.apply(LIVE)["status"]
    assert s["state"] == "FINISH" and not s["printing"] and s["layer"] == 3


def test_apply_overrides_the_print_and_keeps_the_rest():
    f, t = fake(layer=2)
    t[0] = 1.0
    out = f.apply(LIVE)
    assert out["online"] and out["cameras"] == ["printer"] and out["auth"] == {"pin_set": True}
    s = out["status"]
    assert s["state"] == "RUNNING" and s["printing"] and s["layer"] == 2 and s["total_layers"] == 3
    assert s["seconds_into_layer"] == 1.0 and s["speed"] == "standard"
    assert s["progress_percent"] == 33               # (1000 + 1000 of 6000 ms) done
    assert LIVE["online"] is False                   # the live answer itself is untouched
