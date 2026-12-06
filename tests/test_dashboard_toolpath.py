"""The toolpath routes and static files of the dashboard."""
import pytest
from starlette.testclient import TestClient

from printer_control import dashboard, toolpath
from test_dashboard import FakeFeed, FakePrinter
from test_toolpath import SQUARE, gcode
from test_job import threemf


def make_client(toolpaths):
    printer = FakePrinter()
    auth = dashboard.Auth(lambda: "", lambda h: None, b"k" * 32)
    app = dashboard.build_app(printer, {"printer": FakeFeed()}, auth, dashboard.History(printer),
                              toolpaths=toolpaths)
    return TestClient(app)


@pytest.fixture
def client(tmp_path):
    path = tmp_path / "current.3mf"
    path.write_bytes(threemf(**{"Metadata/plate_1.gcode": "\n".join(gcode(SQUARE, SQUARE))}))
    with make_client(toolpath.Toolpaths(path)) as c:
        yield c


def test_shell_and_layer_need_no_sign_in(client):
    shell = client.get("/api/toolpath")
    assert shell.status_code == 200 and shell.json()["total_layers"] == 2
    assert shell.headers["cache-control"] == "no-cache"
    layer = client.get("/api/toolpath/2").json()
    assert layer["layer"] == 2 and layer["paths"][0][0] == 0


def test_nothing_to_serve_is_a_404(tmp_path):
    for tp in (None, toolpath.Toolpaths(tmp_path / "missing.3mf")):
        with make_client(tp) as c:
            for url in ("/api/toolpath", "/api/toolpath/1"):
                r = c.get(url)
                assert r.status_code == 404 and r.json() == {"error": "No sliced file for this job yet."}


def test_a_layer_out_of_range_is_a_404(client):
    for n in (0, 3):
        r = client.get(f"/api/toolpath/{n}")
        assert r.status_code == 404 and "layer" in r.json()["error"]


def test_gzip_only_when_asked_and_decodes_to_the_same_body(client):
    for url in ("/api/toolpath", "/api/toolpath/1"):
        plain = client.get(url, headers={"Accept-Encoding": "identity"})
        zipped = client.get(url, headers={"Accept-Encoding": "gzip"})
        assert "content-encoding" not in plain.headers
        assert zipped.headers["content-encoding"] == "gzip" and "Accept-Encoding" in zipped.headers["vary"]
        assert zipped.content == plain.content          # httpx decoded the gzip


def test_etag_gives_304_when_it_matches(client):
    for url in ("/api/toolpath", "/api/toolpath/1"):
        tag = client.get(url).headers["etag"]
        assert tag.startswith('"')
        same = client.get(url, headers={"If-None-Match": tag})
        assert same.status_code == 304 and same.content == b"" and same.headers["etag"] == tag
        assert client.get(url, headers={"If-None-Match": '"other"'}).status_code == 200


def test_fonts_are_served_as_fonts_whatever_the_host_knows(client):
    """The page's self-hosted fonts; without a mapping some systems would say octet-stream."""
    r = client.get("/static/ibm-plex-mono-latin-400-normal.woff2")
    assert r.status_code == 200 and r.headers["content-type"] == "font/woff2"
    assert r.content.startswith(b"wOF2")


def test_static_serves_a_plain_file_name_only(client):
    ok = client.get("/static/manifest.webmanifest")
    assert ok.status_code == 200 and ok.headers["cache-control"] == "public, max-age=604800"
    assert client.get("/static/nope.woff2").status_code == 404
    assert client.get("/static/..%2Fdashboard.py").status_code == 404
    assert client.get("/static/../dashboard.py").status_code == 404
    assert client.get("/static/..%5Cdashboard.py").status_code == 404
    assert client.get("/static/%2E%2E").status_code == 404
