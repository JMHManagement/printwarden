"""Web Push to the dashboard's home-screen app: print finished or failed, paused, a watcher alert,
a planned filament change coming up, a new printer alert.

The message is encrypted for each browser (RFC 8291, aes128gcm) and signed with this server's own
VAPID key (RFC 8292), so it needs no push service account. iPhones only allow it for a web app added
to the home screen from an https address (the Tailscale one), on iOS 16.4 or later.
"""
import base64
import json
import os
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

# The VAPID "sub" claim: push services want a contact; a placeholder, so nothing personal is sent.
CONTACT = "mailto:printer-dashboard@example.com"
KINDS = ("done", "paused", "watcher", "filament", "alerts")
MAX_SUBS = 20


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def encrypt(payload: bytes, p256dh: str, auth: str, salt: bytes | None = None,
            server_key: ec.EllipticCurvePrivateKey | None = None) -> bytes:
    """One aes128gcm record for this browser (RFC 8291 section 3.4)."""
    ua_public = unb64(p256dh)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    server_key = server_key or ec.generate_private_key(ec.SECP256R1())
    as_public = server_key.public_key().public_bytes(serialization.Encoding.X962,
                                                      serialization.PublicFormat.UncompressedPoint)
    secret = server_key.exchange(ec.ECDH(), ua_key)
    ikm = _hkdf(unb64(auth), secret, b"WebPush: info\x00" + ua_public + as_public, 32)
    salt = salt or os.urandom(16)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    return salt + struct.pack(">I", 4096) + bytes([len(as_public)]) + as_public + body


class Push:
    def __init__(self, path: Path, post=None, now=time.time):
        self.path, self.now = Path(path), now
        self.post = post or self._post
        self._lock = threading.Lock()
        data = {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        if data.get("private_pem"):
            self.key = serialization.load_pem_private_key(data["private_pem"].encode(), None)
        else:
            self.key = ec.generate_private_key(ec.SECP256R1())
        self.subs: list = data.get("subs") or []
        self.public = b64(self.key.public_key().public_bytes(serialization.Encoding.X962,
                                                              serialization.PublicFormat.UncompressedPoint))
        self._save()

    def _save(self) -> None:
        pem = self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()).decode()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"private_pem": pem, "subs": self.subs}), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    # ---------- subscriptions ----------
    def subscribe(self, sub: dict, kinds=None, label: str = "") -> str:
        endpoint = str(sub.get("endpoint", ""))
        keys = sub.get("keys") or {}
        parsed = urllib.parse.urlparse(endpoint)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("That isn't a push subscription.")
        try:
            if len(unb64(str(keys.get("p256dh", "")))) != 65 or len(unb64(str(keys.get("auth", "")))) != 16:
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError("That push subscription has bad keys.") from None
        kinds = [k for k in (kinds or KINDS) if k in KINDS]
        with self._lock:
            self.subs = [s for s in self.subs if s["endpoint"] != endpoint]
            self.subs.append({"endpoint": endpoint, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]},
                              "kinds": kinds, "label": " ".join(str(label).split())[:40], "added": int(self.now())})
            self.subs = self.subs[-MAX_SUBS:]
            self._save()
        return "Notifications on for this device."

    def unsubscribe(self, endpoint: str) -> str:
        with self._lock:
            self.subs = [s for s in self.subs if s["endpoint"] != endpoint]
            self._save()
        return "Notifications off for this device."

    def find(self, endpoint: str) -> dict | None:
        return next((dict(s) for s in self.subs if s["endpoint"] == endpoint), None)

    # ---------- sending ----------
    def _auth(self, endpoint: str) -> str:
        parsed = urllib.parse.urlparse(endpoint)
        token = jwt.encode({"aud": f"{parsed.scheme}://{parsed.netloc}", "exp": int(self.now()) + 12 * 3600,
                            "sub": CONTACT}, self.key, algorithm="ES256")
        return f"vapid t={token}, k={self.public}"

    @staticmethod
    def _post(url: str, body: bytes, headers: dict) -> int:
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=15) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def send_one(self, endpoint: str, title: str, body: str) -> int:
        """A test message to one device, whatever kinds it chose."""
        sub = self.find(endpoint)
        return self._deliver([sub] if sub else [], None, title, body, "test", "/")

    def send(self, kind: str, title: str, body: str, tag: str = "", url: str = "/") -> int:
        return self._deliver(list(self.subs), kind, title, body, tag or kind, url)

    def _deliver(self, subs: list, kind, title: str, body: str, tag: str, url: str) -> int:
        """Send to each device that wants this kind (None: all given). Returns how many took it.
        A device the push service says is gone (404/410) is dropped."""
        payload = json.dumps({"title": title, "body": body, "tag": tag, "url": url}).encode()
        sent, gone = 0, []
        for sub in subs:
            if kind is not None and kind not in sub.get("kinds", KINDS):
                continue
            try:
                data = encrypt(payload, sub["keys"]["p256dh"], sub["keys"]["auth"])
                status = self.post(sub["endpoint"], data, {
                    "Authorization": self._auth(sub["endpoint"]), "Content-Encoding": "aes128gcm",
                    "Content-Type": "application/octet-stream", "TTL": "86400", "Urgency": "high"})
            except Exception as e:      # one bad device must not stop the others
                print(f"push: {e}", flush=True)
                continue
            if status in (404, 410):
                gone.append(sub["endpoint"])
            elif 200 <= status < 300:
                sent += 1
            else:
                print(f"push: {urllib.parse.urlparse(sub['endpoint']).netloc} answered {status}", flush=True)
        if gone:
            with self._lock:
                self.subs = [s for s in self.subs if s["endpoint"] not in gone]
                self._save()
        return sent


