"""The judge is pluggable: Anthropic, any OpenAI-compatible endpoint, or none. The pause rules do not
live in a backend, so every backend is held to the same shape."""
import json
from types import SimpleNamespace

import pytest

from printer_control import judges
from printer_control import watcher as w


def answer(**over):
    data = {"observations": "Printer camera: part at centre.", "visibility": "good", "failure_mode": "none",
            "seen_in": [], "verdict": "ok", "confidence": 0.9, "reason": "Fine.", "check_next": ""}
    return {**data, **over}


# ---------- reading an answer: strict where it must be, tolerant of how small models wrap JSON ----------

def test_a_clean_answer_becomes_a_verdict():
    v = w.parse_verdict(json.dumps(answer(verdict="failed", confidence=1.7, failure_mode="spaghetti",
                                          seen_in=["Webcam"], reason="Loops.")))
    assert (v.verdict, v.confidence, v.failure_mode, v.seen_in, v.reason) == ("failed", 1.0, "spaghetti", ["Webcam"], "Loops.")


def test_an_answer_wrapped_in_a_code_fence_or_chatter_is_still_read():
    body = json.dumps(answer(verdict="watch", confidence=0.6))
    assert w.parse_verdict("```json\n" + body + "\n```").verdict == "watch"
    assert w.parse_verdict("Sure! Here is my answer:\n" + body + "\nHope that helps.").verdict == "watch"


def test_an_unknown_failure_mode_becomes_other_and_extra_fields_are_ignored():
    v = w.parse_verdict(json.dumps(answer(failure_mode="melted", extra="x")))
    assert v.failure_mode == "other" and v.verdict == "ok"


@pytest.mark.parametrize("bad", ["", "not json at all", "{broken", json.dumps({"verdict": "ok"}),
                                 json.dumps(answer(verdict="maybe")), json.dumps(answer(confidence="high")),
                                 json.dumps([1, 2]), json.dumps(answer(reason=None))])
def test_an_unusable_answer_is_an_error_never_a_verdict(bad):
    with pytest.raises(ValueError):
        w.parse_verdict(bad)


def test_a_failed_verdict_with_no_picture_named_cannot_count_as_a_strike_even_at_full_confidence():
    v = w.parse_verdict(json.dumps(answer(verdict="failed", confidence=1.0, seen_in=[])))
    assert not w.counts_as_strike(v, {"printer": b"a", "webcam": b"b"})     # the pause rule stays in the watcher


# ---------- the OpenAI-compatible backend ----------

class FakeHTTP:
    def __init__(self, reply, status=200):
        self.reply, self.status, self.calls = reply, status, []

    def __call__(self, url, headers, body):
        self.calls.append((url, headers, body))
        return SimpleNamespace(status_code=self.status, json=lambda: self.reply, text=json.dumps(self.reply))


def chat(content=None, finish="stop", refusal=None):
    message = {"role": "assistant", "content": content}
    if refusal:
        message["refusal"] = refusal
    return {"choices": [{"message": message, "finish_reason": finish}]}


def judge(http, **kw):
    return judges.OpenAIJudge("http://localhost:11434/v1/", "key-1", "llava", post=http, **kw)


def test_the_request_has_the_prompt_the_labelled_pictures_and_a_schema():
    http = FakeHTTP(chat(json.dumps(answer(verdict="failed", confidence=0.9, seen_in=["Printer camera", "Webcam"],
                                           failure_mode="spaghetti", reason="Loops."))))
    v = judge(http).look({"printer": b"AAA", "webcam": b"BBB"}, {"file": "part", "layer": 12}, 0.5,
                         expected=b"EXP", focus="first_layer")
    url, headers, body = http.calls[0]
    assert url == "http://localhost:11434/v1/chat/completions" and headers["Authorization"] == "Bearer key-1"
    assert body["model"] == "llava" and body["temperature"] == 0
    system, user = body["messages"]
    assert system == {"role": "system", "content": w.PROMPT} and user["role"] == "user"
    images = [p for p in user["content"] if p["type"] == "image_url"]
    assert len(images) == 3                                             # expected + two cameras
    assert all(p["image_url"]["url"].startswith(("data:image/png;base64,", "data:image/jpeg;base64,")) for p in images)
    said = " ".join(p["text"] for p in user["content"] if p["type"] == "text")
    assert "FIRST-LAYER CHECK" in said and "EXPECTED AT LAYER 12" in said and "Printer camera" in said
    assert body["response_format"]["json_schema"]["schema"] == w.SCHEMA
    assert (v.verdict, v.failure_mode) == ("failed", "spaghetti")


