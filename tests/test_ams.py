"""Which filament goes in which AMS slot (ams.py), and what is sent to the printer for it (bambu.py).
The printer is a fake; nothing here touches Bambu Studio or a real printer."""
import copy
import io
import json
import threading
import zipfile
from pathlib import Path

import pytest

from printer_control import ams, bambu, state as st
from printer_control.ams import Filament
from printer_control.bambu import PrinterError
from printer_control.printers import A1, P1S
from test_bambu_tools import FULL, FakeMqtt, make
from ziputil import put

FIXTURES = Path(__file__).parent / "fixtures"
REPORT = json.loads((FIXTURES / "p1s_ams_pushall.json").read_text(encoding="utf-8"))


def machine(external: tuple | None = None, **bits) -> dict:
    """A P1S with one AMS: A1 PLA red (80% left), A2 PLA white, A3 PETG green, A4 empty (the fixture), and the
    external spool set to `external` = (type, "RRGGBB") or empty."""
    s = copy.deepcopy({k: v for k, v in REPORT.items() if not k.startswith("_")})
    if external:
        s["vt_tray"] = {"id": "254", "tray_type": external[0], "tray_color": external[1] + "FF"}
    return s


def trays(s: dict) -> dict:
    return {t["id"]: t for t in s["ams"]["ams"][0]["tray"]}


def choose(*filaments, slots=None, state=None, model=P1S, count=None):
    used = [f if isinstance(f, Filament) else Filament(i, *f) for i, f in enumerate(filaments)]
    return ams.choose(used, machine() if state is None else state, model, slots, count)


RED, WHITE, GREEN, BLUE = "#FF0000", "#FFFFFF", "#00AE42", "#0000FF"


# ---------- the plate's filaments ----------

def sliced_with(filaments: str, plate: int = 1) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        put(z, "Metadata/slice_info.config",
            f'<config><plate><metadata key="index" value="{plate}"/>{filaments}</plate></config>')
    return buf.getvalue()


def test_the_plates_filaments_are_read_from_slice_info(tmp_path):
    data = sliced_with('<filament id="2" type="PETG" color="#00ae42" used_m="1.2" used_g="3.5"/>'
                       '<filament id="1" type="PLA" color="#FFFFFFFF" used_g="x"/>')
    path = tmp_path / "a.gcode.3mf"
    path.write_bytes(data)
    assert ams.plate_filaments(path) == [Filament(0, "PLA", "#FFFFFF", None), Filament(1, "PETG", "#00AE42", 3.5)]
    with zipfile.ZipFile(path) as z:
        assert ams.plate_filaments(z, 1) == ams.plate_filaments(path, 1)
    assert ams.plate_filaments(path, 2) == []


@pytest.mark.parametrize("filament", ['<filament id="0" type="PLA"/>', '<filament id="x" type="PLA"/>', '<filament type="PLA"/>'])
def test_a_filament_id_that_names_no_filament_is_skipped(tmp_path, filament):
    path = tmp_path / "a.gcode.3mf"
    path.write_bytes(sliced_with(filament))
    assert ams.plate_filaments(path) == []


def test_a_file_that_cannot_be_read_has_no_filaments(tmp_path):
    (tmp_path / "bad").write_bytes(b"nope")
    assert ams.plate_filaments(tmp_path / "bad") == [] and ams.plate_filaments(tmp_path / "missing") == []
    empty = io.BytesIO()
    with zipfile.ZipFile(empty, "w") as z:
        put(z, "x", "y")
    (tmp_path / "e").write_bytes(empty.getvalue())
    assert ams.plate_filaments(tmp_path / "e") == []


# ---------- automatic choice ----------

def test_exact_colours_pick_their_slots():
    plan = choose(("PLA", WHITE), ("PLA", RED))
    assert plan.ok and plan.use_ams and plan.slots == ["A2", "A1"] and plan.ams_mapping == [1, 0]
    assert plan.problems == [] and plan.notes == []
    assert [f.index for f, _ in plan.assignments] == [0, 1]


def test_an_exact_colour_wins_over_an_earlier_slot_of_the_same_type():
    plan = choose(("PLA", WHITE))
    assert plan.ok and plan.slots == ["A2"]          # A1 is also PLA, but red


def test_identical_spools_are_interchangeable_and_the_first_wins():
    s = machine()
    t = trays(s)
    t["3"].update(t["1"])                             # A4 becomes a second white PLA
    t["3"]["id"] = "3"
    s["ams"]["tray_exist_bits"] = "f"
    assert choose(("PLA", WHITE), state=s).slots == ["A2"]


