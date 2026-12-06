"""Dev preview of the dashboard against the live printer. Read-only.

Serves the local `printer_control/dashboard.html` at `/` (no-store, like the real service), the
local `printer_control/static/` files and home-screen app files, and the toolpath routes from a
local copy of the job's `.3mf` (the live service may not have those routes yet). Every other GET
goes to the live service. POSTs are refused, so nothing on the page can change the printer.

    .venv\\Scripts\\python tools\\dev_preview.py COPY_OF_current.3mf [--live URL] [--port 8766]
                                                 [--fake LAYER [--ratio 1.1]]

A pretend print, to watch the dashboard's nozzle when nothing is printing: `--fake LAYER`, or open
`/?fake=LAYER`. It overrides the live status with this job running from LAYER, each layer taking its
estimated time times `ratio` (above 1, the nozzle has to wait near the end of each layer). While it
runs, `/dev/fake?pause=1`, `?pause=0`, `?forget=1` (layer start unknown, like a service restart),
`?next=1` and `?off=1` steer it. This exists only here, never in the service.
"""
import argparse
import json
import math
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from printer_control.toolpath import Toolpaths  # noqa: E402

PACKAGE = ROOT / "printer_control"
STATIC = PACKAGE / "static"
TYPES = {".woff2": "font/woff2", ".png": "image/png", ".webmanifest": "application/manifest+json",
         ".js": "text/javascript", ".css": "text/css", ".json": "application/json"}
APP_FILES = ("manifest.webmanifest", "icon-180.png", "icon-512.png")   # served at the root, as live
LAYER = re.compile(r"/api/toolpath/(\d+)")
NO_FILE = b'{"error":"No sliced file for this job yet."}'


class FakePrint:
    """This job "printing" in real time, each layer taking its estimated time times `ratio`."""

    def __init__(self, layer_ms: list, layer: int = 1, ratio: float = 1.1, now=time.monotonic, name: str = ""):
        self.ms, self.ratio, self.now, self.name = layer_ms, ratio, now, name
        self._layer = max(1, min(layer, len(layer_ms)))
        self.started, self.held, self.paused_at = now(), 0.0, None
        self.known, self.finished = True, False

    @property
    def layer(self) -> int:
        self._advance()
        return self._layer

    def _advance(self) -> None:
        """Move on past every layer whose time is up."""
        if self.paused_at is not None or self.finished:
            return
        while True:
            length = self.ms[self._layer - 1] / 1000 * self.ratio
            if self.now() - self.started - self.held < length:
                return
            if self._layer == len(self.ms):
                self.finished = True
                return
            self.started += length + self.held
            self._layer, self.held, self.known = self._layer + 1, 0.0, True

    def seconds(self) -> float | None:
        self._advance()
        if not self.known:
            return None
        end = self.paused_at if self.paused_at is not None else self.now()
        return round(end - self.started - self.held, 1)

    def pause(self) -> None:
        self._advance()
        if self.paused_at is None:
            self.paused_at = self.now()

    def resume(self) -> None:
        if self.paused_at is not None:
            self.held += self.now() - self.paused_at
            self.paused_at = None

    def forget(self) -> None:
        self.known = False

    def next(self) -> None:
        if self.layer < len(self.ms):
            self._layer, self.started, self.held, self.known = self._layer + 1, self.now(), 0.0, True
            if self.paused_at is not None:
                self.paused_at = self.now()

    def apply(self, live: dict) -> dict:
        """The live /api/status answer with the print replaced by this one."""
        seconds, layer = self.seconds(), self.layer
        state = "FINISH" if self.finished else "PAUSE" if self.paused_at is not None else "RUNNING"
        total = sum(self.ms)
        done = sum(self.ms[:layer - 1]) + min(self.ms[layer - 1], (seconds or 0) * 1000 / self.ratio)
        if self.finished:
            done = total
        status = dict(live.get("status") or {})
        status.update(state=state, printing=not self.finished, layer=layer, file=self.name or status.get("file"),
                      total_layers=len(self.ms), progress_percent=int(100 * done / total),
                      minutes_remaining=math.ceil((total - done) * self.ratio / 60000),
                      speed="standard", seconds_into_layer=seconds, print_error_code=None, alerts=[])
        return {**live, "online": True, "status": status}


