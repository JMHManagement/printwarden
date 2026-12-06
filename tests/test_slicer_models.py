"""Profile flattening, slice results, and the model downloader's fences."""
import io
import json
import zipfile

import httpx
import pytest

from printer_control import models, slicer
from printer_control.bambu import PrinterError
from ziputil import put

PROFILES = {
    ("process", "base"): {"name": "base", "type": "process", "instantiation": "false",
                          "layer_height": "0.2", "wall_loops": "2", "enable_support": "0"},
    ("process", "mid"): {"name": "mid", "inherits": "base", "wall_loops": "3"},
    ("process", "leaf"): {"name": "leaf", "inherits": "mid", "instantiation": "true",
                          "include": ["tpl"], "layer_height": "0.16"},
    ("process", "tpl"): {"name": "tpl", "type": "template", "instantiation": "false",
                         "start_gcode": "G28", "layer_height": "9.9"},
    ("process", "loop_a"): {"name": "loop_a", "inherits": "loop_b"},
    ("process", "loop_b"): {"name": "loop_b", "inherits": "loop_a"},
}


def load(kind, name):
    return dict(PROFILES[(kind, name)])


def test_flatten_layers_parent_then_template_then_own_values():
    flat = slicer.flatten("process", "leaf", load)
    assert flat["wall_loops"] == "3"          # from the middle layer
    assert flat["enable_support"] == "0"      # from the root
    assert flat["start_gcode"] == "G28"       # from the included template
    assert flat["layer_height"] == "0.16"     # the profile's own value beats parent and template
    assert flat["name"] == "leaf" and flat["instantiation"] == "true" and flat["type"] == "process"
    assert "inherits" not in flat and "include" not in flat


def test_flatten_refuses_a_profile_loop():
    with pytest.raises(PrinterError, match="inherits from itself"):
        slicer.flatten("process", "loop_a", load)


def test_overrides_map_to_bambu_settings_and_reject_nonsense():
    o = slicer.process_overrides(supports="on", infill_percent=25, wall_loops=4, brim="outer")
    assert o == {"enable_support": "1", "support_type": "tree(auto)", "sparse_infill_density": "25%",
                 "wall_loops": "4", "brim_type": "outer_only", "curr_bed_type": "Textured PEI Plate"}
    assert slicer.process_overrides() == {"curr_bed_type": "Textured PEI Plate"}  # defaults untouched
    for bad in ({"supports": "maybe"}, {"infill_percent": 300}, {"wall_loops": 99}, {"brim": "huge"},
                {"bed_type": "Glass"}):
        with pytest.raises(PrinterError):
            slicer.process_overrides(**bad)


def test_the_default_plate_is_the_textured_pei_this_a1_has():
    assert slicer.DEFAULT_BED == slicer.BED_TYPES[0] == "Textured PEI Plate"
    assert slicer.process_overrides()["curr_bed_type"] == slicer.DEFAULT_BED


def test_slicing_follows_the_fitted_nozzle_and_refuses_an_unknown_one():
    assert slicer.check_nozzle(None) == 0.4          # the printer couldn't be asked: start_print checks
    assert slicer.check_nozzle(0.6) == 0.6 and slicer.check_nozzle(0.8) == 0.8
    with pytest.raises(PrinterError, match="0.5 mm"):
        slicer.check_nozzle(0.5)


@pytest.mark.parametrize("nozzle,machine,suffix,quality", [
    (0.4, "Bambu Lab A1 0.4 nozzle", " @BBL A1", "0.20mm Standard"),
    (0.6, "Bambu Lab A1 0.6 nozzle", " @BBL A1 0.6 nozzle", "0.30mm Standard"),
    (0.2, "Bambu Lab A1 0.2 nozzle", " @BBL A1 0.2 nozzle", "0.10mm Standard"),
    (0.8, "Bambu Lab A1 0.8 nozzle", " @BBL A1 0.8 nozzle", "0.40mm Standard")])
def test_each_nozzle_has_its_own_machine_and_standard_quality(nozzle, machine, suffix, quality):
    assert (slicer.machine_name(nozzle), slicer.suffix(nozzle), slicer.default_quality(nozzle)) == (machine, suffix, quality)


