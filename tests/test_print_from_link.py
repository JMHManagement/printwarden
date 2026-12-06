"""print_from_link: link -> download -> slice -> checks -> (on the owner's go) start. All fakes."""
import io
import zipfile

import pytest

from printer_control import makerworld, models, slicer, tools
from printer_control.bambu import PrinterError
from printer_control.slicer import Sliced
from test_bambu_tools import JPEG, Clock, FakePrinter, SimpleFeed
from test_preflight import sliced as sliced_bytes
from ziputil import put

FILAMENTS = ["Generic PLA", "Generic PETG", "Bambu PLA Basic", "Generic ABS"]
QUALITIES = ["0.12mm Fine", "0.16mm Optimal", "0.20mm Standard", "0.28mm Extra Draft"]
LINK = "https://makerworld.com/models/2898468"


def project(plates=(1,)) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        put(z, "3D/3dmodel.model", "<model/>")
        for n in plates:
            put(z, f"Metadata/plate_{n}.json", "{}")
    return buf.getvalue()


class Env:
    def __init__(self, tmp_path, monkeypatch, plates=(1,), minutes=80, grams=14.2, size=(80, 60, 45), warning="",
                 files=("a.3mf",), printer=None):
        self.slices, self.fetches = [], []
        self.work = tmp_path
        self.printer = printer or FakePrinter(files=[])
        self.printer.upload = lambda path, name: self.printer.files.append(name)
        monkeypatch.setattr(slicer, "available", lambda kind, nozzle=0.4, model=None: FILAMENTS if kind == "filament" else QUALITIES)
        monkeypatch.setattr(slicer, "check_nozzle", lambda fitted, model=None: 0.4)

        def fake_fetch(url, folder, client=None, makerworld=None):
            self.fetches.append(url)
            folder.mkdir(parents=True, exist_ok=True)
            for name in files:
                (folder / name).write_bytes(project(plates))
            return list(files)

        def fake_slice(model, out_dir, quality, filament, overrides, orient=True, scale=1.0, plate=0, **kw):
            self.slices.append({"model": model.name, "filament": filament, "plate": plate, "overrides": overrides})
            out_dir.mkdir(parents=True, exist_ok=True)
            name = f"{model.stem}{f'-plate{plate}' if plate else ''}.gcode.3mf"
            with zipfile.ZipFile(io.BytesIO(sliced_bytes())) as src, zipfile.ZipFile(out_dir / name, "w") as dst:
                for item in src.infolist():
                    dst.writestr(item, src.read(item))
                put(dst, "Metadata/plate_1.png", b"PNGfake")
            return Sliced(name, minutes, grams, 0.2, overrides.get("enable_support") == "1", list(size), warning)

        monkeypatch.setattr(models, "fetch", fake_fetch)
        monkeypatch.setattr(slicer, "slice_model", fake_slice)
        clock = Clock()
        self.tools = {f.__name__: f for f in tools.build(self.printer, {"printer": SimpleFeed()}, tmp_path,
                                                         sleep=clock.sleep, clock=clock,
                                                         makerworld_store=makerworld.TokenStore(tmp_path / "t.json"))}

    @property
    def call(self):
        fn = self.tools["print_from_link"]
        return lambda url, **kw: fn(url, **{"filament": "Generic PLA", **kw})   # the owner said which filament


def text(result) -> str:
    return result if isinstance(result, str) else result[0]


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def test_without_the_go_it_slices_sends_and_shows_but_does_not_start(env):
    out = env.call(LINK)
    summary = text(out)
    assert "1 h 20 min" in summary and "14.2 g" in summary and "Generic PLA" in summary
    assert "not started" in summary.lower() and "go" in summary.lower()
    assert any(not isinstance(x, str) for x in out[1:])          # the plate preview picture
    assert env.printer.started == [] and env.printer.files == ["a.gcode.3mf"]
    assert env.slices[0]["filament"] == "Generic PLA"            # what the owner named


