"""The checks start_print makes on a sliced file before it sends it to the printer."""
import io
import json
import zipfile

import pytest

from printer_control import preflight
from printer_control.printers import A1
from ziputil import put


BEDS = {"PLA": 65, "PETG": 80, "TPU": 35}    # Bambu's textured-plate temperatures for these


def a1_start(c: int, bed: int = 65) -> str:
    """Bambu's A1 start G-code as Bambu Studio 02.09.01.70 writes it for a print at `c` °C on a
    `bed` °C bed, cut down to its temperatures: 140 to probe, a flush temperature, 170 to wipe,
    `c` - 50 for a moment, and the print temperature itself last."""
    return f""";===== machine: A1 =========================
;===== date: 20260513 ==================
G392 S0
M104 S140
M140 S{bed}
M109 S25 H140
M104 S{c}
    M109 S{c}
    M104 S250
    M109 S250 ;set nozzle to common flush temp
    M109 S270 H300
M104 S170 ; prepare to wipe nozzle
M109 S170
M109 S{c - 50}
G28 Z P0 T300; home z with low precision,permit 300deg temperature
M104 S140 ; prepare to abl
M190 S{bed}; ensure bed temp
M109 S140
M104 S{c} ; prepare to print
;M109 S{c}
    M109 S{c}
    G0 X128 E8  F480
"""


# The start G-code of a file that was started and failed, cut down: not Bambu's A1
# one, and it heats the nozzle once, to 205 °C, whatever the filament. Its settings still said
# PETG at 255 °C.
GENERIC_START = """G0 Z20 F9000
G92 E0; G1 E-10 F1200
G28
M970 Q1 A10 B10 C130 K0
M974 Q1 S1 P0
M220 S100 ;Reset Feedrate
G29 ;Home
G90;
G92 E0 ;Reset Extruder
G1 X10.1 Y20 Z0.28 F5000.0 ;Move to start position
M109 S205;
G1 X10.1 Y200.0 Z0.28 F1500.0 E15 ;Draw the first line
G1 X110 Y110 Z2.0 F3000 ;Move Z Axis up
"""


def plate_gcode(start: str, during: str = "", bed: int | None = 65) -> str:
    """A plate's G-code laid out the way Bambu Studio writes it: the settings as comments (start
    G-code included, on one line), the bed heating Studio puts first, the start G-code, two layers
    and the end G-code. `during` goes into the first layer."""
    layers = "".join(f"; CHANGE_LAYER\n; Z_HEIGHT: {z}\n; FEATURE: Outer wall\nG1 X10 Y10 E.5\n"
                     + (during if z == "0.2" else "") for z in ("0.2", "0.4"))
    heat = "" if bed is None else f"M190 S{bed} ; set bed temperature and wait for it to be reached\n"
    return ("; HEADER_BLOCK_START\n; total layer number: 2\n; HEADER_BLOCK_END\n\n"
            "; CONFIG_BLOCK_START\n; machine_start_gcode = " + start.replace("\n", "\\n") + "\n"
            "; nozzle_temperature = 220\n; CONFIG_BLOCK_END\n\n"
            "; EXECUTABLE_BLOCK_START\nM73 P0 R27\n" + heat + start
            + "; MACHINE_START_GCODE_END\n; filament start gcode\nM106 P3 S180\n" + layers
            + "; MACHINE_END_GCODE_START\n; filament end gcode \nM140 S0 ; turn off bed\n"
            "M104 S0 ; turn off hotend\n; EXECUTABLE_BLOCK_END\n")


def slice_info(*types: str, model_id: str = "") -> str:
    filaments = "".join(f'<filament id="{i}" type="{t}" color="#FFFFFF" used_g="1.2"/>'
                        for i, t in enumerate(types, 1))
    return ('<?xml version="1.0"?><config><plate><metadata key="index" value="1"/>'
            f'<metadata key="printer_model_id" value="{model_id}"/>{filaments}</plate></config>')


def sliced(filament: str = "PLA", c: int = 220, start: str | None = None, gcode: str | None = None,
           info: str | None = None, bed: int | None = None, **settings) -> bytes:
    """A sliced .gcode.3mf for the A1 on its textured plate. Keywords replace project settings;
    None removes one."""
    bed = BEDS.get(filament, 65) if bed is None else bed
    start = a1_start(c, bed) if start is None else start
    project = {"printer_model": "Bambu Lab A1", "printer_settings_id": "Bambu Lab A1 0.4 nozzle",
               "nozzle_diameter": ["0.4"], "curr_bed_type": "Textured PEI Plate",
               "filament_type": [filament], "nozzle_temperature": [str(c)],
               "nozzle_temperature_initial_layer": [str(c)], "textured_plate_temp": [str(bed)],
               "textured_plate_temp_initial_layer": [str(bed)], "machine_start_gcode": start, **settings}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        put(z, "Metadata/project_settings.config",
                   json.dumps({k: v for k, v in project.items() if v is not None}))
        put(z, "Metadata/slice_info.config", slice_info(filament) if info is None else info)
        put(z, "Metadata/plate_1.gcode", plate_gcode(start, bed=bed) if gcode is None else gcode)
    return buf.getvalue()