def test_one_candidate_is_taken_with_a_note_about_the_colour():
    plan = choose(("PETG", RED))
    assert plan.ok and plan.slots == ["A3"] and plan.ams_mapping == [2]
    assert len(plan.notes) == 1 and "#FF0000" in plan.notes[0] and "#00AE42" in plan.notes[0] and "A3" in plan.notes[0]


def test_a_filament_with_no_colour_takes_the_only_slot_of_its_type():
    plan = choose(("PETG", None))
    assert plan.ok and plan.slots == ["A3"] and plan.notes == []


def test_several_candidates_and_no_exact_colour_refuse_and_list_them():
    plan = choose(("PLA", BLUE), ("PETG", GREEN))
    assert not plan.ok and plan.use_ams is False and plan.ams_mapping == "" and plan.assignments == []
    assert plan.candidates == {0: ["A1", "A2"], 1: ["A3"]}
    (problem,) = plan.problems
    assert "Filament 1" in problem and "A1, A2" in problem and "slots" in problem


def test_a_type_that_is_not_loaded_refuses():
    plan = choose(("ABS", RED))
    assert not plan.ok and plan.candidates == {0: []}
    assert "ABS" in plan.problems[0] and "no ABS is loaded in the AMS or on the external spool" in plan.problems[0]
    two = choose(("PLA", RED), ("ABS", RED))
    assert "no ABS is loaded in the AMS." in " ".join(two.problems) and two.candidates[1] == []


def test_a_slot_with_no_type_set_is_not_a_candidate():
    s = machine()
    trays(s)["3"].update(tray_type="", tray_color="00000000")
    s["ams"]["tray_exist_bits"] = "f"
    assert not choose(("PLA", None), ("TPU", None), state=s).ok
    assert choose(("TPU", None), state=s).candidates == {0: []}


def test_two_different_colours_on_one_slot_refuse():
    plan = choose(("PETG", RED), ("PETG", BLUE))
    assert not plan.ok
    assert any("Filament 1" in p and "Filament 2" in p and "A3" in p and "slots" in p for p in plan.problems)


def test_two_filaments_of_different_type_never_share_a_slot():
    s = machine()
    trays(s)["0"]["tray_type"] = "PETG"                # A1 and A3 are both PETG, A2 PLA
    plan = choose(("PETG", GREEN), ("PETG", GREEN), state=s)
    assert plan.ok and plan.slots == ["A3", "A3"] and plan.ams_mapping == [2, 2]      # the same filament twice: fine


def test_the_external_spool_is_a_candidate_for_one_filament():
    plan = choose(("PETG", BLUE), state=machine(("PETG", "0000FF")))
    assert plan.ok and plan.slots == ["Ext"] and plan.use_ams is False and plan.ams_mapping == ""
    assert plan.candidates == {0: ["A3", "Ext"]}


def test_a_lone_external_candidate_is_taken():
    plan = choose(("ABS", None), state=machine(("ABS", "111111")))
    assert plan.ok and plan.slots == ["Ext"] and plan.use_ams is False and plan.ams_mapping == ""


def test_the_external_spool_and_an_ams_slot_that_both_fit_are_ambiguous_without_an_exact_colour():
    plan = choose(("PETG", RED), state=machine(("PETG", "0000FF")))
    assert not plan.ok and plan.candidates == {0: ["A3", "Ext"]} and "A3, Ext" in plan.problems[0]


def test_an_identical_external_spool_comes_after_the_ams_slot():
    plan = choose(("PETG", GREEN), state=machine(("PETG", "00AE42")))
    assert plan.ok and plan.slots == ["A3"]


def test_the_external_spool_is_never_used_for_a_plate_with_several_filaments():
    plan = choose(("PETG", GREEN), ("PETG", BLUE), state=machine(("PETG", "0000FF")))
    assert not plan.ok and plan.candidates == {0: ["A3"], 1: ["A3"]}


def test_a_nearly_empty_spool_is_a_note_not_a_refusal():
    s = machine()
    trays(s)["0"]["remain"] = 4
    plan = choose(("PLA", RED), state=s)
    assert plan.ok and any("A1" in n and "4%" in n for n in plan.notes)
    trays(s)["0"]["remain"] = 10
    assert choose(("PLA", RED), state=s).notes == []
    trays(s)["0"]["remain"] = -1
    assert choose(("PLA", RED), state=s).notes == []


