"""A P1S with an AMS through the connector's tools and the dashboard: status, the plan, starting from slots, and
the slot of a spool. The printer is a fake; nothing here touches Bambu Studio."""
import copy
import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from printer_control import __main__ as main_module
from printer_control import config, dashboard, library, slicer, state as st, tools
from printer_control.bambu import NoAnswer, PrinterError
from printer_control.printers import A1, P1S
from printer_control.remote import hash_password
from test_bambu_tools import FULL, Clock, FakePrinter
from test_dashboard import H, PIN
from test_preflight import fixture, p1s_one_filament

REPORT = json.loads((Path(__file__).parent / "fixtures" / "p1s_ams_pushall.json").read_text(encoding="utf-8"))
RED, WHITE, GREEN = "#FF0000", "#FFFFFF", "#00AE42"


def ams_report(**changes) -> dict:
    state = copy.deepcopy({k: v for k, v in REPORT.items() if not k.startswith("_")})
    state.update(changes)
    return state


class AmsPrinter(FakePrinter):
    """A P1S with an AMS: A1 PLA red, A2 PLA white, A3 PETG green, A4 empty; a job it can download."""
    def __init__(self, job=None, state="IDLE", ams=True, **kwargs):
        super().__init__(state=state, job=fixture("p1s_ams_pla_pla") if job is None else job, **kwargs)
        self.model = P1S
        if ams:
            self.state.update({k: v for k, v in ams_report().items() if k in ("ams",)})
        self.state["vt_tray"] = {"id": "254", "tray_type": "", "tray_color": "00000000"}
        self.sets = []
        self.unanswered = 0

    def start_print(self, filename, **options):
        self.starts = getattr(self, "starts", []) + [options]
        if self.unanswered:
            self.unanswered -= 1
            self.start_options = options
            raise NoAnswer("The printer didn't answer 'project_file'.")
        super().start_print(filename, **options)

    def seconds_into_layer(self):
        return None

    def set_tray_filament(self, slot, **kw):
        self.sets.append((slot, kw))
        return f"Set {slot} to {kw['tray_type']}."

    def set_external_filament(self, **kw):
        return self.set_tray_filament("Ext", **kw)


def box(p, tmp_path=None, **kw):
    clock = Clock()
    return {f.__name__: f for f in tools.build(p, work=tmp_path, sleep=clock.sleep, clock=clock, **kw)}


def start(p, *args, tmp_path=None, **kwargs):
    return box(p, tmp_path)["start_print"]("part.gcode.3mf", True, *args, **kwargs)


# ---------- printer_status ----------

def test_the_status_lists_every_slot_and_the_one_feeding():
    p = AmsPrinter()
    p.state["ams"]["tray_now"] = "1"
    p.state["ams"]["ams"][0]["humidity"] = "3"
    out = box(p)["printer_status"]()
    ams = out["ams"]
    assert ams["feeding"] == "A2" and ams["units"][0]["unit"] == "A" and "3" in ams["units"][0]["humidity"]
    slots = ams["units"][0]["slots"]
    assert slots[0] == "A1: PLA #FF0000, PLA Basic, 80% left"
    assert slots[1].startswith("A2: PLA #FFFFFF") and "feeding the printer now" in slots[1]
    assert slots[2] == "A3: PETG #00AE42, ? left"                 # -1: the printer doesn't know
    assert slots[3] == "A4: empty"
    assert ams["external_spool"] == "empty"


def test_the_status_names_the_external_spool_and_when_it_feeds():
    p = AmsPrinter()
    p.state["vt_tray"] = {"id": "254", "tray_type": "ABS", "tray_color": "111111FF"}
    p.state["ams"]["tray_now"] = "254"
    ams = box(p)["printer_status"]()["ams"]
    assert ams["feeding"] == "Ext" and ams["external_spool"] == "ABS #111111 (feeding the printer now)"
    assert box(AmsPrinter())["printer_status"]()["ams"]["feeding"] is None


