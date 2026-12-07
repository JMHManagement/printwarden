"""The printer-model table, and what follows from the model: the file checks, slicer profile names,
the start command and the refusal message. The A1 is the default everywhere; the P1S is the second model."""
import json
from pathlib import Path

import pytest

from printer_control import bambu, preflight, printers, slicer
from printer_control.bambu import PrinterError
from printer_control.printers import A1, P1S
from test_bambu_tools import FakePrinter, make, echo, toolbox
from test_preflight import a1_start, plate_gcode, printer, slice_info, sliced


# ---------- the table ----------

def test_the_table_holds_bambus_ids_for_each_model():
    assert (A1.key, A1.name, A1.model_id, A1.serial_prefix) == ("A1", "Bambu Lab A1", "N2S", "039")
    assert (P1S.key, P1S.name, P1S.model_id, P1S.serial_prefix) == ("P1S", "Bambu Lab P1S", "C12", "01P")
    assert printers.MODELS == {"A1": A1, "P1S": P1S}
    assert A1.camera == P1S.camera == "jpeg-6000"
    assert A1.flow_calibration is True and P1S.flow_calibration is False


def test_machine_names_follow_bambus_naming():
    assert A1.machine_name(0.4) == "Bambu Lab A1 0.4 nozzle"
    assert P1S.machine_name(0.2) == "Bambu Lab P1S 0.2 nozzle"
    assert P1S.machine_name(0.8) == "Bambu Lab P1S 0.8 nozzle"


STUDIO_PROFILES = [Path("C:/Program Files/Bambu Studio/resources/profiles/BBL"), slicer.PROFILES]


@pytest.mark.skipif(not any(p.is_dir() for p in STUDIO_PROFILES), reason="Bambu Studio isn't installed here")
@pytest.mark.parametrize("model", [A1, P1S])
def test_the_table_agrees_with_bambu_studios_own_files(model):
    """The values were read from Studio's files; this keeps them from drifting from a newer Studio."""
    root = next(p for p in STUDIO_PROFILES if p.is_dir())
    shipped = json.loads((root / "machine" / f"{model.name}.json").read_text(encoding="utf-8"))
    assert shipped["model_id"] == model.model_id
    assert tuple(sorted(float(n) for n in shipped["nozzle_diameter"].split(";"))) == model.nozzles
    printer_file = json.loads((root.parent.parent / "printers" / f"{model.model_id}.json").read_text(encoding="utf-8"))
    info = printer_file["00.00.00.00"]
    assert info["sn_prefix"] == model.serial_prefix and info["display_name"] == model.name
    assert info["print"]["support_flow_calibration"] is model.flow_calibration
    assert info["print"]["ipcam"]["liveview"]["local"] == "local"           # the port 6000 JPEG stream
    for nozzle in model.nozzles:
        template = root / "machine" / f"{model.name} {nozzle:g} nozzle template machine_start_gcode.json"
        if not template.is_file():
            continue                      # the A1's other nozzles inherit the 0.4's start G-code
        first = json.loads(template.read_text(encoding="utf-8"))
        first = first["machine_start_gcode"].splitlines()[0]
        assert model.start_gcode.match(first), first


# ---------- choosing the model ----------

def test_a_printers_announced_model_id_names_its_model():
    assert printers.by_model_id("N2S") is A1 and printers.by_model_id("C12") is P1S
    assert printers.by_model_id("C11") is None            # the P1P: not supported
    assert printers.by_model_id("") is None and printers.by_model_id(None) is None


def test_the_serial_prefix_names_the_model():
    assert printers.by_serial("039A1234567890") is A1 and printers.by_serial("01P00A123456789") is P1S
    assert printers.by_serial("01p00a123456789") is P1S
    assert printers.by_serial("01S00A123456789") is None and printers.by_serial("") is None


def test_detect_prefers_the_announced_id_and_falls_back_to_the_serial():
    assert printers.detect("C12", "03W00X123456789") is P1S
    assert printers.detect("", "01P00A123456789") is P1S
    assert printers.detect("C11", "039A1234567890") is A1       # an unknown id doesn't hide a known serial
    assert printers.detect("", "") is None


def test_the_setting_wins_and_an_old_config_without_it_is_an_a1():
    assert printers.choose("P1S", "01P00A123456789") is P1S
    assert printers.choose("p1s", "") is P1S and printers.choose("A1", "anything") is A1
    assert printers.choose("", "") is A1 and printers.choose("", "03W00X123456789") is A1
    assert printers.choose("", "01P00A123456789") is P1S          # no setting: the serial says so


