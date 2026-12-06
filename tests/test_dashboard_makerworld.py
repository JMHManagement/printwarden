"""The PIN-protected MakerWorld sign-in box: the password goes in, only a token stays."""
import json

import httpx
import pytest
from starlette.testclient import TestClient

from printer_control import dashboard, makerworld
from printer_control.remote import hash_password
from test_dashboard import FakePrinter, H, PIN, sign_in

TOKEN = "fake.jwt.token"
PASSWORD = "hunter2-not-real"


@pytest.fixture
def box(tmp_path):
    def handler(request):
        body = json.loads(request.content or b"{}")
        if request.url.path.endswith("/sendemail/code"):
            return httpx.Response(200, json={"success": True})
        if request.url.path.endswith("/user/login") and "password" in body:
            return httpx.Response(200, json={"success": False, "loginType": "verifyCode"})
        if request.url.path.endswith("/user/login") and body.get("code") == "123456":
            return httpx.Response(200, json={"accessToken": TOKEN})
        return httpx.Response(400, json={})
    store = makerworld.TokenStore(tmp_path / "mw" / "token.json")
    signin = makerworld.SignIn(store, lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    stored = {"hash": hash_password(PIN)}
    printer = FakePrinter()
    auth = dashboard.Auth(lambda: stored["hash"], lambda h: stored.update(hash=h), b"k" * 32)
    app = dashboard.build_app(printer, {}, auth, dashboard.History(printer), makerworld=signin)
    with TestClient(app) as client:
        yield client, store


def test_every_makerworld_endpoint_needs_the_pin_session(box):
    client, store = box
    assert client.get("/api/makerworld").status_code == 401
    for path, body in (("login", {"email": "a@b.co", "password": PASSWORD}), ("code", {"code": "123456"}), ("signout", {})):
        assert client.post(f"/api/makerworld/{path}", json=body, headers=H).status_code == 401
    assert client.post("/api/makerworld/signout", json={}).status_code == 400      # no CSRF header
    assert store.load() is None


def test_the_full_sign_in_and_sign_out_through_the_dashboard(box):
    client, store = box
    assert sign_in(client).status_code == 200
    assert client.get("/api/makerworld").json() == {"available": True, "signed_in": False}
    r = client.post("/api/makerworld/login", json={"email": "me@example.com", "password": PASSWORD}, headers=H)
    assert r.json()["state"] == "need_code" and PASSWORD not in r.text
    assert client.get("/api/makerworld").json()["waiting_for_code"] == "code"
    r = client.post("/api/makerworld/code", json={"code": "123456"}, headers=H)
    assert r.json()["state"] == "signed_in"
    status = client.get("/api/makerworld")
    assert status.json()["signed_in"] is True and TOKEN not in status.text
    assert store.load() == TOKEN
    client.post("/api/makerworld/signout", json={}, headers=H)
    assert store.load() is None and client.get("/api/makerworld").json()["signed_in"] is False


def test_a_refused_login_is_a_plain_error_that_never_echoes_the_password(box):
    client, store = box
    sign_in(client)
    r = client.post("/api/makerworld/login", json={"email": "me@example.com", "password": PASSWORD}, headers=H)
    assert r.status_code == 200
    r = client.post("/api/makerworld/code", json={"code": "000000"}, headers=H)
    assert r.status_code == 422 and PASSWORD not in r.text and store.load() is None


def test_the_page_has_the_box_and_never_stores_the_password():
    html = (dashboard.Path(dashboard.__file__).parent / "dashboard.html").read_text(encoding="utf-8")
    assert 'id="st-mwpass" type="password"' in html and "/api/makerworld/login" in html
    assert "localStorage.setItem('mw" not in html

