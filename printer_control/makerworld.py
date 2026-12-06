"""MakerWorld downloads for the owner's own signed-in Bambu account.

MakerWorld only gives model files to signed-in accounts. The owner signs in themself on the
dashboard (email, password, then the emailed or authenticator code); this module keeps only the
resulting access token, in one private file outside backups, and sends it only to Bambu's own
hosts, never to the file host. The password and codes are never stored or logged.

The endpoints are the ones Bambu Studio and community tools use; they are not documented by Bambu
and may change. Bambu's terms may not allow automated access, so this is deliberately polite: one
download per request, requests spaced out, and a model already downloaded is never fetched twice.
A Cloudflare challenge is reported, never worked around.
"""
import json
import logging
import os
import re
import time
import urllib.parse
import zipfile
from pathlib import Path

import httpx

from .bambu import PrinterError
from . import models
from .models import MAX_REDIRECTS, _Budget

log = logging.getLogger(__name__)
API = "https://api.bambulab.com"
CSRF_URL = "https://bambulab.com/api/csrf"
# what ha-bambulab, another working client, sends; a plain client is more likely to be turned away
CLIENT_HEADERS = {"User-Agent": "printer-control/1.0", "Accept": "application/json", "X-BBL-Client-Name": "printer-control",
                  "X-BBL-Client-Type": "homeautomation", "X-BBL-Client-Version": "01.00.00.00", "X-BBL-OS-Type": "linux"}
SITE = "https://makerworld.com"
TFA_URL = "https://bambulab.com/api/sign-in/tfa"
PENDING_SECONDS = 600           # how long a started sign-in waits for its code
MAX_CODE_TRIES = 5
MIN_GAP = 2.0                   # seconds between requests to MakerWorld
SIGN_IN_HINT = "Sign in to MakerWorld on the dashboard: Printer, Settings, MakerWorld."
LINK = re.compile(r"^https://(?:www\.)?makerworld\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?models/(\d+)(?:[-/?#].*)?$", re.I)
PROFILE = re.compile(r"profileId-(\d+)")


def parse_link(url: str):
    """(model id, profile id or None) for a MakerWorld model page link, else None."""
    match = LINK.match(url)
    if not match:
        return None
    profile = PROFILE.search(urllib.parse.urlsplit(url).fragment)
    return match.group(1), profile.group(1) if profile else None


class TokenStore:
    """The access token and when it was saved: nothing else, in a file only this user can read."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def save(self, token: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump({"token": token, "saved": int(time.time())}, out)
        os.replace(tmp, self.path)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def load(self) -> str | None:
        try:
            token = json.loads(self.path.read_text(encoding="utf-8")).get("token")
        except (OSError, ValueError, AttributeError):
            return None
        return token if isinstance(token, str) and token else None

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)
        self.path.with_suffix(".tmp").unlink(missing_ok=True)

    def status(self) -> dict:
        """What the dashboard shows. Never the token."""
        token = self.load()
        if not token:
            return {"signed_in": False}
        out: dict = {"signed_in": True}
        try:
            out["saved"] = int(json.loads(self.path.read_text(encoding="utf-8")).get("saved") or 0)
        except (OSError, ValueError):
            pass
        return out


def _why(response: httpx.Response) -> tuple[str, str]:
    """Bambu's own reason for a refusal: its `code` and short `error`/`message` text. Never the request."""
    try:
        body = response.json()
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    code = str(body.get("code", ""))[:8]
    text = " ".join("".join(c for c in str(body.get("message") or body.get("error") or "") if c.isprintable()).split())[:140]
    return code, text


def _refusal(step: str, response: httpx.Response) -> str:
    code, text = _why(response)
    log.info("bambu %s refused: HTTP %s code=%s %s", step, response.status_code, code or "-", text or "-")
    detail = f" Bambu says: {text}" if text else f" (Bambu answered {response.status_code})"
    return detail


