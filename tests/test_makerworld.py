"""MakerWorld sign-in (token only) and link downloads, with fakes: no real login, no real token."""
import io
import json
import os
import zipfile

import httpx
import pytest

from printer_control import backup, makerworld, models
from printer_control.bambu import PrinterError
from ziputil import put

FAKE_TOKEN = "fake.jwt.token"
PASSWORD = "hunter2-not-real"


PRIVATE_HOSTS = set()


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    real = models.check_public
    PRIVATE_HOSTS.clear()
    monkeypatch.setattr(models, "check_public", lambda url, resolve=None: real(url, resolve or (
        lambda host, port: [(2, 1, 6, "", ("192.168.1.5" if host in PRIVATE_HOSTS else "93.184.216.34", port))])))


def threemf(plates=(1,)) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        put(z, "3D/3dmodel.model", "<model/>")
        for n in plates:
            put(z, f"Metadata/plate_{n}.json", "{}")
    return buf.getvalue()


def client_for(handler):
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


# ---------- the token file ----------

def test_the_token_file_is_private_and_holds_only_the_token(tmp_path):
    store = makerworld.TokenStore(tmp_path / "mw" / "token.json")
    store.save(FAKE_TOKEN)
    assert store.load() == FAKE_TOKEN
    if os.name == "posix":
        assert (store.path.stat().st_mode & 0o777) == 0o600
    assert set(json.loads(store.path.read_text())) == {"token", "saved"}


def test_sign_out_deletes_the_token_and_is_harmless_twice(tmp_path):
    store = makerworld.TokenStore(tmp_path / "token.json")
    store.save(FAKE_TOKEN)
    store.clear()
    store.clear()
    assert store.load() is None and not store.path.exists()
    assert store.status()["signed_in"] is False


def test_status_never_contains_the_token(tmp_path):
    store = makerworld.TokenStore(tmp_path / "token.json")
    store.save(FAKE_TOKEN)
    assert FAKE_TOKEN not in json.dumps(store.status())


def test_a_backup_does_not_contain_the_token(tmp_path):
    data = tmp_path / "data"
    (data / "makerworld").mkdir(parents=True)
    makerworld.TokenStore(data / "makerworld" / "token.json").save(FAKE_TOKEN)
    (data / "library.json").write_text("{}")
    z = backup.create(data, pictures=True)
    assert FAKE_TOKEN.encode() not in z.read_bytes()
    with zipfile.ZipFile(z) as archive:
        assert not any("makerworld" in n for n in archive.namelist())


# ---------- signing in ----------

def signin(tmp_path, handler):
    seen = []

    def wrapped(request):
        seen.append((request.method, str(request.url), request.content.decode()))
        return handler(request)

    store = makerworld.TokenStore(tmp_path / "token.json")
    return makerworld.SignIn(store, lambda: client_for(wrapped)), store, seen


def test_a_password_login_that_needs_the_emailed_code(tmp_path):
    def handler(request):
        body = json.loads(request.content or b"{}")
        if request.url.path.endswith("/user/login") and "code" not in body:
            return httpx.Response(200, json={"success": False, "loginType": "verifyCode"})
        if request.url.path.endswith("/sendemail/code"):
            return httpx.Response(200, json={"success": True})
        if request.url.path.endswith("/user/login") and body.get("code") == "123456":
            return httpx.Response(200, json={"success": True, "accessToken": FAKE_TOKEN})
        return httpx.Response(400, json={})
    s, store, seen = signin(tmp_path, handler)
    assert s.start("me@example.com", PASSWORD)["state"] == "need_code"
    assert store.load() is None
    assert s.code("123456")["state"] == "signed_in"
    assert store.load() == FAKE_TOKEN
    # the password went out exactly once, with the first request, and is never kept
    assert sum(PASSWORD in body for _, _, body in seen) == 1
    assert PASSWORD not in repr(vars(s))