def test_the_ams_mapping_is_as_long_as_the_project_with_minus_one_for_unused_filaments():
    plan = choose(Filament(1, "PLA", WHITE), Filament(3, "PETG", GREEN), count=5)
    assert plan.ok and plan.ams_mapping == [-1, 1, -1, 2, -1]
    assert plan.ams_mapping2 == [{"ams_id": 255, "slot_id": 255}, {"ams_id": 0, "slot_id": 1},
                                 {"ams_id": 255, "slot_id": 255}, {"ams_id": 0, "slot_id": 2},
                                 {"ams_id": 255, "slot_id": 255}]
    assert choose(Filament(1, "PLA", WHITE), Filament(3, "PETG", GREEN)).ams_mapping == [-1, 1, -1, 2]


def test_a_second_units_slots_count_on_from_the_first():
    s = machine()
    s["ams"]["ams"].append({"id": "1", "humidity": "3", "tray": [
        {"id": "0", "tray_type": "ABS", "tray_color": "111111FF", "remain": 50}]})
    s["ams"]["tray_exist_bits"] = "17"
    plan = choose(("ABS", None), state=s)
    assert plan.ok and plan.slots == ["B1"] and plan.ams_mapping == [4]
    assert plan.ams_mapping2 == [{"ams_id": 1, "slot_id": 0}]


# ---------- no AMS: the external spool, as today ----------

def test_a_printer_without_an_ams_prints_from_the_external_spool():
    s = machine(("PLA", "FF0000"))
    s.pop("ams")
    plan = choose(("PLA", RED), state=s)
    assert plan.ok and plan.slots == ["Ext"] and plan.use_ams is False and plan.ams_mapping == ""


def test_the_a1_never_uses_the_ams_even_if_a_report_had_one():
    plan = choose(("PLA", WHITE), state=machine(("PLA", "FFFFFF")), model=A1)
    assert plan.ok and plan.slots == ["Ext"] and plan.use_ams is False


def test_external_spool_problems_say_what_they_always_said():
    s = machine(("PETG", "00AE42"))
    s.pop("ams")
    assert choose(("PLA", RED), state=s).problems == ["It was sliced for PLA, but the external spool is set to PETG."]
    none = choose(("PLA", RED), state={"gcode_state": "IDLE"})
    assert "doesn't say what filament is on the external spool" in none.problems[0]
    many = choose(("PLA", RED), ("PLA", WHITE), state=s)
    assert many.problems == ["It prints with 2 filaments, but only the one on the external spool is used "
                             "(an AMS isn't supported)."]


def test_ams_slots_are_refused_without_an_ams_and_ext_is_accepted():
    s = machine(("PLA", "FF0000"))
    s.pop("ams")
    for model in (A1, P1S):
        plan = choose(("PLA", RED), slots=["A1"], state=s, model=model)
        assert not plan.ok and "A1" in plan.problems[0]
    assert "has no AMS" in choose(("PLA", RED), slots=["A1"], state=s, model=A1).problems[0]
    assert "isn't reporting an AMS" in choose(("PLA", RED), slots=["A1"], state=s).problems[0]
    ok = choose(("PLA", RED), slots=["Ext"], state=s)
    assert ok.ok and ok.use_ams is False and ok.ams_mapping == "" and ok.slots == ["Ext"]
    assert choose(("PLA", RED), slots=["ext"], state=s).ok


# ---------- the owner's own choice ----------

def test_explicit_slots_are_used_in_filament_order():
    plan = choose(("PLA", RED), ("PLA", RED), slots=["a2", "A1"])
    assert plan.ok and plan.slots == ["A2", "A1"] and plan.ams_mapping == [1, 0]
    assert len(plan.notes) == 1 and "A2" in plan.notes[0] and "#FFFFFF" in plan.notes[0]   # a colour difference is a note


def test_a_slot_holding_another_type_is_refused():
    plan = choose(("PETG", GREEN), slots=["A1"])
    assert not plan.ok and "PETG" in plan.problems[0] and "A1 holds PLA" in plan.problems[0]
    assert choose(("pla", RED), slots=["A1"]).ok                   # case does not matter


def test_an_empty_slot_is_refused():
    plan = choose(("PLA", RED), slots=["A4"])
    assert not plan.ok and "A4 is empty" in plan.problems[0]