def test_a_setting_that_contradicts_the_serial_or_names_nothing_known_is_refused():
    with pytest.raises(printers.UnknownModel, match="looks like a P1S"):
        printers.choose("A1", "01P00A123456789")
    with pytest.raises(printers.UnknownModel, match="looks like a A1"):
        printers.choose("P1S", "039A1234567890")
    with pytest.raises(printers.UnknownModel, match="X1C"):
        printers.choose("X1C", "")


def test_config_has_a_printer_model_setting_that_defaults_to_nothing():
    from printer_control import config
    assert config.Config().printer_model == ""


# ---------- the start G-code line ----------

@pytest.mark.parametrize("line,a1,p1s", [
    (";===== machine: A1 =========================", True, False),
    (";===== machine: A1 mini =====================", False, False),
    (";===== machine: P1S-0.4 ========================", False, True),
    (";===== machine: P1S-0.2 ========================", False, True),
    (";===== machine: P1S ========================", False, True),
    (";===== machine: P1P-0.4 ========================", False, False),
    (";===== machine: X1C-0.4 ========================", False, False),
    ("; machine: P1S-0.4", False, False)])
def test_each_models_start_line_matches_only_that_model(line, a1, p1s):
    assert bool(A1.start_gcode.match(line)) is a1 and bool(P1S.start_gcode.match(line)) is p1s


# ---------- the file checks follow the model ----------

def p1s_start(c: int, bed: int = 65) -> str:
    """Bambu's P1S start G-code (Studio 02.09's template), cut down to its temperatures: fan-on at 75, bed,
    the print temperature, the common flush temperature, a drop to wipe, 140 to probe, then the print temperature."""
    return f""";===== machine: P1S-0.4 ========================
;===== date: 20251031 =====================
M104 S75 ;set extruder temp to turn on the HB fan and prevent filament oozing from nozzle
M140 S{bed} ;set bed temp
M190 S{bed} ;wait for bed temp
M104 S{c} ;set extruder temp
    M109 S{c}
M109 S250 ;set nozzle to common flush temp
M104 S{c}
M109 S{c - 20} ; drop nozzle temp, make filament shink a bit
M104 S140 ; set temp down to heatbed acceptable
M109 S140 ; wait nozzle temp down to heatbed acceptable
M104 S{c} ; set extrude temp earlier, to reduce wait time
M109 S{c}
"""


def p1s_file(filament: str = "PLA", c: int = 220, bed: int = 65, **settings) -> bytes:
    start = p1s_start(c, bed)
    own = dict(info=slice_info(filament, model_id="C12"), printer_model="Bambu Lab P1S",
               printer_settings_id="Bambu Lab P1S 0.4 nozzle")
    return sliced(filament, c, start=start, bed=bed, **{**own, **settings})


def a1_file(**settings) -> bytes:
    return sliced(info=slice_info("PLA", model_id="N2S"), **settings)


def why(tmp_path, data: bytes, model, state=None) -> str:
    path = tmp_path / "job.gcode.3mf"
    path.write_bytes(data)
    return " ".join(preflight.check(path, printer() if state is None else state, model=model))


def test_a_p1s_file_passes_on_a_p1s(tmp_path):
    assert why(tmp_path, p1s_file(), P1S) == ""
    assert why(tmp_path, p1s_file("PETG", 255, 80), P1S, printer("PETG")) == ""


def test_a_p1s_file_is_refused_on_an_a1(tmp_path):
    reason = why(tmp_path, p1s_file(), A1)
    assert "Bambu Lab P1S, not a Bambu Lab A1" in reason
    assert "A1 start G-code" in reason                                   # its start line isn't the A1's either


def test_an_a1_file_is_refused_on_a_p1s(tmp_path):
    assert why(tmp_path, a1_file(), A1) == ""
    reason = why(tmp_path, a1_file(), P1S)
    assert "Bambu Lab A1, not a Bambu Lab P1S" in reason
    assert "P1S start G-code" in reason


def test_the_model_id_stands_in_when_a_file_names_no_model(tmp_path):
    assert why(tmp_path, p1s_file(printer_model=None), P1S) == ""
    wrong = sliced(info=slice_info("PLA", model_id="N2S"), start=p1s_start(220), printer_model=None)
    assert "not a Bambu Lab P1S" in why(tmp_path, wrong, P1S)
    assert "not a Bambu Lab P1S" in why(tmp_path, a1_file(printer_model=None), P1S)