def _duration(seconds: float) -> str:
    m = int(seconds // 60)
    return f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min"


class Notifier:
    """Watches the printer, the watcher and the journal, and says what happened. Each thing is
    told once: the state it last saw is remembered between ticks (not across a restart)."""

    def __init__(self, push: Push, get_state, watch=None, pause_layers=lambda: [], describe=lambda c: c):
        self.push, self.get_state, self.watch = push, get_state, watch
        self.pause_layers, self.describe = pause_layers, describe
        self._state = self._job = None
        self._alerts: set = set()
        self._events = None
        self._warned: set = set()

    def job_ended(self, job: dict) -> None:
        took = _duration(job["ended"] - job["started"]) if job.get("started") and job.get("ended") else ""
        if job.get("result") == "finished":
            self.push.send("done", "Print finished", f"{job['name']}" + (f" · {took}" if took else ""), tag="job")
        elif job.get("result") == "failed":
            why = f" ({self.describe(job['error'])})" if job.get("error") else ""
            self.push.send("done", "Print stopped or failed", f"{job['name']}{why}", tag="job")

    def tick(self) -> None:
        try:
            state = self.get_state() or {}
        except Exception:
            return
        from .state import hms_codes, error_code
        gcode_state = state.get("gcode_state")
        name = state.get("subtask_name") or ""
        if name != self._job:
            self._job, self._warned = name, set()
        if self._state is not None and gcode_state == "PAUSE" and self._state != "PAUSE":
            code = error_code(state.get("print_error") or 0)
            layer = state.get("layer_num")
            planned = layer in set(self.pause_layers() or [])
            why = (self.describe(code) if code else "planned pause (filament change)" if planned
                   else "paused from the printer, the app or the watcher")
            self.push.send("paused", "Print paused", f"{name}: {why}" if name else why, tag="pause")
        self._state = gcode_state
        alerts = set(hms_codes(state))
        for code in sorted(alerts - self._alerts):
            self.push.send("alerts", "Printer alert", self.describe(code), tag=code)
        self._alerts = alerts
        if gcode_state == "RUNNING":
            layer, total = state.get("layer_num") or 0, state.get("total_layer_num") or 0
            for p in sorted(self.pause_layers() or []):
                if p in self._warned or not (p - 2 <= layer < p):
                    continue
                self._warned.add(p)
                self.push.send("filament", "Filament change soon",
                               f"{name}: the planned pause at layer {p} is {p - layer} layer(s) away.", tag=f"fil{p}")
        if self.watch is not None:
            events = list(self.watch.events)
            last = max((e["time"] for e in events), default=0)
            if self._events is None:
                self._events = last
            for e in events:
                if e["time"] > self._events and e.get("kind") in ("paused", "failed"):
                    self.push.send("watcher", "Watcher: print may have failed" if e["kind"] == "failed"
                                   else "Watcher paused your print", e["text"][:180], tag="watcher")
            self._events = max(self._events, last)

    def run_forever(self, every: float = 5.0) -> None:
        def loop():
            while True:
                try:
                    self.tick()
                except Exception as e:
                    print(f"notifier: {e}", flush=True)
                time.sleep(every)
        threading.Thread(target=loop, daemon=True).start()
