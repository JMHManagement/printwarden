"""The watcher's prompts describe the printer that is connected: the A1's wording is pinned (it was tuned on
real frames), the P1S gets its own description, and nothing about a bed that slides. Room-specific wording
comes only from the owner's `watch_room_notes`."""
import json
from pathlib import Path

import pytest

from printer_control import job, judges, printers, watcher as w
from printer_control.printers import A1, P1S

FIXTURES = Path(__file__).parent / "fixtures"
A1_PROMPT_VERSION = "8d1808c1"      # the generic A1 prompt (no room notes); the verdict database keys on it
P1S_PROMPT_VERSION = "91dfaf5f"     # unchanged since the P1S was added


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8").replace("\r\n", "\n")


# ---------- the A1's wording is pinned ----------

def test_the_a1_prompts_are_byte_identical_to_the_pinned_fixtures():
    assert w.prompt_for(A1) == fixture("a1_watcher_prompt.txt")
    assert w.bed_prompt_for(A1) == fixture("a1_bed_prompt.txt")
    assert w.FIRST_LAYER_FOCUS == fixture("a1_first_layer_focus.txt")
    assert w.PROMPT == w.prompt_for(A1) and w.BED_PROMPT == w.bed_prompt_for(A1)


def test_the_prompt_versions_are_pinned_so_a_change_to_a_prompt_is_a_deliberate_one():
    assert w.PROMPT_VERSION == w.prompt_version(A1) == A1_PROMPT_VERSION
    assert w.prompt_version(P1S) == P1S_PROMPT_VERSION != w.prompt_version(A1)


# ---------- the P1S gets its own ----------

def test_the_p1s_prompt_carries_the_p1s_description_and_camera_view():
    prompt = w.prompt_for(P1S)
    assert P1S.machine_description in prompt and P1S.camera_view in prompt
    assert "Bambu Lab P1S 3D printer" in prompt
    desc = P1S.machine_description
    assert "enclosed CoreXY" in desc and "glass door" in desc and "lid" in desc
    assert "only up and down" in desc and "auxiliary part-cooling fan" in desc and "left side" in desc
    view = P1S.camera_view
    assert "front-left upper corner" in view and "inside the chamber" in view and "looking down across the bed" in view
    assert A1.machine_description not in prompt and A1.camera_view not in prompt


# the A1's look, and every cue that has the plate or the part sliding with a bed that moves in Y
A1_ONLY = ["A1", "open frame", "slides front to back", "moves forward and back", "the bed has moved", "the bed moved",
           "changes with the bed", "pushed forward", "moves with the plate", "gantry rises", "gantry is at",
           "wide-angle", "orange", "goes to the far left", "flow-calibration",
           "white box", "moves front to back", "shifts between shots", "low printer camera", "almost level"]


@pytest.mark.parametrize("text", [w.prompt_for(P1S), w.bed_prompt_for(P1S)], ids=["watch", "bed"])
def test_the_p1s_prompts_have_no_a1_look_and_no_bed_that_moves_front_to_back(text):
    for phrase in A1_ONLY:
        assert phrase not in text, phrase


def test_the_p1s_expectation_note_says_the_bed_only_goes_up_and_down():
    empty = job.Job()
    tail_a1 = job.expectation(empty, 5, None, model=A1).splitlines()[-1]
    tail_p1s = job.expectation(empty, 5, None, model=P1S).splitlines()[-1]
    assert tail_a1 == ("Positions are on the plate. The plate moves front to back, so a part's place in the "
                       "picture shifts between shots.")
    assert tail_a1 == job.expectation(empty, 5, None).splitlines()[-1]       # the default is the A1's
    assert "moves front to back" not in tail_p1s and "shifts" not in tail_p1s and "lowers" in tail_p1s


def test_the_a1_wording_still_says_the_bed_slides():
    assert "The bed slides front to back" in w.prompt_for(A1) and "The bed slides front to back" in w.bed_prompt_for(A1)


@pytest.mark.parametrize("model", list(printers.MODELS.values()), ids=lambda m: m.key)
def test_every_model_makes_complete_prompts(model):
    for text in (w.prompt_for(model), w.bed_prompt_for(model)):
        assert "<<" not in text and ">>" not in text
        assert f"Bambu Lab {model.key} 3D printer" in text
    assert model.machine_description and model.camera_view and model.bed_note