def test_a_p1s_file_with_a_generic_start_gcode_is_refused_on_a_p1s(tmp_path):
    """The wrong-start-G-code failure, on the other model: the right printer name, but not Bambu's start G-code."""
    generic = "G28\nM109 S205\nG1 X10 Y20 Z0.28 F5000\n"
    data = sliced(start=generic, info=slice_info("PLA", model_id="C12"), printer_model="Bambu Lab P1S",
                  printer_settings_id="Bambu Lab P1S 0.4 nozzle")
    assert "isn't Bambu's P1S start G-code" in why(tmp_path, data, P1S)


def test_a_file_that_claims_p1s_but_runs_the_a1_or_p1p_start_is_refused(tmp_path):
    claims = dict(info=slice_info("PLA", model_id="C12"), printer_model="Bambu Lab P1S")
    assert "isn't Bambu's P1S start G-code" in why(tmp_path, sliced(**claims), P1S)          # A1 start
    p1p = p1s_start(220).replace("P1S-0.4", "P1P-0.4")
    assert "isn't Bambu's P1S start G-code" in why(tmp_path, sliced(start=p1p, **claims), P1S)


FIXTURES = Path(__file__).parent / "fixtures"


def test_bambu_studios_own_p1s_start_gcode_reads_as_the_p1s_and_not_the_a1():
    """tests/fixtures/p1s_studio_0209_plate.gcode: the start and first layer of a PLA cube sliced by Bambu Studio
    02.09.00.74 with its P1S 0.4 nozzle profile (not hand-written: the start line, the 250 flush and the 140
    probe temperatures are as Bambu ships them)."""
    lines = (FIXTURES / "p1s_studio_0209_plate.gcode").read_text(encoding="utf-8").splitlines(keepends=True)
    g = preflight.scan(lines, P1S)
    assert g.bambu_start and g.layers and g.first_layer == 220.0 and g.bed_first_layer == 55.0 and g.later == []
    assert not preflight.scan(lines, A1).bambu_start


def test_the_p1s_temperature_and_nozzle_checks_still_apply(tmp_path):
    assert "needs 230-270" in why(tmp_path, p1s_file("PETG", 205, 80), P1S, printer("PETG"))
    assert "0.4 mm nozzle, but the printer has a 0.6" in why(tmp_path, p1s_file(), P1S, printer(nozzle="0.6"))


def test_a_file_that_prints_with_several_filaments_is_refused_whatever_the_model(tmp_path):
    data = sliced(info=slice_info("PLA", "PLA", model_id="C12"), start=p1s_start(220),
                  printer_model="Bambu Lab P1S", filament_type=["PLA", "PLA"])
    reason = why(tmp_path, data, P1S)
    assert "2 filaments" in reason and "external spool" in reason


# ---------- slicing follows the model ----------

def make_p1s_profiles(root, monkeypatch):
    """A tiny copy of Bambu's P1S layout: its presets are the X1 Carbon's, and filaments have no common suffix."""
    p04, p06 = "Bambu Lab P1S 0.4 nozzle", "Bambu Lab P1S 0.6 nozzle"
    x1c04 = "Bambu Lab X1 Carbon 0.4 nozzle"
    files = {
        f"machine/{p04}": {"name": p04, "nozzle_diameter": ["0.4"], "include": ["tpl start"]},
        "machine/tpl start": {"machine_start_gcode": ";===== machine: P1S-0.4 =====\nM109 S[nozzle_temperature_initial_layer]"},
        f"machine/{p06}": {"name": p06, "inherits": p04, "nozzle_diameter": ["0.6"]},
        "process/0.20mm Standard @BBL X1C": {"name": "a", "compatible_printers": [x1c04, p04]},
        "process/0.08mm Extra Fine @BBL X1C": {"name": "b", "compatible_printers": [x1c04]},        # not for the P1S
        "process/0.30mm Standard @BBL X1C 0.6 nozzle": {"name": "c", "layer_height": "0.3", "compatible_printers": [p06]},
        "filament/Generic PETG": {"name": "d", "compatible_printers": [p04, p06]},
        "filament/Generic PETG @0.2 nozzle": {"name": "e", "compatible_printers": ["Bambu Lab P1S 0.2 nozzle"]},
        "filament/Bambu PLA Basic @BBL P1S 0.4 nozzle": {"name": "f", "compatible_printers": [p04]},
        "filament/Bambu PLA Basic @BBL P1S 0.6 nozzle": {"name": "g", "compatible_printers": [p06]},
        "filament/Bambu PLA Basic @BBL X1C 0.2 nozzle": {"name": "h", "compatible_printers": ["Bambu Lab P1S 0.2 nozzle"]},
        "filament/Bambu ABS @BBL X1C": {"name": "i", "compatible_printers": [x1c04]},               # not for the P1S
        "filament/Generic PLA-CF @BBL A1": {"name": "j", "compatible_printers": ["Bambu Lab A1 0.4 nozzle"]}}
    for key, data in files.items():
        path = root / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
    monkeypatch.setattr(slicer, "PROFILES", root)


