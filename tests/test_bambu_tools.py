"""The printer client and the tools, against a fake printer link (no network)."""
import json
import os
import struct
import threading

import pytest

from printer_control import bambu, slicer, tools
from test_preflight import GENERIC_START, sliced

JPEG = b"\xff\xd8" + b"x" * 500 + b"\xff\xd9"
FULL = {"gcode_state": "IDLE", "nozzle_temper": 25.0, "mc_percent": 0, "bed_temper": 24.0}


def feeder(data: bytes, chunk: int = 7):
    """A recv() that hands the data out in small pieces, the way a socket does."""
    pos = [0]

    def recv(n):
        piece = data[pos[0]:pos[0] + min(n, chunk)]
        pos[0] += len(piece)
        return piece
    return recv


def frame(payload: bytes) -> bytes:
    return struct.pack("<IIII", len(payload), 0, 1, 0) + payload


# ---------- camera ----------

def test_camera_frame_is_reassembled_from_small_reads():
    assert bambu.read_camera_frame(feeder(frame(JPEG))) == JPEG


def test_camera_closed_early_is_an_error_not_a_partial_image():
    with pytest.raises(bambu.PrinterError):
        bambu.read_camera_frame(feeder(frame(JPEG)[:100]))


def test_camera_rejects_absurd_size_and_non_jpeg():
    with pytest.raises(bambu.PrinterError):
        bambu.read_camera_frame(feeder(struct.pack("<IIII", 2**31, 0, 1, 0)))
    with pytest.raises(bambu.PrinterError):
        bambu.read_camera_frame(feeder(frame(b"not a jpeg at all")))


# ---------- MQTT client ----------

class FakeMqtt:
    """Records what was published and lets the test answer as the printer would."""
    def __init__(self, printer, answer=None):
        self.sent, self.printer, self.answer = [], printer, answer

    def publish(self, topic, payload):
        import json
        message = json.loads(payload)
        self.sent.append(message)
        if self.answer:
            reply = self.answer(message)
            if reply is not None:
                threading.Thread(target=self.printer.handle_report, args=(reply,)).start()


def make(answer=None):
    p = bambu.Printer("10.0.0.9", "SERIAL1", "code")
    p._client = FakeMqtt(p, answer)
    p._ready.set()
    return p


def echo(result="success", **extra):
    def answer(message):
        (section, body), = message.items()
        if body["command"] == "pushall":
            return {"print": {"command": "push_status", **FULL}}
        return {section: {**body, "result": result, **extra}}
    return answer


def test_command_succeeds_only_on_the_printers_own_reply():
    p = make(echo())
    p.pause()
    assert p._client.sent[-1]["print"]["command"] == "pause"


def test_nothing_is_sent_before_the_report_subscription_is_live():
    p = make(echo())
    p._ready.clear()
    with pytest.raises(bambu.PrinterError, match="Can't reach"):
        p._publish({"print": {"command": "pause"}}, wait=0.1)
    assert p._client.sent == []


def test_silent_printer_is_a_failure():
    p = make(lambda m: None)
    with pytest.raises(bambu.PrinterError, match="didn't answer"):
        p.command("print", {"command": "pause"}, timeout=0.2)


def test_firmware_block_is_reported_as_such():
    def blocked(message):
        (section, body), = message.items()
        return {section: {"sequence_id": body["sequence_id"], "command": body["command"],
                          "err_code": 84033543}}
    with pytest.raises(bambu.PrinterError, match="firmware blocked"):
        make(blocked).stop()


def test_refusal_is_a_failure():
    with pytest.raises(bambu.PrinterError, match="refused"):
        make(echo(result="failed", reason="busy")).resume()


def test_reply_to_another_command_is_not_taken_as_ours():
    def wrong_seq(message):
        (section, body), = message.items()
        return {section: {**body, "sequence_id": "999999999", "result": "success"}}
    with pytest.raises(bambu.PrinterError, match="didn't answer"):
        make(wrong_seq).command("print", {"command": "pause"}, timeout=0.2)


def test_state_merges_deltas_and_refreshes_when_stale():
    p = make(echo())
    assert p.snapshot_state()["gcode_state"] == "IDLE"
    p.handle_report({"print": {"mc_percent": 12}})
    s = p.snapshot_state()
    assert s["mc_percent"] == 12 and s["gcode_state"] == "IDLE"


def test_reports_time_the_layer_as_they_arrive():
    from printer_control.state import LayerClock
    t = [50.0]
    p = make(echo())
    p.layer_clock = LayerClock(now=lambda: t[0])
    p.handle_report({"print": {"gcode_state": "RUNNING", "layer_num": 12}})
    assert p.seconds_into_layer() is None           # first report: the layer was already under way
    t[0] = 51.0
    p.handle_report({"print": {"layer_num": 13}})   # a delta carrying only the new layer
    t[0] = 57.5
    p.handle_report({"print": {"mc_percent": 40}})  # reports without a layer don't reset it
    assert p.seconds_into_layer() == 6.5


def test_unreachable_printer_never_returns_stale_state():
    p = make(lambda m: None)
    p.state = dict(FULL)  # old data from before the printer went away
    with pytest.raises(bambu.PrinterError, match="No status"):
        p.snapshot_state(timeout=0.2)