def encrypted(data: bytes, member: str) -> bytes:
    """The same zip with `member` flagged as encrypted, as a password-protected 3MF would be."""
    b, at = bytearray(data), 0
    while True:
        at = b.index(b"PK\x01\x02", at)                           # a central directory entry
        size = int.from_bytes(b[at + 28:at + 30], "little")
        if b[at + 46:at + 46 + size] == member.encode():
            b[at + 8] |= 1                                        # general purpose flag: encrypted
            return bytes(b)
        at += 4


def printer(spool: str = "PLA", nozzle: str | None = "0.4") -> dict:
    """The printer state the checks read: its nozzle and the filament set for the external spool."""
    state = {"gcode_state": "IDLE", "vt_tray": {"id": "254", "tray_type": spool, "tray_color": "00AE42FF"}}
    if nozzle is not None:
        state["nozzle_diameter"] = nozzle
    return state


def check(tmp_path, data: bytes, state: dict | None = None) -> str:
    path = tmp_path / "job.gcode.3mf"
    path.write_bytes(data)
    return " ".join(preflight.check(path, printer() if state is None else state, model=A1))


def test_a_good_pla_file_passes(tmp_path):
    assert check(tmp_path, sliced()) == ""


def test_a_good_petg_file_passes_although_its_start_gcode_waits_at_205(tmp_path):
    # Bambu's own A1 start G-code holds PETG at 255 - 50 = 205 °C for a moment, before levelling.
    # What counts is the temperature when printing starts.
    assert "M109 S205" in a1_start(255)
    assert check(tmp_path, sliced("PETG", 255), printer("PETG")) == ""


def test_the_file_that_failed_on_2026_11_12_is_refused(tmp_path):
    """Its settings said PETG at 255 °C, but its start G-code wasn't the A1's and held 205 °C."""
    why = check(tmp_path, sliced("PETG", 255, start=GENERIC_START), printer("PETG"))
    assert "205 °C" in why and "230-270 °C" in why
    assert "A1 start G-code" in why


def test_a_cold_first_layer_is_refused_even_after_the_a1_start_gcode(tmp_path):
    gcode = plate_gcode(a1_start(255, 80) + "M104 S205\n", bed=80)   # something after Bambu's start drops it
    why = check(tmp_path, sliced("PETG", 255, gcode=gcode), printer("PETG"))
    assert "205 °C" in why and "first layer" in why and "start G-code" not in why


def test_settings_out_of_range_are_refused(tmp_path):
    assert "205 °C" in check(tmp_path, sliced("PETG", 205), printer("PETG"))


def test_changes_while_printing_are_checked_but_the_heater_off_at_the_end_is_not(tmp_path):
    hot = sliced(gcode=plate_gcode(a1_start(220), during="M104 S260 ; layer 2 temperature\n"))
    assert "260 °C" in check(tmp_path, hot)
    assert "M104 S0" in plate_gcode(a1_start(220))       # in every file, and fine
    assert check(tmp_path, sliced()) == ""


@pytest.mark.parametrize("filament,c,ok", [("PLA", 190, True), ("PLA", 230, True), ("PLA", 231, False),
                                            ("PETG", 229, False), ("PETG", 230, True), ("PETG", 270, True),
                                            ("TPU", 200, True), ("TPU", 240, True), ("TPU", 245, False)])
def test_sane_temperature_ranges_per_filament(tmp_path, filament, c, ok):
    assert (check(tmp_path, sliced(filament, c), printer(filament)) == "") is ok


def test_a_filament_with_no_known_range_is_refused_and_says_what_to_add(tmp_path):
    why = check(tmp_path, sliced("PLA-CF", 220), printer("PLA-CF"))
    assert "PLA-CF" in why and "NOZZLE_RANGES" in why and "BED_RANGES" in why


def test_the_file_must_be_for_the_filament_on_the_external_spool(tmp_path):
    why = check(tmp_path, sliced("PLA"), printer("PETG"))
    assert "sliced for PLA" in why and "set to PETG" in why
    assert check(tmp_path, sliced("PLA"), printer("pla")) == ""


def test_a_spool_that_reports_nothing_is_refused_and_says_so(tmp_path):
    for state in (printer(""), {"gcode_state": "IDLE", "nozzle_diameter": "0.4"}):
        assert "doesn't say what filament" in check(tmp_path, sliced(), state)


def test_it_must_be_sliced_for_the_a1(tmp_path):
    x1 = sliced(printer_model="Bambu Lab X1 Carbon", printer_settings_id="Bambu Lab X1 Carbon 0.4 nozzle")
    assert "Bambu Lab X1 Carbon" in check(tmp_path, x1)
    mini = sliced(printer_model="Bambu Lab A1 mini", printer_settings_id="Bambu Lab A1 mini 0.4 nozzle",
                  start=a1_start(220).replace("machine: A1 ", "machine: A1 mini "))
    why = check(tmp_path, mini)
    assert "Bambu Lab A1 mini" in why and "A1 start G-code" in why   # the A1 mini's isn't the A1's


def test_the_printer_is_told_by_its_model_not_the_profile_name(tmp_path):
    assert check(tmp_path, sliced(printer_settings_id="My A1, renamed")) == ""
    by_id = sliced(printer_model=None, info=slice_info("PLA", model_id="N2S"))     # the A1's model id
    assert check(tmp_path, by_id) == ""
    assert "unknown printer" in check(tmp_path, sliced(printer_model=None))
    mini_id = sliced(printer_model=None, info=slice_info("PLA", model_id="N1"))
    assert "unknown printer" in check(tmp_path, mini_id)


