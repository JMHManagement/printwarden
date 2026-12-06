"""The watcher's decisions, with a fake printer, cameras, detector, Claude and clock."""
import json
from types import SimpleNamespace

import pytest

from printer_control import state as st
from printer_control import watcher as w
from printer_control.bambu import NoAnswer, PrinterError

OK = w.Verdict("ok", 0.9, "Clean layers.")
FAILED = w.Verdict("failed", 0.95, "Spaghetti over the front left of the bed.")
UNSURE = w.Verdict("failed", 0.5, "Might be stringing.")
WATCH = w.Verdict("watch", 0.6, "Dark picture.")


class Rig:
    def __init__(self, verdicts=(), scores=(), judge=True, detector=True, job=None):
        self.t = 1000.0
        self.extra = {}                    # more of the printer's report, e.g. print_error
        self._state, self.entries = "RUNNING", []
        self.pauses, self.alerts, self.looks = 0, [], 0
        self.focuses = []
        self.expecteds = []
        self.verdicts, self.scores = list(verdicts), list(scores)
        self.pause_error = None
        self.pause_shows = True            # False: the printer answers "pause" but keeps reporting RUNNING
        self.pause_lost = False            # True: whatever the printer did, its answer never comes
        self.camera_ok = True
        self.watcher = w.Watcher(self, self.frames, st.summarize,
                                 detector=self.detect if detector else None,
                                 judge=self.judge if judge else None,
                                 notify=self.alerts.append, claude_seconds=300, now=lambda: self.t,
                                 job=job)
        self.jobs = []

    # fake printer
    @property
    def state(self):
        return self._state

    @state.setter
    def state(self, value):
        """Like the printer's own report handling, every change into PAUSE, FINISH or FAILED is
        noted as it happens, even when no tick looks at that moment."""
        if value != self._state and value in ("PAUSE", "FINISH", "FAILED"):
            self.entries.append({"n": len(self.entries) + 1, "state": value, "job": "part",
                                 "print_error": self.extra.get("print_error", 0),
                                 "alerts": st.hms_codes(self.extra)})
        self._state = value

    def entered_since(self, n):
        return [dict(e) for e in self.entries if e["n"] > n]

    def snapshot_state(self):
        return {"gcode_state": self.state, "nozzle_temper": 220, "mc_percent": 50, "subtask_name": "part",
                **self.extra}

    def pause(self):
        if self.pause_error:
            raise PrinterError(self.pause_error)
        self.pauses += 1
        if self.pause_shows:
            self.state = "PAUSE"
        if self.pause_lost:
            raise NoAnswer("The printer didn't answer 'pause'.")

    def frames(self):
        if not self.camera_ok:
            raise PrinterError("camera down")
        return {"printer": b"jpeg"}

    def detect(self):
        return self.scores.pop(0) if self.scores else 0.0

    def judge(self, frames, status, score, job=None, focus=None, expected=None):
        self.looks += 1
        self.expecteds.append(expected)
        self.jobs.append(job)
        self.focuses.append(focus)
        v = self.verdicts.pop(0) if self.verdicts else OK
        if isinstance(v, Exception):
            raise v
        return v

    def step(self, seconds=10, times=1):
        for _ in range(times):
            self.watcher.tick()
            self.t += seconds


def test_nothing_happens_when_not_printing():
    r = Rig(verdicts=[FAILED, FAILED])
    for s in ("IDLE", "FINISH", "PREPARE", "PAUSE"):
        r.state = s
        r.step(times=3)
    assert r.looks == 0 and r.pauses == 0


def test_healthy_print_is_checked_on_schedule_and_left_alone():
    r = Rig()
    r.step(times=61)                      # ~10 minutes of ticks
    assert r.looks == 3 and r.pauses == 0 and r.alerts == []   # at 0, 5 and 10 minutes
    assert r.watcher.status()["last_verdict"]["verdict"] == "ok"


def test_one_failed_verdict_is_not_enough_two_in_a_row_pauses():
    r = Rig(verdicts=[FAILED, FAILED])
    r.step()
    assert r.looks == 1 and r.pauses == 0          # first strike: no pause yet
    r.step(times=2)
    assert r.looks == 1                            # confirmation waits for fresh pictures
    r.step(times=2)                                # 30 s later
    assert r.looks == 2 and r.pauses == 1
    assert len(r.alerts) == 1 and "Spaghetti" in r.alerts[0] and "paused" in r.alerts[0]


def test_failed_then_ok_does_not_pause():
    r = Rig(verdicts=[FAILED, OK, FAILED, OK])
    r.step(times=80)
    assert r.pauses == 0 and r.alerts == []


def test_unsure_or_watch_verdicts_never_pause():
    r = Rig(verdicts=[UNSURE, UNSURE, WATCH, UNSURE])
    r.step(times=100)
    assert r.pauses == 0


def test_after_the_owner_resumes_its_pause_the_rest_of_the_print_is_watched():
    r = Rig(verdicts=[FAILED] * 4)
    r.step(times=6)
    assert r.pauses == 1
    looks = r.looks
    r.step(times=30)                               # paused: nothing more
    assert r.looks == looks
    r.state = "RUNNING"                            # the owner resumed: their call on that failure
    r.step(times=30)                               # so the next look comes on the normal schedule,
    assert r.looks == looks and r.pauses == 1      # not straight away
    r.step(times=5)                                # and a fresh pair of failed verdicts pauses again
    assert r.looks == looks + 2 and r.pauses == 2
    assert [e["kind"] for e in r.watcher.events].count("resumed") == 1


def test_a_new_print_gets_a_fresh_watcher():
    r = Rig(verdicts=[FAILED] * 4)
    r.step(times=6)
    r.state = "FINISH"; r.step()
    r.state = "RUNNING"
    r.step(times=6)
    assert r.pauses == 2


