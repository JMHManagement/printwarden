"""Health: is the printer connected, do the cameras work, is the watcher itself still running."""
from types import SimpleNamespace

import pytest

from printer_control import health
from printer_control.bambu import Printer, PrinterError


class FakePrinter:
    def __init__(self, state="FINISH"):
        self.last_report, self.state, self.reconnects = 1000.0, {"gcode_state": state}, []

    unreachable = False

    def snapshot_state(self, max_age=30, timeout=8):
        if self.unreachable:                    # like the real one while its full report is missing
            raise PrinterError("No status from the printer.")
        return dict(self.state)

    def known_state(self):
        return dict(self.state)                 # the last thing it said: never waits, never asks

    def reconnect(self):
        self.reconnects.append(1)

    link_ok = True
    link_checks = 0
    sessions = 0

    def link_check(self, timeout=6.0):
        self.link_checks += 1
        return self.link_ok

    def fresh_session(self, timeout=20.0):
        self.sessions += 1
        return True


class FakeFeed:
    def __init__(self, age=5.0, error=None, running=True, heals=False):
        self.age, self.error, self.running, self.heals, self.probes = age, error, running, heals, 0

    def status(self):
        return {"age": self.age, "error": self.error, "running": self.running}

    def frame(self, max_age=5.0, timeout=12.0):
        self.probes += 1
        if self.heals:
            self.age, self.error, self.running = 1.0, None, True
            return b"jpeg"
        raise PrinterError(self.error or "no picture")


class FakeWatch:
    def __init__(self, enabled=True, tick_age=3.0, alive=True):
        self.enabled, self.tick_age, self.alive, self.restarts = enabled, tick_age, alive, 0
        self.now = None

    def heartbeat(self):
        return {"alive": self.alive, "age": self.tick_age}

    def restart(self):
        self.restarts += 1
        self.alive, self.tick_age = True, 0.0


class Rig:
    def __init__(self, state="FINISH", feeds=None, watch="default"):
        self.t = 1000.0
        self.printer = FakePrinter(state)
        self.feeds = {"printer": FakeFeed(), "webcam": FakeFeed()} if feeds is None else feeds
        self.watch = FakeWatch() if watch == "default" else watch
        self.alerts = []
        self.health = health.Health(self.printer, self.feeds, self.watch, now=lambda: self.t)
        self.sup = health.Supervisor(self.health, self.alerts.append, now=lambda: self.t)

    def silent_for(self, seconds):
        self.printer.last_report = self.t - seconds


# ---------- the picture ----------

def test_everything_fine_is_ok_and_says_nothing():
    r = Rig()
    r.silent_for(3)
    snap = r.health.snapshot()
    assert snap["level"] == "ok" and snap["summary"] == ""
    assert snap["printer"]["ok"] is True and snap["watcher"]["ok"] is True
    assert snap["cameras"]["webcam"]["ok"] is True


def test_a_printer_that_has_gone_quiet_is_bad_and_one_not_heard_yet_is_a_warning():
    r = Rig()
    r.silent_for(health.PRINTER_SILENT + 10)
    snap = r.health.snapshot()
    assert snap["level"] == "bad" and snap["printer"]["ok"] is False and "printer" in snap["summary"].lower()
    r.printer.last_report = 0.0
    snap = r.health.snapshot()
    assert snap["level"] == "warn" and snap["printer"]["ok"] is None


def test_a_camera_with_an_error_is_a_warning_and_one_never_used_is_not_counted():
    r = Rig(feeds={"printer": FakeFeed(age=None, error="The camera didn't send a picture in time."),
                   "webcam": FakeFeed(age=None, error=None)})
    r.silent_for(2)
    snap = r.health.snapshot()
    assert snap["cameras"]["printer"]["ok"] is False and snap["cameras"]["webcam"]["ok"] is None
    assert snap["level"] == "warn" and "printer camera" in snap["summary"].lower()


def test_a_camera_that_recovered_is_ok_again():
    r = Rig(feeds={"webcam": FakeFeed(age=4.0, error="old error")})
    r.silent_for(2)
    assert r.health.snapshot()["cameras"]["webcam"]["ok"] is False        # error still set: not recovered
    r.feeds["webcam"].error = None
    assert r.health.snapshot()["cameras"]["webcam"]["ok"] is True