class Preview(BaseHTTPRequestHandler):
    toolpaths: Toolpaths
    live: str
    fake: FakePrint | None = None
    lock = threading.Lock()

    @classmethod
    def start_fake(cls, layer: int, ratio: float = 1.1) -> None:
        found = cls.toolpaths.shell_bytes()
        if found:
            cls.fake = FakePrint([l["ms"] for l in json.loads(found[1])["layers"]], layer, ratio,
                                 name=f"{cls.toolpaths.path.stem} (pretend print)")

    def do_GET(self):
        path, _, query = self.path.partition("?")
        ask = {k: v[-1] for k, v in urllib.parse.parse_qs(query).items()}
        if path == "/dev/fake" or (path == "/" and "fake" in ask):
            with Preview.lock:
                self.steer(ask)
                f = Preview.fake
                state = {"on": False} if not f else {"on": True, "layer": f.layer, "seconds": f.seconds(),
                                                     "paused": f.paused_at is not None, "finished": f.finished}
            if path == "/dev/fake":
                return self.send(200, json.dumps(state).encode(), "application/json", {"Cache-Control": "no-store"})
        if path == "/":
            return self.send(200, (PACKAGE / "dashboard.html").read_bytes().replace(b"__PRINTER__", b"A1"), "text/html; charset=utf-8",
                             {"Cache-Control": "no-store"})
        if path == "/api/status" and Preview.fake:
            return self.fake_status()
        if path.startswith("/static/"):
            return self.static(path[len("/static/"):], {"Cache-Control": "public, max-age=604800"})
        if path.lstrip("/") in APP_FILES:
            return self.static(path.lstrip("/"), {})
        if path == "/api/toolpath":
            return self.cached(self.toolpaths.shell_bytes())
        layer = LAYER.fullmatch(path)
        if layer:
            n = int(layer.group(1))
            found = self.toolpaths.layer_bytes(n)
            if found is None and self.toolpaths.layer_count() is not None:
                return self.send(404, b'{"error":"There is no layer %d in this job."}' % n, "application/json")
            return self.cached(found)
        self.forward()

    def do_POST(self):
        self.send(403, b'{"error":"The preview is read-only."}', "application/json")

    def steer(self, ask: dict) -> None:
        """?fake=N or ?layer=N (with ratio=R) starts the pretend print; pause, forget, next, off steer it."""
        if "off" in ask:
            Preview.fake = None
            return
        start = ask.get("fake") or ask.get("layer") or ""
        if start.isdigit():
            self.start_fake(int(start), float(ask.get("ratio", 1.1)))
        f = Preview.fake
        if not f:
            return
        if ask.get("pause") == "1":
            f.pause()
        elif ask.get("pause") == "0":
            f.resume()
        if "forget" in ask:
            f.forget()
        if "next" in ask:
            f.next()

    def fake_status(self):
        """The live status (for cameras, sign-in and temperatures) with the pretend print in it."""
        try:
            with urllib.request.urlopen(self.live + "/api/status", timeout=15) as r:
                live = json.loads(r.read())
        except (OSError, ValueError):
            live = {"auth": {"pin_set": True, "signed_in": False, "connector_ready": False}, "cameras": []}
        with Preview.lock:
            body = Preview.fake.apply(live) if Preview.fake else live
        self.send(200, json.dumps(body).encode(), "application/json", {"Cache-Control": "no-store"})

    def static(self, name: str, headers: dict):
        """A plain file name in the static folder, never a path (same rule as the service)."""
        file = STATIC / name
        if name != Path(name).name or name.startswith(".") or not file.is_file():
            return self.send(404, b'{"error":"Not found."}', "application/json")
        self.send(200, file.read_bytes(), TYPES.get(file.suffix, "application/octet-stream"), headers)

    def cached(self, found):
        """As the service does it: ETag, 304 when it matches, gzip when asked for."""
        if found is None:
            return self.send(404, NO_FILE, "application/json")
        etag, plain, zipped = found
        headers = {"ETag": etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
        if self.headers.get("If-None-Match") == etag:
            return self.send(304, b"", None, headers)
        if "gzip" in self.headers.get("Accept-Encoding", ""):
            return self.send(200, zipped, "application/json", {**headers, "Content-Encoding": "gzip"})
        self.send(200, plain, "application/json", headers)

    def forward(self):
        """GET from the live service, streaming (the camera's MJPEG never ends)."""
        try:
            response = urllib.request.urlopen(self.live + self.path, timeout=15)
        except urllib.error.HTTPError as e:
            response = e                       # a 404 or 503 from the service is passed on as is
        except OSError:
            return self.send(502, b'{"error":"The live service did not answer."}', "application/json")
        with response:
            self.send_response(response.status)
            for key in ("Content-Type", "Cache-Control"):
                if response.headers.get(key):
                    self.send_header(key, response.headers[key])
            self.end_headers()
            try:
                while chunk := response.read1(65536):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except OSError:
                pass                           # the browser went away

    def send(self, code: int, body: bytes, content_type: str | None, headers: dict | None = None):
        self.send_response(code)
        if content_type:
            self.send_header("Content-Type", content_type)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        if code != 304:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if code != 304:
            self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("job", type=Path, help="a local copy of the running job's current.3mf")
    parser.add_argument("--live", default="http://printer.local:8080", help="the live dashboard service")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--fake", type=int, metavar="LAYER", help="pretend this job is printing from LAYER")
    parser.add_argument("--ratio", type=float, default=1.1, help="real layer time / estimate in the pretend print")
    args = parser.parse_args()
    Preview.toolpaths, Preview.live = Toolpaths(args.job), args.live.rstrip("/")
    if args.fake:
        Preview.start_fake(args.fake, args.ratio)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Preview)
    server.daemon_threads = True
    print(f"Preview on http://127.0.0.1:{args.port}/ (job file {args.job}, live {Preview.live})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