def test_a_pause_that_has_not_shown_yet_is_not_taken_for_a_resume():
    r = Rig(verdicts=[FAILED] * 10)
    r.pause_shows = False                          # answered, but the next reports still say RUNNING
    r.step(times=4)
    assert r.pauses == 1
    looks = r.looks
    r.step(times=3)
    assert r.looks == looks and "resumed" not in [e["kind"] for e in r.watcher.events]
    r.state = "PAUSE"; r.step()
    r.state = "RUNNING"; r.step()
    assert "resumed" in [e["kind"] for e in r.watcher.events]


def test_a_pause_never_seen_is_reported_as_not_confirmed_and_watching_goes_on():
    r = Rig(verdicts=[FAILED] * 20)
    r.pause_shows = False
    r.step(times=4)
    assert r.pauses == 1
    r.step(times=int(w.PAUSE_GRACE // 10) + 2)
    notice = [a for a in r.alerts if "not confirmed" in a]
    assert len(notice) == 1 and "NOT paused" not in notice[0]
    r.step(times=40)
    assert r.pauses == 2


def test_a_pause_the_looks_missed_is_taken_as_a_resume_not_a_failed_pause():
    r = Rig(verdicts=[FAILED] * 10)
    r.pause_shows = False
    r.step(times=4)
    assert r.pauses == 1
    r.state = "PAUSE"                              # paused, and the owner resumed it,
    r.state = "RUNNING"                            # both between two looks
    r.step(times=int(w.PAUSE_GRACE // 10) + 2)
    assert "resumed" in [e["kind"] for e in r.watcher.events]
    assert not any("not confirmed" in a for a in r.alerts)


# ---------- telling the owner what the printer did ----------

def test_the_owner_is_told_when_the_printer_pauses_by_itself():
    r = Rig()
    r.step()
    r.state, r.extra = "PAUSE", {"print_error": 0x07FF8011}       # e.g. the spool ran out
    r.step(times=5)
    assert len(r.alerts) == 1 and "07FF_8011" in r.alerts[0] and "paused" in r.alerts[0]
    r.state, r.extra = "RUNNING", {}
    r.step()
    r.state, r.extra = "PAUSE", {"hms": [{"attr": 0x07000100, "code": 0x00010001}]}
    r.step()
    assert len(r.alerts) == 2 and "HMS_0700_0100_0001_0001" in r.alerts[1]


def test_a_pause_with_no_error_is_not_news():
    r = Rig()                                      # paused from the screen, the app, or planned
    r.step()
    r.state = "PAUSE"
    r.step(times=5)
    assert r.alerts == []


def test_an_error_that_comes_just_before_the_printers_pause_is_still_its_reason():
    """The error and the PAUSE come in separate reports, and a tick can land between them."""
    r = Rig()
    r.step()                                       # printing, no error
    r.extra = {"print_error": 0x07FF8011}          # the error's report...
    r.step()                                       # ...a tick, still RUNNING...
    r.state = "PAUSE"                              # ...then the pause's report
    r.step()
    assert len(r.alerts) == 1 and "07FF_8011" in r.alerts[0]


def test_the_baseline_is_taken_again_when_printing_resumes():
    r = Rig()
    r.step()
    r.extra = {"print_error": 0x07FF8011}
    r.state = "PAUSE"; r.step()                    # the printer's own pause: told
    r.state = "RUNNING"; r.step()                  # resumed, the old code still reported
    r.state = "PAUSE"; r.step()                    # the owner pauses: not news
    assert len(r.alerts) == 1


def test_a_pause_from_before_the_watcher_started_is_not_news():
    r = Rig()
    r.state, r.extra = "PAUSE", {"print_error": 0x07FF8011}
    r.step(times=3)
    assert r.alerts == []
    r.state = "RUNNING"; r.step()
    r.extra = {"print_error": 0x07FF8012}
    r.state = "PAUSE"; r.step()                    # a new one after it started is
    assert len(r.alerts) == 1 and "07FF_8012" in r.alerts[0]


def test_an_alert_that_was_already_there_while_printing_does_not_make_a_pause_the_printers():
    r = Rig()
    r.extra = {"hms": [{"attr": 0x03000100, "code": 0x00010007}]}  # a warning the print ran with
    r.step()
    r.state = "PAUSE"                              # then the owner paused it
    r.step(times=3)
    assert r.alerts == []
    r.state = "RUNNING"; r.step()
    r.extra = {"hms": [{"attr": 0x03000100, "code": 0x00010007}], "print_error": 0x07FF8011}
    r.state = "PAUSE"                              # a new error comes with this pause
    r.step()
    assert len(r.alerts) == 1 and "07FF_8011" in r.alerts[0]


def test_the_owner_is_told_when_a_print_ends():
    r = Rig()
    r.step()
    r.state = "FINISH"
    r.step(times=3)
    assert len(r.alerts) == 1 and "part" in r.alerts[0] and "finished" in r.alerts[0]
    r.state = "RUNNING"; r.step()
    r.state, r.extra = "FAILED", {"print_error": 50364435}
    r.step(times=3)
    assert len(r.alerts) == 2 and "0300_8013" in r.alerts[1]
    r.state, r.extra = "PAUSE", {}; r.step()
    r.state = "FAILED"; r.step()
    assert len(r.alerts) == 3 and "stopped" in r.alerts[2]


def test_a_print_that_ended_before_the_watcher_started_is_not_news():
    r = Rig()
    r.state = "FINISH"
    r.step(times=3)
    assert r.alerts == []


def test_a_job_that_came_and_went_between_two_looks_is_still_announced():
    r = Rig()
    r.state = "IDLE"
    r.step()
    r.extra = {"print_error": 50364435}
    r.state = "PREPARE"; r.state = "FAILED"        # started and failed between ticks
    r.step(times=3)
    assert len(r.alerts) == 1 and "0300_8013" in r.alerts[0]


def test_an_end_followed_at_once_by_the_next_job_is_still_announced():
    r = Rig()
    r.step()
    r.state = "FINISH"; r.state = "PREPARE"        # finished, and the next print already preparing
    r.step()
    assert len(r.alerts) == 1 and "finished" in r.alerts[0]


def test_a_reprint_that_ends_the_same_way_is_announced_again():
    r = Rig()
    r.step()
    for _ in range(2):
        r.state = "FINISH"; r.step()
        r.state = "RUNNING"; r.step()
    assert [a for a in r.alerts if "finished" in a] == ["Your print part has finished."] * 2


def test_the_owner_is_told_even_with_the_watcher_switched_off():
    r = Rig(verdicts=[FAILED] * 4)
    r.watcher.enabled = False
    r.step()
    r.state = "FINISH"
    r.step()
    assert len(r.alerts) == 1 and r.looks == 0


def test_suspicious_detector_makes_claude_look_early_but_not_constantly():
    r = Rig(scores=[0.0] * 6 + [3.0] * 200)
    r.step(times=6)
    assert r.looks == 1                            # the scheduled look at the start
    r.step(times=3)
    assert r.looks == 2                            # detector crossed SUSPECT: early look
    r.step(times=9)
    assert r.looks == 2                            # ...but not again within the gap
    assert r.pauses == 0                           # Claude says ok, so a high detector alone is ignored


def test_detector_alone_pauses_only_when_claude_is_unavailable_and_it_is_sustained():
    r = Rig(scores=[5.0] * 100, judge=False)
    r.step(times=3)
    assert r.pauses == 0                           # high, but not for long enough yet
    r.step(times=12)
    assert r.pauses == 1 and "Claude checks are not set up" in r.alerts[0]


def test_detector_blip_without_claude_does_not_pause():
    r = Rig(scores=[5.0, 5.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], judge=False)
    r.step(times=40)
    assert r.pauses == 0


def test_claude_outage_falls_back_to_the_detector():
    r = Rig(verdicts=[RuntimeError("api down")] * 50, scores=[5.0] * 100)
    r.step(times=40)
    assert r.pauses == 1 and "could not be reached" in r.alerts[0]
    assert any(e["kind"] == "error" for e in r.watcher.events)


def test_claude_outage_with_a_quiet_detector_does_nothing():
    r = Rig(verdicts=[RuntimeError("api down")] * 50)
    r.step(times=100)
    assert r.pauses == 0 and r.alerts == []


def test_claude_is_told_what_is_being_printed():
    r = Rig(job=lambda state: f"job for {state['subtask_name']}")
    r.step()
    assert r.jobs == ["job for part"]


def test_a_broken_job_lookup_does_not_stop_the_check():
    def boom(state):
        raise RuntimeError("bad file")
    r = Rig(job=boom)
    r.step()
    assert r.looks == 1 and r.jobs == [None]


class FakeFeed:
    def __init__(self, fail_on=()):
        self.n, self.fail_on, self.ages = 0, fail_on, []

    def frame(self, max_age=5.0):
        self.n += 1
        self.ages.append(max_age)
        if self.n in self.fail_on:
            raise PrinterError("camera down")
        return b"shot%d" % self.n


def test_burst_takes_several_spaced_webcam_shots_so_the_toolhead_moves_between_them():
    naps = []
    feeds = {"printer": FakeFeed(), "webcam": FakeFeed()}
    shots = w.burst(feeds, {"webcam": 3}, gap=4, sleep=naps.append)
    assert shots == {"printer": b"shot1", "webcam (shot 1 of 3)": b"shot1",
                     "webcam (shot 2 of 3)": b"shot2", "webcam (shot 3 of 3)": b"shot3"}
    assert naps == [4, 4]                                # waits between shots, not after the last
    assert max(feeds["webcam"].ages[1:]) < 4             # later shots must be new pictures


def test_burst_survives_a_dead_camera_and_a_dropped_shot():
    shots = w.burst({"printer": FakeFeed(fail_on=(1,)), "webcam": FakeFeed(fail_on=(2,))},
                    {"webcam": 3}, gap=0, sleep=lambda s: None)
    assert list(shots) == ["webcam (shot 1 of 3)", "webcam (shot 3 of 3)"]


def test_dead_camera_is_survived():
    r = Rig()
    r.camera_ok = False
    r.step(times=40)
    assert r.pauses == 0 and r.looks == 0


def test_a_lost_answer_to_the_watchers_pause_is_not_called_a_refusal():
    r = Rig(verdicts=[FAILED] * 10)
    r.pause_lost = True                            # it paused, but the answer never came
    r.step(times=4)                                # strike, confirm, pause
    assert r.pauses == 1 and len(r.alerts) == 1
    assert "not confirmed" in r.alerts[0] and "could NOT" not in r.alerts[0] and "refused" not in r.alerts[0]
    r.step()                                       # the next tick checks
    assert len(r.alerts) == 2 and "paused now" in r.alerts[1]


def test_a_lost_pause_that_never_arrived_is_said_so_and_tried_again_soon():
    r = Rig(verdicts=[FAILED] * 10)
    r.pause_lost, r.pause_shows = True, False      # neither the pause nor its answer arrived
    r.step(times=4)
    r.step(times=8)                                # still printing once the grace (60 s) is over
    assert "still running" in r.alerts[-1] and r.pauses == 1
    r.step(times=4)                                # one more failed look (30 s on) pauses again
    assert r.pauses == 2


def test_failed_pause_is_reported_and_retried():
    r = Rig(verdicts=[FAILED] * 10)
    r.pause_error = "The printer didn't answer 'pause'."
    r.step(times=6)
    assert r.pauses == 0 and "could NOT pause" in r.alerts[0]
    r.pause_error = None
    r.step(times=8)
    assert r.pauses == 1


def test_switched_off_watcher_does_nothing():
    r = Rig(verdicts=[FAILED, FAILED], scores=[5.0] * 50)
    r.watcher.enabled = False
    r.step(times=40)
    assert r.looks == 0 and r.pauses == 0


# ---------- the pieces around it ----------

def test_detector_sums_detection_confidences_and_survives_errors():
    ok = SimpleNamespace(status_code=200, json=lambda: {"detections": [["failure", 0.3, [1, 2, 3, 4]],
                                                                       ["failure", 0.45, [5, 6, 7, 8]]]})
    seen = {}
    d = w.Detector("http://127.0.0.1:3333/", "http://host/camera/webcam.jpg",
                   get=lambda url, params: (seen.update(url=url, params=params), ok)[1])
    assert d.score() == pytest.approx(0.75)
    assert seen == {"url": "http://127.0.0.1:3333/p/", "params": {"img": "http://host/camera/webcam.jpg"}}
    assert w.Detector("http://x", "y", get=lambda u, p: SimpleNamespace(status_code=503)).score() is None

    def boom(u, p):
        raise OSError("refused")
    assert w.Detector("http://x", "y", get=boom).score() is None


class FakeMessages:
    def __init__(self, reply):
        self.reply, self.request = reply, None

    def create(self, **kwargs):
        self.request = kwargs
        return self.reply


def claude(text=None, stop_reason="end_turn"):
    content = [SimpleNamespace(type="thinking", thinking="")]
    if text is not None:
        content.append(SimpleNamespace(type="text", text=text))
    messages = FakeMessages(SimpleNamespace(stop_reason=stop_reason, content=content))
    return w.ClaudeJudge("key", client=SimpleNamespace(beta=SimpleNamespace(messages=messages))), messages


def reply(**over):
    data = {"observations": "Printer camera: part at centre.", "visibility": "good", "failure_mode": "none",
            "seen_in": [], "verdict": "ok", "confidence": 0.9, "reason": "Fine.", "check_next": ""}
    return json.dumps({**data, **over})


def texts(content):
    return [c["text"] for c in content if c["type"] == "text"]


def test_claude_request_carries_both_pictures_status_and_a_schema():
    judge, messages = claude(reply(verdict="failed", confidence=1.7, reason="Blob on nozzle.",
                                   failure_mode="nozzle_blob", seen_in=["Printer camera", "Webcam"]))
    v = judge.look({"printer": b"AAA", "webcam": b"BBB"},
                   {"file": "part", "progress_percent": 40, "layer": 12, "total_layers": 100}, 0.55)
    assert (v.verdict, v.confidence, v.reason) == ("failed", 1.0, "Blob on nozzle.")   # confidence clamped
    assert v.failure_mode == "nozzle_blob" and v.seen_in == ["Printer camera", "Webcam"]
    req = messages.request
    assert req["model"] == "claude-opus-5-5" and "thinking" not in req and "tool_choice" not in req
    schema = req["output_config"]["format"]["schema"]
    assert schema["properties"]["verdict"]["enum"] == ["ok", "watch", "failed"]
    # Observations come before the verdict: structured output writes fields in schema order.
    assert list(schema["properties"])[0] == "observations" and set(schema["required"]) == set(schema["properties"])
    images = [c for c in req["messages"][0]["content"] if c["type"] == "image"]
    assert len(images) == 2 and images[0]["source"]["media_type"] == "image/jpeg"
    text = " ".join(texts(req["messages"][0]["content"]))
    assert "Printer camera" in text and "Webcam" in text and 'printing "part", layer 12 of 100 (40% done)' in text
    assert "SPAGHETTI DETECTOR: 0.55" in text


def test_claude_request_puts_what_to_expect_before_the_pictures_and_the_detector_after():
    from printer_control.job import Job, Part
    judge, messages = claude(reply())
    info = Job(parts=[Part("nut_top", (106.5, 121.7, 116.4, 131.4), 13.8)], filament="PETG", color="#000000",
               layer_height=0.2, previews={"top-down": b"PNG"})
    frames = {"printer": b"P", "webcam (shot 1 of 3)": b"W1", "webcam (shot 2 of 3)": b"W2",
              "webcam (shot 3 of 3)": b"W3"}
    judge.look(frames, {"file": "part", "layer": 75, "filament": {"type": "PETG", "color": "#000000"}}, 0.3, info)
    content = messages.request["messages"][0]["content"]
    order = [c["text"].split(":")[0].split(",")[0] if c["type"] == "text" else c["source"]["media_type"]
             for c in content]
    assert order == ["PRINTER STATUS right now", "WHAT SHOULD BE ON THE BED (from the slicer file",
                     "SLICER PREVIEW (top-down)", "image/png", "CAMERA PICTURES",
                     "Printer camera", "image/jpeg", "Webcam", "image/jpeg", "Webcam", "image/jpeg",
                     "Webcam", "image/jpeg", "AUTOMATIC SPAGHETTI DETECTOR", "Judge this look."]
    text = " ".join(texts(content))
    assert "Webcam, shot 2 of 3, about 4 seconds after shot 1" in text
    assert "nut_top" in text and "about 15 mm" in text and "not a camera" in text
    assert "small" in messages.request["system"] and "Absence alone is never enough" in messages.request["system"]


def test_claude_is_told_when_the_job_is_unknown_not_to_call_a_bare_bed_a_failure():
    judge, messages = claude(reply())
    judge.look({"webcam": b"W"}, {"file": "part"}, None)
    text = " ".join(texts(messages.request["messages"][0]["content"]))
    assert "WHAT SHOULD BE ON THE BED: unknown" in text and "Do not treat a bare-looking bed" in text
    assert "SPAGHETTI DETECTOR: no reading" in text


def test_a_failed_verdict_seen_in_one_picture_of_several_is_not_a_strike():
    four = {"printer": b"P", "webcam (shot 1 of 3)": b"1", "webcam (shot 2 of 3)": b"2", "webcam (shot 3 of 3)": b"3"}
    one = w.Verdict("failed", 0.95, "Tangle.", seen_in=["Webcam, shot 2 of 3"])
    two = w.Verdict("failed", 0.95, "Tangle.", seen_in=["webcam, shot 2 of 3", "Printer camera"])
    unmatched = w.Verdict("failed", 0.95, "Tangle.", seen_in=["the left one", "the right one"])
    assert not w.counts_as_strike(one, four)
    assert w.counts_as_strike(two, four)                      # labels compared case-insensitively
    assert w.counts_as_strike(unmatched, four)                # labels that match nothing: count the list
    assert w.counts_as_strike(one, {"webcam": b"1"})          # one picture sent: one is all there is
    assert not w.counts_as_strike(w.Verdict("failed", 0.79, "Tangle.", seen_in=["a", "b"]), four)
    assert not w.counts_as_strike(w.Verdict("watch", 0.95, "Tangle.", seen_in=["a", "b"]), four)


def test_the_watcher_does_not_strike_on_a_failure_only_one_picture_shows():
    lone = w.Verdict("failed", 0.95, "Tangle.", seen_in=["Webcam, shot 1 of 3"])
    r = Rig(verdicts=[lone, lone, lone])
    r.frames = lambda: {"printer": b"P", "webcam (shot 1 of 3)": b"1", "webcam (shot 2 of 3)": b"2"}
    r.watcher.frames = r.frames
    r.step(times=200)
    assert r.pauses == 0 and r.watcher.last_verdict.failure_mode is None


def test_claude_refusal_or_cut_off_reply_is_no_opinion_not_a_verdict():
    assert claude(stop_reason="refusal")[0].look({"printer": b"A"}, {}, None) is None
    assert claude('{"verdict": "fai', stop_reason="max_tokens")[0].look({"printer": b"A"}, {}, None) is None


# --- how often Claude looks: the detector is the main watch, Claude a sparse baseline ---------
# Defaults (Schedule): about 1/8 of the print's length, clamped to 3..15 min; 1.5 min for the
# first 10 layers; 10 min when the length is unknown; at most 5 min when the detector is blind.

SCHED = w.Schedule()


def interval(blind=False, **kw):
    args = dict(total_minutes=None, layer=50, minutes_watched=60)
    return w.check_interval(**{**args, **kw}, schedule=SCHED, blind=blind)


def test_the_default_schedule_is_the_detector_first_one():
    assert (SCHED.per_print, SCHED.lo, SCHED.hi, SCHED.fallback, SCHED.early, SCHED.early_layers,
            SCHED.blind_hi) == (8, 180, 900, 600, 90, 10, 300)


def test_a_half_hour_print_gets_a_look_about_every_four_minutes():
    assert interval(total_minutes=30)[0] == 225


def test_a_long_print_is_checked_at_the_longest_interval():
    assert interval(total_minutes=120)[0] == 900
    assert interval(total_minutes=600)[0] == 900


def test_a_very_short_print_is_checked_at_the_shortest_interval():
    assert interval(total_minutes=10)[0] == 180


def test_an_unknown_length_uses_the_fallback():
    seconds, why = interval(total_minutes=None)
    assert seconds == 600 and "unknown" in why


def test_the_first_layers_are_checked_densely_for_adhesion():
    seconds, why = interval(total_minutes=300, layer=3)
    assert seconds == 90 and "first layers" in why
    assert interval(total_minutes=300, layer=None, minutes_watched=4)[0] == 90   # layer unknown: by time
    assert interval(total_minutes=300, layer=None, minutes_watched=15)[0] == 900
    assert interval(total_minutes=None, layer=2)[0] == 90                         # even with no length


def test_with_the_detector_blind_claude_looks_closer():
    seconds, why = interval(total_minutes=120, blind=True)
    assert seconds == 300 and "detector" in why
    assert interval(total_minutes=None, blind=True)[0] == 300
    assert interval(total_minutes=30, blind=True)[0] == 225          # already closer than the cap
    assert interval(total_minutes=300, layer=3, blind=True)[0] == 90


def test_equal_bounds_give_a_fixed_interval():
    fixed = w.Schedule(lo=300, hi=300, fallback=300, early=300, blind_hi=300)
    assert w.check_interval(30, 2, 1, schedule=fixed)[0] == 300
    assert w.check_interval(None, 50, 60, schedule=fixed, blind=True)[0] == 300


def test_print_length_comes_from_the_slicer_file_first_then_the_status():
    job = SimpleNamespace(minutes=42)
    assert w.print_minutes(job, {"minutes_remaining": 10, "progress_percent": 50}) == 42
    assert w.print_minutes(None, {"minutes_remaining": 15, "progress_percent": 50}) == 30
    assert w.print_minutes(SimpleNamespace(minutes=None), {"minutes_remaining": 20, "progress_percent": 0}) == 20
    assert w.print_minutes(None, {"minutes_remaining": 1, "progress_percent": 99}) is None   # too late to tell
    assert w.print_minutes(None, {"minutes_remaining": None, "progress_percent": 50}) is None
    assert w.print_minutes(None, {}) is None


def scaled_rig(remaining=60, percent=50, layer=50, **kw):
    r = Rig(**kw)                          # default: a 2-hour print, well past the first layers
    r.watcher.schedule = w.Schedule()
    r.extra.update({"mc_remaining_time": remaining, "mc_percent": percent, "layer_num": layer})
    return r


def test_with_a_working_detector_a_long_print_gets_a_sparse_baseline_and_the_status_says_so():
    r = scaled_rig()
    r.step(times=181)                      # ~30 minutes of ticks
    assert r.looks == 3 and r.pauses == 0  # at 0, 15 and 30 minutes
    s = r.watcher.status()
    assert s["check_seconds"] == 900 and s["checking"].startswith("every 15 min")


def test_a_silent_detector_brings_the_looks_closer():
    r = scaled_rig()
    r.watcher.detector = lambda: None      # the detector stops answering
    r.step(times=61)                       # ~10 minutes
    assert r.looks == 3                    # at 0, 5 and 10 minutes
    assert "detector" in r.watcher.status()["checking"]


def test_no_detector_at_all_brings_the_looks_closer():
    r = scaled_rig(detector=False)
    r.step()
    assert r.watcher.status()["check_seconds"] == 300


def test_the_detector_still_makes_claude_look_at_once_between_sparse_looks():
    r = scaled_rig(scores=[0.0] * 30 + [0.9] * 5)
    r.step(times=35)                       # suspicious after ~5 minutes, long before the 15-minute look
    assert r.looks == 2


def test_the_first_layers_of_a_long_print_are_looked_at_every_ninety_seconds():
    r = scaled_rig(layer=2)
    r.step(times=19)                       # 3 minutes
    assert r.looks == 3                    # at 0, 1.5 and 3 minutes


def test_the_estimate_is_kept_when_the_end_of_the_print_hides_it():
    r = scaled_rig()
    r.step()
    r.extra.update({"mc_remaining_time": 0, "mc_percent": 100})
    r.t += 1000
    r.step()
    assert r.watcher.status()["check_seconds"] == 900


def test_a_failed_look_is_still_confirmed_thirty_seconds_later_on_the_sparse_schedule():
    r = scaled_rig(verdicts=[FAILED, FAILED])
    r.step(times=4)                        # 0 s: failed; 30 s: failed again, pause
    assert r.looks == 2 and r.pauses == 1


def test_a_broken_job_lookup_still_scales_from_the_status():
    def boom(state):
        raise RuntimeError("bad file")
    r = scaled_rig(job=boom)
    r.step()
    assert r.looks == 1 and r.watcher.status()["check_seconds"] == 900


def test_the_slicer_estimate_wins_over_the_status():
    r = scaled_rig(job=lambda state: SimpleNamespace(minutes=30, previews={}))
    r.step()
    assert r.watcher.status()["check_seconds"] == 225


def test_without_a_schedule_the_old_fixed_interval_holds():
    r = Rig()
    r.extra.update({"mc_remaining_time": 15, "mc_percent": 50, "layer_num": 2})
    r.step()
    assert r.watcher.status()["check_seconds"] == 300


# --- every look is recorded for the verdict database ------------------------------------------

def recorded_rig(**kw):
    r = Rig(**kw)
    r.records = []
    r.watcher.record = r.records.append
    return r


def test_every_look_is_recorded_with_its_trigger_pictures_and_verdict():
    r = recorded_rig(verdicts=[OK])
    r.step()
    [rec] = r.records
    assert rec["trigger"] == "start" and rec["frames"] == {"printer": b"jpeg"}
    assert rec["verdict"] is OK and rec["error"] is None and rec["status"]["file"] == "part"
    assert rec["time"] == 1000 and isinstance(rec["prompt_version"], str) and len(rec["prompt_version"]) == 8


def test_the_trigger_says_why_claude_looked():
    r = recorded_rig(verdicts=[OK, OK, FAILED, FAILED], scores=[0.0] * 31 + [0.9] * 20)
    r.step(times=40)
    assert [x["trigger"] for x in r.records] == ["start", "scheduled", "detector", "confirm"]


def test_a_failed_check_is_recorded_with_its_error():
    r = recorded_rig(verdicts=[RuntimeError("API down")])
    r.step()
    [rec] = r.records
    assert rec["verdict"] is None and "API down" in rec["error"]


def test_a_broken_recorder_never_stops_the_watcher_or_its_pause():
    r = recorded_rig(verdicts=[FAILED, FAILED])
    def boom(rec):
        raise OSError("disk full")
    r.watcher.record = boom
    r.step(times=4)
    assert r.pauses == 1
    assert any("disk full" in e["text"] for e in r.watcher.events)


# --- the first-layer check: one dedicated close look once layer 1 is down -----------------------

def layered_rig(layer, **kw):
    r = scaled_rig(layer=layer, **kw)
    r.watcher.schedule = w.Schedule(early=900)      # keep the dense early looks out of the way
    return r


def test_one_dedicated_look_comes_as_soon_as_layer_one_is_done():
    r = layered_rig(1)
    r.step(times=2)
    assert r.looks == 1                             # the ordinary first look
    r.extra["layer_num"] = 2
    r.step()
    assert r.looks == 2 and r.focuses == [None, "first_layer"]


def test_the_first_layer_look_is_recorded_with_its_own_trigger():
    r = layered_rig(1)
    r.records = []
    r.watcher.record = r.records.append
    r.step()
    r.extra["layer_num"] = 2
    r.step()
    assert [x["trigger"] for x in r.records] == ["start", "first-layer"]


def test_the_first_layer_look_happens_once_only():
    r = layered_rig(1)
    r.step()
    for layer in (2, 3, 4):
        r.extra["layer_num"] = layer
        r.step()
    assert r.focuses.count("first_layer") == 1


def test_a_print_joined_far_along_gets_no_first_layer_look():
    r = layered_rig(80)
    r.step(times=3)
    assert r.focuses == [None]


def test_a_failed_first_layer_is_confirmed_with_the_same_focus_and_pauses_on_two():
    r = layered_rig(1, verdicts=[OK, FAILED, FAILED])
    r.step()
    r.extra["layer_num"] = 2
    r.step(times=5)
    assert r.focuses[:3] == [None, "first_layer", "first_layer"] and r.pauses == 1


def test_a_judge_that_takes_no_focus_still_works():
    r = layered_rig(1)
    r.watcher.judge = lambda frames, status, score, job=None: OK
    r.step()
    r.extra["layer_num"] = 2
    r.step()
    assert r.watcher.last_verdict is OK


def test_the_judge_is_told_to_check_adhesion_and_may_name_a_first_layer_failure():
    judge, messages = claude(reply(failure_mode="first_layer"))
    judge.look({"printer": b"AAA"}, {"file": "part", "layer": 2}, None, focus="first_layer")
    said = " ".join(texts(messages.request["messages"][0]["content"]))
    assert "FIRST-LAYER CHECK" in said and "not stuck" in said
    assert "first_layer" in messages.request["output_config"]["format"]["schema"]["properties"]["failure_mode"]["enum"]
    judge.look({"printer": b"AAA"}, {"file": "part", "layer": 12}, None)
    assert "FIRST-LAYER CHECK" not in " ".join(texts(messages.request["messages"][0]["content"]))


# --- the expected picture: what the slicer says the print looks like now, for the judge only ----

def test_the_judge_gets_the_expected_picture_for_the_current_layer():
    seen = []
    r = scaled_rig(layer=12, job=lambda state: SimpleNamespace(minutes=None, previews={}))
    r.watcher.expected = lambda state: seen.append(st.summarize(state)["layer"]) or b"png"
    r.step()
    assert r.expecteds == [b"png"] and seen == [12]


def test_no_expected_picture_means_the_judge_is_called_as_before():
    r = scaled_rig()
    r.watcher.expected = lambda state: None
    r.watcher.judge = lambda frames, status, score, job=None: OK       # takes no expected at all
    r.step()
    assert r.watcher.last_verdict is OK


def test_a_broken_expected_picture_does_not_stop_the_check():
    r = scaled_rig()
    def boom(state):
        raise RuntimeError("bad gcode")
    r.watcher.expected = boom
    r.step()
    assert r.looks == 1 and r.expecteds == [None]


def test_claude_sees_the_expected_picture_after_the_slicer_previews_and_before_the_cameras():
    from printer_control.job import Job
    judge, messages = claude(reply())
    info = Job(filament="PETG", layer_height=0.2, previews={"top-down": b"PNG"})
    judge.look({"printer": b"P"}, {"file": "part", "layer": 12}, 0.3, info, expected=b"EXPECTED-PNG")
    content = messages.request["messages"][0]["content"]
    order = [c["text"].split(":")[0].split(",")[0] if c["type"] == "text" else c["source"]["media_type"]
             for c in content]
    assert order == ["PRINTER STATUS right now", "WHAT SHOULD BE ON THE BED (from the slicer file",
                     "SLICER PREVIEW (top-down)", "image/png", "EXPECTED AT LAYER 12", "image/png",
                     "CAMERA PICTURES", "Printer camera", "image/jpeg", "AUTOMATIC SPAGHETTI DETECTOR",
                     "Judge this look."]
    said = " ".join(texts(content))
    assert "not a camera picture" in said and "front of the bed is at the bottom" in said
    judge.look({"printer": b"P"}, {"file": "part", "layer": 12}, None)
    assert "EXPECTED AT LAYER" not in " ".join(texts(messages.request["messages"][0]["content"]))


# --- fixes from the Opus review: the confirm gap, confidence, stale expected pictures, strike pictures ---

def test_a_first_layer_look_never_cuts_the_confirm_gap_short():
    r = layered_rig(1, verdicts=[FAILED, FAILED])
    r.step()                                   # t=0: failed, a strike, the confirming look is due at t=30
    r.extra["layer_num"] = 2                   # layer 2 arrives at t=10
    r.step(times=2)                            # t=10, t=20
    assert r.looks == 1 and r.pauses == 0
    r.step()                                   # t=30: the confirming look, still asked about the first layer
    assert r.looks == 2 and r.focuses[-1] == "first_layer" and r.pauses == 1


def test_the_detector_does_not_pull_a_pending_confirming_look_forward():
    r = scaled_rig()
    wt = r.watcher
    wt._strike, wt._next_look, wt._last_early = r.t, r.t + 30, 0.0
    wt.detector = lambda: 1.0
    for _ in range(5):
        wt._sample_detector(r.t)
    assert wt.score >= w.SUSPECT and wt._next_look == r.t + 30


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", "true", '"Infinity"', '"nan"', "null", '"high"'])
def test_a_confidence_that_is_not_a_real_number_is_an_error_never_full_confidence(bad):
    body = ('{"verdict":"failed","confidence":%s,"reason":"x","seen_in":["a","b"],"failure_mode":"spaghetti"}' % bad)
    with pytest.raises(ValueError):
        w.parse_verdict(body)


def test_a_confidence_slightly_out_of_range_is_still_clamped():
    assert w.parse_verdict('{"verdict":"ok","confidence":1.7,"reason":"x"}').confidence == 1.0
    assert w.parse_verdict('{"verdict":"ok","confidence":"0.6","reason":"x"}').confidence == 0.6


def test_the_expected_picture_is_only_used_when_the_job_file_was_read_for_this_print():
    r = scaled_rig(job=lambda state: None)         # the lookup found nothing (the old file may still be there)
    r.watcher.expected = lambda state: b"stale-png"
    r.step()
    assert r.expecteds == [None]


def test_naming_only_the_expected_or_preview_pictures_is_not_a_strike():
    frames = {"printer": b"a", "webcam": b"b"}
    only_aids = w.Verdict("failed", 0.95, "x", seen_in=["Expected picture", "Slicer preview (top-down)"])
    assert not w.counts_as_strike(only_aids, frames)
    assert not w.counts_as_strike(w.Verdict("failed", 0.95, "x", seen_in=["Printer camera", "Expected picture"]), frames)
    assert w.counts_as_strike(w.Verdict("failed", 0.95, "x", seen_in=["Printer camera", "Webcam"]), frames)
    assert w.counts_as_strike(w.Verdict("failed", 0.95, "x", seen_in=["the front camera", "the other camera"]), frames)


# --- a heartbeat, so something can tell that the watcher itself has stopped ----------------------

def test_the_watcher_beats_on_every_tick_even_when_nothing_is_printing():
    r = Rig()
    r.state = "IDLE"
    assert r.watcher.heartbeat()["age"] is None             # not run yet
    r.step()
    assert r.watcher.heartbeat()["age"] == 10               # ticked at t=1000, now t=1010
    assert r.watcher.heartbeat()["alive"] is False          # no loop thread: the rig calls tick() itself


def test_a_dead_loop_is_restarted_and_a_live_one_is_left_alone():
    r = Rig()
    starts = []
    r.watcher._start_loop = lambda every: starts.append(every)
    r.watcher.restart()
    assert starts == [10.0]                                  # no loop yet: started
    r.watcher._thread = SimpleNamespace(is_alive=lambda: True)
    r.watcher.restart()
    assert starts == [10.0]                                  # alive: nothing to do
    r.watcher._thread = SimpleNamespace(is_alive=lambda: False)
    r.watcher.restart()
    assert starts == [10.0, 10.0]


def test_starting_the_loop_twice_never_leaves_two_loops_running():
    import threading
    r = Rig()
    r.state = "IDLE"
    before = threading.active_count()
    r.watcher.run_forever(every=3600)
    r.watcher.run_forever(every=3600)
    r.watcher.restart()
    assert threading.active_count() == before + 1


# --- "Check now": a look on demand, through the same machinery and the same rules ----------------

def test_check_now_makes_the_next_tick_look_even_though_the_schedule_says_later():
    r = scaled_rig()
    r.records = []
    r.watcher.record = r.records.append
    r.step()                                           # the first look; the next is 15 minutes away
    assert r.looks == 1
    assert r.watcher.request_look() is True
    r.step()
    assert r.looks == 2 and r.records[-1]["trigger"] == "manual"
    r.step(times=3)
    assert r.looks == 2                                # back to the schedule afterwards


def test_check_now_is_refused_when_nothing_is_printing_or_there_is_no_judge_or_the_watcher_is_off():
    r = scaled_rig()
    r.state = "FINISH"
    r.step()
    assert r.watcher.request_look() is False
    r = scaled_rig(judge=False)
    assert r.watcher.request_look() is False
    r = scaled_rig()
    r.watcher.enabled = False
    assert r.watcher.request_look() is False


def test_one_failed_look_from_check_now_never_pauses_it_takes_the_usual_two():
    r = scaled_rig(verdicts=[OK, FAILED, FAILED])
    r.step()
    r.watcher.request_look()
    r.step()
    assert r.pauses == 0                               # one failed verdict: a strike, not a pause
    r.step(times=4)                                    # the confirming look 30 s later
    assert r.pauses == 1


def test_check_now_never_cuts_the_gap_before_a_confirming_look_short():
    r = scaled_rig(verdicts=[FAILED, FAILED])
    r.step()                                           # failed: a strike, the confirming look is 30 s away
    assert r.looks == 1
    assert r.watcher.request_look() is False           # refused while a confirming look is pending
    r.step(times=2)                                    # t=10, t=20
    assert r.looks == 1 and r.pauses == 0
    r.step()                                           # t=30: the confirming look, on its own schedule
    assert r.looks == 2 and r.pauses == 1


def test_a_request_made_between_ticks_is_taken_by_the_next_tick_and_labelled_manual_once():
    r = scaled_rig()
    r.records = []
    r.watcher.record = r.records.append
    r.step()
    assert r.watcher.request_look() is True
    assert r.watcher._next_look > r.t                  # nothing is changed behind the loop's back
    r.step()
    r.step(times=40)
    assert [x["trigger"] for x in r.records].count("manual") == 1


def test_a_confirming_look_with_no_verdict_keeps_the_confirm_gap_and_check_now_works():
    r = scaled_rig(verdicts=[FAILED, RuntimeError("api down"), FAILED])
    r.step()                                       # strike
    r.step(seconds=30)                             # confirming look errors out
    assert r.watcher._next_look <= r.t - 30 + w.CONFIRM_SECONDS      # r.t has moved on 30 s since the look


def test_a_strike_does_not_survive_the_owner_pausing_and_resuming():
    r = Rig(verdicts=[FAILED, FAILED, FAILED])
    r.step()                                       # strike
    r.state = "PAUSE"
    r.step(times=60)
    r.state = "RUNNING"
    r.step()
    assert r.pauses == 0                           # one failed look after a resume is a new strike, not a pause


def test_a_late_pause_after_a_lost_answer_is_not_written_off_after_one_tick():
    r = Rig(verdicts=[FAILED] * 10)
    r.pause_lost, r.pause_shows = True, False
    r.step(times=4)
    r.step()                                       # ~10 s after the pause: still inside the grace
    assert not any("still running" in a for a in r.alerts)
    r.state = "PAUSE"
    r.step()
    assert "paused now" in r.alerts[-1]
