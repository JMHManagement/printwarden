"""First-run setup: one command starts a small web page that finds the printer, asks for its access
code, tests the connection, and writes config.toml, then the service starts. No file to edit by hand.

The page is open to the local network while it is up, so it needs a one-time key that is printed in
the terminal (and carried in the link shown there): anyone else on the network can see the page but
can't use it. It exists only until setup is saved.
"""
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import sys
import threading
import tomllib
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from . import __version__, config, discover, printers, slicer
from . import state as st
from .bambu import Printer, firmware_warning

ACCESS = re.compile(r"^[A-Za-z0-9]{6,16}$")
SERIAL = re.compile(r"^[0-9A-Za-z]{12,20}$")
API_KEY = re.compile(r"^[A-Za-z0-9_\-]{10,300}$")
DEVICE = re.compile(r"^/dev/[A-Za-z0-9_.\-/]+$")

CHECK_MESSAGE = ("Couldn't get a status from the printer. Check the address, the serial number and the access "
                 "code (on the printer: Settings, then WLAN or LAN, shows the code), and that the printer is on "
                 "Wi-Fi and on the same network as this computer.")


def needed(mode: str, path) -> bool:
    """Whether setup should run: asked for, or the service was started with no config.toml yet. The
    small commands (status, snapshot, set-password) just say the config is missing."""
    return mode == "setup" or (mode in ("", "serve") and not Path(path).exists())


def url(host: str, port: int, key: str) -> str:
    return f"http://{host}:{port}/?key={key}"


LINK = re.compile(r"http://[^\s/]+:(\d+)/\?key=([A-Za-z0-9_\-]+)")


def find_link(text: str, host: str = "localhost") -> str | None:
    """The setup link run() last printed, in `text` (the program's log), re-aimed at `host`: the tray opens
    it on the machine itself, where it is printed with the LAN address. None if setup hasn't printed one."""
    found = LINK.findall(text)
    return url(host, int(found[-1][0]), found[-1][1]) if found else None


def validate(raw: dict) -> dict:
    """The fields tidied and checked, or ValueError with a reason in plain words. Only keys that were
    given are returned."""
    out = {}
    ip = str(raw.get("printer_ip", "")).strip()
    try:
        ok = ipaddress.ip_address(ip).version == 4 and ipaddress.ip_address(ip).is_private
    except ValueError:
        ok = False
    if not ok:
        raise ValueError("The printer address must be a home-network IP address such as 10.0.0.50 "
                         "(on the printer: Settings, then WLAN).")
    out["printer_ip"] = ip
    serial = str(raw.get("printer_serial", "")).strip()
    if not SERIAL.match(serial):
        raise ValueError("The serial number is 12 to 20 letters and digits (on the printer: Settings, then Device).")
    # What discovery heard the printer announce (its SSDP DevModel, `printer_dev_model`, never saved): a model in the
    # table is accepted whatever its serial prefix, and decides the model. Otherwise the serial prefix does.
    announced = printers.by_model_id(str(raw.get("printer_dev_model", "") or ""))
    unsupported = None if announced else printers.unsupported(serial)
    if unsupported:
        raise ValueError(unsupported)
    out["printer_serial"] = serial
    configured = str(raw.get("printer_model", "") or "").strip()
    if announced:
        if configured and configured.lower() != announced.key.lower():
            raise ValueError(f"The printer announced itself as a {announced.key}, but the model is set to {configured}.")
        out["printer_model"] = announced.key
    else:
        try:
            out["printer_model"] = printers.choose(configured, serial).key
        except printers.UnknownModel as e:
            raise ValueError(str(e)) from None
    code = str(raw.get("access_code", "")).strip()
    if not ACCESS.match(code):
        raise ValueError("The access code is 6 to 16 letters and digits with no spaces (on the printer: "
                         "Settings, then WLAN or LAN).")
    out["access_code"] = code
    key = str(raw.get("anthropic_api_key", "") or "").strip()
    if key:
        if not API_KEY.match(key):
            raise ValueError("That doesn't look like an API key: letters, digits, - and _ only.")
        out["anthropic_api_key"] = key
    cam = str(raw.get("webcam_device", "") or "").strip()
    if cam:
        if not DEVICE.match(cam) or ".." in cam:
            raise ValueError("The webcam is a device path such as /dev/video0.")
        out["webcam_device"] = cam
    return out


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    return json.dumps(v)                    # JSON strings and arrays are valid TOML