def test_a_loaded_slot_with_no_type_set_says_to_set_it():
    s = machine()
    trays(s)["3"].update(tray_type="", tray_color="00000000")
    s["ams"]["tray_exist_bits"] = "f"
    plan = choose(("PLA", RED), slots=["A4"], state=s)
    assert not plan.ok and "A4" in plan.problems[0] and "isn't set" in plan.problems[0]


@pytest.mark.parametrize("label", ["E1", "A5", "A0", "AA", "", "Ext2", "1A"])
def test_an_unknown_slot_name_is_refused(label):
    plan = choose(("PLA", RED), slots=[label])
    assert not plan.ok and "isn't a slot name" in plan.problems[0] and "A1 to D4" in plan.problems[0]


def test_a_unit_the_printer_does_not_report_is_refused():
    plan = choose(("PLA", RED), slots=["B1"])
    assert not plan.ok and "no AMS unit B" in plan.problems[0]


def test_the_number_of_slots_must_match_the_filaments():
    assert "2 filaments but 1 slot was given" in choose(("PLA", RED), ("PLA", WHITE), slots=["A1"]).problems[0]
    assert "1 filament but 2 slots were given" in choose(("PLA", RED), slots=["A1", "A2"]).problems[0]
    assert "0 slots" in choose(("PLA", RED), slots=[]).problems[0]


def test_the_external_spool_cannot_be_mixed_with_ams_slots():
    plan = choose(("PLA", RED), ("PLA", WHITE), slots=["A1", "Ext"], state=machine(("PLA", "FFFFFF")))
    assert not plan.ok and "can't be mixed" in plan.problems[0]
    assert not choose(("PLA", RED), ("PLA", WHITE), slots=["Ext", "Ext"], state=machine(("PLA", "FFFFFF"))).ok


def test_an_explicit_external_spool_must_match_the_files_type():
    ok = choose(("PETG", GREEN), slots=["Ext"], state=machine(("PETG", "0000FF")))
    assert ok.ok and ok.use_ams is False and ok.ams_mapping == "" and ok.slots == ["Ext"]
    assert len(ok.notes) == 1 and "Ext" in ok.notes[0]
    assert choose(("PLA", GREEN), slots=["Ext"], state=machine(("PETG", "0000FF"))).problems == [
        "It was sliced for PLA, but the external spool is set to PETG."]
    assert "doesn't say what filament is on the external spool" in choose(("PLA", RED), slots=["Ext"]).problems[0]


def test_two_different_filaments_cannot_be_given_the_same_slot():
    plan = choose(("PLA", RED), ("PLA", WHITE), slots=["A1", "A1"])
    assert not plan.ok and "both use slot A1" in plan.problems[0] and "different slot" in plan.problems[0]
    assert choose(("PLA", RED), ("PLA", RED), slots=["A1", "A1"]).ams_mapping == [0, 0]


def test_a_filament_with_no_type_or_a_plate_with_none_is_refused():
    assert not choose(("", RED)).ok and "doesn't say what type" in choose(("", RED)).problems[0]
    assert "doesn't say which filament" in ams.choose([], machine(), P1S).problems[0]


def test_a_plan_is_not_ok_when_it_has_problems_whatever_else_it_holds():
    plan = choose(("PLA", BLUE))
    assert not plan.ok and plan.ams_mapping == "" and plan.ams_mapping2 == [] and plan.assignments == []


# ---------- what is sent to the printer ----------

def echo_all(result="success"):
    def answer(message):
        (section, body), = message.items()
        if body["command"] == "pushall":
            return {"print": {"command": "push_status", **FULL, **{k: v for k, v in REPORT.items() if k in ("ams", "vt_tray")}}}
        return {section: {**body, "result": result}}
    return answer


def p1s_with_ams(answer=None) -> bambu.Printer:
    p = make(answer or echo_all())
    p.model = P1S
    return p


def project_file(p) -> dict:
    return next(m["print"] for m in p._client.sent if m.get("print", {}).get("command") == "project_file")


A1_START = {
    "command": "project_file", "param": "Metadata/plate_1.gcode", "url": "file:///sdcard/job.gcode.3mf",
    "subtask_name": "job", "file": "", "md5": "", "project_id": "0", "profile_id": "0", "task_id": "0",
    "subtask_id": "0", "bed_type": "auto", "timelapse": False, "bed_leveling": True, "bed_levelling": True,
    "flow_cali": False, "vibration_cali": False, "layer_inspect": False, "use_ams": False, "ams_mapping": "",
}


