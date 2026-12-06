"""A generic outgoing webhook, so other tools (Home Assistant, n8n, a script) can react to the
printer: one JSON POST per event, `{"event": ..., "time": ..., ...}`.

Events: `job_started`, `job_ended` (`job`: id, name, result, layers, progress, started, ended, error,
material), `alert` (`text`: what the owner is told: a pause, a failed print, a finish) and `look`
(a watcher look that was not "ok": verdict, confidence, reason, failure_mode, trigger, job, layer).
With `webhook_secret` set, the body is signed: `X-Printwarden-Signature: sha256=<hex HMAC-SHA256 of
the body>`. Sending is fire-and-forget on its own thread: a receiver that is down is noted in
`last_error` and never slows or breaks the watcher.
"""
import hashlib
import hmac
import json
import queue
import threading
import time

BRIEF = ("id", "name", "result", "layers", "progress", "started", "ended", "error", "material", "partial")


class Webhook:
    def __init__(self, url: str = "", secret: str = "", post=None, spawn=None, now=time.time,
                 queue_size: int = 50):
        self.url, self.secret, self.now = (url or "").strip(), secret or "", now
        self.last_error = ""
        self._queue: queue.Queue | None = None
        self._thread = None
        if post is None:
            import httpx

            def post(url, body, headers):
                response = httpx.post(url, content=body, headers=headers, timeout=10)
                if response.status_code >= 300:
                    raise OSError(f"the receiver answered {response.status_code}")
        self._post = post
        self._spawn = spawn or self._enqueue
        self._queue_size = queue_size

    def _enqueue(self, job) -> None:
        """One worker thread takes events in order; when it is far behind (a receiver that hangs), new
        events are dropped rather than piling up threads."""
        if self._queue is None:
            self._queue = queue.Queue(maxsize=self._queue_size)
            self._thread = threading.Thread(target=self._work, daemon=True)
            self._thread.start()
        try:
            self._queue.put_nowait(job)
        except queue.Full:
            self.last_error = "the webhook queue is full: an event was dropped"

    def _work(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            job()

    def close(self, wait: float = 5.0) -> None:
        """Send what is queued (and what is being sent), up to `wait` seconds, then stop the worker."""
        if self._queue is not None:
            try:
                self._queue.put(None, timeout=wait)
            except queue.Full:
                return
            self._thread.join(wait)

    def send(self, event: str, **data) -> None:
        if not self.url.lower().startswith(("http://", "https://")):
            return
        body = json.dumps({"event": event, "time": int(self.now()), **data}, default=str).encode()
        headers = {"Content-Type": "application/json", "User-Agent": "printwarden"}
        if self.secret:
            headers["X-Printwarden-Signature"] = "sha256=" + hmac.new(self.secret.encode(), body,
                                                                        hashlib.sha256).hexdigest()

        def go():
            try:
                self._post(self.url, body, headers)
                self.last_error = ""
            except Exception as e:      # never let a receiver break anything here
                self.last_error = str(e) or type(e).__name__
        self._spawn(go)


def attach(hook: Webhook, journal) -> None:
    """Report job starts and ends from the journal (no pictures, no trace)."""
    def job(event):
        return lambda j: hook.send(event, job={k: j.get(k) for k in BRIEF})
    journal.on_begin.append(job("job_started"))
    journal.on_end.append(job("job_ended"))


def notifier(hook: Webhook, inner):
    """`inner(text)` (whatever already tells the owner) plus an `alert` event; either failing leaves the other."""
    def notify(text: str) -> None:
        try:                        # the existing notifier first: nothing here may stand in its way
            inner(text)
        except Exception as e:
            print(f"alert notifier: {e}", flush=True)
        try:
            hook.send("alert", text=text)
        except Exception as e:
            print(f"alert webhook: {e}", flush=True)
    return notify
