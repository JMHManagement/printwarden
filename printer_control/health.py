"""Is everything the watcher depends on working? The printer's connection, each camera, and the
watcher's own loop. `Health.snapshot()` is the picture the dashboard shows (quiet when all is
well); `Supervisor` is a small loop that keeps it that way and tells the owner when it can't:

- A printer that goes quiet is first asked for a full report (a harmless read: an idle printer may
  legitimately say nothing for minutes), then, if still silent, its connection is reopened.
- During a print, a printer that can't be reached for a few minutes, a camera that sends no pictures,
  or a watcher that stopped checking each produce one alert (and one when it is back): while any
  of them is down, nothing is protecting the print.
- A watcher whose loop thread has died is restarted. One that is stuck inside a call can't be
  restarted from outside; it is reported.
- Reports arriving does not prove our requests get through: a long-lived MQTT session can go one-way
  (temperatures update, but a start or pause is never answered). So every few minutes a request is
  made to the printer and its answer awaited; if none comes, a brand-new session is opened.
"""
import logging
import threading
import time

from . import printers
from .state import ACTIVE_STATES

PROBE_AFTER = 60            # s of silence before the printer is asked for a full report
PROBE_EVERY = 30
PRINTER_SILENT = 120        # s without a report: the printer counts as not answering
RECONNECT_AFTER = 150       # s of silence before the connection is reopened...
RECONNECT_EVERY = 60        # ...at most this often
LINK_CHECK_EVERY = {"printing": 300, "idle": 900}   # s between round-trip checks, even while reports flow
PRINTER_ALERT_AFTER = 180   # s unreachable during a print before the owner is told
CAMERA_ALERT_AFTER = 180    # s a camera has been failing during a print before the owner is told
WATCHER_STALLED = 600       # s without a tick: the watcher counts as stopped (one Claude look can take 3 x 120 s with retries, plus a file download)
WATCHER_ALERT_EVERY = 600   # a watcher that keeps dying is restarted each time but announced this rarely
CAMERA_STALE = 120          # s: a running camera whose newest picture is older than this has stalled
CAMERA_PROBE_EVERY = 60     # s between attempts to get a picture from a failing camera during a print
FIRMWARE_RETRY = 300        # s between attempts to read the firmware version while it is still unknown...
FIRMWARE_TRIES = 5          # ...and how many attempts in all (a printer that never answers is left alone)

log = logging.getLogger(__name__)
CAMERA_NAMES = {"printer": "printer camera", "webcam": "webcam"}
RANK = {"ok": 0, "warn": 1, "bad": 2}


def _camera_name(name: str) -> str:
    return CAMERA_NAMES.get(name, f"{name} camera")