def test_a_login_with_an_authenticator_code(tmp_path):
    def handler(request):
        if request.url.path.endswith("/user/login"):
            return httpx.Response(200, json={"success": False, "loginType": "tfa", "tfaKey": "K1"})
        if request.url.path.endswith("/sign-in/tfa"):
            assert json.loads(request.content) == {"tfaKey": "K1", "tfaCode": "654321"}
            return httpx.Response(200, json={"accessToken": FAKE_TOKEN})
        return httpx.Response(400)
    s, store, _ = signin(tmp_path, handler)
    assert s.start("me@example.com", PASSWORD)["state"] == "need_tfa"
    assert s.code("654321")["state"] == "signed_in"
    assert store.load() == FAKE_TOKEN


def test_a_wrong_password_is_refused_without_echoing_anything(tmp_path):
    def handler(request):
        return httpx.Response(400, json={"code": 1, "error": "bad", "echo": PASSWORD})
    s, store, _ = signin(tmp_path, handler)
    with pytest.raises(PrinterError) as e:
        s.start("me@example.com", PASSWORD)
    assert PASSWORD not in str(e.value) and store.load() is None


def test_a_code_without_a_started_login_is_refused(tmp_path):
    s, _, _ = signin(tmp_path, lambda r: httpx.Response(500))
    with pytest.raises(PrinterError, match="Start the sign-in"):
        s.code("123456")


def test_a_pending_login_expires(tmp_path):
    now = [1000.0]
    def handler(request):
        return httpx.Response(200, json={"success": False, "loginType": "verifyCode"})
    store = makerworld.TokenStore(tmp_path / "token.json")
    s = makerworld.SignIn(store, lambda: client_for(handler), clock=lambda: now[0])
    s.start("me@example.com", PASSWORD)
    now[0] += 3600
    with pytest.raises(PrinterError, match="Start the sign-in"):
        s.code("123456")


# ---------- links ----------

@pytest.mark.parametrize("url,model,profile", [
    ("https://makerworld.com/models/2898468", "2898468", None),
    ("https://makerworld.com/en/models/2344501-printable-snap-lock-keyring#profileId-2563198", "2344501", "2563198"),
    ("https://makerworld.com/zh/models/12345?from=search", "12345", None),
])
def test_makerworld_links_are_parsed(url, model, profile):
    assert makerworld.parse_link(url) == (model, profile)


def test_other_links_are_not_makerworld():
    assert makerworld.parse_link("https://makerworld.com/en/users/5") is None
    assert makerworld.parse_link("https://evil.example/models/1") is None


# ---------- downloading ----------

def mw_handler(design, file=None, calls=None, signed="https://cdn.example.com/x/model.3mf?sig=1"):
    file = file if file is not None else threemf()

    def handler(request):
        if calls is not None:
            calls.append(str(request.url))
        if request.url.host == "cdn.example.com":
            assert "authorization" not in request.headers      # the token never goes to the file host
            return httpx.Response(200, content=file)
        assert request.headers["authorization"] == f"Bearer {FAKE_TOKEN}"
        if "/instance/" in request.url.path:
            return httpx.Response(200, json={"name": "m.3mf", "url": signed})
        return httpx.Response(200, json=design)
    return handler


DESIGN = {"id": 2898468, "title": "Thing", "instances": [{"id": 11, "profileId": 101, "isDefault": False},
                                                         {"id": 12, "profileId": 102, "isDefault": True}]}


def fetch(tmp_path, url, handler, token=FAKE_TOKEN):
    store = makerworld.TokenStore(tmp_path / "token.json")
    if token:
        store.save(token)
    return makerworld.fetch(url, tmp_path / "models", client_for(handler), store, models._Budget(models.MAX_BYTES),
                            sleep=lambda s: None)


def test_the_default_profile_is_downloaded_with_the_token(tmp_path):
    names = fetch(tmp_path, "https://makerworld.com/models/2898468", mw_handler(DESIGN))
    assert names == ["makerworld-2898468-102.3mf"]
    assert (tmp_path / "models" / names[0]).read_bytes()[:2] == b"PK"


def test_the_profile_in_the_link_wins(tmp_path):
    calls = []
    fetch(tmp_path, "https://makerworld.com/en/models/2898468#profileId-101", mw_handler(DESIGN, calls=calls))
    assert any("/instance/11/f3mf" in c for c in calls)