def test_the_nozzle_must_match_the_printers(tmp_path):
    assert "0.6 mm" in check(tmp_path, sliced(nozzle_diameter=["0.6"]))
    assert "nozzle size" in check(tmp_path, sliced(), printer(nozzle=None))


def test_a_file_sliced_for_the_fitted_0_6_nozzle_passes_a_0_6_printer(tmp_path):
    assert check(tmp_path, sliced(nozzle_diameter=["0.6"]), printer(nozzle="0.6")) == ""
    assert "0.4 mm" in check(tmp_path, sliced(), printer(nozzle="0.6"))


def test_the_build_plate_must_be_set(tmp_path):
    assert "build plate" in check(tmp_path, sliced(curr_bed_type=None))
    assert "build plate" in check(tmp_path, sliced(curr_bed_type=""))


def test_a_plate_printing_two_filaments_is_refused(tmp_path):
    two = sliced(filament_type=["PLA", "PLA"], nozzle_temperature=["220", "220"],
                 nozzle_temperature_initial_layer=["220", "220"], info=slice_info("PLA", "PLA"))
    assert "2 filaments" in check(tmp_path, two)


def test_the_plates_own_filament_is_the_one_checked(tmp_path):
    # The project has PLA and PETG; plate 1 prints only the second one.
    info = '<config><plate><metadata key="index" value="1"/><filament id="2" type="PETG"/></plate></config>'
    data = sliced("PETG", 255, filament_type=["PLA", "PETG"], nozzle_temperature=["220", "255"],
                  nozzle_temperature_initial_layer=["220", "255"], textured_plate_temp=["65", "80"],
                  textured_plate_temp_initial_layer=["65", "80"], info=info)
    assert check(tmp_path, data, printer("PETG")) == ""


def test_what_is_not_a_sliced_file_is_refused(tmp_path):
    assert "isn't a sliced" in check(tmp_path, b"not a zip")
    project = io.BytesIO()
    with zipfile.ZipFile(project, "w") as z:
        put(z, "3D/3dmodel.model", "<model/>")              # a project that was never sliced
    assert "project_settings.config" in check(tmp_path, project.getvalue())
    settings_only = io.BytesIO()
    with zipfile.ZipFile(settings_only, "w") as z, zipfile.ZipFile(io.BytesIO(sliced())) as good:
        put(z, "Metadata/project_settings.config", good.read("Metadata/project_settings.config"))
    assert "no G-code" in check(tmp_path, settings_only.getvalue())


def test_a_damaged_file_is_refused_not_crashed_on(tmp_path):
    data = bytearray(sliced())
    at = data.index(b"M104 S140")                   # inside the stored G-code: its CRC no longer matches
    data[at:at + 4] = b"XXXX"
    assert "damaged" in check(tmp_path, bytes(data))
    odd = io.BytesIO()
    with zipfile.ZipFile(odd, "w") as z:
        put(z, "Metadata/project_settings.config", "[1, 2]")   # JSON, but not settings
    assert "can't be read" in check(tmp_path, odd.getvalue())


def test_an_encrypted_file_is_refused_not_crashed_on(tmp_path):
    why = check(tmp_path, encrypted(sliced(), "Metadata/project_settings.config"))
    assert "can't be read" in why and "encrypted" in why


def test_a_filament_id_out_of_range_names_no_filament(tmp_path):
    info = '<config><plate><metadata key="index" value="1"/><filament id="0" type="PLA"/></plate></config>'
    assert "doesn't say what filament" in check(tmp_path, sliced(filament_type=["PETG", "PLA"], info=info))


# ---------- the bed ----------

def test_the_bed_at_the_first_layer_must_be_the_plates_own_temperature(tmp_path):
    gcode = plate_gcode(a1_start(255, 70), bed=70)              # settings say 80 for the textured plate
    why = check(tmp_path, sliced("PETG", 255, gcode=gcode), printer("PETG"))
    assert "70 °C" in why and "80 °C" in why and "Textured PEI Plate" in why


@pytest.mark.parametrize("filament,bed,ok", [("PLA", 44, False), ("PLA", 45, True), ("PLA", 70, True),
                                              ("PLA", 71, False), ("PETG", 59, False), ("PETG", 60, True),
                                              ("PETG", 90, True), ("PETG", 91, False), ("TPU", 24, False),
                                              ("TPU", 25, True), ("TPU", 55, True), ("TPU", 56, False)])
def test_sane_bed_temperatures_per_filament(tmp_path, filament, bed, ok):
    c = {"PLA": 220, "PETG": 255, "TPU": 230}[filament]
    assert (check(tmp_path, sliced(filament, c, bed=bed), printer(filament)) == "") is ok


def test_each_plate_has_its_own_temperature(tmp_path):
    eng = sliced("PETG", 255, bed=70, curr_bed_type="Engineering Plate", eng_plate_temp=["70"],
                 eng_plate_temp_initial_layer=["70"], textured_plate_temp_initial_layer=["80"])
    assert check(tmp_path, eng, printer("PETG")) == ""
    # PLA on the Cool Plate is 35 °C in Bambu's profiles: below what this check allows for PLA
    cool = sliced("PLA", 220, bed=35, curr_bed_type="Cool Plate", cool_plate_temp=["35"],
                  cool_plate_temp_initial_layer=["35"])
    assert "45-70 °C" in check(tmp_path, cool)