def test_no_key_means_no_authorization_header_for_a_local_server():
    http = FakeHTTP(chat(json.dumps(answer())))
    judges.OpenAIJudge("http://localhost:8080/v1", "", "m", post=http).look({"printer": b"A"}, {}, None)
    assert "Authorization" not in http.calls[0][1]


def test_a_cut_off_or_refused_reply_is_no_opinion():
    assert judge(FakeHTTP(chat(json.dumps(answer()), finish="length"))).look({"printer": b"A"}, {}, None) is None
    assert judge(FakeHTTP(chat(None, refusal="I can't help"))).look({"printer": b"A"}, {}, None) is None
    assert judge(FakeHTTP({"choices": []})).look({"printer": b"A"}, {}, None) is None


def test_an_http_error_or_gibberish_raises_so_the_watcher_logs_it():
    with pytest.raises(RuntimeError, match="401"):
        judge(FakeHTTP({"error": "bad key"}, status=401)).look({"printer": b"A"}, {}, None)
    with pytest.raises(ValueError):
        judge(FakeHTTP(chat("I think the print looks fine"))).look({"printer": b"A"}, {}, None)


def test_the_watcher_survives_a_judge_that_raises_and_never_pauses_on_it():
    from tests.test_watcher import Rig
    r = Rig()
    r.watcher.judge = judge(FakeHTTP(chat("nonsense"))).look
    r.step(times=3)
    assert r.pauses == 0 and any(e["kind"] == "error" for e in r.watcher.events)


# ---------- choosing a backend from the config ----------

def cfg(**kw):
    from printer_control.config import Config
    return Config(**kw)


def test_the_default_is_claude_when_there_is_a_key_and_nothing_when_there_is_not():
    assert judges.make(cfg()) is None
    assert judges.make(cfg(anthropic_api_key="k", watch_model="m"), client=object()).__self__.model == "m"


def test_openai_needs_a_url_and_a_model_and_unknown_names_are_refused():
    judge = judges.make(cfg(judge="openai", judge_url="http://x/v1", judge_model="llava"))
    assert isinstance(judge.__self__, judges.OpenAIJudge)
    with pytest.raises(ValueError, match="judge_url"):
        judges.make(cfg(judge="openai", judge_model="llava"))
    with pytest.raises(ValueError, match="judge_model"):
        judges.make(cfg(judge="openai", judge_url="http://x/v1"))
    with pytest.raises(ValueError, match="nonsense"):
        judges.make(cfg(judge="nonsense"))


def test_none_switches_claude_off_even_with_a_key_and_anthropic_without_a_key_is_refused():
    assert judges.make(cfg(judge="none", anthropic_api_key="k")) is None
    with pytest.raises(ValueError, match="anthropic_api_key"):
        judges.make(cfg(judge="anthropic"))


def test_the_model_name_recorded_with_each_look_follows_the_backend():
    assert judges.model_name(cfg(judge="openai", judge_model="llava", watch_model="claude-x")) == "llava"
    assert judges.model_name(cfg(anthropic_api_key="k", watch_model="claude-x")) == "claude-x"
    assert judges.model_name(cfg()) == ""


# ---------- the bed check: is the plate empty before a new print starts ----------

def bed_answer(**over):
    return {**{"observations": "Webcam: bare plate.", "visibility": "good", "empty": True, "confidence": 0.9, "what": ""}, **over}