def test_each_models_machine_names_and_default_qualities(tmp_path):
    assert slicer.machine_name(0.6, P1S) == "Bambu Lab P1S 0.6 nozzle"
    assert slicer.machine_name(0.6) == "Bambu Lab A1 0.6 nozzle"            # no model: the A1, as before
    assert slicer.suffix(0.4, P1S) == " @BBL X1C" and slicer.suffix(0.8, P1S) == " @BBL X1C 0.8 nozzle"
    assert [slicer.default_quality(n, P1S) for n in (0.2, 0.4, 0.6, 0.8)] == [
        "0.10mm Standard", "0.20mm Standard", "0.30mm Standard", "0.40mm Standard"]


def test_the_p1s_offers_only_profiles_that_list_it_as_compatible(tmp_path, monkeypatch):
    make_p1s_profiles(tmp_path, monkeypatch)
    assert slicer.available("process", 0.4, P1S) == ["0.20mm Standard"]
    assert slicer.available("process", 0.6, P1S) == ["0.30mm Standard"]
    assert slicer.available("filament", 0.4, P1S) == ["Bambu PLA Basic", "Generic PETG"]
    assert slicer.available("filament", 0.2, P1S) == ["Bambu PLA Basic", "Generic PETG"]
    assert slicer.available("filament", 0.6, P1S) == ["Bambu PLA Basic", "Generic PETG"]
    assert slicer.available("filament", 0.4) == ["Generic PLA-CF"]          # the A1 looks by suffix, as before


def test_p1s_filament_profiles_are_found_by_their_odd_names(tmp_path, monkeypatch):
    make_p1s_profiles(tmp_path, monkeypatch)
    assert slicer.filament_profile("Generic PETG", 0.4, P1S) == "Generic PETG"
    assert slicer.filament_profile("Generic PETG", 0.2, P1S) == "Generic PETG @0.2 nozzle"
    assert slicer.filament_profile("Bambu PLA Basic", 0.4, P1S) == "Bambu PLA Basic @BBL P1S 0.4 nozzle"
    assert slicer.filament_profile("Bambu PLA Basic", 0.6, P1S) == "Bambu PLA Basic @BBL P1S 0.6 nozzle"
    assert slicer.filament_profile("Bambu PLA Basic", 0.2, P1S) == "Bambu PLA Basic @BBL X1C 0.2 nozzle"
    with pytest.raises(PrinterError, match="Bambu ABS"):
        slicer.filament_profile("Bambu ABS", 0.4, P1S)                      # an X1C-only profile
    with pytest.raises(PrinterError, match="0.4 mm nozzle"):
        slicer.check_quality("0.08mm Extra Fine", 0.4, P1S)


def test_a_p1s_slice_uses_the_p1s_machine_and_its_start_gcode(tmp_path, monkeypatch):
    make_p1s_profiles(tmp_path / "prof", monkeypatch)
    model = tmp_path / "part.stl"
    model.write_text("solid")
    out, seen = tmp_path / "out", []
    with pytest.raises(PrinterError, match="no result"):
        slicer.slice_model(model, out, "0.30mm Standard", "Generic PETG", {}, nozzle=0.6, printer_model=P1S,
                           run=lambda *a, **k: seen.append(a[0]))
    machine = json.loads((out / "machine.json").read_text())
    assert machine["nozzle_diameter"] == ["0.6"] and "machine: P1S-0.4" in machine["machine_start_gcode"]
    assert json.loads((out / "process.json").read_text())["layer_height"] == "0.3"
    assert json.loads((out / "filament.json").read_text())["name"] == "d"


def test_check_nozzle_names_the_model_in_its_refusal():
    with pytest.raises(PrinterError, match="P1S profiles only"):
        slicer.check_nozzle(0.5, P1S)
    with pytest.raises(PrinterError, match="A1 profiles only"):
        slicer.check_nozzle(0.5)
    assert slicer.check_nozzle(0.8, P1S) == 0.8 and slicer.check_nozzle(None, P1S) == 0.4


# ---------- the start command ----------