def test_start_print_sends_what_bambu_studio_sends_an_a1_with_no_ams():
    p = make(echo())
    p.start_print("v1.2_bracket.gcode.3mf")
    sent = p._client.sent[-1]["print"]
    assert sent["command"] == "project_file" and sent["param"] == "Metadata/plate_1.gcode"
    assert sent["url"] == "file:///sdcard/v1.2_bracket.gcode.3mf" and sent["subtask_name"] == "v1.2_bracket"
    # Bed leveling is on unless the owner turns it off; flow calibration and timelapse are off unless turned
    # on. Both spellings of the levelling key are sent: which one firmware 01.04 reads is unconfirmed, and it
    # ignores keys it doesn't know.
    assert sent["bed_leveling"] is True and sent["bed_levelling"] is True
    assert sent["flow_cali"] is False and sent["timelapse"] is False
    assert sent["vibration_cali"] is False and sent["layer_inspect"] is False
    assert sent["use_ams"] is False and sent["ams_mapping"] == ""


def test_start_print_forgets_the_last_jobs_progress_as_it_sends():
    p = make(echo())
    p.state = {**FULL, "gcode_state": "FAILED", "subtask_name": "old", "mc_percent": 100, "layer_num": 80,
               "total_layer_num": 80, "mc_remaining_time": 0, "print_error": 50364435}
    p._full.set()
    p.start_print("new.gcode.3mf")
    assert not any(k in p.state for k in ("mc_percent", "layer_num", "total_layer_num", "mc_remaining_time"))
    assert p.state["gcode_state"] == "FAILED"       # the printer, not us, says when the job begins
    assert p.state["print_error"] == 50364435       # still the printer's error until a job prepares
    assert not p._full.is_set()                     # the next status read asks for everything


def test_a_report_of_a_new_job_clears_the_old_jobs_progress():
    p = make(echo())
    p.handle_report({"print": {**FULL, "gcode_state": "FINISH", "subtask_name": "old", "mc_percent": 100,
                               "layer_num": 80}})
    p.handle_report({"print": {"gcode_state": "PREPARE", "subtask_name": "new"}})
    assert "mc_percent" not in p.state and "layer_num" not in p.state


def test_after_a_new_job_starts_the_next_status_read_refills_what_was_dropped():
    """A reprint: deltas only, and total_layer_num never changes, so it is never resent."""
    full = {**FULL, "gcode_state": "FINISH", "subtask_name": "benchy", "layer_num": 80, "total_layer_num": 80,
            "mc_remaining_time": 0}
    pushes = []

    def answer(message):
        (section, body), = message.items()
        if body["command"] == "pushall":
            pushes.append(1)
            return {"print": {"command": "push_status", **full, "gcode_state": "PREPARE", "layer_num": 0}}
        return {section: {**body, "result": "success"}}
    p = make(answer)
    p.handle_report({"print": {"command": "push_status", **full}})
    assert p._full.is_set()
    p.handle_report({"print": {"gcode_state": "PREPARE"}})          # same file again
    assert "total_layer_num" not in p.state and not p._full.is_set()
    s = p.snapshot_state()
    assert pushes == [1] and s["total_layer_num"] == 80 and s["layer_num"] == 0
    p.snapshot_state()
    assert pushes == [1]                                           # refilled: no more asking


def test_the_first_report_is_not_taken_for_a_new_job_even_while_preparing():
    p = make(echo())
    p.handle_report({"print": {**FULL, "gcode_state": "PREPARE", "subtask_name": "job"}})   # no layer fields
    assert p._full.is_set() and p.state["mc_percent"] == 0


def test_a_report_that_starts_a_job_and_carries_everything_needs_no_second_ask():
    p = make(echo())
    p.handle_report({"print": {**FULL, "subtask_name": "old", "layer_num": 9, "total_layer_num": 9,
                               "mc_remaining_time": 0}})
    p.handle_report({"print": {**FULL, "gcode_state": "PREPARE", "subtask_name": "new", "layer_num": 0,
                               "total_layer_num": 120, "mc_remaining_time": 30}})
    assert p._full.is_set() and p.state["total_layer_num"] == 120


def test_the_printer_keeps_a_record_of_entering_pause_finish_and_failed():
    p = make(echo())
    p.handle_report({"print": {**FULL, "gcode_state": "FINISH", "subtask_name": "a"}})   # first report: no change seen
    for delta in ({"gcode_state": "PREPARE", "subtask_name": "b"}, {"gcode_state": "RUNNING"},
                  {"gcode_state": "PAUSE"}, {"gcode_state": "PAUSE"}, {"gcode_state": "RUNNING"},
                  {"print_error": 50364435}, {"gcode_state": "FAILED"}):
        p.handle_report({"print": delta})
    entries = p.entered_since(0)
    assert [(e["state"], e["job"]) for e in entries] == [("PAUSE", "b"), ("FAILED", "b")]
    assert entries[1]["print_error"] == 50364435
    assert p.entered_since(entries[0]["n"]) == [entries[1]]


def test_a_dropped_connection_makes_the_next_status_read_ask_for_everything():
    """A job started during a short drop would otherwise go unseen: deltas sent while we were away
    are lost, and a cached snapshot still looks current."""
    p = make(echo())
    p.handle_report({"print": {"command": "push_status", **FULL}})
    assert p._full.is_set()
    p._on_disconnect(None, None, None, None, None)
    assert not p._full.is_set() and not p._ready.is_set()


def test_one_report_that_cannot_be_read_does_not_stop_the_rest(caplog):
    from types import SimpleNamespace
    p = make(echo())
    p._on_message(None, None, SimpleNamespace(payload=b"{not json"))
    p.handle_report = lambda message: 1 / 0          # whatever goes wrong inside
    p._on_message(None, None, SimpleNamespace(payload=b'{"print": {"mc_percent": 5}}'))
    del p.handle_report
    p._on_message(None, None, SimpleNamespace(payload=b'{"print": {"mc_percent": 7}}'))
    assert p.state["mc_percent"] == 7
    assert len([r for r in caplog.records if "report" in r.getMessage()]) == 2


