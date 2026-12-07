"""The web dashboard: a page on the home network showing the camera, print progress and
temperatures, with pause / resume / stop / light buttons.

Looking is open to anyone on the home network. Buttons that change something need a 6-digit PIN,
which the page offers to set on first visit, like OctoPrint's first-run setup.

The PIN is only for this page, which is reachable from the home network and the tailnet. The
claude.ai connector is on the public internet, where a 6-digit PIN could be guessed in time, so
it has its own long password, set from this page once signed in and typed once in claude.ai.
"""
import asyncio
import contextlib
import hashlib
import hmac
import os
import re
import secrets
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from . import __version__, ams, backup, controls, filament, hms, library as records, preflight, printers, slicer, toolpath, watcher
from . import state as st
from .bambu import PrinterError
from .journal import plate_png, slice_facts
from .remote import check_password, hash_password

COOKIE = "printer_session"
SESSION_TTL = 30 * 86400
MAX_FAILURES = 5
MAX_LABEL_PHOTO = 10 * 1024 * 1024      # a phone photo of a spool label
LOCKOUT_SECONDS = 900
MIN_PASSWORD = 12


def normalize_public_url(url: str) -> str:
    """The address as the connector's host check compares it (exactly, on the netloc): lowercase scheme and host,
    and no explicit :443, which a browser never sends. Call it on an address public_url_problem accepted."""
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port not in (None, 443) else ""
    return f"{parts.scheme.lower()}://{host}{port}"


def public_url_problem(url: str) -> str | None:
    """Why `url` can't be the connector's public address (the one the Funnel or tunnel gives), or None if it can:
    https, a host name, no slash at the end and no /mcp (that is added in Claude), nothing else."""
    from urllib.parse import urlsplit
    if not url:
        return "Paste the https address first."
    if any(c in url for c in ' "\\\t\r\n') or url != url.strip():
        return "That address has spaces or quotes in it."
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port
    except ValueError:
        return "That doesn't look like an address."
    if parts.scheme != "https" or not host:
        return "It must start with https:// (the Tailscale Funnel address does)."
    if parts.username or parts.password or parts.query or parts.fragment:
        return "Only the address itself: no login, ? or # part."
    if parts.path == "/":
        return "Remove the slash at the end."
    if parts.path:
        return "Only the address, without a path: leave off /mcp, it is added in Claude."
    return None
PIN = re.compile(r"\d{6}")
NO_FILE = "No sliced file for this job yet."
BED_CHECK_SECONDS = 180     # how long a bed photo the owner confirmed stays good for starting
FILES_SECONDS = 20          # the SD card's file list is reused this long


def pin_problem(pin: str) -> str:
    """Why this PIN is not acceptable, or "" if it is."""
    if not PIN.fullmatch(pin):
        return "The PIN must be exactly 6 digits."
    if len(set(pin)) == 1 or pin in "0123456789012345" or pin in "9876543210987654":
        return "That PIN is too easy to guess. Pick another."
    return ""
PAGE = Path(__file__).with_name("dashboard.html")
STATIC = Path(__file__).with_name("static")


class Auth:
    """PIN check and signed session cookies. The cookie is `expiry.signature`; the signature
    covers the current PIN hash, so changing the PIN signs everyone out."""

    def __init__(self, get_hash, set_hash, secret: bytes, now=time.time):
        self.get_hash, self.set_hash, self.secret, self.now = get_hash, set_hash, secret, now
        self.failures: list[float] = []
        self.locked_until = 0.0
        self._attempt = threading.Lock()      # one guess at a time: parallel ones must not outrun the lockout

    def _sign(self, expiry: int) -> str:
        return hmac.new(self.secret, f"{expiry}|{self.get_hash()}".encode(), hashlib.sha256).hexdigest()

    def make_cookie(self) -> str:
        expiry = int(self.now()) + SESSION_TTL
        return f"{expiry}.{self._sign(expiry)}"

    def valid(self, cookie: str | None) -> bool:
        if not cookie or not self.get_hash():
            return False
        expiry, _, signature = cookie.partition(".")
        if not expiry.isdigit() or int(expiry) < self.now():
            return False
        return hmac.compare_digest(signature, self._sign(int(expiry)))

    def locked(self) -> bool:
        return self.now() < self.locked_until

    def login(self, password: str) -> bool:
        with self._attempt:
            if self.locked() or not self.get_hash():
                return False
            if check_password(password, self.get_hash()):
                self.failures = []
                return True
            now = self.now()
            self.failures = [t for t in self.failures if t > now - LOCKOUT_SECONDS] + [now]
            if len(self.failures) >= MAX_FAILURES:
                self.locked_until, self.failures = now + LOCKOUT_SECONDS, []
            return False


class History:
    """Temperatures for the chart: one sample every few seconds, the last hour kept in memory."""

    def __init__(self, printer, every: float = 5.0, keep: int = 720):
        self.printer, self.every = printer, every
        self.samples: deque = deque(maxlen=keep)

    def sample(self) -> None:
        s = self.printer.state
        if "nozzle_temper" in s:
            self.samples.append([int(time.time()), s.get("nozzle_temper"), s.get("nozzle_target_temper"),
                                 s.get("bed_temper"), s.get("bed_target_temper")])

    def start(self) -> None:
        def loop():
            while True:
                self.sample()
                time.sleep(self.every)
        threading.Thread(target=loop, daemon=True).start()


