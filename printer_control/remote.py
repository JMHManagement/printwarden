"""claude.ai connector: serves the printer tools as a remote MCP server so Claude can use them
from any chat on claude.ai or the phone app.

claude.ai connects with OAuth, so this file is a tiny single-user OAuth server: when you add the
connector, claude.ai opens our login page, you type the password you set with `set-password`,
and claude.ai gets short-lived access tokens (rotated with refresh tokens).

Hardening beyond the SDK's demo provider:
- the password is stored only as a scrypt hash; comparison is constant-time
- 5 wrong passwords lock logins for 15 minutes
- only Claude's own callback URLs can register, so a look-alike app can't phish a login
- tokens are stored only as SHA-256 hashes, expire, and refresh tokens rotate on every use
"""
import hashlib
import hmac
import html
import json
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .config import ROOT

STATE_PATH = ROOT / "remote_state.json"
SCOPE = "printer"
CLAUDE_CALLBACKS = ("https://claude.ai/api/mcp/auth_callback",
                    "https://claude.ai/api/organizations/custom-connectors/oauth/callback",
                    "https://claude.com/api/mcp/auth_callback")
ACCESS_TTL = 3600
REFRESH_TTL = 60 * 86400
CODE_TTL = 300
LOGIN_TTL = 600
MAX_FAILURES = 5
LOCKOUT_SECONDS = 900


# ---------- password ----------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        scheme, salt, digest = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    candidate = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
    return hmac.compare_digest(candidate.hex(), digest)


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---------- OAuth provider ----------