def test_connect_hands_paho_the_callbacks_that_cope(monkeypatch):
    import paho.mqtt.client as mqtt

    class Client:
        def __init__(self, *args, **kwargs): pass
        def username_pw_set(self, *args): pass
        def tls_set_context(self, *args): pass
        def reconnect_delay_set(self, *args): pass
        def connect_async(self, *args): pass
        def loop_start(self): pass
    monkeypatch.setattr(mqtt, "Client", Client)
    p = bambu.Printer("10.0.0.9", "SERIAL1", "code")
    p.connect()
    assert p._client.on_message == p._on_message and p._client.on_disconnect == p._on_disconnect


def test_a_silent_printer_is_a_no_answer_not_a_refusal():
    with pytest.raises(bambu.NoAnswer):
        make(lambda m: None).command("print", {"command": "pause"}, timeout=0.2)
    with pytest.raises(bambu.PrinterError) as refused:
        make(echo(result="failed", reason="busy")).resume()
    assert not isinstance(refused.value, bambu.NoAnswer)


def test_an_unanswered_command_is_logged_with_its_name_and_sequence(caplog):
    p = make(lambda m: None)
    with caplog.at_level("WARNING"), pytest.raises(bambu.NoAnswer):
        p.command("print", {"command": "project_file"}, timeout=0.1)
    sent = p._client.sent[-1]["print"]
    assert any("project_file" in r.getMessage() and sent["sequence_id"] in r.getMessage() for r in caplog.records)


def test_link_check_is_true_only_when_a_full_report_comes_back():
    p = make(echo())
    assert p.link_check(timeout=1) is True
    assert p._client.sent[-1]["pushing"]["command"] == "pushall"
    assert make(lambda m: None).link_check(timeout=0.1) is False
    p = make(echo())
    p._ready.clear()                                   # not subscribed: _publish raises, link_check must not
    assert p._client is not None and p.link_check(timeout=0.1) is False
    assert bambu.Printer("1.2.3.4", "S", "c").link_check(timeout=0.1) is False


class FakePaho:
    """A paho client whose socket shutdown makes the 'loop thread' drop and resubscribe."""
    def __init__(self, printer, resubscribes=True, connected=True):
        self.printer, self.resubscribes, self.connected, self.reconnect_called = printer, resubscribes, connected, False

    def is_connected(self):
        return self.connected

    def socket(self):
        outer = self

        class Sock:
            def shutdown(self, how):
                def loop():
                    outer.printer._on_disconnect()
                    if outer.resubscribes:
                        outer.printer._ready.set()
                threading.Thread(target=loop).start()
        return Sock()

    def reconnect(self):
        self.reconnect_called = True


def test_fresh_session_drops_the_socket_and_waits_for_the_resubscription():
    p = bambu.Printer("1.2.3.4", "S", "c")
    p._client = FakePaho(p)
    p._ready.set()
    p._full.set()
    assert p.fresh_session(timeout=2) is True
    assert not p._full.is_set() and not p._client.reconnect_called     # paho's own reconnect() is never used


def test_fresh_session_reports_a_session_that_never_comes_back():
    p = bambu.Printer("1.2.3.4", "S", "c")
    p._client = FakePaho(p, resubscribes=False)
    p._ready.set()
    assert p.fresh_session(timeout=0.2) is False
    assert bambu.Printer("1.2.3.4", "S", "c").fresh_session(timeout=0.1) is False   # never connected


# ---------- tools ----------

class FakePrinter:
    """Behaves like the printer: a started job shows up as PREPARE, a pause as PAUSE and so on.
    With takes=False it answers every command but nothing changes."""

    def __init__(self, state="IDLE", files=("part.gcode.3mf",), job=None, spool="PLA", takes=True):
        self.state = {**FULL, "gcode_state": state, "nozzle_diameter": "0.4",
                      "vt_tray": {"id": "254", "tray_type": spool, "tray_color": "FFFFFFFF"}}
        self.files, self.job, self.takes = list(files), sliced() if job is None else job, takes
        self.started, self.downloads, self.calls = [], [], []
        self.stop_error = "The printer didn't answer 'stop'."
        self.link_alive, self.sessions, self.after_session = False, 0, None

    def link_check(self, timeout=6.0):
        return self.link_alive

    def fresh_session(self, timeout=20.0):
        self.sessions += 1
        if self.after_session:
            self.after_session()
        return True

    def snapshot_state(self, max_age=30):
        return json.loads(json.dumps(self.state))

    def list_files(self):
        return self.files + ["notes.txt"]

    def download(self, remote, local):
        self.downloads.append(remote)
        local.write_bytes(self.job)

    def start_print(self, filename, **options):
        self.started.append(filename)
        self.start_options = options
        if self.takes:
            self.state.update(gcode_state="PREPARE", subtask_name=filename[:-len(".gcode.3mf")])

    def _command(self, name, gcode_state):
        self.calls.append(name)
        if self.takes:
            self.state["gcode_state"] = gcode_state

    def pause(self):
        self._command("pause", "PAUSE")

    def resume(self):
        self._command("resume", "RUNNING")

    def stop(self):
        if self.stop_error:
            raise bambu.PrinterError(self.stop_error)
        self._command("stop", "FAILED")

    def snapshot(self):
        return JPEG


class Clock:
    """Fake time for the tools' waiting: sleeping moves it on at once."""
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def toolbox(printer, work=None, clock=None) -> dict:
    """All the tools from one build, so they share what send_to_printer remembers."""
    clock = clock or Clock()
    return {f.__name__: f for f in tools.build(printer, work=work, sleep=clock.sleep, clock=clock)}


def tool(printer, name, work=None, clock=None):
    return toolbox(printer, work, clock)[name]