def test_a_bed_change_after_the_first_layer_must_stay_in_range(tmp_path):
    cool = sliced(gcode=plate_gcode(a1_start(220), during="M140 S40 ; bed for the other layers\n"))
    assert "to 40 °C (its G-code, later in the print)" in check(tmp_path, cool)     # PLA: 45-70
    assert check(tmp_path, sliced(gcode=plate_gcode(a1_start(220), during="M140 S60\n"))) == ""
    off = sliced(gcode=plate_gcode(a1_start(220), during="M140 S0\n"))              # bed off mid-print
    assert "to 0 °C" in check(tmp_path, off)
    assert "M140 S0" in plate_gcode(a1_start(220))     # the end G-code turns it off: not read, fine
    assert check(tmp_path, sliced()) == ""


def test_a_nozzle_turned_off_mid_print_is_refused(tmp_path):
    off = sliced(gcode=plate_gcode(a1_start(220), during="M104 S0\n"))
    assert "at 0 °C (its G-code, later in the print)" in check(tmp_path, off)


def test_every_plate_slice_model_offers_has_its_bed_settings_known():
    from printer_control import slicer
    assert set(preflight.PLATE_KEYS) == set(slicer.BED_TYPES)


def test_a_bed_never_heated_before_printing_is_refused(tmp_path):
    start = a1_start(220).replace("M140 S65\n", "").replace("M190 S65; ensure bed temp\n", "")
    why = check(tmp_path, sliced(start=start, gcode=plate_gcode(start, bed=None)))
    assert "bed" in why and "first layer" in why


def test_settings_must_give_the_plates_bed_temperature(tmp_path):
    assert "bed temperature" in check(tmp_path, sliced(textured_plate_temp_initial_layer=None))


# ---------- reading the G-code ----------

def test_scan_reads_the_setpoint_when_printing_starts():
    g = preflight.scan(plate_gcode(a1_start(255, 80), bed=80).splitlines(keepends=True))
    assert g.bambu_start and g.layers and g.first_layer == 255.0 and g.later == [] and g.bed_first_layer == 80.0
    bad = preflight.scan(plate_gcode(GENERIC_START, bed=80).splitlines(keepends=True))
    assert not bad.bambu_start and bad.first_layer == 205.0 and bad.bed_first_layer == 80.0


@pytest.mark.parametrize("line,nozzle,bed", [("m104 s231\n", 231.0, 65.0), ("M104S232\n", 232.0, 65.0),
                                             ("M109 R233 ; wait\n", 233.0, 65.0), ("M109R234\n", 234.0, 65.0),
                                             ("M140S70\n", 220.0, 70.0), ("m190 r71\n", 220.0, 71.0),
                                             ("M104 T0 S235\n", 235.0, 65.0), ("M1040 S999\n", 220.0, 65.0),
                                             ("N10 M104 S236*45\n", 236.0, 65.0), ("n20 m140 s72\n", 220.0, 72.0),
                                             ("N30M109 R237\n", 237.0, 65.0), ("N104 S999\n", 220.0, 65.0)])
def test_scan_reads_setpoints_however_they_are_written(line, nozzle, bed):
    g = preflight.scan(plate_gcode(a1_start(220) + line).splitlines(keepends=True))
    assert (g.first_layer, g.bed_first_layer) == (nozzle, bed)


# ---------- a P1S with an AMS: several filaments on one plate ----------
# The files are tests/fixtures/p1s_ams_pla_pla.json and p1s_ams_pla_petg.json: HAND-BUILT from Bambu Studio's installed
# templates (the real P1S start G-code and first layer, the P1S change_filament_gcode template rendered with plausible
# values), NOT sliced: Bambu Studio is never run for them (it crashed a PC slicing a two-filament plate once).
import copy
from pathlib import Path

from printer_control import ams
from printer_control.printers import P1S

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str, edit=None, info=None, **settings) -> bytes:
    """A .gcode.3mf made from fixtures/<name>.json. `edit(gcode)` rewrites the G-code; keywords replace project settings."""
    data = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    gcode = edit(data["gcode"]) if edit else data["gcode"]
    project = {**data["project_settings"], **settings}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        put(z, "Metadata/project_settings.config", json.dumps({k: v for k, v in project.items() if v is not None}))
        put(z, "Metadata/slice_info.config", data["slice_info"] if info is None else info(data["slice_info"]))
        put(z, "Metadata/plate_1.gcode", gcode)
    return buf.getvalue()


def ams_printer(external: tuple | None = None) -> dict:
    """A P1S with an AMS holding A1 PLA red, A2 PLA white, A3 PETG green (4th slot empty), as in fixtures/p1s_ams_pushall.json."""
    report = json.loads((FIXTURES / "p1s_ams_pushall.json").read_text(encoding="utf-8"))
    state = copy.deepcopy({k: v for k, v in report.items() if not k.startswith("_")})
    if external:
        state["vt_tray"] = {"id": "254", "tray_type": external[0], "tray_color": external[1] + "FF"}
    return state