def write_config(path, values: dict) -> None:
    """config.toml with `values` set, keeping any other settings already there (comments are not
    kept). Written atomically, readable by the owner only: it holds the access code and API key.
    A config that can't be read, or that holds settings this can't write back, is never overwritten:
    ValueError says what to do by hand."""
    path = Path(path)
    merged: dict = {}
    if path.exists():
        try:
            merged = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError(f"{path.name} exists but can't be read (it isn't valid TOML). Fix or remove it by hand, "
                             "then run setup again: it will not overwrite a file it can't read.") from None
        for key, value in merged.items():
            if not isinstance(value, (str, int, float, bool)) and not (
                    isinstance(value, list) and all(isinstance(v, (str, int, float, bool)) for v in value)):
                raise ValueError(f"{path.name} has a setting this page can't rewrite ({key}). Edit {path.name} by hand "
                                 "instead.")
    merged.update(values)
    body = "# Written by the setup page. Edit freely; see config.example.toml for every setting.\n" + "".join(
        f"{k} = {_toml_value(v)}\n" for k, v in merged.items())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(body)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def test_connection(ip: str, serial: str, code: str, dev_model: str = "", printer_class=Printer) -> dict:
    """Connect to the printer and ask for its status. Never raises: the answer is {ok, message, state}."""
    try:
        fields = validate({"printer_ip": ip, "printer_serial": serial, "access_code": code, "printer_dev_model": dev_model})
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    printer = None
    try:
        printer = printer_class(fields["printer_ip"], fields["printer_serial"], fields["access_code"])
        printer.connect()
        raw = printer.snapshot_state(max_age=0, timeout=10)
        state = st.summarize(raw)["state"] or "unknown"
        message, version = f"Connected. The printer says it is {state}.", None
        if hasattr(printer, "read_firmware"):       # one small request; None when it isn't answered
            version = printer.read_firmware()
            warning = firmware_warning(printers.MODELS[fields["printer_model"]], version)
            message += f" {warning}" if warning else ""
        return {"ok": True, "state": state, "firmware": version, "message": message}
    except Exception:
        return {"ok": False, "message": CHECK_MESSAGE}
    finally:
        if printer is not None:
            try:
                printer.close()
            except Exception:
                pass


def _ask_claude(key: str) -> None:
    import anthropic
    try:
        anthropic.Anthropic(api_key=key, timeout=20, max_retries=0).messages.create(
            model="claude-haiku-5-5", max_tokens=1, messages=[{"role": "user", "content": "Hi"}])
    except anthropic.AuthenticationError as e:
        raise PermissionError(str(e)) from e


def test_key(key: str, ask=_ask_claude) -> dict:
    key = (key or "").strip()
    if not key:
        return {"ok": False, "message": "Paste a key first."}
    if not API_KEY.match(key):
        return {"ok": False, "message": "That doesn't look like an API key."}
    try:
        ask(key)
    except PermissionError:
        return {"ok": False, "message": "That key was rejected. Check it at console.anthropic.com."}
    except Exception as e:
        return {"ok": False, "message": f"Couldn't check the key: {str(e)[:120]}"}
    return {"ok": True, "message": "Key accepted."}