def test_a_p1s_start_has_no_flow_calibration_and_is_otherwise_the_a1s():
    p = make(echo())
    p.model = P1S
    p.start_print("v1.2_bracket.gcode.3mf")
    sent = p._client.sent[-1]["print"]
    assert sent["flow_cali"] is False and sent["bed_leveling"] is True and sent["bed_levelling"] is True
    assert sent["use_ams"] is False and sent["ams_mapping"] == "" and sent["bed_type"] == "auto"
    assert sent["url"] == "file:///sdcard/v1.2_bracket.gcode.3mf" and sent["layer_inspect"] is False


def test_the_printer_knows_its_model_and_defaults_to_the_a1():
    assert bambu.Printer("10.0.0.9", "S", "c").model is A1
    assert bambu.Printer("10.0.0.9", "S", "c", model=P1S).model is P1S


def test_flow_calibration_is_refused_where_the_model_has_none():
    p = make(echo())
    p.model = P1S
    with pytest.raises(PrinterError, match="P1S has no flow calibration"):
        p.start_print("part.gcode.3mf", flow_cali=True)
    assert [m for m in p._client.sent if m.get("print", {}).get("command") == "project_file"] == []


def p1s_printer(**kwargs) -> FakePrinter:
    p = FakePrinter(job=p1s_file(), **kwargs)
    p.model = P1S
    return p


def test_a_p1s_starts_a_p1s_file_through_the_tools():
    p = p1s_printer()
    assert toolbox(p)["start_print"]("part.gcode.3mf", True) == "Started part.gcode.3mf."


def test_a_p1s_refuses_an_a1_file_through_the_tools():
    p = p1s_printer()
    p.job = a1_file()
    result = toolbox(p)["start_print"]("part.gcode.3mf", True)
    assert result.startswith("Not started.") and "not a Bambu Lab P1S" in result and p.started == []


def test_an_a1_refuses_a_p1s_file_through_the_tools():
    p = FakePrinter(job=p1s_file())
    result = toolbox(p)["start_print"]("part.gcode.3mf", True)
    assert result.startswith("Not started.") and "not a Bambu Lab A1" in result and p.started == []


def test_flow_calibration_on_a_p1s_is_refused_before_anything_is_sent():
    p = p1s_printer()
    result = toolbox(p)["start_print"]("part.gcode.3mf", True, flow_calibration=True)
    assert result.startswith("Not started.") and "flow calibration" in result and p.started == []


# ---------- a command the printer refuses for authorization ----------

def blocked(code=84033543, **extra):
    def answer(message):
        (section, body), = message.items()
        return {section: {"sequence_id": body["sequence_id"], "command": body["command"], "err_code": code, **extra}}
    return answer


@pytest.mark.parametrize("model", [A1, P1S])
@pytest.mark.parametrize("action", ["pause", "resume", "stop"])
def test_an_authorization_refusal_says_what_to_turn_on(model, action):
    p = make(blocked())
    p.model = model
    with pytest.raises(PrinterError) as e:
        getattr(p, action)()
    text = str(e.value)
    assert "LAN-only" in text and "Developer Mode" in text and "Bambu Handy" in text and "cloud" in text


def test_a_start_the_printer_refuses_for_authorization_says_it_too():
    p = make(blocked())
    p.model = P1S
    with pytest.raises(PrinterError, match="Developer Mode"):
        p.start_print("part.gcode.3mf")


def test_an_authorization_reason_without_the_known_code_gets_the_same_message():
    p = make(blocked(code=1234, result="failed", reason="Authorization control: command refused"))
    with pytest.raises(PrinterError, match="Developer Mode"):
        p.pause()


def test_other_refusals_keep_their_own_reason():
    with pytest.raises(PrinterError, match="busy") as e:
        make(echo(result="failed", reason="busy")).resume()
    assert "Developer Mode" not in str(e.value)


# ---------- the AMS flag ----------

def test_the_p1s_takes_an_ams_and_the_a1_is_left_without_one():
    assert P1S.ams is True and A1.ams is False


@pytest.mark.skipif(not any(p.is_dir() for p in STUDIO_PROFILES), reason="Bambu Studio isn't installed here")
@pytest.mark.parametrize("model", [A1, P1S])
def test_the_ams_flag_follows_bambu_studios_printer_file(model):
    """C12 (P1S): use_ams_type "generic", support_ams_humidity. N2S (A1): "f1", the AMS lite: not supported here."""
    root = next(p for p in STUDIO_PROFILES if p.is_dir())
    info = json.loads((root.parent.parent / "printers" / f"{model.model_id}.json").read_text(encoding="utf-8"))["00.00.00.00"]
    assert (info["use_ams_type"] == "generic") is model.ams
    assert info["print"]["support_ams_humidity"] is model.ams