def make_profiles(root, monkeypatch):
    """A tiny copy of Bambu's A1 layout: the 0.6 machine inherits the 0.4's, which carries the start G-code."""
    files = {
        "machine/Bambu Lab A1 0.4 nozzle": {"name": "Bambu Lab A1 0.4 nozzle", "nozzle_diameter": ["0.4"],
                                            "include": ["tpl start"]},
        "machine/tpl start": {"machine_start_gcode": "M104 S[nozzle_temperature_initial_layer] ; A1 start"},
        "machine/Bambu Lab A1 0.6 nozzle": {"name": "Bambu Lab A1 0.6 nozzle", "inherits": "Bambu Lab A1 0.4 nozzle",
                                            "nozzle_diameter": ["0.6"]},
        "process/0.20mm Standard @BBL A1": {"name": "x"},
        "process/0.30mm Standard @BBL A1 0.6 nozzle": {"name": "y", "layer_height": "0.3"},
        "filament/Generic PETG @BBL A1": {"name": "f", "compatible_printers": ["Bambu Lab A1 0.4 nozzle",
                                                                            "Bambu Lab A1 0.6 nozzle"]},
        "filament/Generic PETG @BBL A1 0.2 nozzle": {"name": "f2"},
        "filament/Generic PLA-CF @BBL A1": {"name": "g", "compatible_printers": ["Bambu Lab A1 0.4 nozzle"]}}
    for key, data in files.items():
        path = root / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
    monkeypatch.setattr(slicer, "PROFILES", root)


def test_profiles_are_chosen_for_the_nozzle(tmp_path, monkeypatch):
    make_profiles(tmp_path, monkeypatch)
    assert slicer.available("process", 0.6) == ["0.30mm Standard"]
    assert slicer.available("process") == ["0.20mm Standard"]
    assert slicer.available("filament", 0.6) == ["Generic PETG"]        # PLA-CF isn't listed for 0.6
    assert slicer.filament_profile("Generic PETG", 0.6) == "Generic PETG @BBL A1"
    assert slicer.filament_profile("Generic PETG", 0.2) == "Generic PETG @BBL A1 0.2 nozzle"
    with pytest.raises(PrinterError, match="0.6 mm nozzle"):
        slicer.check_quality("0.20mm Standard", 0.6)
    with pytest.raises(PrinterError, match="Generic PLA-CF"):
        slicer.filament_profile("Generic PLA-CF", 0.6)
    flat = slicer.flatten("machine", slicer.machine_name(0.6), slicer.load_profile)
    assert flat["nozzle_diameter"] == ["0.6"] and "A1 start" in flat["machine_start_gcode"]


def test_slice_writes_the_fitted_nozzles_settings_and_command(tmp_path, monkeypatch):
    make_profiles(tmp_path / "prof", monkeypatch)
    model = tmp_path / "part.stl"
    model.write_text("solid")
    out = tmp_path / "out"
    seen = []
    with pytest.raises(PrinterError, match="no result"):
        slicer.slice_model(model, out, "0.30mm Standard", "Generic PETG", {}, nozzle=0.6,
                           run=lambda *a, **k: seen.append(a[0]))
    assert json.loads((out / "machine.json").read_text())["nozzle_diameter"] == ["0.6"]
    assert json.loads((out / "process.json").read_text())["layer_height"] == "0.3"
    assert "A1 start" in json.loads((out / "machine.json").read_text())["machine_start_gcode"]


@pytest.mark.parametrize("raw,clean", [("../../etc/passwd", "passwd"), ("my part (v2).stl", "my_part_v2_.stl"),
                                       ("C:\\Users\\x\\benchy.3mf", "benchy.3mf"), ("a;rm -rf.stl", "a_rm_-rf.stl")])
def test_file_names_cannot_escape_or_inject(raw, clean):
    assert slicer.safe_name(raw) == clean


def test_empty_file_name_is_refused():
    with pytest.raises(PrinterError):
        slicer.safe_name("../..")


RESULT = {"return_code": 0, "error_string": "Success.", "layer_height": 0.2000000029,
          "sliced_plates": [{"total_predication": 1182.3, "warning_message": "",
                             "filaments": [{"total_used_g": 3.6927}],
                             "objects": [{"bbox": {"width": 19.99999, "depth": 20.0, "height": 20.0}}]}]}