class Health:
    def __init__(self, printer, feeds: dict, watch=None, now=time.monotonic):
        self.printer, self.feeds, self.watch, self.now = printer, feeds, watch, now
        self.started = now()

    def printer_age(self) -> float:
        """Seconds since the printer last reported (or, if it never has, since this started)."""
        last = getattr(self.printer, "last_report", 0.0)
        return self.now() - (last or self.started)

    def snapshot(self) -> dict:
        problems, level = [], "ok"

        def worse(to: str, text: str) -> None:
            nonlocal level
            if RANK[to] > RANK[level]:
                level = to
            problems.append((RANK[to], text))

        age = self.printer_age()
        never = not getattr(self.printer, "last_report", 0.0)
        if never and age <= PRINTER_SILENT:
            printer = {"ok": None, "age": None, "text": "connecting"}
            worse("warn", "The printer hasn't answered yet.")
        elif age > PRINTER_SILENT:
            printer = {"ok": False, "age": int(age), "text": f"no report for {int(age // 60)} min"}
            worse("bad", "The printer isn't answering.")
        else:
            printer = {"ok": True, "age": int(age), "text": "connected"}

        cameras = {}
        for name, feed in self.feeds.items():
            got = feed.status()
            if not got.get("running", True):
                # nobody is looking, so the feed is closed: whatever it last said is history
                cameras[name] = {"ok": None, "age": None, "error": None, "text": "not in use"}
            elif got["error"]:
                cameras[name] = {"ok": False, "age": got["age"], "error": got["error"], "text": got["error"]}
                worse("warn", f"The {_camera_name(name)} isn't sending pictures.")
            elif got["age"] is not None and got["age"] > CAMERA_STALE:
                text = f"no picture for {int(got['age'])} s"
                cameras[name] = {"ok": False, "age": int(got["age"]), "error": text, "text": text}
                worse("warn", f"The {_camera_name(name)} isn't sending pictures.")
            elif got["age"] is None:
                cameras[name] = {"ok": None, "age": None, "error": None, "text": "not in use"}
            else:
                cameras[name] = {"ok": True, "age": int(got["age"]), "error": None, "text": "working"}

        if self.watch is None:
            watcher = {"ok": None, "enabled": None, "age": None, "text": "not running"}
        else:
            beat = self.watch.heartbeat()
            enabled = bool(self.watch.enabled)
            stopped = not beat["alive"] or (beat["age"] is not None and beat["age"] > WATCHER_STALLED)
            if not enabled:
                watcher = {"ok": None, "enabled": False, "age": beat["age"], "text": "switched off"}
                worse("warn", "The watcher is switched off.")
            elif stopped:
                watcher = {"ok": False, "enabled": True, "age": beat["age"], "text": "stopped checking"}
                worse("bad", "The watcher has stopped checking.")
            else:
                watcher = {"ok": True, "enabled": True, "age": beat["age"], "text": "checking"}
        known = getattr(self.printer, "known_firmware", None)
        version = known() if known else None
        model = getattr(self.printer, "model", printers.A1)
        newer = printers.has_authorization_control(model, version)
        if newer:
            firmware = {"ok": False, "version": version,
                        "text": f"{version}: may refuse start, pause and stop; last version without this: "
                                f"{model.last_open_firmware}. See docs/firmware.md"}
            worse("warn", f"Firmware {version} may refuse pause, stop and start from other software.")
        else:       # None: not read yet, or not a version number: nothing to say
            firmware = {"ok": None if newer is None else True, "version": version if newer is not None else None,
                        "text": version if newer is not None else "unknown"}
        worst = max(problems, key=lambda p: p[0])[1] if problems else ""
        return {"level": level, "summary": worst, "printer": printer, "cameras": cameras, "watcher": watcher,
                "firmware": firmware}