def test_the_pause_rules_and_verdict_wording_are_the_same_for_every_model():
    def section(text, start, end):
        return text.split(start, 1)[1].split(end, 1)[0]
    for start, end in (("WHAT YOUR ANSWER DOES", "THE PRINTER"), ("THE DETECTOR SCORE", "VERDICTS AND CONFIDENCE"),
                       ("VERDICTS AND CONFIDENCE", "YOUR ANSWER")):
        a, p = (section(w.prompt_for(m), start, end) for m in (A1, P1S))
        if start == "THE DETECTOR SCORE":
            a, p = a.replace("the light's", "X"), p.replace("the chamber light's", "X")
        assert a == p, start
    for text in (w.prompt_for(A1), w.prompt_for(P1S)):
        assert "0.8 or higher on two looks in a row, about 30 seconds apart" in text
        assert "A pause is never a cancel." in text


# ---------- the model reaches the judges ----------

def test_claude_gets_the_prompts_of_the_printer_it_was_built_for():
    from tests.test_watcher import claude, reply
    judge, messages = claude(reply())
    assert judge.printer_model is A1                                  # the default
    judge.look({"printer": b"A"}, {"file": "part"}, 0.1)
    assert messages.request["system"] == w.PROMPT
    judge, messages = claude(reply())
    judge.printer_model = P1S
    judge.look({"printer": b"A"}, {"file": "part"}, 0.1)
    assert messages.request["system"] == w.prompt_for(P1S)
    judge, messages = claude(json.dumps({"observations": "", "visibility": "good", "empty": True,
                                         "confidence": 0.9, "what": ""}))
    judge.printer_model = P1S
    judge.check_bed({"printer": b"A"})
    assert messages.request["system"] == w.bed_prompt_for(P1S)


def test_the_openai_backend_sends_the_same_prompts_by_model():
    from tests.test_judges import FakeHTTP, chat, answer, bed_answer
    http = FakeHTTP(chat(json.dumps(answer())))
    judges.OpenAIJudge("http://x/v1", "k", "m", post=http, printer_model=P1S).look({"printer": b"A"}, {}, None)
    assert http.calls[0][2]["messages"][0]["content"] == w.prompt_for(P1S)
    http = FakeHTTP(chat(json.dumps(bed_answer())))
    judges.OpenAIJudge("http://x/v1", "k", "m", post=http, printer_model=P1S).check_bed({"printer": b"A"})
    assert http.calls[0][2]["messages"][0]["content"] == w.bed_prompt_for(P1S)
    http = FakeHTTP(chat(json.dumps(answer())))
    judges.OpenAIJudge("http://x/v1", "k", "m", post=http).look({"printer": b"A"}, {}, None)
    assert http.calls[0][2]["messages"][0]["content"] == w.PROMPT


def cfg(**kw):
    from printer_control.config import Config
    return Config(**kw)


def test_the_judges_made_from_a_config_follow_its_printer_model():
    judge = judges._backend(cfg(anthropic_api_key="k", printer_model="P1S"), client=object())
    assert judge.printer_model is P1S
    assert judges._backend(cfg(anthropic_api_key="k", printer_serial="01P00A000000000"), client=object()).printer_model is P1S
    assert judges._backend(cfg(anthropic_api_key="k"), client=object()).printer_model is A1
    assert judges._backend(cfg(judge="openai", judge_url="http://x/v1", judge_model="m",
                               printer_model="P1S")).printer_model is P1S
    assert judges._backend(cfg(anthropic_api_key="k"), client=object(), printer_model=P1S).printer_model is P1S


def test_a_looks_prompt_version_is_the_connected_models():
    from tests.test_watcher import recorded_rig, OK
    r = recorded_rig(verdicts=[OK])
    r.step()
    assert r.records[0]["prompt_version"] == A1_PROMPT_VERSION
    r = recorded_rig(verdicts=[OK])
    r.model = P1S               # the printer object's own `.model`
    r.step()
    assert r.records[0]["prompt_version"] == w.prompt_version(P1S)


# ---------- room notes: what is in the owner's room never comes from the code ----------

NOTES = "a green cable behind the printer, a shelf at the left edge, the window"
TAGGED = "\n".join([NOTES, "lamp: the desk lamp", "light: Light. The desk lamp washes out the right of the plate.",
                    "not-spaghetti: the green cable off the bed", "not-on-bed: the shelf and the cable"])


def test_without_notes_the_a1_prompt_has_generic_room_wording():
    text = w.prompt_for(A1)
    assert "Anything in the room does not move at all: cables, objects and lights in the room. None of these is filament." in text
    assert "any lamp on or near the printer" in text and "the light's glare" in text
    assert w.prompt_for(printers.with_room_notes(A1, "")) == text == w.PROMPT