def p1s_plan(tmp_path, data: bytes, state: dict | None = None, slots=None):
    path = tmp_path / "job.gcode.3mf"
    path.write_bytes(data)
    problems, chosen = preflight.plan(path, ams_printer() if state is None else state, model=P1S, slots=slots)
    return " ".join(problems), chosen


def same_bed(gcode: str) -> str:
    return gcode.replace("S55", "S65")


COMPATIBLE_BED = dict(textured_plate_temp=["65", "65"], textured_plate_temp_initial_layer=["65", "65"])


def test_the_two_colour_pla_plate_passes_and_each_filament_gets_its_slot(tmp_path):
    why, chosen = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla"))
    assert why == "" and chosen.ok and chosen.use_ams
    assert chosen.slots == ["A1", "A2"] and chosen.ams_mapping == [0, 1]
    assert [f.color for f, _ in chosen.assignments] == ["#FF0000", "#FFFFFF"]


def test_the_flush_at_240_is_allowed_for_pla_although_it_prints_at_230_at_most(tmp_path):
    data = json.loads((FIXTURES / "p1s_ams_pla_pla.json").read_text(encoding="utf-8"))
    assert "M109 S240" in data["gcode"] and "; FLUSH_START" in data["gcode"]
    assert preflight.scan(data["gcode"].splitlines(keepends=True), P1S).flush == [240.0, 220.0]
    assert p1s_plan(tmp_path, fixture("p1s_ams_pla_pla"))[0] == ""


def test_a_flush_hotter_than_bambus_own_is_refused(tmp_path):
    why, chosen = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla", lambda g: g.replace("M109 S240", "M109 S265")))
    assert "flushes the nozzle at 265 °C" in why and "PLA flush at 190-240 °C at most" in why
    assert chosen.ok                       # the slots are fine; the file is what is wrong


def test_a_flush_below_what_the_filaments_print_at_is_refused(tmp_path):
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla", lambda g: g.replace("M109 S240", "M109 S150")))
    assert "flushes the nozzle at 150 °C" in why


def test_the_same_temperature_outside_a_flush_is_not_a_flush(tmp_path):
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla", lambda g: g.replace("M104 S220\n; CHANGE_LAYER\n; Z_HEIGHT: 0.8", "M104 S240\n; CHANGE_LAYER\n; Z_HEIGHT: 0.8").replace("G1 X10 Y10 E.5\nM104 S220", "G1 X10 Y10 E.5\nM104 S240")))
    assert "prints PLA at 240 °C (its G-code, later in the print); PLA needs 190-230 °C" in why


def test_pla_and_petg_are_refused_for_the_bed(tmp_path):
    why, chosen = p1s_plan(tmp_path, fixture("p1s_ams_pla_petg"))
    assert "different beds" in why and "Filament 1 (PLA #FF0000) wants the bed at 55 °C" in why
    assert "heats the bed to 55 °C" in why and "PLA and PETG together need 60-70 °C" in why
    assert chosen.ok and chosen.slots == ["A1", "A3"]


def test_pla_and_petg_on_a_bed_that_suits_both_pass_with_the_hotter_petg_flush(tmp_path):
    data = fixture("p1s_ams_pla_petg", same_bed, **COMPATIBLE_BED)
    why, chosen = p1s_plan(tmp_path, data)
    assert why == "" and chosen.slots == ["A1", "A3"] and chosen.ams_mapping == [0, 2]
    assert preflight.scan(json.loads((FIXTURES / "p1s_ams_pla_petg.json").read_text(encoding="utf-8"))["gcode"].splitlines(True), P1S).flush == [260.0, 255.0]


def test_a_flush_above_petgs_260_is_refused_even_for_pla_and_petg(tmp_path):
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_petg", lambda g: same_bed(g).replace("M109 S260", "M109 S285"), **COMPATIBLE_BED))
    assert "flushes the nozzle at 285 °C" in why and "PLA and PETG flush at 190-260 °C at most" in why


def test_pla_and_petg_with_no_common_bed_say_so(tmp_path, monkeypatch):
    monkeypatch.setitem(preflight.BED_RANGES, "PETG", (75, 90))
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_petg"))
    assert "PLA and PETG need different beds" in why and "no bed temperature suits both" in why


def test_each_filament_is_checked_against_its_own_type_not_the_others(tmp_path):
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_petg", lambda g: same_bed(g), **COMPATIBLE_BED,
                                        nozzle_temperature=["255", "255"], nozzle_temperature_initial_layer=["220", "255"]))
    assert "Filament 1 (PLA #FF0000) prints PLA at 255 °C (its settings (nozzle_temperature)); PLA needs 190-230 °C" in why
    assert "Filament 2" not in why


def test_a_nozzle_temperature_no_used_type_prints_at_is_refused(tmp_path):
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_petg", lambda g: same_bed(g).replace("G1 X10 Y10 E.5\nM104 S255", "G1 X10 Y10 E.5\nM104 S285"), **COMPATIBLE_BED))
    assert "prints PETG at 285 °C (its G-code, later in the print); PETG needs 230-270 °C" in why


def test_a_type_with_no_known_range_is_refused_in_a_multi_filament_plate(tmp_path):
    state = ams_printer()
    state["ams"]["ams"][0]["tray"][3] = {"id": "3", "tray_type": "ABS", "tray_color": "000000FF"}
    state["ams"]["tray_exist_bits"] = "f"
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla", filament_type=["PLA", "ABS"]), state)
    assert "ABS" in why and "NOZZLE_RANGES" in why and "BED_RANGES" in why


