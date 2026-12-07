"""Talks to a Bambu Lab printer (an A1 or a P1S, see printers.py) over the home network: MQTT for status and
commands (port 8883), the built-in camera (port 6000), and FTPS for files (port 990). All three use the user `bblp`
and the printer's access code. The printer's certificate is self-signed by Bambu, so it can't be
verified against public CAs; the connection is still encrypted and never leaves the LAN.

Needs firmware without Bambu's authorization control, or LAN-only mode with Developer Mode on: with it the
printer rejects pause/stop/start from anything but Bambu's own apps (err_code 84033543). The control starts at
each model's `auth_firmware` in printers.py (A1: 01.05.00.00; P1S: 01.08.02.00, from forum reports, not Bambu).
Verified on an A1 with 01.04.00.00; the P1S is expected to behave the same and has not been tried.
"""
import contextlib
import json
import logging
import socket
import ssl
import struct
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from . import ams, printers
from . import state as st
from .procutil import no_window

USER = "bblp"
MAX_FRAME = 8 * 1024 * 1024  # a camera frame is ~150 KB; anything huge is a corrupt header
log = logging.getLogger(__name__)
# Nozzle range the printer is given for an external spool whose label doesn't say, by tray type.
FILAMENT_NOZZLE = {"PLA": (190, 230), "PETG": (220, 260), "TPU": (200, 240), "ABS": (240, 270),
                   "ASA": (240, 270), "PLA-CF": (190, 230), "PETG-CF": (220, 260)}
NOTED = ("PAUSE", "FINISH", "FAILED")   # states whose every entry the printer object records
# What the printer says when it refuses a command from third-party software (found on an A1, 01.05+).
AUTH_ERROR = 84033543


def authorization_help(model: printers.PrinterModel) -> str:
    """What to do when the printer refuses a command for authorization: the two ways out, for this model."""
    return (f"The printer's firmware only accepts start, pause and stop from other software with authorization "
            f"control off. Either (a) put the printer back on firmware {model.last_open_firmware}, the last "
            "version without it, so Bambu Handy keeps working: copy that firmware to the SD card and update "
            "from there (Bambu's wiki, \"Firmware update from SD card\"); or (b) turn on LAN-only mode and "
            "Developer Mode on the printer (Settings > WLAN/Network), which disconnects Bambu Handy and the cloud.")


def firmware_warning(model: printers.PrinterModel, version) -> str | None:
    """A warning for a printer whose firmware has authorization control, else None (also for a version that
    isn't known or isn't a Bambu version number)."""
    if not printers.has_authorization_control(model, version):
        return None
    return (f"Firmware {version.strip()} is newer than {model.last_open_firmware}, the last without "
            f"authorization control: this {model.key} may refuse pause, stop and start from other software "
            f"unless LAN-only mode with Developer Mode is on, or it is put back on {model.last_open_firmware}.")


class PrinterError(Exception):
    """The printer refused or didn't answer. The message is safe to show the user."""


class NoAnswer(PrinterError):
    """The command went out but no answer came: it may or may not have arrived, so only the
    printer's state can tell whether it took effect."""


