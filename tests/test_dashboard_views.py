"""The dashboard's small pure rules (which camera Now opens with, what a tab tap does), run under node."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = (Path(__file__).resolve().parents[1] / "printer_control" / "dashboard.html").read_text(encoding="utf-8")
BLOCK = HTML.split("// @pure-start", 1)[1].split("// @pure-end", 1)[0]
node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def run(expr: str, tmp_path):
    script = tmp_path / "t.js"
    script.write_text(BLOCK + f"\nconsole.log(JSON.stringify({expr}))", encoding="utf-8")
    out = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


@node
@pytest.mark.parametrize("pref, cams, view, cam", [
    ("webcam", ["printer", "webcam"], "webcam", "webcam"),
    ("printer", ["printer", "webcam"], "printer", "printer"),
    ("toolpath", ["printer", "webcam"], "toolpath", "webcam"),     # the camera still sits beside it on desktop
    ("webcam", ["printer"], "printer", "printer"),                 # no USB camera: fall back to what exists
    ("printer", ["webcam"], "webcam", "webcam"),
    ("toolpath", ["printer"], "toolpath", "printer"),
    ("webcam", [], "printer", "printer"),
])
def test_now_opens_with_the_default_camera(pref, cams, view, cam, tmp_path):
    assert run(f"startView({json.dumps(pref)}, {json.dumps(cams)})", tmp_path) == {"view": view, "cam": cam}


@node
def test_tapping_the_tab_you_are_on_goes_nowhere(tmp_path):
    assert run("tabGoesTo('now', 'now')", tmp_path) is None
    assert run("tabGoesTo('files', 'files')", tmp_path) is None
    assert run("tabGoesTo('now', 'files')", tmp_path) == "#/files"
    assert run("tabGoesTo('details', 'now')", tmp_path) == "#/now"           # from a sub-page the tab is a way back


@node
def test_a_page_opened_again_is_not_redone(tmp_path):
    cur = {"page": "files", "arg": ""}
    # the same route arriving as a hashchange (first tap with no hash yet) renders nothing
    assert run(f"shouldRender({json.dumps(cur)}, {{page:'files',arg:''}}, false)", tmp_path) is False
    assert run(f"shouldRender({json.dumps(cur)}, {{page:'files',arg:''}}, true)", tmp_path) is True      # forced (go() to the same hash)
    assert run(f"shouldRender({json.dumps(cur)}, {{page:'history',arg:''}}, false)", tmp_path) is True
    assert run(f"shouldRender({json.dumps({'page': 'job', 'arg': '1'})}, {{page:'job',arg:'2'}}, false)", tmp_path) is True
    assert run("shouldRender(null, {page:'now',arg:''}, false)", tmp_path) is True                     # first render