def test_start_needs_the_bed_confirmed_clear():
    p = FakePrinter()
    assert "Not started" in tool(p, "start_print")("part.gcode.3mf", False)
    assert p.started == []


def test_start_refused_while_printing():
    p = FakePrinter(state="RUNNING")
    assert "busy" in tool(p, "start_print")("part.gcode.3mf", True)
    assert p.started == []


def test_start_refused_for_a_file_that_isnt_there():
    p = FakePrinter()
    assert "no file" in tool(p, "start_print")("other.gcode.3mf", True)
    assert p.started == []


def test_start_happy_path():
    p = FakePrinter()
    assert tool(p, "start_print")("part.gcode.3mf", True) == "Started part.gcode.3mf."
    assert p.started == ["part.gcode.3mf"]
    assert p.downloads == ["part.gcode.3mf"]        # not sent from here: checked from the printer's copy


def test_start_takes_only_sliced_3mf_files():
    p = FakePrinter(files=["part.gcode", "model.3mf"])
    for name in ("part.gcode", "model.3mf"):
        assert ".gcode.3mf" in tool(p, "start_print")(name, True)
    assert p.started == [] and p.downloads == []


def test_start_refuses_the_file_that_failed_on_2026_11_12():
    p = FakePrinter(job=sliced("PETG", 255, start=GENERIC_START), spool="PETG")
    result = tool(p, "start_print")("part.gcode.3mf", True)
    assert result.startswith("Not started.") and "205 °C" in result and "230-270 °C" in result
    assert p.started == []


def test_start_checks_the_servers_own_copy_when_send_to_printer_put_it_there(tmp_path):
    (tmp_path / "sliced").mkdir()
    local = tmp_path / "sliced" / "part.gcode.3mf"
    local.write_bytes(sliced())
    p = FakePrinter(files=[], job=b"the card's copy is not read")
    p.upload = lambda path, name: p.files.append(name)
    box = toolbox(p, tmp_path)
    assert box["send_to_printer"]("part.gcode.3mf").startswith("part.gcode.3mf is on the printer")
    assert box["start_print"]("part.gcode.3mf", True) == "Started part.gcode.3mf."
    assert p.downloads == []
    # Sliced again since it was sent: the copy here is no longer the one on the card.
    p.state["gcode_state"] = "FINISH"
    local.write_bytes(sliced(c=225))
    os.utime(local, ns=(1, 1))
    assert box["start_print"]("part.gcode.3mf", True).startswith("Not started.")
    assert p.downloads == ["part.gcode.3mf"] and p.started == ["part.gcode.3mf"]


def test_start_waits_until_the_printer_takes_the_job_up():
    class Slow(FakePrinter):
        polls = 0

        def snapshot_state(self, max_age=30):
            if self.started:
                self.polls += 1
                if self.polls == 3:
                    self.state.update(gcode_state="PREPARE", subtask_name="part")
            return super().snapshot_state(max_age)

    clock = Clock()
    p = Slow(takes=False)
    assert tool(p, "start_print", clock=clock)("part.gcode.3mf", True) == "Started part.gcode.3mf."
    assert 0 < clock.t < tools.START_WAIT


def test_a_job_the_printer_never_takes_up_is_a_failure_with_its_reasons():
    clock = Clock()
    p = FakePrinter(takes=False)

    def start_print(name, **options):              # answered, then an error instead of a start
        p.started.append(name)
        p.state.update(print_error=50364435, hms=[{"attr": 0x03000100, "code": 0x00010007}])
    p.start_print = start_print
    result = tool(p, "start_print", clock=clock)("part.gcode.3mf", True)
    assert result.startswith("Failed:") and "0300_8013" in result and "HMS_0300_0100_0001_0007" in result
    assert "IDLE" in result and tools.START_WAIT <= clock.t <= tools.START_WAIT + tools.POLL


def test_no_answer_to_the_start_is_not_taken_as_a_failure():
    """The reply can be lost while the job still arrives: the printer's state says which."""
    p = FakePrinter()

    def start_print(name, **options):              # took the job, but the answer never came
        p.started.append(name)
        p.state.update(gcode_state="PREPARE", subtask_name="part")
        raise bambu.NoAnswer("The printer didn't answer 'project_file'.")
    p.start_print = start_print
    assert tool(p, "start_print")("part.gcode.3mf", True) == "Started part.gcode.3mf."


def test_no_answer_and_no_start_says_both_within_the_wait():
    clock = Clock()
    p = FakePrinter(takes=False)

    def start_print(name, **options):
        p.started.append(name)
        raise bambu.NoAnswer("The printer didn't answer 'project_file'.")
    p.start_print = start_print
    result = tool(p, "start_print", clock=clock)("part.gcode.3mf", True)
    assert result.startswith("Failed:") and "never answered" in result and "IDLE" in result
    assert clock.t <= tools.START_GRACE + tools.START_WAIT + 2 * tools.POLL
    assert p.sessions == 1 and p.started == ["part.gcode.3mf"] * 2      # one reconnect, exactly one retry
    assert "reconnected" in result and "sent the start again" in result


def no_answer_start(p, takes_on_retry=True):
    """A start_print whose first call is never answered (the job doesn't arrive); later ones behave per takes_on_retry."""
    def start_print(name, **options):
        p.started.append(name)
        if len(p.started) > 1 and takes_on_retry:
            p.state.update(gcode_state="PREPARE", subtask_name=name[:-len(".gcode.3mf")])
            return
        raise bambu.NoAnswer("The printer didn't answer 'project_file'.")
    p.start_print = start_print