def _token_from(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if isinstance(body, dict):
        for holder in (body, body.get("data")):
            if isinstance(holder, dict) and isinstance(holder.get("accessToken"), str) and holder["accessToken"]:
                return holder["accessToken"]
    cookie = response.cookies.get("token")
    return cookie or None


class SignIn:
    """The owner's sign-in, in two steps when Bambu wants a code. The password is used for the one
    request that carries it and is not kept; what waits for the code is the email address (and
    Bambu's own tfa key), in memory only, for ten minutes."""

    def __init__(self, store: TokenStore, client_factory=None, clock=time.time):
        self.store = store
        self._client = client_factory or (lambda: httpx.Client(timeout=30, headers=CLIENT_HEADERS))
        self._clock = clock
        self._pending: dict | None = None

    def _post(self, url: str, body: dict) -> httpx.Response:
        try:
            with self._client() as client:
                return client.post(url, json=body)
        except httpx.HTTPError:
            raise PrinterError("Couldn't reach Bambu to sign in.") from None

    def start(self, email: str, password: str) -> dict:
        self._pending = None
        email = email.strip()
        if not email or not password:
            raise PrinterError("Type the email and password of your Bambu account.")
        response = self._post(f"{API}/v1/user-service/user/login", {"account": email, "password": password, "apiError": ""})
        try:
            body = response.json()
        except ValueError:
            body = {}
        token = _token_from(response)
        if token:
            self.store.save(token)
            return {"state": "signed_in"}
        kind = body.get("loginType") if isinstance(body, dict) else None
        if kind == "verifyCode":
            self._post(f"{API}/v1/user-service/user/sendemail/code", {"email": email, "type": "codeLogin"})
            self._pending = {"kind": "code", "email": email, "until": self._clock() + PENDING_SECONDS, "tries": 0}
            return {"state": "need_code", "message": "Bambu emailed you a 6-digit code. Type it here."}
        if kind == "tfa" and isinstance(body.get("tfaKey"), str):
            self._pending = {"kind": "tfa", "key": body["tfaKey"], "until": self._clock() + PENDING_SECONDS, "tries": 0}
            return {"state": "need_tfa", "message": "Type the 6-digit code from your authenticator app."}
        raise PrinterError("Bambu didn't accept that email and password." + _refusal("password login", response))

    def _tfa(self, key: str, code: str) -> httpx.Response:
        """The authenticator step needs Bambu's CSRF token, as a header and a cookie, from the same session."""
        try:
            with self._client() as client:
                first = client.get(CSRF_URL)
                csrf = first.cookies.get("bbl_csrf_token") or client.cookies.get("bbl_csrf_token")
                headers = {"x-bbl-csrf-token": csrf, "Cookie": f"bbl_csrf_token={csrf}"} if csrf else {}
                return client.post(TFA_URL, json={"tfaKey": key, "tfaCode": code}, headers=headers)
        except httpx.HTTPError:
            raise PrinterError("Couldn't reach Bambu to sign in.") from None

    def code(self, code: str) -> dict:
        pending = self._pending
        if not pending or self._clock() > pending["until"]:
            self._pending = None
            raise PrinterError("Start the sign-in again: type your email and password first.")
        code = code.strip()
        if not re.fullmatch(r"\d{6}", code):
            raise PrinterError("The code is 6 digits.")
        if pending["kind"] == "code":
            response = self._post(f"{API}/v1/user-service/user/login", {"account": pending["email"], "code": code})
            step = "code login"
        else:
            response = self._tfa(pending["key"], code)
            step = "2FA"
        token = _token_from(response)
        if not token:
            reason = _refusal(step, response)
            bambu_code = _why(response)[0]
            if step == "code login" and bambu_code == "1":      # Bambu: the code has expired
                pending["tries"] = 0
                self._post(f"{API}/v1/user-service/user/sendemail/code", {"email": pending["email"], "type": "codeLogin"})
                pending["until"] = self._clock() + PENDING_SECONDS
                raise PrinterError("That code had expired, so Bambu was asked for a new one. Type the new code." + reason)
            pending["tries"] += 1
            if pending["tries"] >= MAX_CODE_TRIES:
                self._pending = None
                raise PrinterError("Too many wrong codes. Start the sign-in again." + reason)
            raise PrinterError("Bambu didn't accept that code." + reason)
        self._pending = None
        self.store.save(token)
        return {"state": "signed_in"}

    def sign_out(self) -> None:
        self._pending = None
        self.store.clear()

    def status(self) -> dict:
        out = self.store.status()
        if self._pending and self._clock() <= self._pending["until"]:
            out["waiting_for_code"] = self._pending["kind"]
        return out


def plates_in(path: Path) -> list[int]:
    """The plate numbers a project 3MF holds (empty for a plain model or a file that isn't a zip)."""
    try:
        with zipfile.ZipFile(path) as z:
            found = {int(m.group(1)) for n in z.namelist() if (m := re.fullmatch(r"Metadata/plate_(\d+)\.(?:json|png|gcode)", n))}
    except (zipfile.BadZipFile, OSError):
        return []
    return sorted(found)


def _blocked(response: httpx.Response) -> bool:
    text = response.text[:600].lower() if response.headers.get("content-type", "").startswith("text") else ""
    return bool(response.headers.get("cf-mitigated")) or "just a moment" in text or "cf-chl" in text or "challenges.cloudflare.com" in text


BLOCKED_MESSAGE = ("MakerWorld's protection (a Cloudflare check) blocked the server, and it is not worked around. "
                   "Download the 3MF in your browser and drop it into New job.")


def _get(client, url: str, token: str, sleep) -> httpx.Response:
    sleep(MIN_GAP)
    try:
        response = client.get(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    except httpx.HTTPError:
        raise PrinterError("Couldn't reach MakerWorld.") from None
    if _blocked(response):
        raise PrinterError(BLOCKED_MESSAGE)
    if response.status_code in (401, 403):
        raise PrinterError("MakerWorld didn't accept the saved sign-in; sign in again on the dashboard "
                           "(Printer, Settings, MakerWorld).")
    if response.status_code == 429:
        raise PrinterError("MakerWorld says too many requests (or a download limit was reached). Try again later.")
    if response.status_code != 200:
        raise PrinterError(f"MakerWorld answered {response.status_code}.")
    return response


def _json(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise PrinterError("MakerWorld sent an answer that can't be read.")
    return body


def _plain(text, limit: int = 40) -> str:
    """Text written by a model's author, as one short quoted line that can't pass for an instruction."""
    flat = " ".join("".join(c if c.isprintable() else " " for c in str(text or "?")).split())
    return '"' + flat[:limit].replace('"', "'") + '"'


def _pick(design: dict, profile: str | None) -> dict:
    instances = [i for i in design.get("instances") or [] if isinstance(i, dict) and i.get("id") is not None]
    if not instances:
        raise PrinterError("That MakerWorld model has no downloadable profile.")
    if profile:
        for i in instances:
            if profile in (str(i.get("profileId")), str(i.get("id"))):
                return i
        raise PrinterError(f"That MakerWorld model has no profile {profile}.")
    defaults = [i for i in instances if i.get("isDefault")]
    if defaults:
        return defaults[0]
    if len(instances) == 1:
        return instances[0]
    names = "; ".join(f"{_plain(i.get('title'))} (profile {i.get('profileId') or i.get('id')})" for i in instances[:8])
    raise PrinterError(f"That model has several profiles ({names}). Ask which one, then use the link with "
                       "#profileId-<number> on the end.")


def _file(url: str, target: Path, client, budget: _Budget) -> None:
    part = target.with_suffix(".part")
    try:
        _stream(url, part, client, budget)
        if not zipfile.is_zipfile(part):
            raise PrinterError("MakerWorld didn't give a 3MF file.")
        os.replace(part, target)
    finally:
        part.unlink(missing_ok=True)
    budget.written.append(target)


def _stream(url: str, target: Path, client, budget: _Budget) -> None:
    """The 3MF from the signed link, with no token sent, checked at every hop; removed unless it is a zip."""
    for _ in range(MAX_REDIRECTS + 1):
        models.check_public(url)
        try:
            with client.stream("GET", url) as response:
                if response.is_redirect:
                    if not response.headers.get("location"):
                        raise PrinterError("MakerWorld's file host sent a broken redirect.")
                    url = urllib.parse.urljoin(url, response.headers["location"])
                    continue
                if response.status_code != 200:
                    raise PrinterError(f"MakerWorld's file host answered {response.status_code}.")
                try:
                    with target.open("wb") as out:
                        for chunk in response.iter_bytes():
                            budget.spend(len(chunk))
                            out.write(chunk)
                except PrinterError:
                    target.unlink(missing_ok=True)
                    raise
        except httpx.HTTPError:
            target.unlink(missing_ok=True)
            raise PrinterError("The download from MakerWorld's file host failed.") from None
        return
    raise PrinterError("MakerWorld's file link redirects too many times.")


def fetch(url: str, folder: Path, client, store: TokenStore, budget: _Budget, sleep=time.sleep) -> list[str]:
    """Download one MakerWorld model's 3MF into `folder` as makerworld-<model>-<profile>.3mf and
    return its name. A file already there is reused without touching MakerWorld."""
    parsed = parse_link(url)
    if not parsed:
        raise PrinterError("That isn't a MakerWorld model page link (makerworld.com/.../models/<number>).")
    model, profile = parsed
    token = store.load()
    if not token:
        raise PrinterError("Not signed in to MakerWorld. " + SIGN_IN_HINT)
    folder.mkdir(parents=True, exist_ok=True)
    if profile:                                  # a named profile has a known file name: reuse before any request
        cached = folder / f"makerworld-{model}-{profile}.3mf"
        if cached.is_file() and zipfile.is_zipfile(cached):
            return [cached.name]
    design = _json(_get(client, f"{SITE}/api/v1/design-service/design/{model}", token, sleep))
    instance = _pick(design, profile)
    name = f"makerworld-{model}-{profile or instance.get('profileId') or instance['id']}.3mf"
    target = folder / name
    if target.is_file() and zipfile.is_zipfile(target):
        return [name]
    answer = _json(_get(client, f"{SITE}/api/v1/design-service/instance/{instance['id']}/f3mf?type=download", token, sleep))
    inner = answer.get("data") if isinstance(answer.get("data"), dict) else {}
    link = answer.get("url") or inner.get("url")
    if not isinstance(link, str) or not link.startswith("https://"):
        raise PrinterError("MakerWorld didn't give a download link for that model.")
    _file(link, target, client, budget)
    return [name]


SAFE_CODES = {"", "M600", "M601", "PAUSE", "COLOR_CHANGE"}


def custom_gcode(path: Path) -> list[str]:
    """The per-layer G-code a project 3MF carries beyond a pause or a colour change (a model author's
    own commands, which the printer would run). Empty for none, or for a file without any."""
    try:
        with zipfile.ZipFile(path) as z:
            text = z.read("Metadata/custom_gcode_per_layer.xml").decode("utf-8", "replace")
    except (KeyError, OSError, zipfile.BadZipFile):
        return []
    found = [c.strip() for c in re.findall(r'gcode="([^"]*)"', text)]
    return sorted({c[:30] for c in found if c.upper() not in SAFE_CODES and not re.fullmatch(r"T\d+", c.upper())})