def test_a_bed_answer_is_read_and_a_confidence_that_is_not_a_number_is_refused():
    v = w.parse_bed(json.dumps(bed_answer(empty=False, confidence=0.82, what="a part at the front left")))
    assert (v.empty, v.confidence, v.what) == (False, 0.82, "a part at the front left")
    assert w.parse_bed("```json\n" + json.dumps(bed_answer()) + "\n```").empty is True
    for bad in ('{"empty": "yes", "confidence": 0.9}', '{"empty": true, "confidence": NaN}', '{"empty": true}',
                '{"empty": true, "confidence": true}', "nope", json.dumps(bed_answer(what=None))):
        with pytest.raises(ValueError):
            w.parse_bed(bad)
    assert len(w.parse_bed(json.dumps(bed_answer(what="x" * 900))).what) <= 200


def test_claude_is_shown_the_cameras_and_asked_only_whether_the_plate_is_empty():
    from tests.test_watcher import claude, reply, texts
    judge, messages = claude(json.dumps(bed_answer(empty=False, confidence=0.9, what="a printed part, centre")))
    v = judge.check_bed({"printer": b"AAA", "webcam": b"BBB"})
    assert (v.empty, v.what) == (False, "a printed part, centre")
    req = messages.request
    assert req["system"] == w.BED_PROMPT and "EMPTY" in req["system"]
    schema = req["output_config"]["format"]["schema"]
    assert schema == w.BED_SCHEMA and set(schema["required"]) == set(schema["properties"])
    content = req["messages"][0]["content"]
    assert [c["type"] for c in content].count("image") == 2
    assert any("Printer camera" in t for t in texts(content)) and any("Webcam" in t for t in texts(content))


def test_a_cut_off_claude_answer_to_the_bed_check_is_no_opinion():
    from tests.test_watcher import claude
    judge, _ = claude(json.dumps(bed_answer()), stop_reason="max_tokens")
    assert judge.check_bed({"printer": b"AAA"}) is None


def test_the_openai_backend_asks_the_same_bed_question():
    http = FakeHTTP(chat(json.dumps(bed_answer(empty=True, confidence=0.7))))
    v = judge(http).check_bed({"printer": b"AAA", "webcam": b"BBB"})
    assert v.empty is True and v.confidence == 0.7
    body = http.calls[0][2]
    assert body["messages"][0] == {"role": "system", "content": w.BED_PROMPT}
    assert body["response_format"]["json_schema"]["schema"] == w.BED_SCHEMA
    assert len([p for p in body["messages"][1]["content"] if p["type"] == "image_url"]) == 2
    assert judge(FakeHTTP(chat(None, refusal="no"))).check_bed({"printer": b"A"}) is None


def test_make_bed_follows_the_judge_and_can_be_switched_off():
    assert judges.make_bed(cfg()) is None
    assert judges.make_bed(cfg(anthropic_api_key="k"), client=object()).__self__.model == "claude-opus-5-5"
    assert judges.make_bed(cfg(anthropic_api_key="k", bed_check=False), client=object()) is None
    assert isinstance(judges.make_bed(cfg(judge="openai", judge_url="http://x/v1", judge_model="m")).__self__, judges.OpenAIJudge)


def test_an_out_of_range_confidence_is_refused_for_the_bed_not_read_as_full_confidence():
    for bad in (30, 1.6, 100):
        with pytest.raises(ValueError):
            w.parse_bed(json.dumps(bed_answer(empty=False, confidence=bad)))
    assert w.parse_bed(json.dumps(bed_answer(confidence=1.02))).confidence == 1.0       # rounding noise is fine


def test_the_claude_bed_check_uses_its_own_short_timeout_and_no_retries():
    from tests.test_watcher import claude
    judge, messages = claude(json.dumps(bed_answer()))
    seen = {}
    real = judge.client

    class Wrapped:
        beta = real.beta

        def with_options(self, **kw):
            seen.update(kw)
            return real
    judge.client = Wrapped()
    assert judge.check_bed({"printer": b"AAA"}).empty is True
    assert seen == {"timeout": w.BED_JUDGE_SECONDS, "max_retries": 0}


def test_a_hung_bed_judge_is_given_up_on_after_the_limit_not_waited_for():
    import time as _t
    assert w.with_timeout(lambda x: x * 2, 21, 5) == 42
    start = _t.time()
    assert w.with_timeout(lambda x: _t.sleep(3), None, 0.2) is None
    assert _t.time() - start < 1.5
    assert w.with_timeout(lambda x: 1 / 0, None, 5) is None                 # an error is no opinion too