def test_a_job_that_shows_up_within_the_grace_period_needs_no_reconnect_or_retry():
    p = FakePrinter(takes=False)
    polls = []

    def start_print(name, **options):
        p.started.append(name)
        raise bambu.NoAnswer("x")
    p.start_print = start_print
    real = p.snapshot_state

    def snap(max_age=30):
        polls.append(1)
        if len(polls) >= 5:
            p.state.update(gcode_state="PREPARE", subtask_name="part")
        return real(max_age)
    p.snapshot_state = snap
    assert tool(p, "start_print")("part.gcode.3mf", True) == "Started part.gcode.3mf."
    assert p.sessions == 0 and len(p.started) == 1


def test_an_unanswered_start_on_a_dead_link_reconnects_and_retries_once():
    p = FakePrinter(takes=False)
    no_answer_start(p)
    result = tool(p, "start_print")("part.gcode.3mf", True)
    assert result.startswith("Started part.gcode.3mf.") and "reconnected" in result
    assert p.sessions == 1 and len(p.started) == 2


def test_no_retry_when_the_job_began_during_the_reconnect():
    p = FakePrinter(takes=False)
    no_answer_start(p, takes_on_retry=False)
    p.after_session = lambda: p.state.update(gcode_state="RUNNING", subtask_name="part")   # it was there after all
    result = tool(p, "start_print")("part.gcode.3mf", True)
    assert result.startswith("Started") and len(p.started) == 1


def test_no_retry_when_the_fresh_session_does_not_come_back():
    p = FakePrinter(takes=False)
    no_answer_start(p)                                   # a retry would succeed, so any retry shows up
    p.fresh_session = lambda timeout=20.0: False
    result = tool(p, "start_print")("part.gcode.3mf", True)
    assert len(p.started) == 1 and result.startswith("Failed:")
    assert "tried to reconnect to the printer, but the connection didn't come back, so I did not send the start again." in result


def test_no_retry_when_the_printer_is_busy_after_the_reconnect():
    p = FakePrinter(takes=False)
    no_answer_start(p, takes_on_retry=False)
    p.after_session = lambda: p.state.update(gcode_state="RUNNING", subtask_name="someone_elses")
    result = tool(p, "start_print")("part.gcode.3mf", True)
    assert len(p.started) == 1 and result.startswith("Failed:") and "did not send the start again" in result


def test_no_retry_when_the_state_cannot_be_read_after_the_reconnect():
    p = FakePrinter(takes=False)
    no_answer_start(p, takes_on_retry=False)

    def unreadable():
        def snap(max_age=30):
            raise bambu.PrinterError("No status from the printer.")
        p.snapshot_state = snap
    p.after_session = unreadable
    result = tool(p, "start_print")("part.gcode.3mf", True)
    assert len(p.started) == 1 and result.startswith("Failed:") and "did not send the start again" in result


def test_someone_elses_job_is_not_taken_for_ours():
    p = FakePrinter(takes=False)
    p.start_print = lambda name, **o: p.state.update(gcode_state="PREPARE", subtask_name="from_handy")
    assert tool(p, "start_print")("part.gcode.3mf", True).startswith("Failed:")


def test_pause_resume_and_stop_are_confirmed_by_the_printers_state():
    p = FakePrinter(state="RUNNING")
    p.stop_error = None
    box = toolbox(p)
    assert box["pause_print"]() == "Paused."
    assert box["resume_print"]() == "Resumed."
    assert box["stop_print"]() == "Stopped. The print is cancelled."
    assert p.calls == ["pause", "resume", "stop"]


def test_a_change_not_seen_yet_is_not_confirmed_rather_than_failed():
    clock = Clock()
    p = FakePrinter(state="RUNNING", takes=False)
    result = tool(p, "pause_print", clock=clock)()
    assert result.startswith("Not confirmed yet:") and "still reports RUNNING" in result
    assert "buffered moves" in result and tools.CONFIRM_WAIT <= clock.t <= tools.CONFIRM_WAIT + tools.POLL


def test_no_answer_to_a_pause_is_judged_by_the_state():
    p = FakePrinter(state="RUNNING")

    def pause():
        p.state["gcode_state"] = "PAUSE"
        raise bambu.NoAnswer("The printer didn't answer 'pause'.")
    p.pause = pause
    assert tool(p, "pause_print")() == "Paused."


def test_commands_that_have_nothing_to_act_on_say_so_and_send_nothing():
    for state in ("IDLE", "FINISH", "FAILED"):
        p = FakePrinter(state=state)
        p.stop_error = None
        box = toolbox(p)
        assert box["stop_print"]().startswith("Nothing was printing"), state
        assert box["pause_print"]().startswith("Nothing is printing"), state
        assert box["resume_print"]().startswith("Nothing is paused"), state
        assert p.calls == []
    p = FakePrinter(state="RUNNING")
    assert tool(p, "resume_print")().startswith("Nothing is paused") and p.calls == []
    p = FakePrinter(state="PAUSE")
    assert tool(p, "pause_print")() == "Already paused." and p.calls == []


def test_failed_stop_says_failed():
    assert tool(FakePrinter(state="RUNNING"), "stop_print")().startswith("Failed:")


def test_list_files_marks_which_files_start_print_takes():
    assert tool(FakePrinter(), "list_files")() == [{"name": "part.gcode.3mf", "can_start": True}]
    files = tool(FakePrinter(files=["a.gcode.3mf", "project.3mf", "old.gcode"]), "list_files")()
    assert files == [{"name": "a.gcode.3mf", "can_start": True}, {"name": "project.3mf", "can_start": False},
                     {"name": "old.gcode", "can_start": False}]


def test_slicing_tools_only_exist_with_a_work_folder(tmp_path):
    assert "slice_model" not in [f.__name__ for f in tools.build(FakePrinter())]
    assert "slice_model" in [f.__name__ for f in tools.build(FakePrinter(), work=tmp_path)]