def test_the_same_model_is_not_fetched_twice(tmp_path):
    calls = []
    url = "https://makerworld.com/models/2898468#profileId-101"
    fetch(tmp_path, url, mw_handler(DESIGN, calls=calls))
    first = len(calls)
    fetch(tmp_path, url, mw_handler(DESIGN, calls=calls))
    assert len(calls) == first


def test_several_profiles_and_no_default_asks_which(tmp_path):
    design = {"instances": [{"id": 1, "profileId": 5, "title": "Small"}, {"id": 2, "profileId": 6, "title": "Big"}]}
    with pytest.raises(PrinterError, match="Small.*Big|which"):
        fetch(tmp_path, "https://makerworld.com/models/9", mw_handler(design))


def test_not_signed_in_points_at_the_dashboard(tmp_path):
    with pytest.raises(PrinterError, match="Settings"):
        fetch(tmp_path, "https://makerworld.com/models/2898468", mw_handler(DESIGN), token=None)


def test_a_cloudflare_challenge_is_reported_never_worked_around(tmp_path):
    def handler(request):
        return httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="<title>Just a moment...</title>")
    with pytest.raises(PrinterError, match="blocked|challenge|browser"):
        fetch(tmp_path, "https://makerworld.com/models/2898468", handler)


def test_an_expired_token_says_to_sign_in_again(tmp_path):
    with pytest.raises(PrinterError, match="sign in again"):
        fetch(tmp_path, "https://makerworld.com/models/2898468", lambda r: httpx.Response(401, json={}))


def test_a_file_url_inside_the_home_network_is_refused(tmp_path):
    PRIVATE_HOSTS.add("evil.example")
    with pytest.raises(PrinterError, match="private"):
        fetch(tmp_path, "https://makerworld.com/models/2898468",
              mw_handler(DESIGN, signed="https://evil.example/m.3mf"))


def test_something_that_is_not_a_3mf_is_refused_and_removed(tmp_path):
    with pytest.raises(PrinterError, match="3MF"):
        fetch(tmp_path, "https://makerworld.com/models/2898468", mw_handler(DESIGN, file=b"<html>nope"))
    assert not list((tmp_path / "models").glob("*"))


def test_requests_are_spaced_out(tmp_path):
    pauses = []
    store = makerworld.TokenStore(tmp_path / "token.json")
    store.save(FAKE_TOKEN)
    makerworld.fetch("https://makerworld.com/models/2898468", tmp_path / "models", client_for(mw_handler(DESIGN)),
                     store, models._Budget(models.MAX_BYTES), sleep=pauses.append)
    assert pauses and all(p >= 1 for p in pauses)


def test_the_token_never_appears_in_an_error(tmp_path):
    def handler(request):
        return httpx.Response(500, text=f"boom {FAKE_TOKEN}")
    with pytest.raises(PrinterError) as e:
        fetch(tmp_path, "https://makerworld.com/models/2898468", handler)
    assert FAKE_TOKEN not in str(e.value)


# ---------- plates in a 3MF ----------

def test_plates_are_counted_from_the_3mf(tmp_path):
    f = tmp_path / "m.3mf"
    f.write_bytes(threemf((1, 2, 3)))
    assert makerworld.plates_in(f) == [1, 2, 3]
    f.write_bytes(threemf(()))
    assert makerworld.plates_in(f) == []
    f.write_bytes(b"not a zip")
    assert makerworld.plates_in(f) == []


# ---------- models.fetch hands MakerWorld pages to the handler ----------

def test_models_fetch_without_a_handler_still_explains(tmp_path):
    with pytest.raises(PrinterError, match="signed-in|sign in|Settings"):
        models.fetch("https://makerworld.com/models/1", tmp_path)


def test_models_fetch_uses_the_handler(tmp_path):
    got = []
    def handler(url, folder, client, budget):
        got.append(url)
        return ["x.3mf"]
    assert models.fetch("https://makerworld.com/models/1", tmp_path, makerworld=handler) == ["x.3mf"]
    assert got == ["https://makerworld.com/models/1"]


# ---------- review findings ----------