def test_no_filament_named_asks_with_the_loaded_one_as_a_hint_and_does_nothing_else(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch, printer=FakePrinter(files=[], spool="PETG"))
    out = text(e.tools["print_from_link"](LINK))
    assert out.startswith("needs_answer") and "PETG" in out and "hint" in out
    assert e.slices == [] and e.fetches == [] and e.printer.files == [] and e.printer.started == []
    out = text(e.tools["print_from_link"](LINK, filament="  "))
    assert out.startswith("needs_answer")


def test_a_named_filament_is_used_even_when_it_differs_from_the_spool_and_slice_model_says_so(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch, printer=FakePrinter(files=[], spool="PETG"))
    e.call(LINK, filament="Generic PLA")
    assert e.slices[0]["filament"] == "Generic PLA"
    out = e.tools["slice_model"]("a.3mf", "Generic PLA")
    assert "filament_note" in out and "PETG" in out["filament_note"]


def test_slice_model_asks_which_plate_instead_of_taking_the_first(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch, plates=(1, 2))
    e.call(LINK, plate=1)
    out = e.tools["slice_model"]("a.3mf", "Generic PLA")
    assert isinstance(out, str) and out.startswith("needs_answer") and len(e.slices) == 1


def test_no_spool_set_and_no_filament_named_asks_the_owner(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch, printer=FakePrinter(files=[], spool=""))
    assert "no filament is set" in text(e.tools["print_from_link"](LINK)).lower()
    assert e.slices == [] and e.fetches == []


def test_go_without_a_confirmed_bed_prepares_but_does_not_start(env):
    summary = text(env.call(LINK, go=True))
    assert "check_bed" in summary and env.printer.started == []


def test_go_with_a_clear_bed_starts_with_the_default_options(env):
    out = text(env.call(LINK, go=True, bed_is_clear=True))
    assert "Started a.gcode.3mf" in out
    assert env.printer.started == ["a.gcode.3mf"]
    opts = env.printer.start_options
    assert opts["bed_leveling"] is True and opts["flow_cali"] is False and opts["timelapse"] is False


def test_the_preview_call_then_the_go_call_slices_only_once(env):
    env.call(LINK)
    env.call(LINK, go=True, bed_is_clear=True)
    assert len(env.slices) == 1 and env.printer.started == ["a.gcode.3mf"]


def test_changing_a_choice_slices_again(env):
    env.call(LINK)
    env.call(LINK, supports="on", go=True, bed_is_clear=True)
    assert len(env.slices) == 2 and env.slices[1]["overrides"]["enable_support"] == "1"


def test_several_plates_asks_which_before_slicing(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch, plates=(1, 2, 3))
    out = text(e.call(LINK))
    assert "3 plates" in out and "plate" in out and e.slices == []
    e.call(LINK, plate=2)
    assert e.slices[0]["plate"] == 2


def test_a_plate_the_file_does_not_have_is_refused(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch, plates=(1, 2))
    assert "no plate 5" in text(e.call(LINK, plate=5)).lower()
    assert e.slices == []


def test_long_large_and_supports_are_flagged(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch, minutes=15 * 60, size=(240, 200, 30), warning="floating regions need support")
    summary = text(e.call(LINK))
    assert "long" in summary.lower() and "large" in summary.lower() and "support" in summary.lower()


def test_several_files_from_one_link_are_not_guessed_at(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch, files=("a.stl", "b.stl"))
    out = text(e.call("https://example.com/pack.zip"))
    assert "2 files" in out and e.slices == []


def test_a_refused_start_reports_the_reason(env):
    env.printer.state["gcode_state"] = "RUNNING"
    out = text(env.call(LINK, go=True, bed_is_clear=True))
    assert "busy" in out.lower() or "not started" in out.lower() or "printing" in out.lower()
    assert env.printer.started == []


def test_a_fetch_failure_comes_back_as_a_sentence(env, monkeypatch):
    def boom(*a, **k):
        raise PrinterError("Not signed in to MakerWorld.")
    monkeypatch.setattr(models, "fetch", boom)
    assert text(env.call(LINK)) == "Failed: Not signed in to MakerWorld."