def test_send_to_printer_uploads_and_confirms_the_file_arrived(tmp_path):
    p = FakePrinter(files=[])
    uploaded = []
    p.upload = lambda local, name: (uploaded.append(name), p.files.append(name))
    send = tool(p, "send_to_printer", tmp_path)
    assert send("ghost.gcode.3mf").startswith("Failed: there is no sliced file")
    (tmp_path / "sliced").mkdir()
    (tmp_path / "sliced" / "part.gcode.3mf").write_bytes(b"x")
    (tmp_path / "sliced" / "process.json").write_text("{}")
    assert send("process.json").startswith("Failed")           # only sliced prints may be sent
    assert send("../sliced/part.gcode.3mf").startswith("part.gcode.3mf is on the printer")
    assert uploaded == ["part.gcode.3mf"]
    p.upload = lambda local, name: None                        # upload "worked" but nothing arrived
    p.files.clear()
    assert send("part.gcode.3mf") == "Failed: the upload finished but the file isn't on the printer."


def test_send_to_printer_will_not_overwrite_the_file_being_printed(tmp_path):
    (tmp_path / "sliced").mkdir()
    for name in ("part.gcode.3mf", "other.gcode.3mf"):
        (tmp_path / "sliced" / name).write_bytes(b"x")
    p = FakePrinter(state="PAUSE", files=[])
    p.state["subtask_name"] = "part"
    uploaded = []
    p.upload = lambda local, name: (uploaded.append(name), p.files.append(name))
    send = tool(p, "send_to_printer", tmp_path)
    assert "printing" in send("part.gcode.3mf") and uploaded == []
    assert send("other.gcode.3mf").startswith("other.gcode.3mf is on the printer")
    p.state["gcode_state"] = "FINISH"                          # over: it may be replaced now
    assert send("part.gcode.3mf").startswith("part.gcode.3mf is on the printer")


def test_slice_of_a_missing_model_is_refused(tmp_path):
    assert "no downloaded model" in tool(FakePrinter(), "slice_model", tmp_path)("nope.stl", "Bambu PLA Basic")


def fake_slicing(monkeypatch, tmp_path) -> list:
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "part.stl").write_text("solid")
    ran = []

    def slice_model(source, out_dir, quality, filament, overrides, **kwargs):
        ran.append(overrides)
        return slicer.Sliced("part.gcode.3mf", 20, 3.7, 0.2, False, [20, 20, 20], "")
    monkeypatch.setattr(slicer, "slice_model", slice_model)
    return ran


def test_slicing_is_refused_for_a_nozzle_bambu_has_no_a1_profile_for(tmp_path, monkeypatch):
    ran = fake_slicing(monkeypatch, tmp_path)
    p = FakePrinter()
    p.state["nozzle_diameter"] = "0.5"
    result = tool(p, "slice_model", tmp_path)("part.stl", "Bambu PLA Basic")
    assert result.startswith("Failed:") and "0.5 mm" in result and ran == []


def test_slicing_follows_the_nozzle_the_printer_reports(tmp_path, monkeypatch):
    fake_slicing(monkeypatch, tmp_path)
    seen = {}
    real = slicer.slice_model
    monkeypatch.setattr(slicer, "slice_model", lambda *a, **k: (seen.update(k), real(*a, **k))[1])
    p = FakePrinter()
    p.state["nozzle_diameter"] = "0.6"
    result = tool(p, "slice_model", tmp_path)("part.stl", "Generic PETG")
    assert seen["nozzle"] == 0.6 and result["nozzle_mm"] == 0.6 and result["quality"] == "0.30mm Standard"


def test_slice_says_which_plate_and_nozzle_it_is_for(tmp_path, monkeypatch):
    ran = fake_slicing(monkeypatch, tmp_path)
    result = tool(FakePrinter(), "slice_model", tmp_path)("part.stl", "Bambu PLA Basic")
    assert result["bed_type"] == "Textured PEI Plate" and result["nozzle_mm"] == 0.4
    assert ran[0]["curr_bed_type"] == "Textured PEI Plate"


def test_slicing_goes_ahead_when_the_printer_cannot_be_asked(tmp_path, monkeypatch):
    ran = fake_slicing(monkeypatch, tmp_path)

    class Offline(FakePrinter):
        def snapshot_state(self, max_age=30):
            raise bambu.PrinterError("No status from the printer.")
    result = tool(Offline(), "slice_model", tmp_path)("part.stl", "Bambu PLA Basic")
    assert len(ran) == 1 and "start_print" in result["nozzle_note"]


def test_status_and_snapshot():
    p = FakePrinter()
    assert tool(p, "printer_status")()["ready_for_new_print"] is True
    assert tool(p, "camera_snapshot")().data == JPEG


def test_status_names_the_filament_on_the_external_spool():
    assert tool(FakePrinter(spool="PETG"), "printer_status")()["filament"] == {"type": "PETG", "color": "#FFFFFF"}


def test_download_encodes_the_file_name_so_it_cannot_add_curl_options(tmp_path):
    from printer_control.bambu import Printer
    printer, seen = Printer("1.2.3.4", "SERIAL", "code"), []
    printer._curl = lambda lines, timeout: seen.extend(lines) or ""
    printer.download('cache/My part".3mf\nupload-file = "/etc/passwd', tmp_path / "x.3mf")
    assert seen[0] == 'url = "ftps://1.2.3.4:990/cache/My%20part%22.3mf%0Aupload-file%20%3D%20%22/etc/passwd"'
    assert len(seen) == 3 and not any(line.startswith("upload") for line in seen)