def test_slice_result_is_read_from_result_json(tmp_path):
    (tmp_path / "result.json").write_text(json.dumps(RESULT))
    (tmp_path / "cube.gcode.3mf").write_bytes(b"x")
    s = slicer.read_result(tmp_path, "cube.gcode.3mf", supports_on=False)
    assert s.describe() == {"file": "cube.gcode.3mf", "print_time_minutes": 20, "filament_grams": 3.7,
                            "layer_height_mm": 0.2, "size_mm": [20.0, 20.0, 20.0], "supports": False,
                            "warning": None}


def test_failed_or_missing_slice_is_an_error(tmp_path):
    with pytest.raises(PrinterError, match="no result"):
        slicer.read_result(tmp_path, "cube.gcode.3mf", False)
    (tmp_path / "result.json").write_text(json.dumps({"return_code": -50, "error_string": "Object is outside the plate."}))
    with pytest.raises(PrinterError, match="outside the plate"):
        slicer.read_result(tmp_path, "cube.gcode.3mf", False)
    (tmp_path / "result.json").write_text(json.dumps(RESULT))  # says success, but no file was written
    with pytest.raises(PrinterError, match="no printable file"):
        slicer.read_result(tmp_path, "cube.gcode.3mf", False)


def test_slice_never_reads_a_previous_runs_result(tmp_path, monkeypatch):
    model = tmp_path / "part.stl"
    model.write_text("solid")
    out = tmp_path / "out"
    out.mkdir()
    (out / "result.json").write_text(json.dumps(RESULT))   # stale success from an earlier slice
    (out / "part.gcode.3mf").write_bytes(b"old")
    monkeypatch.setattr(slicer, "load_profile", lambda kind, name: {"name": name, "type": kind})
    monkeypatch.setattr(slicer, "PROFILES", tmp_path)                    # as if Bambu Studio were installed
    crashed = lambda *a, **k: None                           # Bambu Studio "ran" but wrote nothing
    with pytest.raises(PrinterError, match="no result"):
        slicer.slice_model(model, out, "0.20mm Standard", "Bambu PLA Basic", {}, run=crashed)


def test_unsliceable_file_type_is_refused(tmp_path):
    with pytest.raises(PrinterError, match="Can't slice"):
        slicer.slice_model(tmp_path / "notes.txt", tmp_path, "q", "f", {})


# ---------- downloader ----------

def resolver(ip):
    return lambda host, port: [(None, None, None, None, (ip, port))]


@pytest.mark.parametrize("url,ip", [("http://example.com/a.stl", "93.184.216.34"),
                                    ("https://printer.local/a.stl", "10.0.0.79"),
                                    ("https://evil.example/a.stl", "127.0.0.1"),
                                    ("https://evil.example/a.stl", "10.0.0.5"),
                                    ("https://evil.example/a.stl", "169.254.169.254"),
                                    ("ftp://example.com/a.stl", "93.184.216.34")])
def test_only_public_https_links_are_fetched(url, ip):
    with pytest.raises(PrinterError):
        models.check_public(url, resolver(ip))


def test_public_https_link_passes():
    models.check_public("https://files.example.com/a.stl", resolver("93.184.216.34"))


def client_for(handler):
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    real = models.check_public
    monkeypatch.setattr(models, "check_public",
                        lambda url, resolve=None: real(url, resolve or resolver(
                            "10.0.0.6" if "internal" in url else "93.184.216.34")))


def test_download_saves_a_model_under_a_safe_name(tmp_path):
    c = client_for(lambda r: httpx.Response(200, content=b"solid x", headers={
        "content-disposition": 'attachment; filename="../My Part.stl"'}))
    assert models.fetch("https://files.example.com/dl?id=5", tmp_path, c) == ["My_Part.stl"]
    assert (tmp_path / "My_Part.stl").read_bytes() == b"solid x"