def test_a_printer_without_an_ams_reads_exactly_as_before():
    out = box(FakePrinter())["printer_status"]()
    assert "ams" not in out and out["filament"] == {"type": "PLA", "color": "#FFFFFF"}
    assert "ams" not in box(AmsPrinter(ams=False))["printer_status"]()


# ---------- starting from slots ----------

def test_an_unambiguous_plate_is_mapped_by_itself_and_the_message_says_how():
    p = AmsPrinter()
    result = start(p)
    assert result.startswith("Started part.gcode.3mf.")
    assert "Filament 1 PLA #FF0000 -> A1; 2 PLA #FFFFFF -> A2" in result
    assert p.start_options["use_ams"] is True and p.start_options["ams_mapping"] == [0, 1]


def test_explicit_slots_are_used_in_filament_order():
    p = AmsPrinter()
    result = start(p, slots=["A2", "A1"])
    assert "Filament 1 PLA #FF0000 -> A2; 2 PLA #FFFFFF -> A1" in result
    assert p.start_options["ams_mapping"] == [1, 0]


def test_slots_may_arrive_as_a_comma_separated_string():
    p = AmsPrinter()
    start(p, slots="a2, a1")
    assert p.start_options["ams_mapping"] == [1, 0]


def test_a_colour_difference_is_said_in_the_start_message():
    assert "#FF0000 but slot A2 holds #FFFFFF" in start(AmsPrinter(), slots=["A2", "A1"])


def test_an_unclear_choice_is_refused_listing_each_filament_and_its_candidates():
    p = AmsPrinter()
    p.state["ams"]["ams"][0]["tray"][0]["tray_color"] = "0000FFFF"
    p.state["ams"]["ams"][0]["tray"][1]["tray_color"] = "000000FF"
    result = start(p)
    assert result.startswith("Not started.") and p.started == []
    assert "Filament 1 (PLA #FF0000): A1, A2" in result and "Filament 2 (PLA #FFFFFF): A1, A2" in result
    assert "slots" in result and "owner" in result


def test_a_wrong_slot_is_refused_and_nothing_is_sent():
    p = AmsPrinter()
    result = start(p, slots=["A1", "A3"])
    assert result.startswith("Not started.") and "A3 holds PETG" in result and p.started == []
    assert start(AmsPrinter(), slots=["A1"]).startswith("Not started.")              # wrong count


def test_slots_on_an_a1_are_refused():
    p = FakePrinter()
    result = box(p)["start_print"]("part.gcode.3mf", True, slots=["A1"])
    assert result.startswith("Not started.") and "no AMS" in result and p.started == []


def test_the_a1_start_through_the_tools_sends_todays_options_only():
    p = FakePrinter()
    assert box(p)["start_print"]("part.gcode.3mf", True) == "Started part.gcode.3mf."
    assert p.start_options == {"bed_leveling": True, "flow_cali": False, "timelapse": False}


def test_a_single_filament_job_on_the_external_spool_keeps_todays_start_and_message():
    p = AmsPrinter(job=p1s_one_filament("PLA", 220, 55, "#00FF00"))
    p.state["vt_tray"] = {"id": "254", "tray_type": "PLA", "tray_color": "00FF00FF"}
    assert start(p) == "Started part.gcode.3mf."
    assert "use_ams" not in p.start_options and "ams_mapping" not in p.start_options


def test_the_retry_after_no_answer_keeps_the_same_mapping():
    p = AmsPrinter()
    p.unanswered = 1
    p.link_alive = True
    p.state["gcode_state"] = "IDLE"
    clock = Clock()
    t = {f.__name__: f for f in tools.build(p, work=None, sleep=clock.sleep, clock=clock)}
    p.after_session = lambda: None
    t["start_print"]("part.gcode.3mf", True, slots=["A2", "A1"])
    assert len(p.starts) == 2 and p.starts[0] == p.starts[1]
    assert p.starts[1]["use_ams"] is True and p.starts[1]["ams_mapping"] == [1, 0]