def test_the_a1_start_payload_is_exactly_what_it_was():
    p = make(echo_all())
    p.start_print("job.gcode.3mf")
    sent = project_file(p)
    assert {k: v for k, v in sent.items() if k != "sequence_id"} == A1_START
    assert list(sent) == ["sequence_id", *A1_START]                       # the order too: the same bytes


def test_a_p1s_start_without_the_ams_is_the_same_payload():
    p = p1s_with_ams()
    p.start_print("job.gcode.3mf")
    assert {k: v for k, v in project_file(p).items() if k != "sequence_id"} == A1_START


def test_a_p1s_start_from_ams_slots_sends_the_mapping():
    p = p1s_with_ams()
    plan = choose(Filament(0, "PLA", WHITE), Filament(1, "PLA", RED))
    p.start_print("job.gcode.3mf", use_ams=True, ams_mapping=plan.ams_mapping)
    sent = project_file(p)
    assert sent["use_ams"] is True and sent["ams_mapping"] == [1, 0]
    assert sent["ams_mapping2"] == [{"ams_id": 0, "slot_id": 1}, {"ams_id": 0, "slot_id": 0}]
    rest = {k: v for k, v in sent.items() if k not in ("sequence_id", "use_ams", "ams_mapping", "ams_mapping2")}
    assert rest == {k: v for k, v in A1_START.items() if k not in ("use_ams", "ams_mapping")}


def test_unused_filaments_are_sent_as_minus_one():
    p = p1s_with_ams()
    p.start_print("job.gcode.3mf", use_ams=True, ams_mapping=[-1, 2, -1])
    sent = project_file(p)
    assert sent["ams_mapping"] == [-1, 2, -1]
    assert sent["ams_mapping2"][0] == {"ams_id": 255, "slot_id": 255} and sent["ams_mapping2"][1] == {"ams_id": 0, "slot_id": 2}


@pytest.mark.parametrize("mapping", [None, [], "", [-1, -1], [16], [1.5], ["0"], [True], "0,1"])
def test_a_mapping_that_cannot_be_right_is_refused_before_anything_is_sent(mapping):
    p = p1s_with_ams()
    with pytest.raises(PrinterError, match="mapping"):
        p.start_print("job.gcode.3mf", use_ams=True, ams_mapping=mapping)
    assert [m for m in p._client.sent if m.get("print", {}).get("command") == "project_file"] == []


def test_a_mapping_without_use_ams_is_refused_not_dropped():
    p = p1s_with_ams()
    with pytest.raises(PrinterError, match="mapping"):
        p.start_print("job.gcode.3mf", ams_mapping=[0])


def test_the_a1_cannot_start_from_an_ams():
    p = make(echo_all())
    with pytest.raises(PrinterError, match="no AMS"):
        p.start_print("job.gcode.3mf", use_ams=True, ams_mapping=[0])
    assert [m for m in p._client.sent if m.get("print", {}).get("command") == "project_file"] == []


# ---------- telling the printer what is in a slot ----------

def tray_responder(read_back=None, answer=True):
    """Answers like a P1S: ams_filament_setting is echoed (or not), and pushall reports `read_back`'s trays."""
    def respond(message):
        (section, body), = message.items()
        if body["command"] == "pushall":
            s = copy.deepcopy({k: v for k, v in REPORT.items() if k in ("ams", "vt_tray")})
            for key, (kind, color) in (read_back or {}).items():
                if key == "Ext":
                    s["vt_tray"] = {"id": "254", "tray_type": kind, "tray_color": color}
                else:
                    unit = ord(key[0]) - 65
                    while len(s["ams"]["ams"]) <= unit:
                        s["ams"]["ams"].append({"id": str(len(s["ams"]["ams"])), "tray": [{"id": str(i)} for i in range(4)]})
                        s["ams"]["ams_exist_bits"] = format((1 << len(s["ams"]["ams"])) - 1, "x")      # a bit per unit
                    s["ams"]["ams"][unit]["tray"][int(key[1]) - 1] = {"id": str(int(key[1]) - 1), "tray_type": kind, "tray_color": color}
                    s["ams"]["tray_exist_bits"] = format(int(s["ams"]["tray_exist_bits"], 16) | 1 << unit * 4 + int(key[1]) - 1, "x")
            return {"print": {"command": "push_status", **FULL, **s}}
        if body["command"] == "ams_filament_setting":
            return {section: {**body, "result": "success"}} if answer else None
        return {section: {**body, "result": "success"}}
    return respond