def test_free_text_notes_become_the_list_in_the_does_not_move_sentence_and_nothing_else_changes():
    plain, noted = w.prompt_for(A1), w.prompt_for(printers.with_room_notes(A1, NOTES))
    assert f"Anything in the room does not move at all: {NOTES}. None of these is filament." in noted
    assert noted == plain.replace("cables, objects and lights in the room", NOTES, 1)
    assert w.prompt_version(printers.with_room_notes(A1, NOTES)) != w.prompt_version(A1)
    assert w.bed_prompt_for(printers.with_room_notes(A1, NOTES)) == w.bed_prompt_for(A1)


def test_tagged_lines_replace_the_light_paragraph_the_lamp_and_the_look_alikes():
    a1 = printers.with_room_notes(A1, TAGGED)
    prompt, bed = w.prompt_for(a1), w.bed_prompt_for(a1)
    assert f"does not move at all: {NOTES}. None" in prompt
    assert "Light. The desk lamp washes out the right of the plate." in prompt and "any lamp on or near" not in prompt
    assert "blown-out areas near the desk lamp." in prompt and "the desk lamp's glare" in prompt
    assert "the green cable off the bed" in prompt and "glitters under the desk lamp" in prompt
    assert "the shelf and the cable, the plate's own speckle" in bed
    assert "<<" not in prompt and "<<" not in bed


def test_notes_work_for_the_p1s_too_and_its_default_is_untouched():
    assert w.prompt_for(P1S) == w.prompt_for(printers.with_room_notes(P1S, ""))
    noted = w.prompt_for(printers.with_room_notes(P1S, NOTES))
    assert f"Anything outside the box does not move at all: {NOTES}, seen through the glass, and their reflections." in noted


def test_notes_cannot_open_a_slot_or_grow_without_limit():
    text = w.prompt_for(printers.with_room_notes(A1, "a cable <<name>> <<nothing>>\n" + "x" * 10_000))
    assert "a cable <<name>> <<nothing>>, x" in text           # no KeyError, nothing substituted into the notes
    assert text.count("x") <= w.ROOM_NOTES_MAX


def test_room_slots_reads_tags_in_any_case_and_ignores_blank_lines():
    assert w.room_slots("a cable.\n\nLAMP:  the lamp \nnot-on-bed: the cable") == {
        "bed_offbed": "the cable", "lamp": "the lamp", "room": "a cable"}
    assert w.room_slots("") == {"room": w.DEFAULT_ROOM}


def test_free_text_lines_are_joined_as_a_list_not_run_together():
    assert w.room_slots("a black cable.\na basket;\n\nthe lamp,")["room"] == "a black cable, a basket, the lamp"
    assert w.room_slots("a cable\n...\na basket")["room"] == "a cable, a basket"          # a line of only punctuation is dropped
    assert w.room_slots("the cable, the lamp.")["room"] == "the cable, the lamp"            # one line is not joined or changed


def test_a_tag_with_nothing_after_it_keeps_the_default():
    slots = w.room_slots("a cable\nlamp:\nlight:   \nnot-on-bed:")
    assert slots == {"room": "a cable"}                       # no "lamp:" in the room list, no slot replaced
    assert "lamp:" not in w.prompt_for(printers.with_room_notes(A1, "a cable\nlamp:"))
    assert w.prompt_for(printers.with_room_notes(A1, "a cable\nlamp:")) == w.prompt_for(printers.with_room_notes(A1, "a cable"))


def test_a_line_starting_with_a_tag_word_and_a_colon_is_that_tag():
    assert w.room_slots("lamp: a desk lamp")["lamp"] == "a desk lamp" and w.room_slots("lamp: a desk lamp")["room"] == w.DEFAULT_ROOM
    assert w.room_slots("lamp on the desk")["room"] == "lamp on the desk"                    # no colon: ordinary text


def test_the_config_setting_reaches_the_judges():
    from printer_control import config
    assert "watch_room_notes" in config.Config.__dataclass_fields__
    cfg = config.Config(printer_serial="039A00123456789", watch_room_notes=NOTES, anthropic_api_key="k")
    assert judges._backend(cfg, client=object()).printer_model.room_notes == NOTES
    assert judges._printer_model(config.Config(printer_serial="039A00123456789")).room_notes == ""
    assert printers.A1.room_notes == "" and printers.with_room_notes(A1, NOTES).key == "A1"
