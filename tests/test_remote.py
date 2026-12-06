"""The claude.ai connector's sign-in, attacked the ways it would be on the open internet."""
import base64
import hashlib
import json
import re
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from printer_control import remote

PUBLIC = "https://home.example.ts.net"
CALLBACK = remote.CLAUDE_CALLBACKS[0]
PASSWORD = "correct horse battery"


def lights(room: str) -> str:
    """Toy tool.

    Args:
        room: Room.
    """
    return f"ok {room}"


@pytest.fixture
def setup(tmp_path):
    state = tmp_path / "state.json"
    provider = remote.OwnerOAuthProvider(remote.hash_password(PASSWORD), PUBLIC, state)
    server = remote.build_server(provider, [lights], [])
    app = server.streamable_http_app(transport_security=server._transport_security)
    with TestClient(app, base_url=PUBLIC, follow_redirects=False) as client:
        yield client, provider, state


def register(client, redirect=CALLBACK):
    return client.post("/register", json={
        "redirect_uris": [redirect], "client_name": "Claude",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none"})


def start_login(client):
    client_id = register(client).json()["client_id"]
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    r = client.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz",
        "scope": remote.SCOPE, "resource": f"{PUBLIC}/mcp"})
    assert r.status_code == 302, r.text
    login_url = r.headers["location"]
    assert login_url.startswith(f"{PUBLIC}/login?req=")
    req = parse_qs(urlparse(login_url).query)["req"][0]
    return client_id, verifier, req


def sign_in(client, password=PASSWORD):
    client_id, verifier, req = start_login(client)
    return client_id, verifier, req, client.post("/login", data={"req": req, "password": password})


def get_tokens(client):
    client_id, verifier, _, r = sign_in(client)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert r.headers["location"].startswith(CALLBACK) and q["state"] == ["xyz"]
    code = q["code"][0]
    t = client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                     "redirect_uri": CALLBACK, "client_id": client_id,
                                     "code_verifier": verifier})
    assert t.status_code == 200, t.text
    return client_id, verifier, code, t.json()


def mcp(client, token, method, params=None, session=None):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
               "Content-Type": "application/json"}
    if session:
        headers["mcp-session-id"] = session
    return client.post("/mcp", headers=headers,
                       json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def rpc_result(response):
    text = response.text
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        text = re.findall(r"^data: (.*)$", text, re.M)[-1]
    return json.loads(text)


def test_password_hash_roundtrip():
    # Not hex digits: the stored hash is hex, so a hex-only password could turn up in it by chance.
    stored = remote.hash_password("plain-word")
    assert remote.check_password("plain-word", stored) and not remote.check_password("plain-wore", stored)
    assert "plain-word" not in stored and not remote.check_password("plain-word", "garbage")


def test_mcp_requires_a_token(setup):
    client, *_ = setup
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    assert "resource_metadata" in r.headers["www-authenticate"]


def test_only_claude_callbacks_can_register(setup):
    client, *_ = setup
    assert register(client, "https://evil.example/callback").status_code == 400
    assert register(client).status_code == 201


def test_wrong_password_gives_no_code(setup):
    client, *_ = setup
    *_, r = sign_in(client, "nope")
    assert r.status_code == 200 and "Wrong password" in r.text


def test_lockout_after_five_failures_blocks_even_the_right_password(setup):
    client, *_ = setup
    _, _, req = start_login(client)
    for _ in range(5):  # the documented limit, not the constant, so raising it fails this test
        client.post("/login", data={"req": req, "password": "nope"})
    r = client.post("/login", data={"req": req, "password": PASSWORD})
    assert r.status_code == 429


def test_login_page_does_not_reflect_unknown_link_ids(setup):
    client, *_ = setup
    r = client.get("/login", params={"req": '"><script>alert(1)</script>'})
    assert "<script>" not in r.text


def test_full_flow_then_tools_work(setup):
    client, *_ = setup
    _, _, _, tokens = get_tokens(client)
    init = mcp(client, tokens["access_token"], "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"}})
    assert init.status_code == 200, init.text
    session = init.headers.get("mcp-session-id")
    listed = rpc_result(mcp(client, tokens["access_token"], "tools/list", session=session))
    assert [t["name"] for t in listed["result"]["tools"]] == ["lights"]


def test_auth_code_is_single_use(setup):
    client, *_ = setup
    client_id, verifier, code, _ = get_tokens(client)
    again = client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                         "redirect_uri": CALLBACK, "client_id": client_id,
                                         "code_verifier": verifier})
    assert again.status_code == 400


def test_refresh_rotates_and_old_refresh_dies(setup):
    client, *_ = setup
    client_id, _, _, tokens = get_tokens(client)
    r1 = client.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                      "refresh_token": tokens["refresh_token"]})
    assert r1.status_code == 200 and r1.json()["refresh_token"] != tokens["refresh_token"]
    r2 = client.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                      "refresh_token": tokens["refresh_token"]})
    assert r2.status_code == 400


def test_tokens_survive_restart_and_are_never_stored_raw(setup):
    client, provider, state = setup
    _, _, _, tokens = get_tokens(client)
    saved = state.read_text()
    assert tokens["access_token"] not in saved and tokens["refresh_token"] not in saved
    reloaded = remote.OwnerOAuthProvider(provider.password_hash, PUBLIC, state)
    import asyncio
    assert asyncio.run(reloaded.load_access_token(tokens["access_token"])) is not None


def test_unknown_host_header_is_rejected(setup):
    client, *_ = setup
    _, _, _, tokens = get_tokens(client)
    r = client.post("http://attacker.example/mcp", headers={"Authorization": f"Bearer {tokens['access_token']}"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code in (400, 421)


def test_double_submit_after_success_says_signed_in_without_a_second_code(setup):
    client, *_ = setup
    _, _, req, first = sign_in(client)
    assert first.status_code == 302
    again = client.post("/login", data={"req": req, "password": PASSWORD})
    assert again.status_code == 200 and "signed in" in again.text
    assert "location" not in again.headers


def test_the_sign_in_page_and_the_server_say_printwarden(setup):
    client, *_ = setup
    _, _, req = start_login(client)
    page = client.get("/login", params={"req": req}).text
    assert "<title>PrintWarden</title>" in page and "<h2>PrintWarden</h2>" in page
    assert "Printer control" not in page
    _, _, _, tokens = get_tokens(client)
    init = mcp(client, tokens["access_token"], "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
    assert rpc_result(init)["result"]["serverInfo"]["name"] == "printwarden"