def test_a_watcher_that_stopped_checking_is_bad_and_one_switched_off_is_a_warning():
    r = Rig(watch=FakeWatch(tick_age=health.WATCHER_STALLED + 5))
    r.silent_for(2)
    snap = r.health.snapshot()
    assert snap["level"] == "bad" and snap["watcher"]["ok"] is False and "watcher" in snap["summary"].lower()
    r.watch = FakeWatch(enabled=False)
    r.health.watch = r.watch
    snap = r.health.snapshot()
    assert snap["level"] == "warn" and snap["watcher"]["text"] == "switched off"


def test_no_watcher_at_all_is_not_a_failure():
    r = Rig(watch=None)
    r.silent_for(2)
    assert r.health.snapshot()["watcher"]["ok"] is None and r.health.snapshot()["level"] == "ok"


# ---------- the supervisor ----------

def test_a_stopped_watcher_is_restarted_and_the_owner_told_once():
    r = Rig(watch=FakeWatch(alive=False, tick_age=9999))
    r.silent_for(2)
    r.sup.check()
    r.sup.check()
    assert r.watch.restarts == 1 and len(r.alerts) == 1 and "restarted it" in r.alerts[0].lower()
    r.t += 30
    r.printer.last_report = r.t - 2
    r.sup.check()
    assert len(r.alerts) == 1                    # the restart was announced with the alert: no second message


def test_a_watcher_that_is_hung_not_dead_is_reported_but_cannot_be_restarted_in_place():
    r = Rig(watch=FakeWatch(alive=True, tick_age=health.WATCHER_STALLED + 60))
    r.silent_for(2)
    r.sup.check()
    assert r.watch.restarts == 0 and len(r.alerts) == 1 and "not checking" in r.alerts[0].lower()
    r.watch.tick_age = 2.0                       # it unsticks by itself
    r.sup.check()
    assert len(r.alerts) == 2 and "back" in r.alerts[1].lower()


def test_a_watcher_the_owner_switched_off_is_not_alarming():
    r = Rig(watch=FakeWatch(enabled=False, alive=False, tick_age=9999))
    r.silent_for(2)
    r.sup.check()
    assert r.alerts == [] and r.watch.restarts == 0


def test_a_silent_printer_is_asked_to_reconnect_but_not_more_than_once_a_minute():
    r = Rig()
    r.silent_for(health.RECONNECT_AFTER + 5)
    r.sup.check()
    r.t += 20
    r.sup.check()
    assert len(r.printer.reconnects) == 1
    r.t += health.RECONNECT_EVERY
    r.sup.check()
    assert len(r.printer.reconnects) == 2


def test_losing_the_printer_during_a_print_alerts_once_and_says_when_it_is_back():
    r = Rig(state="RUNNING")
    r.silent_for(health.PRINTER_ALERT_AFTER + 5)
    r.sup.check()
    r.sup.check()
    assert len(r.alerts) == 1 and "can't reach the printer" in r.alerts[0].lower()
    r.t += 10
    r.printer.last_report = r.t - 1
    r.sup.check()
    assert len(r.alerts) == 2 and "reconnected" in r.alerts[1].lower()


def test_losing_the_printer_while_idle_does_not_alert():
    r = Rig(state="FINISH")
    r.silent_for(health.PRINTER_ALERT_AFTER + 600)
    r.sup.check()
    assert r.alerts == []


def test_a_camera_down_for_minutes_during_a_print_alerts_once():
    r = Rig(state="RUNNING", feeds={"webcam": FakeFeed(age=None, error="no picture")})
    r.silent_for(2)
    r.sup.check()
    assert r.alerts == []                       # just noticed
    r.t += health.CAMERA_ALERT_AFTER + 5
    r.printer.last_report = r.t - 2
    r.sup.check()
    r.sup.check()
    assert len(r.alerts) == 1 and "webcam" in r.alerts[0].lower()
    r.feeds["webcam"].error, r.feeds["webcam"].age = None, 1.0
    r.sup.check()
    assert len(r.alerts) == 2 and "working again" in r.alerts[1].lower()


def test_a_failing_notifier_or_printer_never_breaks_the_supervisor():
    r = Rig(watch=FakeWatch(alive=False, tick_age=9999), state="RUNNING")
    r.silent_for(health.PRINTER_ALERT_AFTER + 5)

    def boom(text):
        raise RuntimeError("notifier down")
    r.sup.notify = boom
    r.printer.reconnect = lambda: (_ for _ in ()).throw(OSError("mqtt gone"))
    r.sup.check()                                # must not raise