def test_the_g_codes_bed_must_be_one_the_settings_give(tmp_path):
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla", lambda g: g.replace("S55", "S60")))
    assert "holds the bed at 60 °C" in why and "55 °C" in why


def test_a_bed_change_while_printing_must_stay_in_the_shared_range(tmp_path):
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla", lambda g: g.replace("G1 X10 Y10 E.5\nM104 S220", "M140 S40\nG1 X10 Y10 E.5\nM104 S220")))
    assert "heats the bed to 40 °C (its G-code, later in the print)" in why


def test_a_slot_the_owner_names_is_used_and_a_wrong_one_is_refused(tmp_path):
    why, chosen = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla"), slots=["A2", "A1"])
    assert why == "" and chosen.slots == ["A2", "A1"] and chosen.ams_mapping == [1, 0]
    why, chosen = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla"), slots=["A1", "A3"])
    assert "A3 holds PETG" in why and not chosen.ok
    assert "A4 is empty" in p1s_plan(tmp_path, fixture("p1s_ams_pla_pla"), slots=["A1", "A4"])[0]


def test_an_unclear_choice_is_refused_with_the_candidates_through_check(tmp_path):
    state = ams_printer()
    state["ams"]["ams"][0]["tray"][0]["tray_color"] = "0000FFFF"        # no slot is red or white any more
    state["ams"]["ams"][0]["tray"][1]["tray_color"] = "000000FF"
    why, chosen = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla"), state)
    assert "A1, A2" in why and "slots" in why and not chosen.ok and chosen.candidates == {0: ["A1", "A2"], 1: ["A1", "A2"]}
    path = tmp_path / "job.gcode.3mf"
    assert preflight.check(path, state, model=P1S) == preflight.plan(path, state, model=P1S)[0]


def test_a_single_filament_plate_can_print_from_an_ams_slot(tmp_path):
    state = ams_printer()
    why, chosen = p1s_plan(tmp_path, p1s_one_filament("PETG", 255, 70), state)
    assert why == "" and chosen.use_ams and chosen.slots == ["A3"] and chosen.ams_mapping == [2]


def p1s_one_filament(kind="PLA", c=220, bed=55, color="#FFFFFF") -> bytes:
    start = (FIXTURES / "p1s_studio_0209_plate.gcode").read_text(encoding="utf-8")
    start = start[:start.index("; CHANGE_LAYER")]
    layers = "; CHANGE_LAYER\n; Z_HEIGHT: 0.2\nG1 X10 Y10 E.5\n; CHANGE_LAYER\n; Z_HEIGHT: 0.4\nG1 X10 Y10 E.5\n; MACHINE_END_GCODE_START\n"
    gcode = start.replace("S55", f"S{bed}").replace("S220", f"S{c}") + layers + "; EXECUTABLE_BLOCK_END\n"
    return sliced(kind, c, start="", gcode=gcode, info=slice_info(kind, model_id="C12").replace("#FFFFFF", color), printer_model="Bambu Lab P1S",
                  machine_start_gcode=";===== machine: P1S-0.4 ========================\n", bed=bed)


def test_a_single_filament_plate_takes_the_external_spool_only_by_exact_colour_or_when_it_alone_fits(tmp_path):
    green_petg = p1s_one_filament("PETG", 255, 70, "#00AE42")
    assert p1s_plan(tmp_path, green_petg, ams_printer(("PETG", "00AE42")))[1].slots == ["A3"]      # the AMS slot comes first
    assert p1s_plan(tmp_path, green_petg, ams_printer(("PETG", "0000FF")))[1].candidates == {0: ["A3", "Ext"]}
    why, chosen = p1s_plan(tmp_path, p1s_one_filament("PLA", 220, 55, "#00FF00"), ams_printer(("PLA", "FF00FF")))
    assert "A1, A2, Ext" in why and not chosen.ok                              # nothing matches the colour: ask
    why, chosen = p1s_plan(tmp_path, p1s_one_filament("PLA", 220, 55, "#00FF00"), ams_printer(("PLA", "FF00FF")), slots=["Ext"])
    assert why == "" and chosen.use_ams is False and chosen.ams_mapping == "" and chosen.slots == ["Ext"]
    only = ams_printer(("ABS", "111111"))
    assert p1s_plan(tmp_path, p1s_one_filament("ABS", 250, 90, "#111111"), only)[1].slots == ["Ext"]


def test_a_p1s_that_reports_no_ams_keeps_todays_checks_and_words(tmp_path):
    state = ams_printer()
    del state["ams"]
    two, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla"), state)
    assert two == "It prints with 2 filaments, but only the one on the external spool is used (an AMS isn't supported)."
    one, chosen = p1s_plan(tmp_path, p1s_one_filament(), {**state, "vt_tray": {"id": "254", "tray_type": "PETG", "tray_color": "00AE42FF"}})
    assert one == "It was sliced for PLA, but the external spool is set to PETG."
    assert chosen.use_ams is False and chosen.ams_mapping == "" and not chosen.ok
    ok, chosen = p1s_plan(tmp_path, p1s_one_filament(), {**state, "vt_tray": {"id": "254", "tray_type": "PLA", "tray_color": "00AE42FF"}})
    assert ok == "" and chosen.use_ams is False and chosen.slots == ["Ext"] and chosen.ams_mapping == ""