def test_the_dashboards_start_carries_slots_and_remembers_what_was_used():
    p = AmsPrinter()
    t = box(p)
    assert t["start_print"].without_camera_check("part.gcode.3mf", slots=["A2", "A1"]).startswith("Started")
    assert p.start_options["ams_mapping"] == [1, 0] and t["start_print"].slots_used("part.gcode.3mf") == ["A2", "A1"]
    p2 = AmsPrinter()
    t2 = box(p2)
    t2["start_print"].without_camera_check("part.gcode.3mf")
    assert t2["start_print"].slots_used("part.gcode.3mf") == ["A1", "A2"]
    p3 = FakePrinter()
    t3 = box(p3)
    t3["start_print"].without_camera_check("part.gcode.3mf")
    assert t3["start_print"].slots_used("part.gcode.3mf") is None          # the external spool: nothing remembered


class RecordingLibrary(library.Library):
    """The real library, noting how the chat path and the dashboard path each talk to it."""
    def __init__(self, path):
        super().__init__(path)
        self.calls = []

    def started(self, name, slots=None):
        self.calls.append(("started", name, slots))
        super().started(name, slots)

    def plan_slots(self, name, slots):
        self.calls.append(("plan_slots", name, slots))
        super().plan_slots(name, slots)


def test_a_chat_start_records_only_the_slot_plan_and_never_touches_the_queue(tmp_path):
    lib = RecordingLibrary(tmp_path / "lib.json")
    lib.queue.append({"name": "part.gcode.3mf", "added": 1})
    t = box(AmsPrinter(), library=lib)
    t["start_print"]("part.gcode.3mf", True)
    assert lib.calls == [("plan_slots", "part.gcode.3mf", ["A1", "A2"])]
    assert [q["name"] for q in lib.queue] == ["part.gcode.3mf"]
    lib.calls.clear()
    a1 = box(FakePrinter(), library=lib)
    a1["start_print"]("part.gcode.3mf", True)
    assert lib.calls == [("plan_slots", "part.gcode.3mf", None)] and len(lib.queue) == 1     # an A1: no queue change either
    lib.calls.clear()
    t["start_print"].without_camera_check("part.gcode.3mf")             # the dashboard does its own bookkeeping
    assert lib.calls == []


def test_a_refused_start_records_nothing(tmp_path):
    lib = RecordingLibrary(tmp_path / "lib.json")
    box(AmsPrinter(), library=lib)["start_print"]("part.gcode.3mf", True, slots=["A1", "A3"])
    assert lib.calls == []


def test_the_tools_docstring_tells_claude_when_to_pass_slots():
    doc = box(AmsPrinter())["start_print"].__doc__
    assert "slots" in doc and "candidates" in doc and "owner" in doc
    assert "AMS, if fitted, is not used" not in tools.INSTRUCTIONS and "slots" in tools.INSTRUCTIONS


# ---------- spool slots through the tools ----------

def test_set_spool_on_printer_takes_a_slot(tmp_path):
    lib = library.Library(tmp_path / "lib.json")
    lib.spool({"action": "add", "material": "PETG", "color": "#00AE42", "name": "PETG Green", "total_g": 1000})
    spool_id = lib.spools[0]["id"]
    p = AmsPrinter()
    t = box(p, library=lib)
    out = t["set_spool_on_printer"](spool_id, slot="A3")
    assert p.sets[0][0] == "A3" and "A3" in out and lib.on_printer()["A3"]["id"] == spool_id
    out = t["set_spool_on_printer"](spool_id)
    assert p.sets[1][0] == "Ext" and lib.loaded()["id"] == spool_id
    assert t["set_spool_on_printer"](spool_id, slot="Z9").startswith("Failed:")


def test_add_spool_takes_a_slot(tmp_path):
    lib = library.Library(tmp_path / "lib.json")
    p = AmsPrinter()
    t = box(p, library=lib)
    out = t["add_spool"]("PLA", "#FF0000", load_now=True, set_printer=True, slot="A1")
    assert p.sets[0][0] == "A1" and lib.on_printer()["A1"]["material"] == "PLA" and lib.loaded() is None
    assert t["add_spool"]("PLA", "#FF0000", load_now=True, slot="nope").startswith("Failed:")


# ---------- the setting that caps the slicer ----------