def test_a_quiet_printer_is_asked_for_a_full_report_before_anyone_calls_it_silent():
    r = Rig(state="FINISH")
    asked = []

    def snapshot_state(max_age=30, timeout=8):
        asked.append(max_age)
        if max_age == 0:
            r.printer.last_report = r.t                 # it answers the request
        return {"gcode_state": "FINISH"}
    r.printer.snapshot_state = snapshot_state
    r.silent_for(health.PROBE_AFTER + 5)
    r.sup.check()
    assert 0 in asked and r.printer.reconnects == [] and r.alerts == []
    assert r.health.snapshot()["printer"]["ok"] is True
    asked.clear()
    r.t += 10
    r.silent_for(health.PROBE_AFTER + 5)
    r.sup.check()                                       # within PROBE_EVERY: not asked again
    assert 0 not in asked


# ---------- fixes from the Opus review ----------

def test_the_lost_printer_alert_still_fires_when_asking_the_printer_for_its_state_would_fail():
    r = Rig(state="RUNNING")
    r.printer.unreachable = True                 # during an outage the printer's full report is missing
    r.silent_for(health.PRINTER_ALERT_AFTER + 5)
    r.sup.check()
    assert len(r.alerts) == 1 and "can't reach the printer" in r.alerts[0].lower()


def test_a_printer_that_never_reported_is_judged_from_when_the_service_started():
    r = Rig(state="RUNNING")
    r.printer.last_report = 0.0
    r.health.started = r.t
    assert r.health.snapshot()["printer"]["ok"] is None                       # still connecting
    r.t += health.RECONNECT_AFTER + 10
    r.sup.check()
    assert r.printer.reconnects == [1]
    r.t += health.PRINTER_ALERT_AFTER
    r.sup.check()
    assert any("can't reach the printer" in a.lower() for a in r.alerts)
    assert r.health.snapshot()["printer"]["ok"] is False


def test_a_camera_that_is_not_running_is_not_in_use_whatever_its_last_error_was():
    r = Rig(feeds={"webcam": FakeFeed(age=900.0, error="old error", running=False)})
    r.silent_for(2)
    snap = r.health.snapshot()
    assert snap["cameras"]["webcam"]["ok"] is None and snap["level"] == "ok"


def test_a_running_camera_that_stopped_sending_without_an_error_is_failing():
    r = Rig(feeds={"webcam": FakeFeed(age=health.CAMERA_STALE + 20.0)})
    r.silent_for(2)
    snap = r.health.snapshot()
    assert snap["cameras"]["webcam"]["ok"] is False and "webcam" in snap["summary"].lower()


def test_an_old_camera_error_from_before_the_print_does_not_alert_at_once_and_is_probed_away():
    feed = FakeFeed(age=None, error="old error", running=True, heals=True)
    r = Rig(state="FINISH", feeds={"webcam": feed})
    r.silent_for(2)
    r.sup.check()
    r.t += 3600                                   # an hour idle with the error showing
    r.printer.state["gcode_state"] = "RUNNING"
    r.silent_for(2)
    r.sup.check()                                 # the print has begun: probe it, don't alarm
    assert r.alerts == [] and feed.probes >= 1 and feed.error is None