def test_delete_and_rename_send_ftp_commands_and_nothing_a_name_could_add():
    from printer_control.bambu import Printer, PrinterError
    printer, seen = Printer("1.2.3.4", "SERIAL", "code"), []
    printer._curl = lambda lines, timeout: seen.append(list(lines)) or ""
    printer.delete_file("old part.3mf")
    printer.rename_file("a.3mf", "b (2).3mf")
    assert seen[0] == ['url = "ftps://1.2.3.4:990/"', 'quote = "DELE old part.3mf"', "list-only"]
    assert seen[1] == ['url = "ftps://1.2.3.4:990/"', 'quote = "RNFR a.3mf"', 'quote = "RNTO b (2).3mf"', "list-only"]
    for bad in ('x".3mf', "x\n.3mf", "../x.3mf", "a\\b.3mf", "", "x;y"):
        with pytest.raises(PrinterError):
            printer.delete_file(bad)
        with pytest.raises(PrinterError):
            printer.rename_file("a.3mf", bad)
    assert len(seen) == 2


def bedbox(printer, v=None, exc=False, feeds=None):
    from printer_control import watcher
    seen = []

    def bed_judge(frames):
        seen.append(sorted(frames))
        if exc:
            raise RuntimeError("API down")
        return v
    clock = Clock()
    feeds = feeds if feeds is not None else {"webcam": SimpleFeed(), "printer": SimpleFeed()}
    box = {f.__name__: f for f in tools.build(printer, feeds, sleep=clock.sleep, clock=clock, bed_judge=bed_judge)}
    return box, seen


class SimpleFeed:
    def frame(self, *a, **k):
        return JPEG


def test_the_chat_start_is_refused_when_the_camera_is_sure_the_plate_is_occupied():
    from printer_control.watcher import BedVerdict
    p = FakePrinter()
    box, seen = bedbox(p, BedVerdict(False, 0.9, "a part at the front left"))
    out = box["start_print"]("part.gcode.3mf", True)
    assert out.startswith("Not started") and "front left" in out and "dashboard" in out
    assert p.started == [] and seen == [["printer", "webcam"]]


def test_the_chat_start_goes_ahead_when_the_camera_says_empty_is_unsure_fails_or_has_no_cameras():
    from printer_control.watcher import BedVerdict
    for v, exc, feeds in ((BedVerdict(True, 0.9, ""), False, None), (BedVerdict(False, 0.4, "?"), False, None),
                          (None, False, None), (None, True, None), (BedVerdict(False, 0.95, "x"), False, {})):
        p = FakePrinter()
        box, _ = bedbox(p, v, exc, feeds)
        assert box["start_print"]("part.gcode.3mf", True) == "Started part.gcode.3mf."
        assert p.started == ["part.gcode.3mf"]


def test_the_dashboard_can_start_without_the_second_camera_check_because_it_did_its_own():
    from printer_control.watcher import BedVerdict
    p = FakePrinter()
    box, seen = bedbox(p, BedVerdict(False, 0.99, "a part"))
    assert box["start_print"].without_camera_check("part.gcode.3mf") == "Started part.gcode.3mf."
    assert seen == []


def test_a_hung_camera_judge_never_hangs_the_chat_start(monkeypatch):
    import time as _t
    from printer_control import watcher
    monkeypatch.setattr(watcher, "BED_JUDGE_SECONDS", 0.2)
    p = FakePrinter()
    clock = Clock()
    box = {f.__name__: f for f in tools.build(p, {"webcam": SimpleFeed()}, sleep=clock.sleep, clock=clock,
                                              bed_judge=lambda frames: _t.sleep(3))}
    start = _t.time()
    assert box["start_print"]("part.gcode.3mf", True) == "Started part.gcode.3mf."
    assert _t.time() - start < 1.5



# ---------- the start options: bed leveling, flow calibration, the printer's own timelapse ----------

def test_the_start_command_carries_the_owners_switches_in_both_levelling_spellings():
    p = make(echo())
    p.start_print("part.gcode.3mf", bed_leveling=False, flow_cali=True, timelapse=True)
    sent = p._client.sent[-1]["print"]
    assert sent["bed_leveling"] is False and sent["bed_levelling"] is False
    assert sent["flow_cali"] is True and sent["timelapse"] is True
    assert sent["vibration_cali"] is False and sent["layer_inspect"] is False       # not offered: the A1 can't inspect
    p.start_print("part.gcode.3mf", flow_cali=True)
    sent = p._client.sent[-1]["print"]
    assert sent["flow_cali"] is True and sent["bed_leveling"] is True and sent["timelapse"] is False


def test_the_chat_start_has_the_three_switches_leveling_on_the_others_off_and_passes_them_on():
    import inspect
    p = FakePrinter()
    start = tool(p, "start_print")
    params = inspect.signature(start).parameters
    assert [n for n in params][:2] == ["filename", "bed_is_clear"]
    assert params["bed_leveling"].default is True
    for name in ("flow_calibration", "timelapse"):
        assert params[name].default is False, name
    start("part.gcode.3mf", True)
    assert p.start_options == {"bed_leveling": True, "flow_cali": False, "timelapse": False}
    p2 = FakePrinter()                                  # a fresh idle printer: the first start took the job
    tool(p2, "start_print")("part.gcode.3mf", True, bed_leveling=False, flow_calibration=True, timelapse=True)
    assert p2.start_options == {"bed_leveling": False, "flow_cali": True, "timelapse": True}


def test_only_a_real_true_turns_flow_and_timelapse_on_and_only_a_real_false_turns_leveling_off():
    p = FakePrinter()
    tool(p, "start_print")("part.gcode.3mf", True, bed_leveling="no", flow_calibration=1, timelapse="true")
    assert p.start_options == {"bed_leveling": True, "flow_cali": False, "timelapse": False}