def test_serving_applies_the_slicers_memory_cap_before_anything_else(monkeypatch):
    monkeypatch.setattr(slicer, "memory_gb", 8)

    class Stop(Exception):
        pass

    def connect(cfg):
        raise Stop
    monkeypatch.setattr(main_module, "connect", connect)
    with pytest.raises(Stop):
        main_module.serve(config.Config(slicer_memory_gb=3))
    assert slicer.memory_gb == 3


# ---------- the dashboard ----------

class Feed:
    def frame(self, *a): return b"\xff\xd8jpeg\xff\xd9"
    def peek(self): return b"\xff\xd8jpeg\xff\xd9", 1


def dash(tmp_path, p, with_tools=True, library_on=True):
    stored = hash_password(PIN)
    auth = dashboard.Auth(lambda: stored, lambda h: None, b"k" * 32)
    clock = Clock()
    lib = library.Library(tmp_path / "lib.json") if library_on else None
    toolset = {f.__name__: f for f in tools.build(p, work=tmp_path, sleep=clock.sleep, clock=clock, library=lib)}
    downloads = []

    def download(remote, local):
        downloads.append(remote)
        p.download(remote, local)
    def dashboard_start(f, clear, **o):                 # as __main__ wires it
        return toolset["start_print"].without_camera_check(f, **o)
    dashboard_start.slots_used = toolset["start_print"].slots_used
    app = dashboard.build_app(p, {"printer": Feed()}, auth, dashboard.History(p), list_files=toolset["list_files"],
                              start_print=dashboard_start,
                              download=download, work=tmp_path, library=lib, tools=toolset)
    client = TestClient(app)
    assert client.post("/api/login", json={"pin": PIN}, headers=H).status_code == 200
    return client, lib, downloads, toolset


def test_the_status_json_carries_the_ams(tmp_path):
    client, *_ = dash(tmp_path, AmsPrinter())
    ams = client.get("/api/status").json()["status"]["ams"]
    assert ams["active"] is None and ams["units"][0]["slots"][0]["slot"] == "A1" and ams["units"][0]["slots"][3]["empty"]
    assert client.get("/api/status").json()["status"]["ams"]["units"][0]["humidity_level"] == 4
    a1 = FakePrinter()
    a1.seconds_into_layer = lambda: None
    plain, *_ = dash(tmp_path, a1)
    assert plain.get("/api/status").json()["status"]["ams"] is None


def test_the_plan_for_an_ams_printer_has_the_filaments_the_slots_and_the_proposal(tmp_path):
    client, _, downloads, _ = dash(tmp_path, AmsPrinter())
    r = client.get("/api/ams/plan", params={"name": "part.gcode.3mf"})
    assert r.status_code == 200
    plan = r.json()
    assert plan["ams"] is True
    assert plan["filaments"] == [{"index": 0, "type": "PLA", "color": RED, "grams": 4.5},
                                 {"index": 1, "type": "PLA", "color": WHITE, "grams": 4.5}]
    assert [s["slot"] for s in plan["slots"]] == ["A1", "A2", "A3", "A4"] and plan["slots"][0]["type"] == "PLA"
    assert plan["auto"] == {"ok": True, "slots": ["A1", "A2"], "problems": [], "notes": [], "candidates": {"0": ["A1", "A2"], "1": ["A1", "A2"]}}
    assert downloads == ["part.gcode.3mf"]


def test_an_unclear_plan_says_why_and_lists_candidates_by_filament_index(tmp_path):
    p = AmsPrinter()
    p.state["ams"]["ams"][0]["tray"][0]["tray_color"] = "0000FFFF"
    p.state["ams"]["ams"][0]["tray"][1]["tray_color"] = "000000FF"
    plan = dash(tmp_path, p)[0].get("/api/ams/plan", params={"name": "part.gcode.3mf"}).json()
    assert plan["auto"]["ok"] is False and plan["auto"]["slots"] is None
    assert plan["auto"]["candidates"] == {"0": ["A1", "A2"], "1": ["A1", "A2"]} and "A1, A2" in plan["auto"]["problems"][0]