def _insecure_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def read_camera_frame(recv) -> bytes:
    """Read one JPEG from the camera stream. `recv(n)` returns up to n bytes, b"" at end.
    Each frame is a 16-byte header (payload size as a little-endian uint32 first) then the JPEG."""
    def exactly(n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = recv(n - len(buf))
            if not chunk:
                raise PrinterError("The camera closed the connection (wrong access code, or busy).")
            buf += chunk
        return buf

    size = struct.unpack("<I", exactly(16)[:4])[0]
    if not 0 < size <= MAX_FRAME:
        raise PrinterError(f"The camera sent a bad frame header (size {size}).")
    image = exactly(size)
    if image[:2] != b"\xff\xd8" or image[-2:] != b"\xff\xd9":
        raise PrinterError("The camera sent something that isn't a JPEG.")
    return image


class Printer:
    def __init__(self, ip: str, serial: str, access_code: str, start_url: str = "file:///sdcard/",
                 model: printers.PrinterModel = printers.A1):
        self.ip, self.serial, self.access_code, self.start_url = ip, serial, access_code, start_url
        self.model = model
        self._firmware: str | None = None      # read_firmware's answer, kept once it is a real version number
        self.state: dict = {}
        self.last_report = 0.0
        self.layer_clock = st.LayerClock()      # when the current layer began (the printer won't say)
        self._lock = threading.Lock()
        self._full = threading.Event()
        self._ready = threading.Event()  # connected AND subscribed, so replies can't be missed
        self._replies: dict[str, dict] = {}
        self._awaiting: set[str] = set()      # sequence ids of our own commands still waiting for a reply
        self._reply_ready = threading.Condition()
        self._seq = int(time.time()) % 100000 * 10
        self._client = None
        # Each time a report moves the printer into PAUSE, FINISH or FAILED, as it happens: the
        # watcher looks only every few seconds, and a state can come and go in between.
        self.entries: deque = deque(maxlen=20)
        self._entered = 0

    # ---------- MQTT ----------

    def connect(self) -> None:
        import paho.mqtt.client as mqtt
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        client.username_pw_set(USER, self.access_code)
        client.tls_set_context(_insecure_context())
        client.on_connect = self._on_connect
        client.on_subscribe = lambda *a: self._ready.set()
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.reconnect_delay_set(1, 30)
        client.connect_async(self.ip, 8883, 60)
        client.loop_start()
        self._client = client

    def close(self) -> None:
        """Stop the MQTT loop and disconnect (a short-lived connection, such as the setup page's test)."""
        client, self._client = self._client, None
        if client is not None:
            try:
                client.disconnect()       # first, so the socket is closed rather than left to the garbage collector
                client.loop_stop()
            except Exception:
                pass

    def reconnect(self) -> None:
        """Nudge a connection that is up but has gone silent (a half-open socket) by shutting its
        socket down, so paho's own loop thread notices and reconnects. Never calls paho's
        `reconnect()` from here: that races the loop thread, and could throw away a command (a
        pause) it had just queued. A connection paho already knows is down is left alone."""
        client = self._client
        if client is None:
            return
        try:
            if client.is_connected():
                client.socket().shutdown(socket.SHUT_RDWR)
        except Exception as e:
            log.warning("Couldn't nudge the printer connection, paho will keep trying: %r", e)

    def fresh_session(self, timeout: float = 20.0) -> bool:
        """Force a brand-new MQTT session even though paho thinks this one is up. A session can go
        one-way (reports keep arriving, our requests go unanswered), which `reconnect()`'s silence
        test never catches. Shuts the socket down like `reconnect()` does and lets paho's loop thread
        redo the connection and the subscription; never calls paho's `reconnect()` (it races that
        thread and could drop a queued command). True once subscribed again within `timeout`."""
        client = self._client
        if client is None:
            return False
        try:
            if client.is_connected():
                self._ready.clear()        # held until the new session is subscribed: nothing goes out meanwhile
                self._full.clear()
                client.socket().shutdown(socket.SHUT_RDWR)
        except Exception as e:
            log.warning("Couldn't start a fresh printer session: %r", e)
            return False
        ok = self._ready.wait(timeout)
        log.warning("Fresh MQTT session to the printer: %s", "ready again" if ok else f"not ready after {timeout:.0f} s")
        return ok

    def link_check(self, timeout: float = 6.0) -> bool:
        """Whether our requests are being handled, not just whether reports arrive: asks for a full
        report and waits for it. Never raises."""
        try:
            self._full.clear()
            self._publish({"pushing": {"sequence_id": "0", "command": "pushall"}})
            ok = self._full.wait(timeout)
        except Exception as e:
            log.warning("Printer link check failed: %r", e)
            return False
        (log.info if ok else log.warning)("Printer link check: %s", "answered" if ok else "no answer to pushall")
        return ok

    def known_firmware(self) -> str | None:
        """The firmware version read_firmware found, or None. Never waits and never asks the printer."""
        return self._firmware

    def read_firmware(self, timeout: float = 6.0) -> str | None:
        """The printer's firmware version, from one `get_version` request (OpenBambuAPI's mqtt.md: the reply's
        `module` list has the main firmware as the module named "ota"). Asked once, then remembered. None
        when it can't be had; never raises."""
        if self._firmware:
            return self._firmware
        try:
            modules = self.command("info", {"command": "get_version"}, timeout=timeout).get("module")
            ota = next(m for m in modules if isinstance(m, dict) and m.get("name") == "ota")
            version = ota.get("sw_ver")
            if printers._firmware_key(version) is None:
                return None
            self._firmware = version.strip()
        except Exception as e:      # not a list, no "ota", a refusal, no answer: the version is just unknown
            log.info("Couldn't read the printer's firmware version: %r", e)
        return self._firmware

    def known_state(self) -> dict:
        """A copy of the last state the printer reported. Never waits and never asks the printer."""
        with self._lock:
            return json.loads(json.dumps(self.state))

    def _on_connect(self, client, userdata, flags, reason_code, properties=None) -> None:
        client.subscribe(f"device/{self.serial}/report")

    def _on_disconnect(self, *args) -> None:
        # Whatever the printer reported while we were away is lost (it sends only changes), so
        # after a reconnect the next status read asks for everything: a job may have started.
        self._ready.clear()
        self._full.clear()

    def _on_message(self, client, userdata, message) -> None:
        # paho re-raises an exception from this callback and its network thread ends with it:
        # one report that can't be read must not end every report after it.
        try:
            self.handle_report(json.loads(message.payload))
        except Exception as e:
            log.warning("Ignored a printer report that couldn't be handled: %r", e)

    def _publish(self, payload: dict, wait: float = 10.0) -> None:
        # A command sent before the report subscription is live gets an answer nobody hears.
        if self._client is None or not self._ready.wait(wait):
            raise PrinterError("Can't reach the printer. Is it on and on Wi-Fi?")
        self._client.publish(f"device/{self.serial}/request", json.dumps(payload))

    def handle_report(self, message: dict) -> None:
        """Every message from the printer lands here: status goes into `state`, command replies
        are parked by sequence id for `command` to pick up."""
        for section, body in message.items():
            if not isinstance(body, dict):
                continue
            command = body.get("command")
            if section == "print" and command in (None, "push_status"):
                with self._lock:
                    before = self.state.get("gcode_state")
                    forgot = st.starts_new_job(self.state, body)
                    st.merge(self.state, body)
                    after = self.state.get("gcode_state")
                    if before is not None and after != before and after in NOTED:
                        self._entered += 1
                        self.entries.append({"n": self._entered, "state": after,
                                             "job": self.state.get("subtask_name") or None,
                                             "print_error": self.state.get("print_error") or 0,
                                             "alerts": st.hms_codes(self.state)})
                    self.last_report = time.monotonic()
                    self.layer_clock.observe(self.state.get("layer_num"), self.state.get("gcode_state"))
                # A new job dropped the last one's progress, and deltas resend only what changed,
                # so the next status read asks for everything, unless this report carried it.
                if st.is_full_report(body) and (not forgot or st.refills_job(body)):
                    self._full.set()
                elif forgot:
                    self._full.clear()
            elif "sequence_id" in body:
                with self._reply_ready:
                    if str(body["sequence_id"]) in self._awaiting:    # other apps' replies are not ours to keep
                        self._replies[str(body["sequence_id"])] = body
                        self._reply_ready.notify_all()

    def command(self, section: str, body: dict, timeout: float = 6.0) -> dict:
        """Send one command and wait for the printer's own answer to it. Raises if the printer
        refuses or stays silent, so a caller never reports success it didn't see."""
        with self._reply_ready:
            self._seq += 1
            seq = str(self._seq)
            self._awaiting.add(seq)
        try:
            self._publish({section: {"sequence_id": seq, **body}})
            deadline = time.time() + timeout
            with self._reply_ready:
                while seq not in self._replies:
                    left = deadline - time.time()
                    if left <= 0:
                        log.warning("No answer to '%s' (sequence %s) after %.0f s", body.get("command"), seq, timeout)
                        raise NoAnswer(f"The printer didn't answer '{body.get('command')}'.")
                    self._reply_ready.wait(left)
                reply = self._replies.pop(seq)
        finally:
            with self._reply_ready:
                self._awaiting.discard(seq)
                self._replies.pop(seq, None)
        if reply.get("err_code") == AUTH_ERROR or "authoriz" in str(reply.get("reason") or "").lower():
            raise PrinterError(f"The printer's firmware blocked '{body.get('command')}' (authorization control). "
                               + authorization_help(self.model))
        if reply.get("result", "success") != "success" or reply.get("err_code"):
            raise PrinterError(f"The printer refused '{body.get('command')}': "
                               f"{reply.get('reason') or reply.get('err_code')}.")
        return reply

    def snapshot_state(self, max_age: float = 30.0, timeout: float = 8.0) -> dict:
        """A copy of the current state, refreshed if it's stale. Raises when the printer can't
        be reached, so stale data is never passed off as current."""
        if time.monotonic() - self.last_report > max_age or not self._full.is_set():
            self._full.clear()
            self._publish({"pushing": {"sequence_id": "0", "command": "pushall"}})
            if not self._full.wait(timeout):
                raise PrinterError("No status from the printer. Is it on and on Wi-Fi?")
        with self._lock:
            return json.loads(json.dumps(self.state))

    def seconds_into_layer(self) -> float | None:
        """Seconds of printing on the current layer, timed from the reports; None if unknown."""
        with self._lock:
            return self.layer_clock.seconds()

    def entered_since(self, n: int) -> list[dict]:
        """The recorded entries into PAUSE, FINISH or FAILED after entry number `n`, oldest first:
        {"n", "state", "job", "print_error", "alerts"}."""
        with self._lock:
            return [dict(e) for e in self.entries if e["n"] > n]

    # ---------- commands ----------

    def pause(self) -> None:
        self.command("print", {"command": "pause"})

    def resume(self) -> None:
        self.command("print", {"command": "resume"})

    def stop(self) -> None:
        self.command("print", {"command": "stop"})

    def set_light(self, on: bool) -> None:
        self.command("system", {"command": "ledctrl", "led_node": "chamber_light",
                                "led_mode": "on" if on else "off", "led_on_time": 500,
                                "led_off_time": 500, "loop_times": 0, "interval_time": 0})

    def set_speed(self, level: int) -> None:
        """The print's speed level: 1 silent, 2 standard, 3 sport, 4 ludicrous (OpenBambuAPI
        print.print_speed). Takes effect on the running print."""
        if level not in (1, 2, 3, 4):
            raise PrinterError("The speed level must be 1 to 4.")
        self.command("print", {"command": "print_speed", "param": str(level)})

    def set_external_filament(self, tray_type: str, color: str, nozzle_min=None, nozzle_max=None,
                              tray_info_idx: str = "", settle: float = 1.0) -> str:
        """Tell the printer what is on its external spool: set_tray_filament for the slot "Ext"."""
        return self.set_tray_filament(ams.EXT, tray_type, color, nozzle_min, nozzle_max, tray_info_idx, settle)

    def set_tray_filament(self, slot: str, tray_type: str, color: str, nozzle_min=None, nozzle_max=None,
                          tray_info_idx: str = "", settle: float = 1.0) -> str:
        """Tell the printer what is in a slot, "Ext" (the external spool) or an AMS slot "A1".."D4" as its screen
        names them, then read its state back. The keys and ids are from OpenBambuAPI's print.ams_filament_setting,
        ha-bambulab, bambulabs_api (ams_id 255, tray_id 254 = the external spool) and Bambu Studio's
        DeviceManager.cpp command_ams_filament_settings (an AMS slot: ams_id = the unit, 0-3, tray_id = the slot
        inside it, 0-3). The external spool was confirmed on an A1 (firmware 01.04, 2026-12-03: vt_tray reported
        the values sent after a pushall; it returns the nozzle temperatures as strings); an AMS slot is built from
        those sources and not yet tried on a P1S.
        The printer may not echo a reply, so a missing one is settled by the state: it must show the new type and
        colour. After a reply a mismatch is only a warning; after silence it is an error."""
        label = ams.normalise(slot)
        if label is None:
            raise PrinterError(f"{slot!r} isn't a slot name. Use A1 to D4 (the unit's letter and the slot's number on "
                               "the printer's screen), or Ext for the external spool.")
        rgb = str(color or "").lstrip("#").upper()
        if len(rgb) != 6 or any(c not in "0123456789ABCDEF" for c in rgb):
            raise PrinterError("The spool's colour must be like #RRGGBB.")
        if label != ams.EXT:
            if not self.model.ams:
                raise PrinterError(f"The {self.model.key} has no AMS, so slot {label} can't be set. Use Ext, the external spool.")
            if label not in {s["slot"] for s in st.ams_slots(self.snapshot_state())}:
                raise PrinterError(f"The printer reports no AMS unit {label[0]}, so slot {label} can't be set.")
        low, high = FILAMENT_NOZZLE.get(tray_type, (190, 240))
        lo, hi = int(nozzle_min or low), int(nozzle_max or high)
        ams_id, tray_id = (255, 254) if label == ams.EXT else (ord(label[0]) - 65, int(label[1]) - 1)
        body = {"command": "ams_filament_setting", "ams_id": ams_id, "tray_id": tray_id, "tray_info_idx": tray_info_idx or "",
                "tray_color": rgb + "FF", "nozzle_temp_min": lo, "nozzle_temp_max": hi, "tray_type": tray_type,
                "setting_id": ""}
        answered = True
        try:
            self.command("print", body)
        except NoAnswer:
            answered = False

        def matches() -> bool:
            fresh = self.snapshot_state(max_age=0)
            if label == ams.EXT:
                seen = st.spool(fresh)
            else:
                seen = next((s for s in st.ams_slots(fresh) if s["slot"] == label and not s["empty"] and s["type"]), None)
            return bool(seen) and seen["type"].upper() == tray_type.upper() and seen["color"] == f"#{rgb}"
        confirmed = False
        for attempt in range(3):
            try:
                confirmed = matches()
            except PrinterError:
                if answered:
                    break               # the reply stands; only the read-back failed
                raise PrinterError("The filament setting was sent, but the printer didn't confirm it "
                                   "(it didn't answer and its state couldn't be read).") from None
            if confirmed:
                break
            if attempt < 2:
                time.sleep(settle)
        where = "the external spool" if label == ams.EXT else f"slot {label}"
        done = f"Set {where} to {tray_type}, #{rgb}, {lo}-{hi} C."
        if confirmed:
            return done
        if not answered:
            raise PrinterError("The filament setting was sent, but the printer didn't confirm it: "
                               f"{'its spool' if label == ams.EXT else 'its slot ' + label} still shows something else. Check its screen.")
        return done + " The printer's state hasn't shown the change yet: check its screen."

    def gcode(self, line: str) -> None:
        """Run one line of G-code (OpenBambuAPI print.gcode_line). Callers choose the line; none
        comes from a user's text."""
        self.command("print", {"command": "gcode_line", "param": line.strip() + "\n"})

    def forget_job(self) -> None:
        """Drop the last job's progress from the known state (not its error: that is still the
        printer's until a new job prepares); the next status read asks for everything."""
        with self._lock:
            st.forget_job(self.state)
        self._full.clear()

    def start_print(self, filename: str, plate: int = 1, bed_leveling: bool = True, flow_cali: bool = False,
                    timelapse: bool = False, use_ams: bool = False, ams_mapping=None) -> None:
        """Start a sliced .gcode.3mf that is already on the printer's SD card. The answer only says
        the printer heard; whether it begins shows in the state afterwards. The three switches are
        Bambu Studio's print-dialog options: bed leveling is ON unless the owner turns it off, flow
        calibration and timelapse are OFF unless the owner turns them on. A model with no flow calibration
        (printers.py) refuses it. With `use_ams` the job prints from AMS slots: `ams_mapping` is Bambu Studio's
        list, one number per project filament (unit*4 + slot, -1 for a filament the plate doesn't use), as
        ams.choose makes it; without it the job prints from the external spool and nothing is mapped."""
        if flow_cali and not self.model.flow_calibration:
            raise PrinterError(f"The {self.model.key} has no flow calibration option, so it can't be switched on.")
        mapping_fields = self._mapping_fields(use_ams, ams_mapping)
        # Before sending: a report of the new job may arrive before the answer does.
        self.forget_job()
        # Keys checked 2026-11-12 against OpenBambuAPI mqtt.md (print.project_file), which lists
        # all of these but spells the levelling key "bed_levelling". ha-bambulab, bambulabs_api
        # and bambu-printer-manager send "bed_leveling", the name Bambu Studio gives the option
        # (SelectMachine.cpp; Studio's MQTT message itself is built in Bambu's closed network
        # plugin). Which one firmware 01.04 reads is unconfirmed (the one real print so far went
        # out with "bed_levelling"), so both are sent; the printer ignores keys it doesn't know.
        # TO CONFIRM on the next print: the levelling stage appears on the printer's screen.
        # Bambu Studio's print dialog (SelectMachine.cpp, on_send_print and update_select_layout)
        # defaults bed leveling and flow dynamics calibration to on, timelapse to off. Here all three
        # are this program's own switches: leveling defaults ON, flow calibration and timelapse OFF.
        # With leveling off the printer uses the mesh it already has. vibration_cali is always false. Studio passes layer_inspect true, which the A1 can't do
        # (printers/N2S.json and C12.json: support_first_layer_inspect false), so false here. bed_type "auto"
        # is OpenBambuAPI's value for local prints; Studio passes the plate ("textured_plate").
        # Without use_ams the filament is the external spool: use_ams false and nothing mapped (the A1's payload
        # since the first print, byte for byte). With it, the mapping follows Bambu Studio (SelectMachine.cpp,
        # get_ams_mapping_result): ams_mapping is a list indexed by project filament holding the tray number
        # unit*4 + slot, -1 for an unused filament; Studio also sends ams_mapping2 (the same as {ams_id, slot_id}
        # pairs). The P1S on 01.08 isn't known to need ams_mapping2 (the H2 firmware does; bambu-printer-manager's
        # protocol reference sends both to P1 printers too); it is sent because Studio sends it and a printer
        # ignores keys it doesn't know. OpenBambuAPI's mqtt.md describes a "reverse", 5-element right-aligned list:
        # Studio's source indexes by project filament, which is what is followed here.
        self.command("print", {
            "command": "project_file", "param": f"Metadata/plate_{plate}.gcode",
            "url": f"{self.start_url}{filename}", "subtask_name": st.job_name(filename),
            "file": "", "md5": "", "project_id": "0", "profile_id": "0", "task_id": "0",
            "subtask_id": "0", "bed_type": "auto", "timelapse": bool(timelapse),
            "bed_leveling": bool(bed_leveling), "bed_levelling": bool(bed_leveling), "flow_cali": bool(flow_cali),
            "vibration_cali": False, "layer_inspect": False, **mapping_fields,
        }, timeout=15.0)

    def _mapping_fields(self, use_ams: bool, ams_mapping) -> dict:
        """The use_ams and ams_mapping keys of a start: today's pair when nothing is mapped, else the list (and its
        ams_mapping2). Refused for a mapping that can't be right: a wrong one makes the printer pause or print the
        wrong filament."""
        if not use_ams:
            if ams_mapping not in (None, "", []):
                raise PrinterError("An AMS mapping was given but use_ams is off: nothing would be mapped.")
            return {"use_ams": False, "ams_mapping": ""}
        if not self.model.ams:
            raise PrinterError(f"The {self.model.key} has no AMS, so a job can't be started from one.")
        ok = (isinstance(ams_mapping, (list, tuple)) and ams_mapping
              and all(isinstance(n, int) and not isinstance(n, bool) and -1 <= n < 16 for n in ams_mapping)
              and any(n >= 0 for n in ams_mapping))
        if not ok:
            raise PrinterError("The AMS mapping must be a list with a slot number (0-15) for each filament the plate "
                               "uses and -1 for the others.")
        return {"use_ams": True, "ams_mapping": list(ams_mapping), "ams_mapping2": ams.mapping2(list(ams_mapping))}

    # ---------- camera ----------

    @contextlib.contextmanager
    def open_camera(self, timeout: float = 10.0):
        """A live camera connection; yields the `recv` to hand to read_camera_frame repeatedly."""
        auth = (struct.pack("<IIII", 0x40, 0x3000, 0, 0) + USER.encode().ljust(32, b"\0")
                + self.access_code.encode().ljust(32, b"\0"))
        try:
            with socket.create_connection((self.ip, 6000), timeout=timeout) as raw:
                with _insecure_context().wrap_socket(raw) as sock:
                    sock.sendall(auth)
                    yield sock.recv
        except OSError as e:
            raise PrinterError(f"Couldn't reach the printer's camera: {e}.") from e

    def snapshot(self) -> bytes:
        """One JPEG from the built-in camera, on its own short-lived connection."""
        with self.open_camera() as recv:
            return read_camera_frame(recv)

    # ---------- files (FTPS, via curl because Python's ftplib can't reuse the TLS session
    # the printer requires on the data connection) ----------

    def _curl(self, lines: list[str], timeout: float) -> str:
        config = "\n".join([f'user = "{USER}:{self.access_code}"', "insecure", "silent",
                            "show-error", *lines]) + "\n"
        try:
            done = subprocess.run(["curl", "-K", "-"], input=config, capture_output=True,
                                  text=True, timeout=timeout, **no_window())
        except (OSError, subprocess.TimeoutExpired) as e:
            raise PrinterError(f"File transfer to the printer failed: {e}.") from e
        if done.returncode != 0:
            raise PrinterError(f"File transfer to the printer failed: {done.stderr.strip()}.")
        return done.stdout

    def list_files(self, folder: str = "") -> list[str]:
        folder = folder.strip("/")
        path = f"{folder}/" if folder else ""
        out = self._curl([f'url = "ftps://{self.ip}:990/{path}"', "list-only"], timeout=30)
        return [line for line in out.splitlines() if line]

    def download(self, remote: str, local: Path) -> None:
        """Copy one file off the SD card. The name is percent-encoded, so nothing in it can add
        lines to curl's config."""
        from urllib.parse import quote
        self._curl([f'url = "ftps://{self.ip}:990/{quote(remote.lstrip("/"), safe="/")}"',
                    f'output = "{local}"', "max-filesize = 300M"], timeout=120)

    @staticmethod
    def _plain_name(name: str) -> str:
        """A file name that can sit inside a curl config line and an FTP command: letters, digits and
        a few punctuation marks, no path, no quotes, no line breaks."""
        ok = " ._-()+&[]#@!'"
        if not name or len(name) > 200 or name[0] in ".-" or not all(c.isalnum() or c in ok for c in name):
            raise PrinterError(f"{name[:40]!r} isn't a plain file name.")
        return name

    def delete_file(self, name: str) -> None:
        """Delete one file in the card's top folder (an FTP DELE)."""
        self._curl([f'url = "ftps://{self.ip}:990/"', f'quote = "DELE {self._plain_name(name)}"', "list-only"],
                   timeout=30)

    def rename_file(self, old: str, new: str) -> None:
        """Rename one file in the card's top folder (an FTP RNFR then RNTO)."""
        self._curl([f'url = "ftps://{self.ip}:990/"', f'quote = "RNFR {self._plain_name(old)}"',
                    f'quote = "RNTO {self._plain_name(new)}"', "list-only"], timeout=30)

    def upload(self, local: Path, remote_name: str) -> None:
        self._curl([f'url = "ftps://{self.ip}:990/{remote_name}"', f'upload-file = "{local}"'],
                   timeout=600)