def test_the_dashboards_start_takes_the_same_switches():
    p = FakePrinter()
    start = tool(p, "start_print").without_camera_check
    start("part.gcode.3mf", flow_calibration=True)
    assert p.start_options == {"bed_leveling": True, "flow_cali": True, "timelapse": False}


def test_replies_to_other_clients_commands_are_not_kept():
    p = make(echo())
    for i in range(500):
        p.handle_report({"system": {"command": "ledctrl", "sequence_id": f"90{i}"}})
    assert len(p._replies) == 0


def test_a_late_reply_to_a_timed_out_command_is_not_kept():
    p = make(lambda m: None)
    with pytest.raises(bambu.NoAnswer):
        p.command("print", {"command": "pause"}, timeout=0.1)
    seq = str(p._seq)
    p.handle_report({"print": {"command": "pause", "sequence_id": seq, "result": "success"}})
    assert p._replies == {}


# ---------- setting the external spool ----------

def spool_printer(reply="success", read_back=None, answer=True):
    """A printer whose ams_filament_setting is answered (or not), and whose state then shows `read_back`
    (a (type, colour) pair), or the unchanged state when it is None."""
    def respond(message):
        (section, body), = message.items()
        if body["command"] == "pushall":
            tray = {"id": "254", "tray_type": read_back[0], "tray_color": read_back[1]} if read_back else {}
            return {"print": {"command": "push_status", **FULL, "vt_tray": tray}}
        if body["command"] == "ams_filament_setting":
            return {section: {**body, "result": reply}} if answer else None
        return {section: {**body, "result": "success"}}
    p = make(respond)
    return p


def sent_settings(p):
    return [m["print"] for m in p._client.sent if m.get("print", {}).get("command") == "ams_filament_setting"]


def test_the_external_spool_is_set_with_the_a1s_external_tray_ids():
    p = spool_printer(read_back=("PLA", "E3DAC9FF"))
    text = p.set_external_filament("PLA", "#e3dac9", 190, 230, "GFL99", settle=0)
    body = sent_settings(p)[0]
    # keys are from OpenBambuAPI / ha-bambulab: TO CONFIRM on the real A1 (firmware 01.04)
    assert {k: v for k, v in body.items() if k != "sequence_id"} == {
        "command": "ams_filament_setting", "ams_id": 255, "tray_id": 254, "tray_info_idx": "GFL99",
        "tray_color": "E3DAC9FF", "nozzle_temp_min": 190, "nozzle_temp_max": 230, "tray_type": "PLA",
        "setting_id": ""}
    assert "PLA" in text and "warning" not in text.lower() and "check" not in text.lower()


def test_missing_temperatures_use_the_materials_defaults():
    for kind, lo, hi in (("PLA", 190, 230), ("PETG", 220, 260), ("TPU", 200, 240), ("ABS", 240, 270),
                         ("ASA", 240, 270), ("PLA-CF", 190, 230), ("PETG-CF", 220, 260)):
        p = spool_printer(read_back=(kind, "FFFFFFFF"))
        p.set_external_filament(kind, "#FFFFFF", None, None, "X", settle=0)
        body = sent_settings(p)[0]
        assert (body["nozzle_temp_min"], body["nozzle_temp_max"]) == (lo, hi)


def test_a_printer_that_says_nothing_is_confirmed_by_reading_its_state_back():
    p = spool_printer(answer=False, read_back=("PETG", "00AE42FF"))
    p.command_timeout = 0.05
    original = p.command
    p.command = lambda section, body, timeout=6.0: original(section, body, timeout=0.05)
    assert "PETG" in p.set_external_filament("PETG", "#00AE42", 230, 250, "GFG99", settle=0)


def test_no_answer_and_a_state_that_did_not_change_is_an_error():
    p = spool_printer(answer=False, read_back=("PLA", "FFFFFFFF"))
    original = p.command
    p.command = lambda section, body, timeout=6.0: original(section, body, timeout=0.05)
    with pytest.raises(bambu.PrinterError, match="didn't confirm"):
        p.set_external_filament("PETG", "#00AE42", 230, 250, "GFG99", settle=0)


def test_an_answered_command_whose_state_does_not_match_is_only_a_warning():
    p = spool_printer(read_back=("PLA", "FFFFFFFF"))
    text = p.set_external_filament("PETG", "#00AE42", 230, 250, "GFG99", settle=0)
    assert "check" in text.lower() and "screen" in text.lower()


def test_a_refused_setting_is_an_error():
    p = spool_printer(reply="fail", read_back=None)
    with pytest.raises(bambu.PrinterError, match="refused"):
        p.set_external_filament("PLA", "#FFFFFF", None, None, "GFL99", settle=0)


def test_a_colour_that_is_not_rrggbb_is_refused_before_anything_is_sent():
    p = spool_printer()
    with pytest.raises(bambu.PrinterError, match="colour"):
        p.set_external_filament("PLA", "blue", None, None, "GFL99", settle=0)
    assert sent_settings(p) == []


def test_a_stored_pla_plus_spool_sends_pla_gfl99_and_pla_default_temps():
    from printer_control import filament as fil
    p = spool_printer(read_back=("PLA", "E3DAC9FF"))
    stored = {"id": "sddf6780d", "material": "PLA+", "brand": "Inland", "name": "PLA+ Bone White",
              "color": "#E3DAC9", "total_g": 1000, "remaining_g": 800.0, "price_per_kg": 15, "loaded": True}
    p.set_external_filament(**fil.printer_setting(stored), settle=0)
    body = sent_settings(p)[0]
    assert (body["tray_type"], body["tray_info_idx"], body["nozzle_temp_min"], body["nozzle_temp_max"]) == (
        "PLA", "GFL99", 190, 230)