def test_a_failing_camera_is_probed_during_a_print_at_most_once_a_minute_and_alerts_if_it_stays_down():
    feed = FakeFeed(age=None, error="no picture", running=True, heals=False)
    r = Rig(state="RUNNING", feeds={"webcam": feed})
    for _ in range(health.CAMERA_ALERT_AFTER // 15 + 3):
        r.silent_for(2)
        r.sup.check()
        r.t += 15
    assert 1 <= feed.probes <= health.CAMERA_ALERT_AFTER // health.CAMERA_PROBE_EVERY + 3
    assert len(r.alerts) == 1 and "webcam" in r.alerts[0].lower()


def test_a_watcher_that_dies_again_and_again_does_not_alert_every_cycle():
    class Crashy(FakeWatch):
        def restart(self):
            self.restarts += 1                    # starts, ticks once...
            self.alive, self.tick_age = True, 0.0

    r = Rig(watch=Crashy(alive=False, tick_age=9999))
    for _ in range(12):
        r.silent_for(2)
        r.sup.check()                             # ...ok for one check, then dead again
        r.watch.alive, r.watch.tick_age = False, 9999
        r.sup.check()
        r.t += 15
    assert len(r.alerts) == 1 and r.watch.restarts >= 2
    r.t += health.WATCHER_ALERT_EVERY
    r.silent_for(2)
    r.watch.alive, r.watch.tick_age = False, 9999      # still dying
    r.sup.check()
    assert len(r.alerts) == 2


def test_the_printer_connection_is_only_nudged_when_it_looks_up_but_silent():
    from types import SimpleNamespace
    import socket
    p = Printer("1.2.3.4", "SERIAL", "code")
    shut = []
    sock = SimpleNamespace(shutdown=lambda how: shut.append(how))
    p._client = SimpleNamespace(is_connected=lambda: True, socket=lambda: sock)
    p.reconnect()
    assert shut == [socket.SHUT_RDWR]                                 # paho's own loop thread reconnects
    p._client = SimpleNamespace(is_connected=lambda: False, socket=lambda: sock)
    p.reconnect()
    assert shut == [socket.SHUT_RDWR]                                 # already reconnecting by itself: hands off
    Printer("1.2.3.4", "SERIAL", "code").reconnect()                  # not connected yet: nothing, no error
    p._client = SimpleNamespace(is_connected=lambda: True, socket=lambda: (_ for _ in ()).throw(OSError("gone")))
    p.reconnect()                                                     # swallowed


def test_known_state_never_waits_or_asks_the_printer():
    p = Printer("1.2.3.4", "SERIAL", "code")
    p.state = {"gcode_state": "RUNNING", "layer_num": 5}
    got = p.known_state()
    assert got == {"gcode_state": "RUNNING", "layer_num": 5} and got is not p.state


def test_a_slow_claude_look_is_not_a_stopped_watcher():
    # one look can take 3 x 120 s (timeout and two retries) plus a file download
    r = Rig(watch=FakeWatch(alive=True, tick_age=420))
    r.silent_for(2)
    assert r.health.snapshot()["watcher"]["ok"] is True


# ---------- the round-trip check ----------

def link_rig(state="FINISH"):
    r = Rig(state)
    r.printer.last_report = r.t              # reports keep flowing the whole time
    r.sup.check()                            # the first look only starts the clock
    return r


def advance(r, seconds):
    r.t += seconds
    r.printer.last_report = r.t
    for f in r.feeds.values():
        f.age = 1.0


def test_the_link_check_runs_on_schedule_only_slower_when_idle():
    r = link_rig("FINISH")
    assert r.printer.link_checks == 0
    advance(r, health.LINK_CHECK_EVERY["idle"] - 1)
    r.sup.check()
    assert r.printer.link_checks == 0
    advance(r, 1)
    r.sup.check()
    r.sup.check()
    assert r.printer.link_checks == 1 and r.printer.sessions == 0 and r.alerts == []


def test_while_printing_the_link_check_runs_more_often():
    r = link_rig("RUNNING")
    advance(r, health.LINK_CHECK_EVERY["printing"])
    r.sup.check()
    assert r.printer.link_checks == 1


def test_a_failed_link_check_opens_a_fresh_session_and_checks_again():
    r = link_rig("FINISH")
    r.printer.link_ok = False
    advance(r, health.LINK_CHECK_EVERY["idle"])
    r.sup.check()
    assert r.printer.sessions == 1 and r.printer.link_checks == 2
    assert r.alerts == []                    # idle: nothing is at risk, so no alert


def test_a_link_that_stays_dead_during_a_print_alerts_once_and_recovery_clears_it():
    r = link_rig("RUNNING")
    r.printer.link_ok = False
    for _ in range(3):
        advance(r, health.LINK_CHECK_EVERY["printing"])
        r.sup.check()
    assert len(r.alerts) == 1 and "pause" in r.alerts[0]
    r.printer.link_ok = True
    advance(r, health.LINK_CHECK_EVERY["printing"])
    r.sup.check()
    assert len(r.alerts) == 2 and "again" in r.alerts[1]
    advance(r, health.LINK_CHECK_EVERY["printing"])
    r.sup.check()
    assert len(r.alerts) == 2


def test_a_link_check_that_blows_up_never_breaks_the_supervisor():
    r = link_rig("FINISH")

    def boom(timeout=6.0):
        raise RuntimeError("x")
    r.printer.link_check = boom
    advance(r, health.LINK_CHECK_EVERY["idle"])
    r.sup.check()