def test_makerworld_gets_the_signed_in_handler_and_printables_still_works(env, monkeypatch):
    seen = []
    real = models.fetch
    monkeypatch.setattr(models, "fetch", lambda url, folder, client=None, makerworld=None: (seen.append(makerworld), real(url, folder))[1])
    env.call(LINK)
    env.call("https://www.printables.com/model/3161-3d-benchy")
    assert callable(seen[0])


# ---------- review findings ----------

def test_a_go_never_starts_what_the_owner_was_not_shown(env):
    env.call(LINK)                                                  # the owner sees one set of choices
    out = text(env.call(LINK, supports="on", go=True, bed_is_clear=True))   # then they change
    assert "NOT started" in out and env.printer.started == []
    assert "Started" in text(env.call(LINK, supports="on", go=True, bed_is_clear=True))


def test_a_flagged_one_call_just_print_it_is_shown_first(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch, minutes=15 * 60)
    assert "NOT started" in text(e.call(LINK, go=True, bed_is_clear=True))
    assert e.printer.started == []
    assert "Started" in text(e.call(LINK, go=True, bed_is_clear=True))


def test_a_clean_one_call_just_print_it_starts(env):
    assert "Started" in text(env.call(LINK, go=True, bed_is_clear=True))


def test_the_same_name_with_different_content_is_not_the_old_print(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch)
    e.call(LINK)
    (e.work / "models" / "a.3mf").write_bytes(project() + b"x")      # another model under the same name
    monkeypatch.setattr(models, "fetch", lambda *a, **k: ["a.3mf"])
    assert "NOT started" in text(e.call(LINK, go=True, bed_is_clear=True))
    assert len(e.slices) == 2 and e.printer.started == []


def test_a_later_plate_is_started_as_that_plate(tmp_path, monkeypatch):
    seen = {}
    e = Env(tmp_path, monkeypatch, plates=(1, 2))
    import printer_control.preflight as pf
    monkeypatch.setattr(pf, "check", lambda path, state, plate=1, model=None: seen.update(plate=plate) or [])
    e.call(LINK, plate=2)
    e.call(LINK, plate=2, go=True, bed_is_clear=True)
    assert seen["plate"] == 2 and e.printer.start_options["plate"] == 2


def test_the_models_own_gcode_is_flagged(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        put(z, "Metadata/plate_1.json", "{}")
        put(z, "Metadata/custom_gcode_per_layer.xml", '<c><layer type="1" gcode="M600"/><layer gcode="G1 X0 Y0"/></c>')
    monkeypatch.setattr(models, "fetch", lambda *a, **k: ((e.work / "models").mkdir(exist_ok=True),
                                                           (e.work / "models" / "g.3mf").write_bytes(buf.getvalue()), ["g.3mf"])[2])
    out = text(e.call(LINK))
    assert "own G-code" in out and "G1 X0 Y0" in out and "M600" not in out


def test_the_owners_optimisations_reach_the_slicer_and_a_bad_quality_is_refused_with_the_choices(env):
    env.call(LINK, supports="normal", quality="0.28mm Extra Draft", brim="outer", infill_percent=40,
             wall_loops=4, auto_orient=False)
    o = env.slices[0]["overrides"]
    assert o["support_type"] == "normal(auto)" and o["brim_type"] == "outer_only"
    assert o["sparse_infill_density"] == "40%" and o["wall_loops"] == "4"
    out = text(env.call(LINK, quality="0.01mm Ultra"))
    assert out.startswith("Failed") and "0.12mm Fine" in out


def test_out_of_range_choices_are_refused_not_passed_to_the_slicer(env):
    for bad in ({"infill_percent": 500}, {"wall_loops": 40}, {"supports": "lots"}, {"brim": "huge"}):
        assert text(env.call(LINK, **bad)).startswith("Failed")
    assert env.slices == []