def test_the_plan_uses_the_servers_own_copy_when_it_is_current(tmp_path):
    (tmp_path / "sliced").mkdir()
    (tmp_path / "sliced" / "part.gcode.3mf").write_bytes(fixture("p1s_ams_pla_pla"))
    client, _, downloads, _ = dash(tmp_path, AmsPrinter(job=b"not a 3mf"))
    plan = client.get("/api/ams/plan", params={"name": "part.gcode.3mf"}).json()
    assert plan["ams"] is True and len(plan["filaments"]) == 2 and downloads == []


def test_the_plan_for_a_printer_without_an_ams(tmp_path):
    client, *_ = dash(tmp_path, FakePrinter(job=fixture("p1s_ams_pla_pla")))
    plan = client.get("/api/ams/plan", params={"name": "part.gcode.3mf"}).json()
    assert plan["ams"] is False and plan["slots"] == [] and len(plan["filaments"]) == 2
    assert plan["auto"]["ok"] is False and plan["auto"]["slots"] is None
    assert plan["auto"]["problems"] == ["It prints with 2 filaments, but only the one on the external spool is used (an AMS isn't supported)."]
    one = dash(tmp_path, FakePrinter())[0].get("/api/ams/plan", params={"name": "part.gcode.3mf"}).json()
    assert one["ams"] is False and one["auto"]["ok"] is True and one["auto"]["slots"] == ["Ext"]


def test_the_plan_refuses_a_name_that_is_not_a_sliced_file(tmp_path):
    client, *_ = dash(tmp_path, AmsPrinter())
    for name in ("", "model.stl", "../x.gcode.3mf", "a/b.gcode.3mf", "notes.txt"):
        r = client.get("/api/ams/plan", params={"name": name})
        assert r.status_code == 400 and "sliced" in r.json()["error"], name


def test_the_plan_says_so_when_the_file_cannot_be_read(tmp_path):
    p = AmsPrinter(job=b"not a zip")
    r = dash(tmp_path, p)[0].get("/api/ams/plan", params={"name": "part.gcode.3mf"})
    assert r.status_code == 422 and "doesn't say which filaments" in r.json()["error"]
    gone = AmsPrinter()
    gone.download = lambda remote, local: (_ for _ in ()).throw(PrinterError("File transfer to the printer failed: nope."))
    r = dash(tmp_path, gone)[0].get("/api/ams/plan", params={"name": "part.gcode.3mf"})
    assert r.status_code == 502 and "nope" in r.json()["error"]
    offline = AmsPrinter()
    offline.snapshot_state = lambda max_age=30: (_ for _ in ()).throw(PrinterError("No status from the printer."))
    assert dash(tmp_path, offline)[0].get("/api/ams/plan", params={"name": "part.gcode.3mf"}).status_code == 502


def post_start(client, **body):
    photo = client.post("/api/bed-check", headers=H).json()
    return client.post("/api/start", headers=H, json={"filename": "part.gcode.3mf", "token": photo["token"],
                                                      "bed_is_clear": True, **body})


def test_start_from_the_dashboard_with_slots_maps_them_and_tells_the_records(tmp_path):
    p = AmsPrinter()
    client, lib, _, _ = dash(tmp_path, p)
    r = post_start(client, slots=["A2", "A1"])
    assert r.status_code == 200 and "Filament 1 PLA #FF0000 -> A2" in r.json()["message"]
    assert p.start_options["ams_mapping"] == [1, 0]
    assert lib.plans and next(iter(lib.plans.values()))["slots"] == ["A2", "A1"]


def test_start_from_the_dashboard_without_slots_remembers_the_automatic_choice(tmp_path):
    p = AmsPrinter()
    client, lib, _, _ = dash(tmp_path, p)
    assert post_start(client).status_code == 200
    assert p.start_options["ams_mapping"] == [0, 1] and next(iter(lib.plans.values()))["slots"] == ["A1", "A2"]