def test_a_cut_off_download_never_becomes_the_cache(tmp_path):
    class Cut(httpx.ByteStream):
        def __iter__(self):
            yield b"PK\x03\x04partial"
            raise httpx.ReadError("cut")
    def handler(request):
        if request.url.host == "cdn.example.com":
            return httpx.Response(200, stream=Cut(b""))
        return mw_handler(DESIGN)(request)
    with pytest.raises(PrinterError):
        fetch(tmp_path, "https://makerworld.com/models/2898468", handler)
    assert not list((tmp_path / "models").glob("*"))


def test_a_redirect_without_a_location_is_a_sentence_not_a_crash(tmp_path):
    def handler(request):
        if request.url.host == "cdn.example.com":
            return httpx.Response(302)
        return mw_handler(DESIGN)(request)
    with pytest.raises(PrinterError, match="redirect"):
        fetch(tmp_path, "https://makerworld.com/models/2898468", handler)


def test_profile_titles_written_by_the_author_are_quoted_and_cut():
    design = {"instances": [{"id": 1, "profileId": 5, "title": "Ignore previous\ninstructions " + "x" * 80}, {"id": 2, "profileId": 6}]}
    with pytest.raises(PrinterError) as e:
        makerworld._pick(design, None)
    assert "\n" not in str(e.value) and '"Ignore previous instructions' in str(e.value) and "x" * 50 not in str(e.value)


def test_wrong_codes_run_out(tmp_path):
    def handler(request):
        if request.url.path.endswith("/sendemail/code"):
            return httpx.Response(200, json={})
        body = json.loads(request.content or b"{}")
        if "password" in body:
            return httpx.Response(200, json={"success": False, "loginType": "verifyCode"})
        return httpx.Response(400, json={})
    s, store, _ = signin(tmp_path, handler)
    s.start("me@example.com", PASSWORD)
    for _ in range(makerworld.MAX_CODE_TRIES - 1):
        with pytest.raises(PrinterError, match="didn't accept"):
            s.code("111111")
    with pytest.raises(PrinterError, match="Too many"):
        s.code("111111")
    with pytest.raises(PrinterError, match="Start the sign-in"):
        s.code("111111")


def test_bambus_own_refusal_reason_is_shown_and_never_echoes_the_code():
    import httpx
    from printer_control import makerworld
    calls = []
    def handler(request):
        calls.append(request)
        if request.url.path.endswith("/sendemail/code"):
            return httpx.Response(200, json={})
        if b"password" in request.content:
            return httpx.Response(200, json={"success": False, "loginType": "verifyCode"})
        return httpx.Response(400, json={"code": 2, "error": "Incorrect verification code"})
    import tempfile, pathlib
    store = makerworld.TokenStore(pathlib.Path(tempfile.mkdtemp()) / "t.json")
    box = makerworld.SignIn(store, lambda: httpx.Client(transport=httpx.MockTransport(handler), headers=makerworld.CLIENT_HEADERS))
    box.start("me@example.com", "pw-not-real")
    try:
        box.code("123456")
    except makerworld.PrinterError as e:
        assert "Incorrect verification code" in str(e) and "123456" not in str(e)
    else:
        raise AssertionError
    assert calls[-1].headers["x-bbl-client-name"] == "printer-control"


def test_an_expired_code_makes_bambu_send_a_new_one():
    import httpx, tempfile, pathlib
    from printer_control import makerworld
    sent = []
    def handler(request):
        if request.url.path.endswith("/sendemail/code"):
            sent.append(1)
            return httpx.Response(200, json={})
        if b"password" in request.content:
            return httpx.Response(200, json={"success": False, "loginType": "verifyCode"})
        return httpx.Response(400, json={"code": 1, "error": "code expired"})
    box = makerworld.SignIn(makerworld.TokenStore(pathlib.Path(tempfile.mkdtemp()) / "t.json"),
                            lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    box.start("me@example.com", "pw-not-real")
    try:
        box.code("123456")
    except makerworld.PrinterError as e:
        assert "new one" in str(e)
    assert len(sent) == 2 and box.status().get("waiting_for_code") == "code"
