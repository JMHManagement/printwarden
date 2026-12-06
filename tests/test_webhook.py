"""A generic outgoing webhook: JSON events for other tools (Home Assistant, n8n, a script)."""
import hashlib
import hmac
import json

from printer_control import webhook


class Posts:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def __call__(self, url, body, headers):
        if self.fail:
            raise OSError("connection refused")
        self.sent.append((url, body, headers))


def hook(posts, secret="", url="http://hook.example/in", **kw):
    return webhook.Webhook(url, secret, post=posts, spawn=lambda f: f(), now=lambda: 1234.0, **kw)


def test_an_event_is_posted_as_json_with_its_name_and_time():
    posts = Posts()
    hook(posts).send("job_ended", job={"name": "caps", "result": "finished"})
    [(url, body, headers)] = posts.sent
    assert url == "http://hook.example/in" and headers["Content-Type"] == "application/json"
    assert json.loads(body) == {"event": "job_ended", "time": 1234, "job": {"name": "caps", "result": "finished"}}
    assert "X-Printwarden-Signature" not in headers


def test_with_a_secret_the_body_is_signed_so_the_receiver_can_check_who_sent_it():
    posts = Posts()
    hook(posts, secret="s3cret").send("alert", text="paused")
    _, body, headers = posts.sent[0]
    expected = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert headers["X-Printwarden-Signature"] == "sha256=" + expected


def test_no_url_means_nothing_is_sent():
    posts = Posts()
    hook(posts, url="").send("alert", text="x")
    assert posts.sent == []


def test_a_receiver_that_is_down_never_breaks_the_caller():
    h = hook(Posts(fail=True))
    h.send("alert", text="x")                      # must not raise
    assert "connection refused" in h.last_error


def test_only_http_and_https_urls_are_used():
    posts = Posts()
    hook(posts, url="file:///etc/passwd").send("alert", text="x")
    hook(posts, url="ftp://x/y").send("alert", text="x")
    assert posts.sent == []


def test_attached_to_the_journal_it_reports_job_start_and_end_without_pictures_or_traces():
    posts = Posts()
    h = hook(posts)

    class Book:
        on_begin, on_end = [], []
    book = Book()
    webhook.attach(h, book)
    full = {"id": "1", "name": "caps", "result": "finished", "layers": 50, "progress": 100, "started": 1, "ended": 9,
            "error": None, "snaps": [{"file": "snap-1.jpg"}], "trace": [[1, 2, 3, 4]], "photo": "end-1.jpg"}
    book.on_begin[0](dict(full, result=None, ended=None))
    book.on_end[0](full)
    events = [json.loads(b) for _, b, _ in posts.sent]
    assert [e["event"] for e in events] == ["job_started", "job_ended"]
    assert events[1]["job"]["name"] == "caps" and events[1]["job"]["result"] == "finished"
    assert not any(k in events[1]["job"] for k in ("snaps", "trace", "photo"))


def test_notify_wrapper_sends_every_alert_to_the_inner_notifier_and_the_webhook():
    posts, told = Posts(), []
    notify = webhook.notifier(hook(posts), told.append)
    notify("I paused your print.")
    assert told == ["I paused your print."] and json.loads(posts.sent[0][1])["text"] == "I paused your print."
    def broken(text):
        raise RuntimeError("notifier down")
    webhook.notifier(hook(posts), broken)("again")             # the webhook still goes out, nothing raises
    assert len(posts.sent) == 2


def test_the_inner_notifier_goes_first_and_a_webhook_that_cannot_even_start_never_stops_it():
    order = []
    class Broken:
        def send(self, event, **data):
            order.append("hook")
            raise RuntimeError("can't start new thread")
    webhook.notifier(Broken(), lambda text: order.append("inner"))("paused")      # must not raise
    assert order == ["inner", "hook"]


def test_events_queue_up_behind_one_worker_and_the_overflow_is_dropped_not_piled_into_threads():
    import threading
    release, started = threading.Event(), threading.Event()
    posts = []

    def slow_post(url, body, headers):
        started.set()
        release.wait(5)
        posts.append(body)
    h = webhook.Webhook("http://hook.example/in", post=slow_post, queue_size=3)
    before = threading.active_count()
    for i in range(10):
        h.send("alert", text=str(i))
    started.wait(5)
    assert threading.active_count() <= before + 1                    # one worker, not ten threads
    assert "queue is full" in h.last_error
    release.set()
    h.close(wait=5)
    assert 1 <= len(posts) <= 4                                       # the one in flight plus a full queue


def test_close_waits_for_the_event_that_is_being_sent_not_just_for_an_empty_queue():
    import time
    done = []

    def slow(url, body, headers):
        time.sleep(0.3)
        done.append(body)
    h = webhook.Webhook("http://hook.example/in", post=slow)
    h.send("alert", text="1")
    h.send("alert", text="2")
    h.close(5)
    assert len(done) == 2


def test_a_failure_with_no_message_is_still_recorded_by_name():
    class Silent(Exception):
        pass

    def post(url, body, headers):
        raise Silent()
    h = hook(Posts())
    h._post = post
    h.send("alert", text="x")
    assert h.last_error == "Silent"