def build_app(printer, feeds: dict, auth: Auth, history: History, connector_ready=lambda: False,
              set_connector_hash=lambda h: None, watch=None, toolpaths=None, journal=None,
              list_files=None, start_print=None, download=None, work: Path | None = None,
              library=None, push=None, tools: dict | None = None, secure_url: str = "",
              verdicts=None, health=None, restart=lambda: None, bed_judge=None, makerworld=None, label_reader=None,
              public_url=lambda: "", set_public_url=lambda url: None) -> Starlette:
    """`feeds` maps a camera name ("printer", "webcam") to its CameraFeed. `connector_ready` says
    whether the claude.ai connector has its password; `set_connector_hash` stores a new one.
    `journal` keeps history and pictures; `list_files()` and `start_print(name, bed_is_clear)` are
    the connector's own tools (same checks); `download(remote, local)` copies a file off the card
    for its thumbnail; `work` is the data folder (sliced/ for local copies, thumbs/ for the cache).
    `bed_judge(frames)` looks at the cameras' pictures and says whether the bed is empty (a
    watcher.BedVerdict, or None); a start the camera is sure is not on an empty bed needs an override.
    `restart()` restarts the service (after a restore, which replaces what it holds in memory).
    `public_url()` is the connector's saved public address and `set_public_url(url)` stores a new one (restart() follows).
    `health` (health.Health) says whether the printer, cameras and watcher are working.
    `verdicts` is the verdict database (verdicts.VerdictDB): looks carry its id and the owner's
    right/wrong label. `secure_url` is the dashboard's HTTPS address (config `secure_url`), which phones need for
    notifications; the page shows it when it is opened at the plain one.
    `label_reader(photo)` reads a filament spool label photo into facts (judges.make_label), or is None
    when the judge is off; the owner then fills the form by hand.
    `makerworld` (makerworld.SignIn) is the owner's MakerWorld sign-in: the PIN-protected box in Settings.
    `library` holds spools, reminders, the queue and settings; `push` the Web Push devices; `tools`
    the connector's tools by name (fetch_model, slice_model, send_to_printer, ...)."""
    tools = tools or {}
    sliced_paths: dict = {}         # sliced file name -> Toolpaths, for the preview before sending
    bed_checks: dict = {}           # token -> (time issued, bed photo file)
    distrust: set = set()           # names whose file on the card may no longer be the server's own copy
    files_cache = {"at": 0.0, "list": None}
    start_lock, thumb_lock = threading.Lock(), threading.Lock()
    def signed_in(request: Request) -> bool:
        return auth.valid(request.cookies.get(COOKIE))

    def guard(request: Request) -> Response | None:
        """Changes need a session and a header a cross-site form can't send (CSRF)."""
        if request.headers.get("x-requested-with") != "dashboard":
            return JSONResponse({"error": "Bad request."}, 400)
        if not signed_in(request):
            return JSONResponse({"error": "Sign in first."}, 401)
        return None

    def session_response(body: dict) -> JSONResponse:
        response = JSONResponse(body)
        response.set_cookie(COOKIE, auth.make_cookie(), max_age=SESSION_TTL, httponly=True,
                            samesite="strict")
        return response

    async def page(request: Request) -> Response:
        # no-store: a home-screen web app otherwise keeps showing an old copy. /static/ files are
        # cached for a week instead, so a changed static file needs a new name.
        shown = PAGE.read_text(encoding="utf-8").replace("__PRINTER__", getattr(printer, "model", printers.A1).key)
        shown = shown.replace("__VERSION__", __version__)
        return HTMLResponse(shown, headers={"Cache-Control": "no-store"})

    async def status(request: Request) -> Response:
        who = {"pin_set": bool(auth.get_hash()), "signed_in": signed_in(request),
               "connector_ready": bool(connector_ready())}
        if who["signed_in"]:
            who["public_url"] = public_url() or ""
        try:
            raw = await run_in_threadpool(printer.snapshot_state)
        except PrinterError as e:
            return JSONResponse({"online": False, "error": str(e), "auth": who, "cameras": list(feeds)})
        model = getattr(printer, "model", printers.A1)
        summary = st.summarize(raw, model)           # "ams" is None for a model that takes no AMS: display and start agree
        summary["wifi_signal"] = raw.get("wifi_signal")
        summary["printer_model"], summary["flow_calibration"] = model.key, model.flow_calibration
        # seconds rather than a time of day, so the page needs no clock agreement with this machine
        summary["seconds_into_layer"] = printer.seconds_into_layer()
        summary["fan_percent"] = controls.fan_percent(raw)
        summary["alerts_info"] = [hms.explain(c) for c in summary.get("alerts") or []]
        summary["error_info"] = hms.explain(summary.get("print_error_code"))
        return JSONResponse({"online": True, "status": summary, "auth": who, "cameras": list(feeds)})

    async def send_cached(request: Request, found) -> Response:
        """A toolpath body with its ETag; 304 if the browser already has it, gzip if it takes it.
        (Not GZipMiddleware: that would buffer the endless camera stream.)"""
        etag, plain, zipped = found
        headers = {"ETag": etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        if "gzip" in request.headers.get("accept-encoding", ""):
            return Response(zipped, media_type="application/json", headers={**headers, "Content-Encoding": "gzip"})
        return Response(plain, media_type="application/json", headers=headers)

    async def toolpath_shell(request: Request) -> Response:
        found = await run_in_threadpool(toolpaths.shell_bytes) if toolpaths else None
        if found is None:
            return JSONResponse({"error": NO_FILE}, 404)
        return await send_cached(request, found)

    async def toolpath_layer(request: Request) -> Response:
        n = request.path_params["n"]
        found = await run_in_threadpool(toolpaths.layer_bytes, n) if toolpaths else None
        if found is None:
            if toolpaths and await run_in_threadpool(toolpaths.layer_count) is not None:
                return JSONResponse({"error": f"There is no layer {n} in this job."}, 404)
            return JSONResponse({"error": NO_FILE}, 404)
        return await send_cached(request, found)

    async def static_file(request: Request) -> Response:
        """Web fonts and the like. Only a plain file name in the static folder, never a path."""
        name = request.path_params["name"]
        file = STATIC / name
        if name != Path(name).name or name.startswith(".") or not file.is_file():
            return JSONResponse({"error": "Not found."}, 404)
        # Python's own type table has no .woff2 (the host's /etc/mime.types may or may not)
        return FileResponse(file, media_type="font/woff2" if file.suffix == ".woff2" else None,
                            headers={"Cache-Control": "public, max-age=604800"})

    async def health_get(request: Request) -> Response:
        if health is None:
            return JSONResponse({"level": "ok", "summary": "", "missing": True})
        return JSONResponse(await run_in_threadpool(health.snapshot))

    async def backup_get(request: Request) -> Response:
        """A zip of the settings, history and verdicts; ?pictures=1 adds the photos. Signed in only."""
        if not signed_in(request):
            return JSONResponse({"error": "Sign in first."}, 401)
        if work is None:
            return JSONResponse({"error": "Not available."}, 404)
        pictures = request.query_params.get("pictures") == "1"
        path = await run_in_threadpool(backup.create, work, pictures)
        name = "printwarden-backup-" + time.strftime("%Y%m%d") + ("-with-pictures" if pictures else "") + ".zip"
        return FileResponse(path, media_type="application/zip", filename=name,
                            background=BackgroundTask(lambda: path.unlink(missing_ok=True)))

    async def restore_post(request: Request) -> Response:
        """The backup zip is the request body. Replaces settings, history and verdicts, then the
        service restarts. Never while a print is on: the restart would interrupt the watcher."""
        denied = guard(request)
        if denied:
            return denied
        if work is None:
            return JSONResponse({"error": "Not available."}, 404)
        def idle() -> None:
            """Raises backup.Refused if a print is on, or if the printer can't be reached to tell."""
            try:
                busy = st.summarize(printer.snapshot_state())["printing"]
            except PrinterError:
                busy = True                  # can't tell whether a print is on: don't restart blind
            if busy:
                raise backup.Refused("A print is on, or the printer can't be reached to check: restore when it "
                                     "is idle, because the service restarts.")
        try:
            await run_in_threadpool(idle)
        except backup.Refused as e:
            return JSONResponse({"error": str(e)}, 409)
        fd, name = tempfile.mkstemp(dir=work, prefix=".restore-upload-", suffix=".zip")
        os.close(fd)
        upload, size = Path(name), 0
        try:
            with upload.open("wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > backup.MAX_RESTORE_BYTES:
                        raise ValueError("That file is too large to be a backup.")
                    f.write(chunk)
            # `idle` runs again just before any file is replaced: a print may have started during the upload
            info = await run_in_threadpool(lambda: backup.restore(upload, work, before_apply=idle))
        except backup.Refused as e:
            return JSONResponse({"error": str(e)}, 409)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 400)
        finally:
            upload.unlink(missing_ok=True)
        restart()
        return JSONResponse({"ok": True, "message": f"Restored {info['jobs']} jobs"
                             + (f" and {info['looks']} looks" if info["looks"] else "")
                             + ". The service is restarting: this page reloads in a few seconds.", **info})

    async def scorecard_get(request: Request) -> Response:
        if verdicts is None:
            return JSONResponse({"missing": True})
        return JSONResponse(await run_in_threadpool(verdicts.scorecard))

    async def watcher_get(request: Request) -> Response:
        return JSONResponse(watch.status() if watch else {"enabled": False, "missing": True})

    async def watcher_set(request: Request) -> Response:
        denied = guard(request)
        if denied:
            return denied
        if watch is None:
            return JSONResponse({"error": "The watcher isn't running."}, 404)
        watch.enabled = bool((await request.json()).get("enabled"))
        watch.log("setting", f"Watcher switched {'on' if watch.enabled else 'off'} from the dashboard.")
        return JSONResponse({"ok": True, "message": f"Watcher {'on' if watch.enabled else 'off'}."})

    async def watcher_check(request: Request) -> Response:
        """Check now: ask the watcher for a look at once. Nothing else changes: the usual rules apply."""
        denied = guard(request)
        if denied:
            return denied
        if watch is None:
            return JSONResponse({"error": "The watcher isn't running."}, 404)
        if not watch.request_look():
            return JSONResponse({"error": "Nothing to check: no print is running, or the watcher is off "
                                          "or has no judge set up."}, 409)
        return JSONResponse({"ok": True, "message": "Asked the watcher to look now. The result appears here in a few seconds."})

    async def history_get(request: Request) -> Response:
        if journal is None:
            return JSONResponse({"jobs": [], "current": None})
        return JSONResponse(journal.history())

    async def looks_get(request: Request) -> Response:
        if journal is None:
            return JSONResponse([])
        looks = journal.timeline(list(watch.events) if watch else [])
        if verdicts is not None:
            labels = await run_in_threadpool(verdicts.labels, [l["id"] for l in looks if l.get("id") is not None])
            for l in looks:
                if l.get("id") is not None:
                    l["label"] = labels.get(l["id"])
        return JSONResponse(looks)

    async def look_label(request: Request) -> Response:
        """The owner's verdict on the watcher's verdict: {"label": "right" | "wrong" | "unsure" |
        null, "note": "..."}."""
        denied = guard(request)
        if denied:
            return denied
        if verdicts is None:
            return JSONResponse({"error": "The verdict database isn't running."}, 404)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        try:
            await run_in_threadpool(verdicts.label, request.path_params["id"], body.get("label"),
                                    str(body.get("note") or ""))
        except KeyError:
            return JSONResponse({"error": "No such look."}, 404)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 400)
        return JSONResponse({"ok": True, "message": "Thanks, noted."})

    async def journal_media(request: Request) -> Response:
        file = journal.media_file(request.path_params["name"]) if journal else None
        if file is None:
            return JSONResponse({"error": "Not found."}, 404)
        # every stored picture has a name of its own, so it never changes
        return FileResponse(file, headers={"Cache-Control": "public, max-age=604800, immutable"})

    def card_files() -> list:
        if time.time() - files_cache["at"] > FILES_SECONDS or files_cache["list"] is None:
            found = list_files()
            if isinstance(found, str):          # the tool reports a failure as text
                raise PrinterError(found.removeprefix("Failed: "))
            files_cache.update(at=time.time(), list=found)
        return files_cache["list"]

    async def files_get(request: Request) -> Response:
        if list_files is None:
            return JSONResponse({"error": "Not available."}, 404)
        try:
            return JSONResponse(await run_in_threadpool(card_files))
        except PrinterError as e:
            return JSONResponse({"error": str(e)}, 502)

    def thumbnail(name: str) -> bytes | None:
        """The plate picture of a file on the card: from the server's own sliced copy when it has
        one, else downloaded once and kept in data/thumbs/."""
        local = work / "sliced" / name if work else None
        if local is not None and local.is_file() and name not in distrust:
            return plate_png(local)
        if download is None or work is None:
            return None
        cache = work / "thumbs" / (hashlib.sha1(name.encode()).hexdigest() + ".png")
        if cache.is_file():
            return cache.read_bytes() or None    # an empty file: the 3mf has no picture
        with thumb_lock:                          # one transfer at a time on the printer's FTP
            if cache.is_file():
                return cache.read_bytes() or None
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".3mf")
            try:
                download(name, tmp)
                png = plate_png(tmp)
            finally:
                tmp.unlink(missing_ok=True)
            cache.write_bytes(png or b"")
            return png

    async def file_thumb(request: Request) -> Response:
        name = request.query_params.get("name", "")
        if list_files is None:
            return JSONResponse({"error": "Not available."}, 404)
        try:
            names = {f["name"] for f in await run_in_threadpool(card_files)}
            if name not in names:                # only files the card lists, never any path
                return JSONResponse({"error": "No such file."}, 404)
            png = await run_in_threadpool(thumbnail, name)
        except PrinterError as e:
            return JSONResponse({"error": str(e)}, 502)
        if not png:
            return JSONResponse({"error": "This file has no preview picture."}, 404)
        return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})

    async def bed_check(request: Request) -> Response:
        """Fresh pictures of the bed for the owner to look at before starting. The token they
        get must come back with the start, within a few minutes."""
        denied = guard(request)
        if denied:
            return denied
        photos, frames = [], {}
        for name, feed in feeds.items():
            try:
                data = await run_in_threadpool(feed.frame, 3.0)
            except Exception:
                continue
            frames[name] = data
            photos.append({"camera": name, "file": journal.record_bed(data) if journal else None})
        if not photos:
            return JSONResponse({"error": "No camera picture right now, so the bed can't be checked."}, 503)
        now = time.time()
        for t in [t for t, (at, *_) in bed_checks.items() if now - at > BED_CHECK_SECONDS]:
            del bed_checks[t]
        seen = None                          # what the camera thinks: advice for the owner, never a hard stop
        if bed_judge is not None and frames:
            seen = await run_in_threadpool(watcher.with_timeout, bed_judge, frames, watcher.BED_JUDGE_SECONDS)
        now = time.time()                    # the photo's age counts from when the owner can see it
        token = secrets.token_urlsafe(16)
        kept = next((p["file"] for p in photos if p["camera"] == "webcam"), photos[0]["file"])
        bed_checks[token] = (now, kept, seen)
        camera = None if seen is None else {"empty": seen.empty, "confidence": round(seen.confidence, 2), "what": seen.what}
        return JSONResponse({"token": token, "photos": photos, "valid_seconds": BED_CHECK_SECONDS, "camera_check": camera})

    async def start(request: Request) -> Response:
        denied = guard(request)
        if denied:
            return denied
        if start_print is None:
            return JSONResponse({"error": "Starting prints isn't available here."}, 404)
        body = await request.json()
        filename, token = str(body.get("filename", "")), str(body.get("token", ""))
        if body.get("bed_is_clear") is not True:
            return JSONResponse({"error": "Confirm the bed is empty first."}, 400)
        issued = bed_checks.pop(token, None)      # each bed check starts one print at most
        if issued is None or time.time() - issued[0] > BED_CHECK_SECONDS:
            return JSONResponse({"error": "That bed photo is too old. Look at a fresh one."}, 409)
        seen = issued[2] if len(issued) > 2 else None
        if (seen is not None and not seen.empty and seen.confidence >= watcher.BED_BLOCK_CONFIDENCE
                and body.get("bed_override") is not True):
            return JSONResponse({"error": f"The camera thinks something is on the bed ({seen.what or 'something'}). "
                                           "Clear it and take a new photo, or confirm that it is empty and start anyway."}, 409)
        slots = body.get("slots")
        if slots is not None and not (isinstance(slots, list) and 0 < len(slots) <= 8
                                      and all(isinstance(x, str) and len(x) <= 8 for x in slots)):
            return JSONResponse({"error": "slots must be a list of slot names, one per filament (such as [\"A1\", \"A2\"])."}, 400)
        if not start_lock.acquire(blocking=False):
            return JSONResponse({"error": "A start is already under way."}, 409)
        try:
            files_cache["at"] = 0.0
            options = {"bed_leveling": body.get("bed_leveling") is not False,       # on unless the owner turned it off
                       "flow_calibration": body.get("flow_calibration") is True,
                       "timelapse": body.get("timelapse") is True}
            if slots is not None:
                options["slots"] = slots
            result = await run_in_threadpool(lambda: start_print(filename, True, **options))
            used = getattr(start_print, "slots_used", None)
            used = (used(filename) if used else None) or slots     # what the start really used, else what was asked for
        finally:
            start_lock.release()
        if result.startswith("Started"):
            if journal and issued[1]:
                journal.started_with(issued[1])
            if library is not None:
                library.started(filename, slots=used) if used else library.started(filename)
            return JSONResponse({"ok": True, "message": result})
        return JSONResponse({"error": result}, 422)

    # ---------- jobs: one in full, its timelapse ----------
    async def job_get(request: Request) -> Response:
        found = journal.job(request.path_params["id"]) if journal else None
        if found is None:
            return JSONResponse({"error": "No such job."}, 404)
        if library is not None:
            found["cost"] = library.job_cost(found)
        return JSONResponse(found)

    async def job_timelapse(request: Request) -> Response:
        if journal is None:
            return JSONResponse({"error": "No such job."}, 404)
        video = await run_in_threadpool(journal.timelapse, request.path_params["id"])
        if video is None:
            return JSONResponse({"error": "Not enough frames for a timelapse (or no video encoder)."}, 404)
        name = f"timelapse-{request.path_params['id']}.mp4"
        return FileResponse(video, media_type="video/mp4", filename=name if "download" in request.query_params else None,
                            headers={"Cache-Control": "private, max-age=600"})

    async def timelapse_delete(request: Request) -> Response:
        denied = guard(request)
        if denied:
            return denied
        if journal is None or not await run_in_threadpool(journal.delete_timelapse, request.path_params["id"]):
            return JSONResponse({"error": "No such finished job."}, 404)
        return JSONResponse({"ok": True, "message": "Timelapse deleted."})

    # ---------- the owner's records ----------
    def jobs_list() -> list:
        return journal.history()["jobs"] if journal else []

    async def library_get(request: Request) -> Response:
        if library is None:
            return JSONResponse({"error": "Not available."}, 404)
        return JSONResponse(library.view(jobs_list()))

    def change(run):
        """A guarded POST whose body goes to `run(body)`, which returns the message to show."""
        async def endpoint(request: Request) -> Response:
            denied = guard(request)
            if denied:
                return denied
            try:
                body = await request.json()
            except ValueError:
                body = {}
            if not isinstance(body, dict):
                return JSONResponse({"error": "Bad request."}, 400)
            try:
                message = await run_in_threadpool(run, body)
            except (PrinterError, ValueError) as e:
                return JSONResponse({"error": str(e)}, 400 if isinstance(e, ValueError) else 502)
            return JSONResponse({"ok": True, "message": message})
        return endpoint

    def need(thing, what="Not available."):
        if thing is None:
            raise PrinterError(what)
        return thing

    def changed_on_card(*names: str) -> None:
        """These names may now be different files on the card: the server's own sliced copy must not
        stand in for them (preflight) or for their picture."""
        forget = getattr(tools.get("send_to_printer"), "forget_sent", None)
        if forget:
            forget(*names)
        distrust.update(names)
        for name in names:
            (work / "thumbs" / (hashlib.sha1(name.encode()).hexdigest() + ".png")).unlink(missing_ok=True) if work else None
        files_cache["list"] = None            # the Files page lists the card again

    def file_op(run, *names):
        """Run a change to the card's files, never while a print is being started from here."""
        if not start_lock.acquire(blocking=False):
            raise PrinterError("A print start is under way: try again in a moment.")
        try:
            return run()
        finally:
            start_lock.release()
            changed_on_card(*names)           # whatever happened, the card may have changed

    def file_delete(body: dict) -> str:
        name = str(body.get("name") or "")
        return file_op(lambda: controls.delete_file(printer, name), name)

    def file_rename(body: dict) -> str:
        old, new = str(body.get("name") or ""), str(body.get("new") or "")
        return file_op(lambda: controls.rename_file(printer, old, new), old, new)

    def queue_change(body: dict) -> str:
        card = [f["name"] for f in card_files()] if body.get("action") == "add" and list_files else None
        return need(library).queue_change(body, card)

    def maintenance(body: dict) -> str:
        lib = need(library)
        return lib.task(body, lib.view(jobs_list())["hours"])

    # ---------- printer controls ----------
    def tool(name: str):
        fn = tools.get(name)
        if fn is None:
            raise PrinterError("Not available here.")
        return fn

    def text_result(result) -> str:
        """The tools report failure as text starting "Failed:"; here that becomes an error."""
        if isinstance(result, str) and result.startswith(("Failed", "Not started")):
            raise PrinterError(result.removeprefix("Failed: "))
        return result

    # ---------- new jobs: models, slicing, sending ----------
    async def models_get(request: Request) -> Response:
        if "list_models" not in tools:
            return JSONResponse({"error": "Not available."}, 404)
        found = await run_in_threadpool(tools["list_models"])
        profiles = await run_in_threadpool(tools["list_print_profiles"]) if "list_print_profiles" in tools else {}
        return JSONResponse({**found, "profiles": profiles})

    async def model_upload(request: Request) -> Response:
        """The file itself is the request body (no form), name in ?name=. Capped like a download."""
        denied = guard(request)
        if denied:
            return denied
        if work is None:
            return JSONResponse({"error": "Not available."}, 404)
        from .models import MAX_BYTES
        try:
            name = slicer.safe_name(request.query_params.get("name", ""))
        except PrinterError as e:
            return JSONResponse({"error": str(e)}, 400)
        if not name.lower().endswith(slicer.MODEL_TYPES):
            return JSONResponse({"error": f"Upload one of {', '.join(slicer.MODEL_TYPES)}."}, 400)
        folder = work / "models"
        folder.mkdir(parents=True, exist_ok=True)
        part, size = folder / f".{name}.part", 0
        try:
            with part.open("wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ValueError(f"That file is over {MAX_BYTES // 1024 // 1024} MB.")
                    f.write(chunk)
            if size == 0:
                raise ValueError("The file was empty.")
            part.replace(folder / name)
        except ValueError as e:
            part.unlink(missing_ok=True)
            return JSONResponse({"error": str(e)}, 400)
        return JSONResponse({"ok": True, "message": f"Uploaded {name}.", "name": name})

    async def spool_scan(request: Request) -> Response:
        """A photo of a spool label is the request body; the answer is a draft for the owner to check, which
        saves nothing."""
        denied = guard(request)
        if denied:
            return denied
        if label_reader is None:
            return JSONResponse({"error": "No label reader: the watcher's judge is off, fill the form by hand."}, 400)
        photo, size = bytearray(), 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_LABEL_PHOTO:
                return JSONResponse({"error": f"That photo is over {MAX_LABEL_PHOTO // 1024 // 1024} MB."}, 400)
            photo += chunk
        if not photo.startswith((b"\xff\xd8", b"\x89PNG")):
            return JSONResponse({"error": "Send a JPEG or PNG photo of the label."}, 400)
        try:
            facts = await run_in_threadpool(label_reader, bytes(photo))
        except Exception as e:      # a model or network failure: the form can still be filled by hand
            return JSONResponse({"error": f"Couldn't read the label ({str(e)[:120] or type(e).__name__}). "
                                          "Try again or fill the form by hand."}, 502)
        if not facts:
            return JSONResponse({"error": "The label reader had no answer for this photo. Try a clearer one or "
                                          "fill the form by hand."}, 502)
        try:
            return JSONResponse({"draft": filament.normalise(facts)})
        except PrinterError as e:
            return JSONResponse({"error": str(e)}, 422)

    def slot_of(body: dict) -> str:
        """The slot a spool route names ("Ext" when it names none); a name that isn't a slot is the caller's mistake."""
        try:
            return records.slot_label(body.get("slot") or "Ext")
        except PrinterError as e:
            raise ValueError(str(e)) from None

    def spool_add(body: dict) -> str:
        return filament.add_spool(need(library), printer, body, loaded=bool(body.get("loaded")),
                                  set_printer=bool(body.get("set_printer")), slot=slot_of(body))

    def slice_it(body: dict) -> dict:
        args = {k: body[k] for k in ("model", "filament", "quality", "supports", "infill_percent", "wall_loops",
                                     "brim", "auto_orient", "scale", "bed_type") if k in body}
        result = tool("slice_model")(**args)
        if isinstance(result, str):
            text_result(result)
        if library is not None and result.get("grams") is not None:
            result["spool_warning"] = library.spool_warning(result.get("grams"))
            result["cost"] = library.job_cost({"id": "", "grams": result["grams"], "ended": None})
        return result

    async def slice_post(request: Request) -> Response:
        denied = guard(request)
        if denied:
            return denied
        body = await request.json()
        if not start_lock.acquire(blocking=False):
            return JSONResponse({"error": "Something else is being sliced or started. Try again in a moment."}, 409)
        try:
            result = await run_in_threadpool(slice_it, body if isinstance(body, dict) else {})
        except (PrinterError, TypeError) as e:
            return JSONResponse({"error": str(e)}, 422)
        finally:
            start_lock.release()
        return JSONResponse({"ok": True, **result})

    @contextlib.contextmanager
    def plan_source(name: str):
        """A local copy of a file on the card to read its filaments from: the server's own sliced copy while it is
        the one on the card, otherwise one download (as start_print's checks make)."""
        local = work / "sliced" / name if work else None
        if local is not None and local.is_file() and name not in distrust:
            yield local
            return
        if download is None or work is None:
            raise PrinterError("This server can't read that file.")
        scratch = work / "preflight"
        scratch.mkdir(parents=True, exist_ok=True)
        with thumb_lock, tempfile.TemporaryDirectory(dir=scratch) as tmp:      # one transfer at a time on the printer's FTP
            copy = Path(tmp) / "job.gcode.3mf"
            download(name, copy)
            yield copy

    def plan_of(name: str) -> dict:
        model = getattr(printer, "model", printers.A1)
        plate = int(m.group(1)) if (m := re.search(r"-plate(\d+)\.gcode\.3mf$", name)) else 1
        state = printer.snapshot_state(max_age=5)
        with plan_source(name) as path:
            used, count = preflight.plate_filaments(path, plate)     # as start_print reads them: the same colours and count
        if not used:
            raise ValueError(f"{name} doesn't say which filaments it uses, so they can't be mapped to slots.")
        chosen = ams.choose(used, state, model, None, count)
        attached = bool(model.ams and st.has_ams(state))
        return {"ams": attached,
                "filaments": [{"index": f.index, "type": f.type, "color": f.color, "grams": f.grams} for f in used],
                "slots": st.ams_slots(state) if attached else [],
                "auto": {"ok": chosen.ok, "slots": chosen.slots if chosen.ok else None, "problems": chosen.problems,
                         "notes": chosen.notes, "candidates": {str(i): v for i, v in chosen.candidates.items()}}}

    async def ams_plan(request: Request) -> Response:
        name = request.query_params.get("name", "")
        try:
            clean = slicer.safe_name(name) if name else ""
        except PrinterError:
            clean = ""
        if not clean or clean != name or not name.lower().endswith(st.SLICED):
            return JSONResponse({"error": "Name a sliced file on the printer (a .gcode.3mf)."}, 400)
        try:
            return JSONResponse(await run_in_threadpool(plan_of, name))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 422)
        except PrinterError as e:
            return JSONResponse({"error": str(e)}, 502)

    def sliced_file(request: Request) -> Path | None:
        if work is None:
            return None
        try:
            name = slicer.safe_name(request.query_params.get("name", ""))
        except PrinterError:
            return None
        file = work / "sliced" / name
        return file if name.endswith(".gcode.3mf") and file.is_file() else None

    async def sliced_info(request: Request) -> Response:
        file = sliced_file(request)
        if file is None:
            return JSONResponse({"error": "No such sliced file."}, 404)
        facts = await run_in_threadpool(slice_facts, file)
        if library is not None:
            facts["spool_warning"] = library.spool_warning(facts.get("grams"))
            facts["cost"] = library.job_cost({"id": "", "grams": facts.get("grams"), "ended": None})
        return JSONResponse({"name": file.name, **facts})

    async def sliced_thumb(request: Request) -> Response:
        file = sliced_file(request)
        png = await run_in_threadpool(plate_png, file) if file else None
        if not png:
            return JSONResponse({"error": "No preview picture."}, 404)
        return Response(png, media_type="image/png", headers={"Cache-Control": "no-cache"})

    def preview_paths(file: Path):
        tp = sliced_paths.get(file.name)
        if tp is None:
            if len(sliced_paths) >= 4:
                sliced_paths.pop(next(iter(sliced_paths)))
            tp = sliced_paths[file.name] = toolpath.Toolpaths(file)
        return tp

    async def sliced_shell(request: Request) -> Response:
        file = sliced_file(request)
        found = await run_in_threadpool(preview_paths(file).shell_bytes) if file else None
        if found is None:
            return JSONResponse({"error": "No toolpath in that file."}, 404)
        return await send_cached(request, found)

    async def sliced_layer(request: Request) -> Response:
        file = sliced_file(request)
        found = await run_in_threadpool(preview_paths(file).layer_bytes, request.path_params["n"]) if file else None
        if found is None:
            return JSONResponse({"error": "No such layer."}, 404)
        return await send_cached(request, found)

    def send_it(body: dict) -> str:
        files_cache["at"] = 0.0
        return text_result(tool("send_to_printer")(str(body.get("sliced_file", ""))))

    # ---------- notifications ----------
    async def push_key(request: Request) -> Response:
        if push is None:
            return JSONResponse({"error": "Not available."}, 404)
        return JSONResponse({"key": push.public, "secure_url": secure_url})

    def push_change(body: dict) -> str:
        p = need(push)
        sub = body.get("subscription") or {}
        if body.get("action") == "off":
            return p.unsubscribe(str(sub.get("endpoint", "")))
        if body.get("action") == "test":
            if not p.find(str(sub.get("endpoint", ""))):
                raise ValueError("This device isn't signed up for notifications.")
            p.send_one(str(sub["endpoint"]), "Test from your printer", "Notifications work on this device.")
            return "Test sent."
        return p.subscribe(sub, body.get("kinds"), body.get("label", ""))

    async def push_state(request: Request) -> Response:
        """Whether this device's subscription (by endpoint) is known, and for which kinds."""
        if push is None:
            return JSONResponse({"error": "Not available."}, 404)
        found = push.find(request.query_params.get("endpoint", ""))
        return JSONResponse({"subscribed": bool(found), "kinds": found["kinds"] if found else []})

    async def service_worker(request: Request) -> Response:
        # at the root so it may control the whole page; never cached, so a new one takes over
        return FileResponse(STATIC / "sw.js", media_type="text/javascript",
                            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

    async def temps(request: Request) -> Response:
        return JSONResponse(list(history.samples))

    async def camera_jpg(request: Request) -> Response:
        feed = feeds.get(request.path_params["name"])
        if feed is None:
            return JSONResponse({"error": "No such camera."}, 404)
        try:
            data = await run_in_threadpool(feed.frame)
        except PrinterError as e:
            return JSONResponse({"error": str(e)}, 503)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    async def camera_mjpg(request: Request) -> Response:
        feed = feeds.get(request.path_params["name"])
        if feed is None:
            return JSONResponse({"error": "No such camera."}, 404)

        async def frames():
            last = -1
            while not await request.is_disconnected():
                data, seq = feed.peek()
                if data is not None and seq != last:
                    last = seq
                    yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                           + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n")
                await asyncio.sleep(0.2)
        return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame",
                                 headers={"Cache-Control": "no-store"})

    async def set_pin(request: Request) -> Response:
        if request.headers.get("x-requested-with") != "dashboard":
            return JSONResponse({"error": "Bad request."}, 400)
        if auth.get_hash():  # first-run only; afterwards it is reset in the server's config.toml
            return JSONResponse({"error": "A PIN is already set."}, 403)
        pin = str((await request.json()).get("pin", ""))
        if pin_problem(pin):
            return JSONResponse({"error": pin_problem(pin)}, 400)
        auth.set_hash(await run_in_threadpool(hash_password, pin))
        return session_response({"ok": True})

    def busy() -> bool:
        try:
            return bool(st.summarize(printer.snapshot_state())["printing"])
        except PrinterError:
            return True

    async def connector_address(request: Request) -> Response:
        denied = guard(request)
        if denied:
            return denied
        url = str((await request.json()).get("public_url", ""))
        problem = public_url_problem(url)
        if problem:
            return JSONResponse({"error": problem}, 400)
        if await run_in_threadpool(busy):      # saving restarts the service, which would blind the watcher
            return JSONResponse({"error": "A print is on, or the printer can't be reached to check: "
                                          "set this when it is idle, because the service restarts."}, 409)
        saved = normalize_public_url(url)
        await run_in_threadpool(lambda: set_public_url(saved))
        restart()
        return JSONResponse({"ok": True, "message": "Address saved. The service restarts now so the connector picks it up."})

    async def connector_password(request: Request) -> Response:
        denied = guard(request)
        if denied:
            return denied
        password = str((await request.json()).get("password", ""))
        if len(password) < MIN_PASSWORD:
            return JSONResponse({"error": f"Use at least {MIN_PASSWORD} characters."}, 400)
        if password.isdigit():
            return JSONResponse({"error": "Don't use digits only for this one."}, 400)
        if await run_in_threadpool(busy):      # saving restarts the service, which would blind the watcher
            return JSONResponse({"error": "A print is on, or the printer can't be reached to check: "
                                          "set this when it is idle, because the service restarts."}, 409)
        await run_in_threadpool(lambda: set_connector_hash(hash_password(password)))
        return JSONResponse({"ok": True, "message": "Connector password saved. The service restarts now."})

    async def login(request: Request) -> Response:
        if request.headers.get("x-requested-with") != "dashboard":
            return JSONResponse({"error": "Bad request."}, 400)
        if auth.locked():
            return JSONResponse({"error": "Too many wrong PINs. Try again in 15 minutes."}, 429)
        password = str((await request.json()).get("pin", ""))
        if not await run_in_threadpool(auth.login, password):
            return JSONResponse({"error": "Wrong PIN."}, 401)
        return session_response({"ok": True})

    async def logout(request: Request) -> Response:
        if request.headers.get("x-requested-with") != "dashboard":
            return JSONResponse({"error": "Bad request."}, 400)
        response = JSONResponse({"ok": True, "message": "Locked."})
        response.delete_cookie(COOKIE, httponly=True, samesite="strict")
        return response

    async def makerworld_status(request: Request) -> Response:
        if not signed_in(request):
            return JSONResponse({"error": "Sign in first."}, 401)
        if makerworld is None:
            return JSONResponse({"available": False})
        return JSONResponse({"available": True, **makerworld.status()})

    def makerworld_step(run):
        async def endpoint(request: Request) -> Response:
            denied = guard(request)
            if denied:
                return denied
            if makerworld is None:
                return JSONResponse({"error": "MakerWorld isn't set up here."}, 404)
            try:
                body = await request.json()
                body = body if isinstance(body, dict) else {}
                result = await run_in_threadpool(run, body)
            except PrinterError as e:
                return JSONResponse({"error": str(e)}, 422)
            return JSONResponse({"ok": True, **result})
        return endpoint

    def mw_login(body: dict) -> dict:
        return makerworld.start(str(body.get("email", "")), str(body.get("password", "")))

    def mw_code(body: dict) -> dict:
        return makerworld.code(str(body.get("code", "")))

    def mw_signout(body: dict) -> dict:
        makerworld.sign_out()
        return {"state": "signed_out"}

    def action(run, done: str):
        async def endpoint(request: Request) -> Response:
            denied = guard(request)
            if denied:
                return denied
            try:
                await run_in_threadpool(run, await request.json() if request.headers.get(
                    "content-type", "").startswith("application/json") else {})
            except PrinterError as e:
                return JSONResponse({"error": str(e)}, 502)
            return JSONResponse({"ok": True, "message": done})
        return endpoint

    return Starlette(routes=[
        Route("/", page),
        Route("/api/status", status),
        Route("/api/temps", temps),
        Route("/api/toolpath", toolpath_shell),
        Route("/api/toolpath/{n:int}", toolpath_layer),
        Route("/static/{name}", static_file),
        Route("/api/health", health_get),
        Route("/api/scorecard", scorecard_get),
        Route("/api/backup", backup_get),
        Route("/api/restore", restore_post, methods=["POST"]),
        Route("/api/watcher", watcher_get),
        Route("/api/watcher", watcher_set, methods=["POST"]),
        Route("/api/watcher/check", watcher_check, methods=["POST"]),
        Route("/api/history", history_get),
        Route("/api/looks", looks_get),
        Route("/api/looks/{id:int}/label", look_label, methods=["POST"]),
        Route("/journal/{name}", journal_media),
        Route("/api/files", files_get),
        Route("/api/files/thumb", file_thumb),
        Route("/api/files/delete", change(file_delete), methods=["POST"]),
        Route("/api/files/rename", change(file_rename), methods=["POST"]),
        Route("/api/bed-check", bed_check, methods=["POST"]),
        Route("/api/jobs/{id}", job_get),
        Route("/api/jobs/{id}/timelapse.mp4", job_timelapse),
        Route("/api/jobs/{id}/timelapse/delete", timelapse_delete, methods=["POST"]),
        Route("/api/library", library_get),
        Route("/api/settings", change(lambda b: need(library).set_settings(b)), methods=["POST"]),
        Route("/api/spools", change(lambda b: need(library).spool(b)), methods=["POST"]),
        Route("/api/spool/scan", spool_scan, methods=["POST"]),
        Route("/api/spool/add", change(spool_add), methods=["POST"]),
        Route("/api/spool/set_printer", change(lambda b: filament.set_spool_on_printer(
            need(library), printer, str(b.get("id", "")), slot=slot_of(b))), methods=["POST"]),
        Route("/api/maintenance", change(maintenance), methods=["POST"]),
        Route("/api/queue", change(queue_change), methods=["POST"]),
        Route("/api/speed", change(lambda b: controls.set_speed(printer, b.get("speed"))), methods=["POST"]),
        Route("/api/fan", change(lambda b: controls.set_fan(printer, b.get("percent"))), methods=["POST"]),
        Route("/api/preheat", change(lambda b: controls.preheat(printer, b.get("material"))), methods=["POST"]),
        Route("/api/cooldown", change(lambda b: controls.cooldown(printer)), methods=["POST"]),
        Route("/api/models", models_get),
        Route("/api/models/upload", model_upload, methods=["POST"]),
        Route("/api/models/fetch", change(lambda b: text_result(tool("fetch_model")(str(b.get("url", ""))))),
              methods=["POST"]),
        Route("/api/slice", slice_post, methods=["POST"]),
        Route("/api/ams/plan", ams_plan),
        Route("/api/sliced", sliced_info),
        Route("/api/sliced/thumb", sliced_thumb),
        Route("/api/sliced/toolpath", sliced_shell),
        Route("/api/sliced/toolpath/{n:int}", sliced_layer),
        Route("/api/send", change(send_it), methods=["POST"]),
        Route("/api/push/key", push_key),
        Route("/api/push/state", push_state),
        Route("/api/push", change(push_change), methods=["POST"]),
        Route("/sw.js", service_worker),
        Route("/api/start", start, methods=["POST"]),
        Route("/camera/{name}.jpg", camera_jpg),
        Route("/camera/{name}.mjpg", camera_mjpg),
        # what an iPhone needs to keep the page on the home screen as an app
        *(Route(f"/{f}", lambda request, f=f: FileResponse(STATIC / f))
          for f in ("manifest.webmanifest", "icon-180.png", "icon-512.png")),
        Route("/api/makerworld", makerworld_status),
        Route("/api/makerworld/login", makerworld_step(mw_login), methods=["POST"]),
        Route("/api/makerworld/code", makerworld_step(mw_code), methods=["POST"]),
        Route("/api/makerworld/signout", makerworld_step(mw_signout), methods=["POST"]),
        Route("/api/set-pin", set_pin, methods=["POST"]),
        Route("/api/connector-password", connector_password, methods=["POST"]),
        Route("/api/connector-address", connector_address, methods=["POST"]),
        Route("/api/login", login, methods=["POST"]),
        Route("/api/logout", logout, methods=["POST"]),
        Route("/api/pause", action(lambda body: printer.pause(), "Paused."), methods=["POST"]),
        Route("/api/resume", action(lambda body: printer.resume(), "Resumed."), methods=["POST"]),
        Route("/api/stop", action(lambda body: printer.stop(), "Stopped."), methods=["POST"]),
        Route("/api/light", action(lambda body: printer.set_light(bool(body.get("on"))), "Light set."),
              methods=["POST"]),
    ])


def load_secret(path: Path) -> bytes:
    """The cookie-signing key, created on first run. Deleting the file signs everyone out."""
    if not path.exists():
        path.write_bytes(secrets.token_bytes(32))
        path.chmod(0o600)
    return path.read_bytes()