# ---------- reading a filament spool's label ----------

def label_answer(**over):
    return {**{"material": "PLA+", "color_name": "Bone White", "color_hex": "#E3DAC9", "brand": "Inland",
               "weight_g": 1000, "diameter_mm": 1.75, "nozzle_min": 190, "nozzle_max": 230, "bed_min": 50,
               "bed_max": 60}, **over}


def test_a_label_answer_is_read_with_unprinted_fields_as_none():
    facts = judges.parse_label("```json\n" + json.dumps(label_answer(brand=None, bed_min=None, bed_max=None)) + "\n```")
    assert facts["material"] == "PLA+" and facts["color_hex"] == "#E3DAC9" and facts["nozzle_max"] == 230
    assert facts["brand"] is None and facts["bed_min"] is None
    assert judges.parse_label(json.dumps({"material": "PETG"}))["color_hex"] is None     # missing counts as unprinted
    assert judges.parse_label(json.dumps(label_answer(weight_g="1 kg", nozzle_min="hot")))["weight_g"] is None
    for bad in ("", "nope", "[1]", json.dumps({"color_hex": "#FFFFFF"})):           # no material at all: nothing usable
        with pytest.raises(ValueError):
            judges.parse_label(bad)


def test_claude_reads_a_label_from_one_picture_with_a_schema():
    from tests.test_watcher import claude
    judge, messages = claude(json.dumps(label_answer()))
    read = judges.make_label(cfg(anthropic_api_key="k"), client=judge.client)
    facts = read(b"\xff\xd8jpegbytes")
    assert facts["color_name"] == "Bone White" and facts["bed_max"] == 60
    req = messages.request
    assert req["system"] == judges.LABEL_PROMPT
    schema = req["output_config"]["format"]["schema"]
    assert schema == judges.LABEL_SCHEMA and set(schema["required"]) == set(schema["properties"])
    content = req["messages"][0]["content"]
    assert [c["type"] for c in content].count("image") == 1
    assert content[0]["source"]["media_type"] == "image/jpeg" or content[1]["source"]["media_type"] == "image/jpeg"


def test_a_png_is_sent_as_a_png_and_a_cut_off_answer_is_no_reading():
    from tests.test_watcher import claude
    judge, messages = claude(json.dumps(label_answer()))
    judges.make_label(cfg(anthropic_api_key="k"), client=judge.client)(b"\x89PNG\r\n\x1a\nxx")
    images = [c for c in messages.request["messages"][0]["content"] if c["type"] == "image"]
    assert images[0]["source"]["media_type"] == "image/png"
    cut, _ = claude(json.dumps(label_answer()), stop_reason="max_tokens")
    assert judges.make_label(cfg(anthropic_api_key="k"), client=cut.client)(b"\xff\xd8x") is None


def test_the_openai_backend_reads_a_label_too():
    http = FakeHTTP(chat(json.dumps(label_answer(material="PETG"))))
    assert callable(judges.make_label(cfg(judge="openai", judge_url="http://x/v1", judge_model="m")))
    reader = judges.OpenAIJudge("http://x/v1", "", "m", post=http)
    facts = judges.read_label_openai(reader, b"\xff\xd8abc")
    assert facts["material"] == "PETG"
    body = http.calls[0][2]
    assert body["messages"][0] == {"role": "system", "content": judges.LABEL_PROMPT}
    assert body["response_format"]["json_schema"]["schema"] == judges.LABEL_SCHEMA
    assert body["messages"][1]["content"][0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert judges.read_label_openai(judge(FakeHTTP(chat(None, refusal="no"))), b"\xff\xd8abc") is None
    with pytest.raises(RuntimeError, match="500"):
        judges.read_label_openai(judge(FakeHTTP({}, status=500)), b"\xff\xd8abc")


def test_make_label_is_off_with_no_judge():
    assert judges.make_label(cfg()) is None
    assert judges.make_label(cfg(anthropic_api_key="k", bed_check=False), client=object()) is not None   # not tied to the bed check