class OwnerOAuthProvider:
    """Single-user OAuth authorization server. Clients and tokens persist across restarts,
    so a reboot doesn't force you to reconnect claude.ai."""

    def __init__(self, password_hash: str, public_url: str, state_path: Path = STATE_PATH,
                 allowed_redirects: tuple[str, ...] = CLAUDE_CALLBACKS):
        self.password_hash = password_hash
        self.public_url = public_url.rstrip("/")
        self.state_path = state_path
        self.allowed_redirects = allowed_redirects
        self._lock = threading.Lock()
        self.pending: dict[str, dict] = {}  # login request id -> authorize params (memory only)
        self.completed: dict[str, float] = {}  # used request ids, so a double-submit isn't "expired"
        self.codes: dict[str, AuthorizationCode] = {}
        self.failures: list[float] = []
        self.locked_until = 0.0
        self._load()

    # persistence
    def _load(self) -> None:
        data = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        self.clients = {k: OAuthClientInformationFull.model_validate(v)
                        for k, v in data.get("clients", {}).items()}
        self.access = {k: AccessToken.model_validate(v) for k, v in data.get("access", {}).items()}
        self.refresh = {k: RefreshToken.model_validate(v) for k, v in data.get("refresh", {}).items()}

    def _save(self) -> None:
        now = time.time()
        self.access = {k: v for k, v in self.access.items() if (v.expires_at or now + 1) > now}
        self.refresh = {k: v for k, v in self.refresh.items() if (v.expires_at or now + 1) > now}
        data = {"clients": {k: v.model_dump(mode="json") for k, v in self.clients.items()},
                "access": {k: v.model_dump(mode="json") for k, v in self.access.items()},
                "refresh": {k: v.model_dump(mode="json") for k, v in self.refresh.items()}}
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(self.state_path)

    # clients
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in (client_info.redirect_uris or [])]
        if not uris or any(u not in self.allowed_redirects for u in uris):
            raise RegistrationError(error="invalid_redirect_uri",
                                    error_description="Only Claude may connect to this server.")
        with self._lock:
            self.clients[client_info.client_id] = client_info
            self._save()

    # authorization
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if str(params.redirect_uri) not in self.allowed_redirects:
            raise AuthorizeError(error="invalid_request", error_description="Unexpected redirect.")
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v["expires"] > now}
        req = secrets.token_urlsafe(24)
        self.pending[req] = {"client_id": client.client_id, "params": params, "expires": now + LOGIN_TTL}
        return f"{self.public_url}/login?req={req}"

    def login_page(self, req: str, error: str = "") -> HTMLResponse:
        pending = self.pending.get(req)
        if not pending or pending["expires"] < time.time():
            return HTMLResponse(_page("This sign-in link expired. Start again from claude.ai."), 400)
        host = html.escape(urlparse(str(pending["params"].redirect_uri)).hostname or "")
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        form = f"""<p><b>{host}</b> wants to control your 3D printer.</p>{err}
<form method="post" action="/login" onsubmit="this.querySelector('button').disabled=true"><input type="hidden" name="req" value="{html.escape(req)}">
<input type="password" name="password" placeholder="Password" autofocus required>
<button type="submit">Allow</button></form>"""
        return HTMLResponse(_page(form))

    async def login_submit(self, request: Request) -> Response:
        form = await request.form()
        req, password = str(form.get("req", "")), str(form.get("password", ""))
        now = time.time()
        if now < self.locked_until:
            return HTMLResponse(_page("Too many wrong passwords. Try again in 15 minutes."), 429)
        pending = self.pending.get(req)
        if not pending and self.completed.get(req, 0) > now:
            return HTMLResponse(_page("You're signed in. You can close this tab."))
        if not pending or pending["expires"] < now:
            return HTMLResponse(_page("This sign-in link expired. Start again from claude.ai."), 400)
        if not check_password(password, self.password_hash):
            self.failures = [t for t in self.failures if t > now - LOCKOUT_SECONDS] + [now]
            if len(self.failures) >= MAX_FAILURES:
                self.locked_until = now + LOCKOUT_SECONDS
                self.failures = []
            return self.login_page(req, "Wrong password.")
        self.failures = []
        del self.pending[req]
        self.completed = {k: v for k, v in self.completed.items() if v > now}
        self.completed[req] = now + LOGIN_TTL
        params: AuthorizationParams = pending["params"]
        code = secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code, scopes=[SCOPE], expires_at=now + CODE_TTL, client_id=pending["client_id"],
            code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource, subject="owner")
        return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code,
                                                       state=params.state), status_code=302)

    async def load_authorization_code(self, client, authorization_code: str) -> AuthorizationCode | None:
        return self.codes.get(authorization_code)

    def _issue(self, client_id: str, resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        self.access[_h(access)] = AccessToken(token=_h(access), client_id=client_id, scopes=[SCOPE],
                                              expires_at=now + ACCESS_TTL, resource=resource,
                                              subject="owner")
        self.refresh[_h(refresh)] = RefreshToken(token=_h(refresh), client_id=client_id, scopes=[SCOPE],
                                                 expires_at=now + REFRESH_TTL, resource=resource,
                                                 subject="owner")
        self._save()
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          scope=SCOPE, refresh_token=refresh)

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        with self._lock:
            if self.codes.pop(authorization_code.code, None) is None:  # single use
                raise TokenError(error="invalid_grant", error_description="Code already used.")
            return self._issue(client.client_id, authorization_code.resource)

    async def load_refresh_token(self, client, refresh_token: str) -> RefreshToken | None:
        return self.refresh.get(_h(refresh_token))

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes) -> OAuthToken:
        with self._lock:
            self.refresh.pop(refresh_token.token, None)  # rotate (token field holds the hash)
            return self._issue(client.client_id, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        found = self.access.get(_h(token))
        if not found or (found.expires_at and found.expires_at < time.time()):
            return None
        return found

    async def revoke_token(self, token) -> None:
        with self._lock:
            # Stored token objects carry the hash, never the raw token
            self.access.pop(token.token, None)
            self.refresh.pop(token.token, None)
            self._save()


def _page(body: str) -> str:
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>PrintWarden</title>
<style>body{{font-family:system-ui,sans-serif;max-width:360px;margin:15vh auto;padding:0 16px}}
input,button{{width:100%;padding:12px;margin-top:10px;font-size:16px;box-sizing:border-box}}
button{{background:#c96442;color:#fff;border:0;border-radius:6px}}.err{{color:#b00020}}</style>
</head><body><h2>PrintWarden</h2>{body}</body></html>"""


# ---------- server ----------

def build_server(provider: OwnerOAuthProvider, functions: list, extra_hosts: list[str],
                 instructions: str = "") -> MCPServer:
    public = provider.public_url
    server = MCPServer(
        name="printwarden",
        instructions=instructions,
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=public,  # a str keeps it slash-free; issuer comparison is exact (RFC 8414)
            resource_server_url=AnyHttpUrl(f"{public}/mcp"),
            validate_token_resource=False,
            required_scopes=[SCOPE],
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True),
        ),
    )
    for fn in functions:
        server.add_tool(fn)

    @server.custom_route("/login", methods=["GET"])
    async def login_get(request: Request) -> Response:
        return provider.login_page(request.query_params.get("req", ""))

    @server.custom_route("/login", methods=["POST"])
    async def login_post(request: Request) -> Response:
        return await provider.login_submit(request)

    server._transport_security = TransportSecuritySettings(  # read in serve()
        allowed_hosts=[urlparse(public).netloc, "127.0.0.1:*", "localhost:*", *extra_hosts],
        allowed_origins=["https://claude.ai", "https://claude.com", public,
                         "http://127.0.0.1:*", "http://localhost:*"],
    )
    return server