class Supervisor:
    def __init__(self, health: Health, notify, now=time.time):
        self.health, self.notify, self.now = health, notify, now
        self._flags: set = set()
        self._camera_since: dict = {}
        self._last_probe = self._last_reconnect = 0.0
        self._restarted = False
        self._watcher_alerted = -1e9
        self._camera_probed: dict = {}
        self._last_link_check = None
        self._firmware_tried, self._firmware_asked = -1e9, 0

    def _say(self, text: str) -> None:
        try:
            self.notify(text)
        except Exception as e:      # an alert that can't be delivered must not stop the checks
            print(f"health alert: {e}", flush=True)

    def _printing(self) -> bool:
        """Whether the last thing the printer said was that a print is on. Never asks it: during an
        outage asking would fail, and that is exactly when this answer is needed."""
        try:
            return self.health.printer.known_state().get("gcode_state") in ACTIVE_STATES
        except Exception:
            return False

    def check(self) -> None:
        for step in (self._printer, self._link, self._watcher, self._cameras, self._firmware):
            try:
                step()
            except Exception as e:      # supervision itself must never be what stops
                print(f"health check: {e}", flush=True)

    def _printer(self) -> None:
        h, now = self.health, self.now()
        age = h.printer_age()
        if age > PROBE_AFTER and now - self._last_probe >= PROBE_EVERY:
            self._last_probe = now
            try:
                h.printer.snapshot_state(max_age=0, timeout=6)      # asks for a full report
            except Exception:
                pass
            age = h.printer_age()
        if age > RECONNECT_AFTER and now - self._last_reconnect >= RECONNECT_EVERY:
            self._last_reconnect = now
            try:
                h.printer.reconnect()
            except Exception as e:
                print(f"reconnect: {e}", flush=True)
        if age > PRINTER_ALERT_AFTER and self._printing() and "printer" not in self._flags:
            self._flags.add("printer")
            self._say("I can't reach the printer, so nothing is watching your print right now. "
                      "I keep trying to reconnect and will say when it is back.")
        elif age <= PRINTER_SILENT and "printer" in self._flags:
            self._flags.discard("printer")
            self._say("The printer has reconnected and the watcher can see the print again.")

    def _link(self) -> None:
        h, now = self.health, self.now()
        printing = self._printing()
        every = LINK_CHECK_EVERY["printing" if printing else "idle"]
        if self._last_link_check is None:
            self._last_link_check = now       # the service just started with a fresh session: first check a full interval on
            return
        if now - self._last_link_check < every:
            return
        self._last_link_check = now
        if h.printer_age() > PRINTER_SILENT:
            return                              # reports have stopped: _printer is already on it
        ok = h.printer.link_check()
        if not ok:
            log.warning("Printer link check failed while reports flow; opening a fresh session.")
            h.printer.fresh_session()
            ok = h.printer.link_check()
        if ok:
            if "link" in self._flags:
                self._flags.discard("link")
                self._say("Commands reach the printer again.")
        elif printing and "link" not in self._flags:
            self._flags.add("link")
            self._say("The printer is sending updates but not answering my requests, even after "
                      "reconnecting, so commands like pause may not reach it. I keep checking and will say "
                      "when that is fixed.")

    def _watcher(self) -> None:
        h = self.health
        if h.watch is None:
            return
        ok = h.snapshot()["watcher"]["ok"]
        now = self.now()
        if ok is False:
            restarted = False
            if not h.watch.heartbeat()["alive"]:       # a dead loop is restarted at every check
                try:
                    h.watch.restart()
                    restarted = True
                except Exception as e:
                    print(f"watcher restart: {e}", flush=True)
            first = "watcher" not in self._flags
            self._flags.add("watcher")
            if first:
                self._restarted = restarted
            elif restarted:
                self._restarted = True
            if now - self._watcher_alerted >= WATCHER_ALERT_EVERY:    # a crash loop is one message per 10 min
                self._watcher_alerted = now
                self._say("The watcher stopped checking your print. " + (
                    "I restarted it." if self._restarted else
                    "It is not checking right now and I can't restart it from here: restart the service "
                    "if it stays that way."))
            elif first:
                self._restarted = True                  # a flap we did not announce: no "back" message either
        elif "watcher" in self._flags:
            self._flags.discard("watcher")
            if not self._restarted:         # a restart was already announced with the alert
                self._say("The watcher is back and checking your print again.")

    def _cameras(self) -> None:
        h, now, printing = self.health, self.now(), self._printing()
        if not printing:
            self._camera_since.clear()          # outside a print a camera problem is not the watcher's blindness
        for name, got in h.snapshot()["cameras"].items():
            key = "camera:" + name
            if got["ok"] is False and printing:
                since = self._camera_since.setdefault(name, now)
                if now - self._camera_probed.get(name, -1e9) >= CAMERA_PROBE_EVERY:
                    self._camera_probed[name] = now       # try for a picture: an old error may be stale
                    try:
                        h.feeds[name].frame(timeout=6)
                    except Exception:
                        pass
                    got = h.snapshot()["cameras"][name]
                    if got["ok"] is not False:
                        self._camera_since.pop(name, None)
                        continue
                if now - since >= CAMERA_ALERT_AFTER and key not in self._flags:
                    self._flags.add(key)
                    self._say(f"The {_camera_name(name)} hasn't sent a picture for {int((now - since) // 60)} "
                              "minutes, so the watcher is partly blind.")
            elif got["ok"] is not False:
                self._camera_since.pop(name, None)
                if key in self._flags:
                    self._flags.discard(key)
                    self._say(f"The {_camera_name(name)} is working again.")

    def _firmware(self) -> None:
        """Read the printer's firmware version once it is talking, so the dashboard can warn about firmware
        that refuses other software. One small request, repeated only while the version is still unknown."""
        h, now = self.health, self.now()
        ask, known = getattr(h.printer, "read_firmware", None), getattr(h.printer, "known_firmware", None)
        if ask is None or known is None or known() is not None:
            return
        if not getattr(h.printer, "last_report", 0.0) or h.printer_age() > PRINTER_SILENT:
            return
        if self._firmware_asked >= FIRMWARE_TRIES or now - self._firmware_tried < FIRMWARE_RETRY:
            return
        self._firmware_tried, self._firmware_asked = now, self._firmware_asked + 1
        ask()

    def run_forever(self, every: float = 15.0) -> None:
        def loop():
            while True:
                self.check()
                time.sleep(every)
        threading.Thread(target=loop, daemon=True).start()