def test_ams_slots_are_refused_when_the_printer_has_no_ams(tmp_path):
    state = ams_printer(("PLA", "FF00FF"))
    del state["ams"]
    why, _ = p1s_plan(tmp_path, p1s_one_filament(), state, slots=["A1"])
    assert "isn't reporting an AMS" in why
    assert p1s_plan(tmp_path, p1s_one_filament(), state, slots=["Ext"])[0] == ""
    a1 = tmp_path / "a1.gcode.3mf"
    a1.write_bytes(sliced())
    assert "no AMS" in " ".join(preflight.check(a1, printer(), model=A1, slots=["B2"]))
    assert preflight.check(a1, printer(), model=A1, slots=["Ext"]) == []


def test_an_a1_check_returns_no_plan_for_a_file_it_cannot_read_and_one_for_a_good_file(tmp_path):
    path = tmp_path / "x.gcode.3mf"
    path.write_bytes(b"nope")
    assert preflight.plan(path, printer(), model=A1) == (["It isn't a sliced 3MF file (not a zip)."], None)
    path.write_bytes(sliced())
    problems, chosen = preflight.plan(path, printer(), model=A1)
    assert problems == [] and chosen.slots == ["Ext"] and chosen.use_ams is False and chosen.ams_mapping == ""


@pytest.mark.skipif(not Path("C:/Program Files/Bambu Studio/resources/profiles/BBL/machine").is_dir(), reason="Bambu Studio isn't installed here")
def test_the_flush_limits_agree_with_bambu_studios_own_files():
    """Reads Studio's JSON files only (Studio is not run): the P1S change_filament template, and the generic filament
    profiles' nozzle_temperature_range_high that flush_temperatures falls back to."""
    from printer_control import slicer
    root = Path("C:/Program Files/Bambu Studio/resources/profiles/BBL")
    template = json.loads((root / "machine" / "Bambu Lab P1S 0.4 nozzle template change_filament_gcode.json").read_text(encoding="utf-8"))["change_filament_gcode"]
    assert 'filament_type[next_extruder] == "PETG"}\nM109 S260' in template and "; FLUSH_START" in template
    for kind in ("PLA", "TPU"):
        profile = slicer.flatten("filament", slicer.filament_profile(f"Generic {kind}", 0.4, P1S), slicer.load_profile)
        assert int(profile["nozzle_temperature_range_high"][0]) == preflight.FLUSH_RANGES[kind][1]
        assert profile["filament_flush_temp"] == ["0"]          # 0: the range's high is used
    for kind, (low, high) in preflight.FLUSH_RANGES.items():
        assert low == preflight.NOZZLE_RANGES[kind][0] and high >= preflight.NOZZLE_RANGES[kind][0]


# ---------- the review's findings ----------
import re


def after_first_layer(g: str, edit) -> str:
    head, sep, tail = g.partition("; CHANGE_LAYER")
    return head + sep + edit(tail)


def replace_last(g: str, old: str, new: str) -> str:
    head, _, tail = g.rpartition(old)
    return head + new + tail


def test_a_filament_is_judged_at_its_own_temperature_not_the_union_of_the_used_types(tmp_path):
    """PLA+PETG on a bed that suits both, with every printing set point at 205 °C: PETG would print at PLA's temperature."""
    cold = lambda g: after_first_layer(same_bed(g), lambda t: re.sub(r"M104 S\d+", "M104 S205", t))
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_petg", cold, **COMPATIBLE_BED))
    assert "Filament 2 (PETG #00AE42) prints PETG at 205 °C (its G-code, later in the print); PETG needs 230-270 °C" in why
    assert "Filament 1" not in why                       # the PLA part of the plate is at 205 too, and fine for PLA


def test_the_first_layer_is_judged_against_the_filament_the_start_selects(tmp_path):
    hot = lambda g: replace_last(same_bed(g).replace("M109 S220", "M109 S255"), "M109 S255", "M109 S255")
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_petg", lambda g: same_bed(g).replace("M109 S220\n    G1 X54", "M109 S220\n    G1 X54").replace("M109 S220", "M109 S255"), **COMPATIBLE_BED))
    assert "prints PLA at 255 °C (its G-code, when the first layer starts); PLA needs 190-230 °C" in why


def test_set_points_before_any_tool_select_belong_to_the_plates_first_filament(tmp_path):
    no_select = lambda g: same_bed(g).replace("    T0\n", "")
    assert p1s_plan(tmp_path, fixture("p1s_ams_pla_petg", no_select, **COMPATIBLE_BED))[0] == ""
    hot = lambda g: no_select(g).replace("M109 S220", "M109 S255")
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_petg", hot, **COMPATIBLE_BED))
    assert "Filament 1 (PLA #FF0000) prints PLA at 255 °C" in why


def test_special_tool_numbers_are_not_filaments():
    lines = ["; CHANGE_LAYER\n", "T1000\n", "T255\n", "M104 S205\n", "T1\n", "M104 S255\n"]
    g = preflight.scan(["M104 S220\n"] + lines, P1S)
    assert [(i, c) for i, c, _ in g.printing_by] == [(None, 205.0), (1, 255.0)]