def settings_sent(p) -> list:
    return [m["print"] for m in p._client.sent if m.get("print", {}).get("command") == "ams_filament_setting"]


def test_an_ams_slot_is_set_with_its_unit_and_tray_ids_and_read_back():
    p = p1s_with_ams(tray_responder({"A2": ("PETG", "00AE42FF")}))
    text = p.set_tray_filament("A2", "PETG", "#00ae42", 230, 250, "GFG99", settle=0)
    (body,) = settings_sent(p)
    assert {k: v for k, v in body.items() if k != "sequence_id"} == {
        "command": "ams_filament_setting", "ams_id": 0, "tray_id": 1, "tray_info_idx": "GFG99",
        "tray_color": "00AE42FF", "nozzle_temp_min": 230, "nozzle_temp_max": 250, "tray_type": "PETG", "setting_id": ""}
    assert text == "Set slot A2 to PETG, #00AE42, 230-250 C." and "check" not in text.lower()


def test_a_slot_of_the_second_unit_uses_its_unit_number():
    p = p1s_with_ams(tray_responder({"B3": ("ABS", "111111FF")}))
    p.set_tray_filament("B3", "ABS", "#111111", None, None, "GFB00", settle=0)
    assert (settings_sent(p)[0]["ams_id"], settings_sent(p)[0]["tray_id"]) == (1, 2)


def test_the_external_spool_is_set_as_before_through_the_slot_name():
    p = p1s_with_ams(tray_responder({"Ext": ("PLA", "E3DAC9FF")}))
    text = p.set_tray_filament("Ext", "PLA", "#e3dac9", 190, 230, "GFL99", settle=0)
    (body,) = settings_sent(p)
    assert (body["ams_id"], body["tray_id"]) == (255, 254) and "slot_id" not in body
    assert text == "Set the external spool to PLA, #E3DAC9, 190-230 C."


def test_set_external_filament_is_the_ext_slot_by_another_name():
    p = p1s_with_ams(tray_responder({"Ext": ("PLA", "E3DAC9FF")}))
    assert p.set_external_filament("PLA", "#e3dac9", 190, 230, "GFL99", settle=0) == \
        "Set the external spool to PLA, #E3DAC9, 190-230 C."


def test_a_slot_whose_state_does_not_show_the_change_is_only_a_warning_after_a_reply():
    p = p1s_with_ams(tray_responder({"A2": ("PLA", "FFFFFFFF")}))
    text = p.set_tray_filament("A2", "PETG", "#00AE42", 230, 250, "GFG99", settle=0)
    assert "A2" in text and "check" in text.lower() and "screen" in text.lower()


def test_no_answer_and_an_unchanged_slot_is_an_error():
    p = p1s_with_ams(tray_responder({"A2": ("PLA", "FFFFFFFF")}, answer=False))
    original = p.command
    p.command = lambda section, body, timeout=6.0: original(section, body, timeout=0.05)
    with pytest.raises(PrinterError, match="didn't confirm"):
        p.set_tray_filament("A2", "PETG", "#00AE42", 230, 250, "GFG99", settle=0)


def test_a_slot_name_that_is_wrong_is_refused_before_anything_is_sent():
    p = p1s_with_ams(tray_responder())
    for slot in ("E1", "A9", "", "A"):
        with pytest.raises(PrinterError, match="isn't a slot"):
            p.set_tray_filament(slot, "PLA", "#FFFFFF", settle=0)
    with pytest.raises(PrinterError, match="no AMS unit B"):
        p.set_tray_filament("B1", "PLA", "#FFFFFF", settle=0)
    assert settings_sent(p) == []


def test_a_printer_with_no_ams_only_sets_its_external_spool():
    p = make(tray_responder({"Ext": ("PLA", "FFFFFFFF")}))
    with pytest.raises(PrinterError, match="no AMS"):
        p.set_tray_filament("A1", "PLA", "#FFFFFF", settle=0)
    assert settings_sent(p) == []
    assert "PLA" in p.set_tray_filament("Ext", "PLA", "#FFFFFF", settle=0)


def test_the_colour_is_still_checked_for_a_slot():
    p = p1s_with_ams(tray_responder())
    with pytest.raises(PrinterError, match="colour"):
        p.set_tray_filament("A1", "PLA", "red", settle=0)
    assert settings_sent(p) == []