def test_start_from_the_dashboard_refuses_an_unclear_choice_with_the_candidates(tmp_path):
    p = AmsPrinter()
    p.state["ams"]["ams"][0]["tray"][0]["tray_color"] = "0000FFFF"
    p.state["ams"]["ams"][0]["tray"][1]["tray_color"] = "000000FF"
    client, lib, _, _ = dash(tmp_path, p)
    r = post_start(client)
    assert r.status_code == 422 and "A1, A2" in r.json()["error"] and p.started == [] and not lib.plans


@pytest.mark.parametrize("slots", ["A1", [1, 2], [["A1"]], ["A1"] * 40, {"a": 1}, [None]])
def test_start_refuses_slots_that_are_not_a_list_of_names(tmp_path, slots):
    p = AmsPrinter()
    r = post_start(dash(tmp_path, p)[0], slots=slots)
    assert r.status_code == 400 and "slots" in r.json()["error"] and p.started == []


def test_start_with_slots_on_an_a1_is_refused(tmp_path):
    p = FakePrinter()
    r = post_start(dash(tmp_path, p)[0], slots=["A1"])
    assert r.status_code == 422 and "no AMS" in r.json()["error"] and p.started == []


def test_the_spool_routes_take_a_slot(tmp_path):
    p = AmsPrinter()
    client, lib, _, _ = dash(tmp_path, p)
    lib.spool({"action": "add", "material": "PETG", "color": "#00AE42", "total_g": 1000})
    sid = lib.spools[0]["id"]
    r = client.post("/api/spool/set_printer", headers=H, json={"id": sid, "slot": "A3"})
    assert r.status_code == 200 and p.sets[-1][0] == "A3" and lib.on_printer()["A3"]["id"] == sid
    assert client.post("/api/spool/set_printer", headers=H, json={"id": sid}).status_code == 200
    assert p.sets[-1][0] == "Ext" and lib.loaded()["id"] == sid
    bad = client.post("/api/spool/set_printer", headers=H, json={"id": sid, "slot": "Z9"})
    assert bad.status_code == 400 and "slot" in bad.json()["error"]
    r = client.post("/api/spool/add", headers=H, json={"material": "PLA", "color": "#FF0000", "loaded": True,
                                                       "set_printer": True, "slot": "A1"})
    assert r.status_code == 200 and p.sets[-1][0] == "A1" and lib.on_printer()["A1"]["material"] == "PLA"
    assert client.post("/api/spool/add", headers=H, json={"material": "PLA", "color": "#FF0000", "slot": "Q"}).status_code == 400
    r = client.post("/api/spools", headers=H, json={"action": "slot", "id": sid, "slot": "B2"})
    assert r.status_code == 200 and lib.on_printer()["B2"]["id"] == sid


def test_a_model_that_takes_no_ams_shows_none_and_the_start_agrees(tmp_path):
    """An A1 whose report carries an AMS (an AMS lite): the page must not offer slots the start will not use."""
    p = FakePrinter(job=fixture("p1s_ams_pla_pla"))
    p.state["ams"] = ams_report()["ams"]
    p.seconds_into_layer = lambda: None
    assert "ams" not in box(p)["printer_status"]()
    client, *_ = dash(tmp_path, p)
    assert client.get("/api/status").json()["status"]["ams"] is None
    assert client.get("/api/ams/plan", params={"name": "part.gcode.3mf"}).json()["ams"] is False


def test_the_plan_the_page_proposes_is_the_plan_the_start_makes_when_slice_info_has_no_colours(tmp_path):
    import re
    data = fixture("p1s_ams_pla_pla", info=lambda x: re.sub(r' color="[^"]*"', "", x), filament_colour=["#FFFFFF", "#FF0000"])
    p = AmsPrinter(job=data)
    client, *_ = dash(tmp_path, p)
    plan = client.get("/api/ams/plan", params={"name": "part.gcode.3mf"}).json()
    assert [f["color"] for f in plan["filaments"]] == ["#FFFFFF", "#FF0000"]
    assert plan["auto"]["ok"] is True and plan["auto"]["slots"] == ["A2", "A1"]
    assert start(AmsPrinter(job=data)).startswith("Started")
    q = AmsPrinter(job=data)
    start(q)
    assert q.start_options["ams_mapping"] == [1, 0]