def environment(which=shutil.which, studio: Path = slicer.STUDIO) -> list:
    """What the service uses besides Python, and whether it is here."""
    return [
        {"name": "curl", "ok": bool(which("curl")), "for": "Listing and sending files to the printer's card (needed)"},
        {"name": "ffmpeg", "ok": bool(which("ffmpeg")), "for": "Timelapse videos and a USB webcam (optional)"},
        {"name": "Bambu Studio", "ok": Path(studio).exists(),
         "for": "Slicing models here (optional: slice in Bambu Studio and upload instead). Get it at " + slicer.STUDIO_URL},
    ]


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Set up your printer</title>
<style>
:root{--bg:#F4F4F1;--ink:#101412;--ink2:#4A4F4B;--line:#D5D6D0;--ok:#007A45;--bad:#C4281C}
@media(prefers-color-scheme:dark){:root{--bg:#0B0C0C;--ink:#ECECE6;--ink2:#A3A8A2;--line:#2C2F2D;--ok:#3BDB8B;--bad:#FF6452}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
main{max-width:560px;margin:0 auto;padding:28px 20px 64px}
h1{font-size:28px;margin:0 0 6px}h2{font-size:17px;margin:0 0 6px}p{margin:0 0 12px;color:var(--ink2)}
section{border-top:1px solid var(--line);padding:22px 0}
label{display:block;font-size:14px;font-weight:600;margin:14px 0 4px}
input,select{width:100%;min-height:48px;padding:0 16px;border:1px solid var(--line);border-radius:24px;background:none;color:var(--ink);font:inherit}
select option{color:#101412}
button{min-height:48px;padding:0 22px;border-radius:24px;border:1px solid var(--ink);background:none;color:var(--ink);font:inherit;font-weight:600;cursor:pointer}
button.solid{background:var(--ink);color:var(--bg)}button:disabled{opacity:.4;cursor:default}
.row{display:flex;gap:10px;flex-wrap:wrap;margin-top:12px}
.found{display:block;width:100%;text-align:left;margin-top:8px;border-radius:16px;padding:10px 16px;min-height:48px}
.found small{display:block;font-weight:400;color:var(--ink2)}
.msg{margin-top:10px;font-weight:600}.ok{color:var(--ok)}.bad{color:var(--bad)}
.tool{font-size:14px;color:var(--ink2)}.tool b{color:var(--ink)}
</style></head><body><main>
<h1>Set up your printer</h1>
<p>Find the printer, enter its access code, check the connection. Takes a minute. Nothing leaves this network except the optional Claude key.</p>
<p class="msg bad" id="nokey" hidden>Open the link printed in the terminal (it carries the setup key).</p>
<section><h2>1. The printer</h2>
<p>Turn the printer on and connect it to Wi-Fi first.</p>
<button id="find" type="button">Find my printer</button><div id="found"></div><p class="msg" id="findmsg"></p>
<label for="ip">Printer address</label><input id="ip" inputmode="decimal" autocomplete="off" placeholder="10.0.0.50">
<label for="serial">Serial number</label><input id="serial" autocomplete="off" placeholder="from the printer: Settings, Device">
<label for="model">Printer model</label><select id="model"><option value="A1">Bambu Lab A1</option><option value="P1S">Bambu Lab P1S (not yet tested on real hardware)</option></select>
<label for="code">Access code</label><input id="code" autocomplete="off" placeholder="from the printer: Settings, WLAN or LAN">
<div class="row"><button id="test" type="button">Test connection</button></div><p class="msg" id="testmsg"></p>
</section>
<section><h2>2. Claude watching your prints (optional)</h2>
<p>With an Anthropic API key, Claude looks at your prints and pauses one that has clearly failed. Without it the dashboard, files and controls all work and the watcher stays off. You can add the key later in config.toml.</p>
<label for="key">API key</label><input id="key" autocomplete="off" placeholder="sk-ant-...">
<div class="row"><button id="testkey" type="button">Check the key</button></div><p class="msg" id="keymsg"></p>
</section>
<section id="camsec"><h2>3. USB webcam (optional)</h2>
<p>Linux only for now. Leave empty if you only use the printer's own camera.</p>
<label for="cam">Webcam device</label><input id="cam" autocomplete="off" placeholder="/dev/video0"></section>
<section><h2>4. This computer</h2><div id="env"></div></section>
<section><div class="row"><button class="solid" id="save" type="button">Save and start</button></div><p class="msg" id="savemsg"></p></section>
<p class="tool">PrintWarden __VERSION__</p>
</main>
<script>
const $ = id => document.getElementById(id);
let KEY = new URLSearchParams(location.search).get('key');
try { if (KEY) { sessionStorage.setItem('setupkey', KEY); history.replaceState(null, '', location.pathname); } else KEY = sessionStorage.getItem('setupkey'); } catch (e) {}
if (!KEY) $('nokey').hidden = false;
const api = async (path, body) => {
  const r = await fetch(path, {method: body ? 'POST' : 'GET', headers: {'x-setup-key': KEY || '', 'content-type': 'application/json'}, body: body ? JSON.stringify(body) : undefined});
  const j = await r.json().catch(() => ({})); if (!r.ok && !j.error && !j.message) j.error = 'Request failed (' + r.status + ').'; return j;
};
const say = (id, text, ok) => { const e = $(id); e.textContent = text || ''; e.className = 'msg ' + (ok === true ? 'ok' : ok === false ? 'bad' : ''); };
const PREFIXES = __PREFIXES__;
if (__WINDOWS__) { const s = $('camsec'); s.replaceChildren(); const h = document.createElement('h2'); h.textContent = '3. USB webcam'; const p = document.createElement('p'); p.textContent = "USB webcams aren't supported on Windows yet: PrintWarden uses the printer's own camera. Nothing to do here."; const i = document.createElement('input'); i.id = 'cam'; i.hidden = true; s.append(h, p, i); }
let devModel = '';     // what the search heard the printer announce; forgotten when the serial number is typed over
const fields = () => ({printer_ip: $('ip').value, printer_serial: $('serial').value, printer_dev_model: devModel, printer_model: $('model').value, access_code: $('code').value, anthropic_api_key: $('key').value, webcam_device: $('cam').value});
$('find').onclick = async () => {
  say('findmsg', 'Looking on your network…'); $('found').replaceChildren(); $('find').disabled = true;
  const r = await api('/api/setup/find'); $('find').disabled = false;
  if (r.error) say('findmsg', r.error, false);
  else say('findmsg', r.printers.length ? '' : 'No printer found. Check it is on and on this network, or type its address below.', r.printers.length ? true : false);
  for (const p of r.printers || []) {
    const b = document.createElement('button'); b.type = 'button'; b.className = 'found';
    b.textContent = (p.name || 'Bambu printer') + ' · ' + p.ip; const s = document.createElement('small'); s.textContent = [p.model, p.serial, p.firmware].filter(Boolean).join(' · '); b.append(s);
    b.onclick = () => { devModel = p.model || ''; $('ip').value = p.ip; if (p.serial) $('serial').value = p.serial; if (p.printer_model) $('model').value = p.printer_model; $('code').focus(); };
    $('found').append(b);
  }
};
$('serial').oninput = () => { devModel = ''; const m = PREFIXES[$('serial').value.trim().slice(0, 3).toUpperCase()]; if (m) $('model').value = m; };
$('test').onclick = async () => { say('testmsg', 'Connecting…'); const f = fields(); const r = await api('/api/setup/test', f); say('testmsg', r.message || r.error, !!r.ok); };
$('testkey').onclick = async () => { say('keymsg', 'Checking…'); const r = await api('/api/setup/test-key', {anthropic_api_key: $('key').value}); say('keymsg', r.message || r.error, !!r.ok); };
$('save').onclick = async () => {
  $('save').disabled = true; say('savemsg', 'Saving…');
  const r = await api('/api/setup/save', fields());
  if (!r.ok) { say('savemsg', r.error || 'Could not save.', false); $('save').disabled = false; return; }
  say('savemsg', 'Saved. Starting the dashboard…', true);
  const wait = setInterval(async () => { try { const s = await fetch('/api/status'); const j = await s.json(); if (s.ok && 'online' in j) { clearInterval(wait); location.href = '/'; } } catch (e) {} }, 1500);
};
(async () => { if (!KEY) return; const e = await api('/api/setup/env'); for (const t of e.tools || []) { const d = document.createElement('p'); d.className = 'tool'; d.innerHTML = ''; const b = document.createElement('b'); b.textContent = t.name + ': ' + (t.ok ? 'found' : 'not found'); d.append(b, ' · ' + t.for); $('env').append(d); } })();
</script></body></html>"""


def build_app(token: str, path, find=discover.find, tester=test_connection, key_tester=test_key,
              env=environment, on_done=lambda: None, platform: str = sys.platform) -> Starlette:
    done = {"saved": False}
    lock = threading.Lock()

    def allowed(request: Request) -> bool:
        return hmac.compare_digest(request.headers.get("x-setup-key", "").encode(), token.encode())

    def guard(handler):
        async def endpoint(request: Request) -> Response:
            if not allowed(request):
                return JSONResponse({"error": "This page needs the setup key from the terminal."}, 401)
            return await handler(request)
        return endpoint

    async def page(request: Request) -> Response:
        shown = PAGE.replace("__PREFIXES__", json.dumps({m.serial_prefix: m.key for m in printers.MODELS.values()})).replace("__VERSION__", __version__)
        shown = shown.replace("__WINDOWS__", "true" if platform == "win32" else "false")    # the webcam reader is Linux-only
        return HTMLResponse(shown, headers={"Cache-Control": "no-store"})

    async def find_get(request: Request) -> Response:
        try:
            found = await run_in_threadpool(find)
            for printer in found:       # what the printer announced (its DevModel) or its serial prefix says it is
                seen = printers.detect(printer.get("model") or "", printer.get("serial") or "")
                printer["printer_model"] = seen.key if seen else ""
            return JSONResponse({"printers": found})
        except Exception as e:
            return JSONResponse({"printers": [], "error": f"The search failed: {e}"})

    async def env_get(request: Request) -> Response:
        return JSONResponse({"tools": await run_in_threadpool(env)})

    async def body_of(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            body = {}
        return body if isinstance(body, dict) else {}

    async def test_post(request: Request) -> Response:
        b = await body_of(request)
        try:
            args = [b.get("printer_ip", ""), b.get("printer_serial", ""), b.get("access_code", "")]
            if b.get("printer_dev_model"):      # what the search heard the printer announce; a tester that doesn't take it isn't given it
                args.append(str(b["printer_dev_model"]))
            got = await run_in_threadpool(tester, *args)
        except Exception as e:
            got = {"ok": False, "message": f"The test failed: {e}"}
        return JSONResponse(got)

    async def key_post(request: Request) -> Response:
        b = await body_of(request)
        try:
            got = await run_in_threadpool(key_tester, b.get("anthropic_api_key", ""))
        except Exception as e:
            got = {"ok": False, "message": f"The check failed: {e}"}
        return JSONResponse(got)

    async def save_post(request: Request) -> Response:
        b = await body_of(request)
        with lock:
            if done["saved"]:
                return JSONResponse({"error": "Setup is already finished."}, 409)
            try:
                values = validate(b)
            except ValueError as e:
                return JSONResponse({"error": str(e)}, 400)
            try:
                write_config(path, values)
            except ValueError as e:
                return JSONResponse({"error": str(e)}, 409)
            except OSError as e:
                return JSONResponse({"error": f"Couldn't write the config file: {e}"}, 500)
            done["saved"] = True
        on_done()
        return JSONResponse({"ok": True, "message": "Saved."})

    return Starlette(routes=[
        Route("/", page),
        Route("/api/setup/find", guard(find_get)),
        Route("/api/setup/env", guard(env_get)),
        Route("/api/setup/test", guard(test_post), methods=["POST"]),
        Route("/api/setup/test-key", guard(key_post), methods=["POST"]),
        Route("/api/setup/save", guard(save_post), methods=["POST"]),
    ])


def setup_port(path) -> int:
    """The port the dashboard will use after setup: the config's `dashboard_port` if there is one."""
    try:
        port = tomllib.loads(Path(path).read_text(encoding="utf-8")).get("dashboard_port")
        return port if isinstance(port, int) and 0 < port < 65536 else 8080
    except (OSError, ValueError):
        return 8080


def can_open_browser(platform: str, env, tty: bool) -> bool:
    """Open a browser only where there is a screen and a person at a terminal: not over SSH, not as a service."""
    return bool(tty) and (platform in ("win32", "darwin") or bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")))


def in_container() -> bool:
    return Path("/.dockerenv").exists() or bool(os.environ.get("PRINTWARDEN_IN_DOCKER"))


def links(lan: str, port: int, key: str, in_container: bool = False) -> list:
    """The setup links to print. A container on Docker's own network has an address nobody else can
    reach, so there localhost (on the machine running Docker) comes first."""
    found = [url(lan, port, key)]
    return [url("localhost", port, key), *found] if in_container else found


def run(path=None, port: int | None = None, host: str = "0.0.0.0", open_browser: bool = True) -> bool:
    """Serve the setup page until the config is saved. True if it was."""

    import uvicorn
    path = Path(path or config.CONFIG_PATH)
    port = port or setup_port(path)
    key = secrets.token_urlsafe(9)
    server_box: list = []
    saved = {"ok": False}

    def finished():
        saved["ok"] = True
        threading.Timer(1.5, lambda: setattr(server_box[0], "should_exit", True)).start()   # let the reply go out

    app = build_app(key, path, on_done=finished)
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    server_box.append(server)
    lan = discover.local_ip() or "localhost"
    shown = "\n".join(f"    {u}" for u in links(lan, port, key, in_container()))
    print("\nFirst-run setup starts.\n"
          "Open this link in a browser on any device on your network:\n\n"
          f"{shown}\n\n(the key in the link keeps others on the network out of the setup page)\n", flush=True)
    if open_browser and can_open_browser(sys.platform, os.environ, sys.stdout.isatty()):
        try:
            import webbrowser
            threading.Timer(1.0, lambda: webbrowser.open(url("localhost", port, key))).start()
        except Exception:
            pass
    server.run()
    return saved["ok"]