def test_web_page_link_is_refused_with_a_useful_message(tmp_path):
    c = client_for(lambda r: httpx.Response(200, content=b"<html>", headers={"content-type": "text/html"}))
    with pytest.raises(PrinterError, match="direct download link"):
        models.fetch("https://www.example.com/models/123-thing", tmp_path, c)
    assert list(tmp_path.iterdir()) == []


def test_redirect_into_the_home_network_is_refused(tmp_path):
    c = client_for(lambda r: httpx.Response(302, headers={"location": "https://internal.example/a.stl"}))
    with pytest.raises(PrinterError, match="private network"):
        models.fetch("https://files.example.com/a.stl", tmp_path, c)


def test_oversized_download_is_stopped_and_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(models, "MAX_BYTES", 10)
    c = client_for(lambda r: httpx.Response(200, content=b"x" * 50))
    with pytest.raises(PrinterError, match="over 200 MB"):
        models.fetch("https://files.example.com/big.stl", tmp_path, c)
    assert list(tmp_path.iterdir()) == []


def test_zip_yields_only_its_model_files(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        put(z, "files/part a.stl", "solid a")
        put(z, "../../escape.stl", "solid e")
        put(z, "README.txt", "hi")
        put(z, "run.sh", "rm -rf /")
    c = client_for(lambda r: httpx.Response(200, content=buf.getvalue()))
    assert sorted(models.fetch("https://files.example.com/pack.zip", tmp_path, c)) == ["escape.stl", "part_a.stl"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["escape.stl", "part_a.stl"]  # zip removed, nothing escaped



# ---------- model page links: Printables resolves to its files, MakerWorld is explained ----------

def printables(stls=None, link="https://files.printables.com/media/prints/3161/stls/abc/3dbenchy.stl", ok=True,
               model="3D BENCHY", calls=None, files=None):
    """A fake Printables: the GraphQL API at api.printables.com and the file host."""
    import json as _json
    stls = [{"id": "49068", "name": "3dbenchy.stl", "fileSize": 100}] if stls is None else stls

    def handler(request):
        if request.url.host == "api.printables.com":
            body = _json.loads(request.content)
            if calls is not None:
                calls.append(body)
            if body["operationName"] == "PrintProfile":
                data = {"print": None if model is None else {"id": body["variables"]["id"], "name": model, "stls": stls,
                                                              "gcodes": [{"id": "9", "name": "x.bgcode", "fileSize": 5}]}}
                return httpx.Response(200, json={"data": data})
            return httpx.Response(200, json={"data": {"getDownloadLink": {
                "ok": ok, "errors": None if ok else [{"field": "id", "messages": ["Not available"]}],
                "output": {"link": link, "ttl": 86400} if ok else None}}})
        return httpx.Response(200, content=(files or {}).get(request.url.path, b"solid benchy"))
    return client_for(handler)


@pytest.mark.parametrize("url", ["https://www.printables.com/model/3161-3d-benchy",
                                 "https://printables.com/it/model/3161",
                                 "https://www.printables.com/en/model/3161-3d-benchy/?lang=en#files",
                                 "https://www.printables.com/model/3161"])
def test_a_printables_page_link_is_resolved_to_its_model_file(url, tmp_path):
    calls = []
    assert models.fetch(url, tmp_path, printables(calls=calls)) == ["3dbenchy.stl"]
    assert (tmp_path / "3dbenchy.stl").read_bytes() == b"solid benchy"
    assert calls[0]["variables"]["id"] == "3161" and calls[1]["variables"] == {
        "id": "49068", "modelId": "3161", "fileType": "stl", "source": "model_detail"}


def test_only_model_files_are_taken_not_gcode(tmp_path):
    stls = [{"id": "1", "name": "a.stl", "fileSize": 10}, {"id": "2", "name": "b.3mf", "fileSize": 10},
            {"id": "3", "name": "notes.txt", "fileSize": 10}, {"id": "4", "name": "c.gcode", "fileSize": 10}]
    got = models.fetch("https://www.printables.com/model/7", tmp_path,
                       printables(stls=stls, link="https://files.printables.com/m/f.stl"))
    assert len(got) == 1                                     # both model files saved under the link's name
    asked = []
    models.fetch("https://www.printables.com/model/7", tmp_path, printables(stls=stls, calls=asked))
    assert [c["variables"]["id"] for c in asked if c["operationName"] == "GetDownloadLink"] == ["1", "2"]


def test_a_model_with_no_model_files_or_that_is_missing_says_so(tmp_path):
    with pytest.raises(PrinterError, match="no model files"):
        models.fetch("https://www.printables.com/model/7", tmp_path, printables(stls=[]))
    with pytest.raises(PrinterError, match="no model 7"):
        models.fetch("https://www.printables.com/model/7", tmp_path, printables(model=None))


def test_a_download_the_site_will_not_give_is_reported_with_its_reason(tmp_path):
    with pytest.raises(PrinterError, match="Not available"):
        models.fetch("https://www.printables.com/model/7", tmp_path, printables(ok=False))


def test_too_many_or_too_large_models_are_refused_before_downloading(tmp_path, monkeypatch):
    many = [{"id": str(i), "name": f"p{i}.stl", "fileSize": 1} for i in range(models.MAX_MODEL_FILES + 1)]
    with pytest.raises(PrinterError, match="model files"):
        models.fetch("https://www.printables.com/model/7", tmp_path, printables(stls=many))
    monkeypatch.setattr(models, "MAX_BYTES", 50)
    big = [{"id": "1", "name": "a.stl", "fileSize": 60}]
    with pytest.raises(PrinterError, match="over 200 MB"):
        models.fetch("https://www.printables.com/model/7", tmp_path, printables(stls=big))
    assert list(tmp_path.iterdir()) == []


def test_a_resolved_link_that_points_inside_the_home_network_is_still_refused(tmp_path):
    with pytest.raises(PrinterError, match="private network"):
        models.fetch("https://www.printables.com/model/7", tmp_path, printables(link="https://internal.example/a.stl"))


def test_makerworld_is_explained_not_attempted(tmp_path):
    seen = []
    c = client_for(lambda r: seen.append(r.url) or httpx.Response(200, content=b"<html>"))
    for url in ("https://makerworld.com/en/models/123456-benchy", "https://makerworld.com/models/9"):
        with pytest.raises(PrinterError, match="MakerWorld.*signed-in.*New job"):
            models.fetch(url, tmp_path, c)
    assert seen == []                                        # nothing is requested from MakerWorld


def test_a_page_link_on_another_site_gets_the_old_direct_link_message(tmp_path):
    c = client_for(lambda r: httpx.Response(200, content=b"<html>", headers={"content-type": "text/html"}))
    with pytest.raises(PrinterError, match="direct download link"):
        models.fetch("https://www.thingiverse.com/thing:763622", tmp_path, c)



# ---------- review fixes: one budget for a whole model page, bad API data, no recursion ----------

def test_the_size_cap_is_for_the_whole_model_page_not_for_each_file(tmp_path, monkeypatch):
    monkeypatch.setattr(models, "MAX_BYTES", 100)
    stls = [{"id": "1", "name": "a.stl", "fileSize": 1}, {"id": "2", "name": "b.stl", "fileSize": 1}]
    big = {"/media/prints/3161/stls/abc/3dbenchy.stl": b"x" * 70}
    seen = []
    c = printables(stls=stls, files=big, calls=seen)
    links = iter(["https://files.printables.com/media/prints/3161/stls/abc/3dbenchy.stl",
                  "https://files.printables.com/media/prints/3161/stls/abc/b.stl"])

    def handler(request):
        if request.url.host == "api.printables.com":
            import json as _json
            body = _json.loads(request.content)
            if body["operationName"] == "PrintProfile":
                return httpx.Response(200, json={"data": {"print": {"id": "7", "name": "M", "stls": stls}}})
            return httpx.Response(200, json={"data": {"getDownloadLink": {"ok": True, "errors": None,
                                                                            "output": {"link": next(links), "ttl": 1}}}})
        return httpx.Response(200, content=b"x" * 70)
    with pytest.raises(PrinterError, match="over 200 MB"):
        models.fetch("https://www.printables.com/model/7", tmp_path, client_for(handler))
    assert list(tmp_path.iterdir()) == []                      # all or nothing: the first file is taken back too


@pytest.mark.parametrize("stls", [[{"id": "1", "name": "a.stl", "fileSize": "big"}],
                                  [{"name": "a.stl", "fileSize": 1}],
                                  ["not a dict"],
                                  [{"id": "1", "name": "a.stl", "fileSize": -50}],
                                  [{"id": "1", "name": 7, "fileSize": 1}]])
def test_odd_data_from_the_printables_api_is_a_refusal_never_a_crash(stls, tmp_path):
    with pytest.raises(PrinterError):
        models.fetch("https://www.printables.com/model/7", tmp_path, printables(stls=stls))


def test_a_download_link_that_is_itself_a_model_page_is_not_followed_again(tmp_path):
    calls = []
    c = printables(link="https://www.printables.com/model/99-other", calls=calls,
                   files={"/model/99-other": b"<html>"})
    with pytest.raises(PrinterError):
        models.fetch("https://www.printables.com/model/7", tmp_path, c)
    assert sum(1 for x in calls if x["operationName"] == "PrintProfile") == 1          # no second look-up


def test_first_layer_reads_width_depth_and_rough_contact_area(tmp_path):
    import io, zipfile
    gcode = "\n".join([";LAYER_CHANGE", "G1 X10 Y10 F3000", "G1 X30 Y10 E1", "G1 X30 Y20 E1",
                        ";LAYER_CHANGE", "G1 X100 Y100 E1", "G1 X200 Y200 E1", ""])
    path = tmp_path / "x.gcode.3mf"
    with zipfile.ZipFile(path, "w") as z:
        put(z, "Metadata/plate_1.gcode", gcode)
    f = slicer.first_layer(path)
    assert f == {"width_mm": 20.0, "depth_mm": 10.0, "contact_area_mm2": round(30 * slicer.FIRST_LAYER_LINE_MM)}
    assert slicer.first_layer(tmp_path / "missing.3mf") is None


def test_support_types_include_normal_and_stay_whitelisted():
    o = slicer.process_overrides(supports="normal_buildplate_only")
    assert o["support_type"] == "normal(auto)" and o["support_on_build_plate_only"] == "1"
    with pytest.raises(PrinterError):
        slicer.process_overrides(supports="tree(manual)")


def test_temperature_overrides_cover_the_nozzle_and_the_selected_plate_only():
    profile = {"nozzle_temperature": ["220"], "nozzle_temperature_initial_layer": ["220"],
               "textured_plate_temp": ["60"], "cool_plate_temp": "35"}
    assert slicer.temperature_overrides(profile) == {}
    assert slicer.temperature_overrides(profile, 210) == {"nozzle_temperature": ["210"],
                                                          "nozzle_temperature_initial_layer": ["210"]}
    assert slicer.temperature_overrides(profile, 0, 55, "Cool Plate") == {          # a scalar stays a scalar;
        "cool_plate_temp": "55", "cool_plate_temp_initial_layer": ["55"]}           # a missing key gets Bambu's list
    with pytest.raises(PrinterError):
        slicer.temperature_overrides(profile, 210.5)
    with pytest.raises(PrinterError):
        slicer.temperature_overrides(profile, 0, 0, "Glass")


def test_filament_overrides_are_written_over_the_flattened_filament(tmp_path, monkeypatch):
    make_profiles(tmp_path / "prof", monkeypatch)
    model = tmp_path / "part.stl"
    model.write_text("solid")
    for out_name, extra in (("plain", None), ("fitted", {"nozzle_temperature": ["215"], "name": "kept?"})):
        out = tmp_path / out_name
        with pytest.raises(PrinterError, match="no result"):
            slicer.slice_model(model, out, "0.30mm Standard", "Generic PETG", {}, nozzle=0.6,
                               run=lambda *a, **k: None, **({"filament_overrides": extra} if extra else {}))
    plain = json.loads((tmp_path / "plain" / "filament.json").read_text())
    fitted = json.loads((tmp_path / "fitted" / "filament.json").read_text())
    assert "nozzle_temperature" not in plain                         # no overrides: the profile as it was
    assert fitted["nozzle_temperature"] == ["215"] and fitted["name"] == "kept?"
    assert {k: v for k, v in fitted.items() if k not in ("nozzle_temperature", "name")} == \
        {k: v for k, v in plain.items() if k != "name"}