def test_a_set_point_before_the_tool_select_belongs_to_the_old_filament(tmp_path):
    g = preflight.scan(json.loads((FIXTURES / "p1s_ams_pla_petg.json").read_text(encoding="utf-8"))["gcode"].splitlines(True), P1S)
    assert g.first_filament == 0
    assert [(i, c, w) for i, c, w in g.printing_by if w == "later"] == [(0, 220.0, "later"), (1, 255.0, "later")]


def test_the_temperature_a_flush_ends_on_is_a_printing_temperature(tmp_path):
    warm = lambda g: replace_last(g, "M109 S220", "M109 S240")
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla", warm))
    assert "prints PLA at 240 °C (its G-code, after a filament change); PLA needs 190-230 °C" in why
    assert p1s_plan(tmp_path, fixture("p1s_ams_pla_pla"))[0] == ""          # the hotter flush before it is still allowed


def test_a_flush_that_never_ends_is_refused(tmp_path):
    open_flush = lambda g: g.replace("; FLUSH_END\n", "")
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla", open_flush))
    assert "still open" in why
    cut_short = lambda g: g[:g.index("; MACHINE_END_GCODE_START")].rsplit("; FLUSH_END", 1)[0] + "; MACHINE_END_GCODE_START\n"
    assert "still open" in p1s_plan(tmp_path, fixture("p1s_ams_pla_pla", cut_short))[0]


def test_a_file_whose_two_type_lists_disagree_is_refused(tmp_path):
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla", filament_type=["PLA", "PETG"]))
    assert "Filament 2" in why and "PLA in slice_info.config" in why and "PETG in project_settings.config" in why
    assert p1s_plan(tmp_path, fixture("p1s_ams_pla_pla", filament_type=["pla", "Pla"]))[0] == ""
    single = p1s_plan(tmp_path, p1s_one_filament("PETG", 255, 70, "#00AE42"), None)[0]
    assert single == ""
    odd = fixture("p1s_ams_pla_pla", info=lambda x: x.replace('type="PLA" color="#FFFFFF"', 'type="TPU" color="#FFFFFF"'))
    assert "slice_info.config" in p1s_plan(tmp_path, odd)[0]


def test_a_type_with_ranges_but_no_flush_range_is_refused_for_several_filaments(tmp_path, monkeypatch):
    monkeypatch.setitem(preflight.NOZZLE_RANGES, "ABS", (240, 270))
    monkeypatch.setitem(preflight.BED_RANGES, "ABS", (45, 70))
    state = ams_printer()
    state["ams"]["ams"][0]["tray"][3] = {"id": "3", "tray_type": "ABS", "tray_color": "000000FF"}
    state["ams"]["tray_exist_bits"] = "f"
    data = fixture("p1s_ams_pla_pla", filament_type=["PLA", "ABS"],
                   info=lambda x: x.replace('type="PLA" color="#FFFFFF"', 'type="ABS" color="#FFFFFF"'))
    why, _ = p1s_plan(tmp_path, data, state)                  # no ValueError
    assert "ABS" in why and "FLUSH_RANGES" in why


def test_the_plans_filaments_and_colours_are_the_same_for_the_page_and_the_start(tmp_path):
    """slice_info with no colours: the project settings' filament_colour fills them in, for both."""
    bare = lambda x: re.sub(r' color="[^"]*"', "", x)
    data = fixture("p1s_ams_pla_pla", info=bare, filament_colour=["#FFFFFF", "#FF0000"])
    why, chosen = p1s_plan(tmp_path, data)
    assert why == "" and chosen.slots == ["A2", "A1"] and [f.color for f in chosen.filaments] == ["#FFFFFF", "#FF0000"]
    path = tmp_path / "x.gcode.3mf"
    path.write_bytes(data)
    filaments, count = preflight.plate_filaments(path, 1)
    assert [f.color for f in filaments] == ["#FFFFFF", "#FF0000"] and count == 2


def test_slots_are_refused_when_a_printer_without_an_ams_cant_tell_the_filaments(tmp_path):
    state = ams_printer(("PLA", "FF00FF"))
    del state["ams"]
    two = fixture("p1s_ams_pla_pla", info=lambda x: re.sub(r"<filament [^>]*/>\s*", "", x))
    why, _ = p1s_plan(tmp_path, two, state, slots=["Ext"])
    assert "doesn't say which filament" in why
    one = fixture("p1s_ams_pla_pla", info=lambda x: re.sub(r"<filament [^>]*/>\s*", "", x), filament_type=["PLA"], filament_colour=["#FF0000"])
    assert "isn't reporting an AMS" in p1s_plan(tmp_path, one, state, slots=["A1"])[0]


def test_a_flush_end_temperature_is_checked_even_if_a_later_set_point_cools_it_back_down(tmp_path):
    """The last flush leaves PLA at 240 and the layer prints at that; M104 S220 only comes just before the next layer."""
    def late_cooling(g):
        i = g.index("; FLUSH_START")
        head, tail = g[:i], g[i:]
        tail = tail.replace("M109 S220", "M109 S240")
        j = tail.index("; CHANGE_LAYER")
        return head + tail[:j] + "M104 S220\n" + tail[j:]
    why, _ = p1s_plan(tmp_path, fixture("p1s_ams_pla_pla", late_cooling))
    assert "prints PLA at 240 °C (its G-code, after a filament change); PLA needs 190-230 °C" in why
