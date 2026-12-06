"""One shared camera connection for everyone who wants a picture.

The printer's camera is slow (about a frame a second) and shouldn't be opened once per viewer.
`CameraFeed` keeps a single connection open while anybody is asking for frames, hands every
caller the newest frame, and closes the connection when nobody has asked for a while.
"""
import contextlib
import subprocess
import sys
import threading
import time

from .bambu import PrinterError, read_camera_frame
from .procutil import no_window

MAX_JPEG = 8 * 1024 * 1024


class JpegSplitter:
    """Cuts a continuous MJPEG byte stream into single JPEGs. Call it to get the next picture."""

    def __init__(self, read):
        self._read, self._buf = read, b""

    def __call__(self) -> bytes:
        while True:
            start = self._buf.find(b"\xff\xd8")
            end = self._buf.find(b"\xff\xd9", start + 2) if start >= 0 else -1
            if end >= 0:
                frame, self._buf = self._buf[start:end + 2], self._buf[end + 2:]
                return frame
            if start > 0:
                self._buf = self._buf[start:]  # drop anything before the picture starts
            if len(self._buf) > MAX_JPEG:
                raise PrinterError("The webcam sent something that isn't video.")
            chunk = self._read(65536)
            if not chunk:
                raise PrinterError("The webcam stopped sending video (unplugged, or in use).")
            self._buf += chunk


@contextlib.contextmanager
def open_webcam(device: str, size: str = "1280x720", fps: int = 5, platform: str = sys.platform):
    """A USB webcam read through ffmpeg, which passes the camera's own JPEGs straight through.
    Yields a callable returning the next picture; pair with read_frame=lambda nxt: nxt()."""
    if platform == "win32":      # the `-f v4l2` input below is Linux's; Windows would need ffmpeg's dshow, not done yet
        raise PrinterError("USB webcams are only supported on Linux for now. Clear webcam_device to use the printer's camera.")
    try:
        proc = subprocess.Popen(
            ["ffmpeg", "-loglevel", "error", "-f", "v4l2", "-input_format", "mjpeg",
             "-video_size", size, "-framerate", str(fps), "-i", device,
             "-c", "copy", "-f", "mjpeg", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **no_window())
    except OSError as e:
        raise PrinterError(f"Couldn't start the webcam reader: {e}.") from e
    try:
        yield JpegSplitter(proc.stdout.read1)
    finally:
        proc.kill()
        proc.wait()


class CameraFeed:
    def __init__(self, open_stream, idle_after: float = 20.0, retry_delay: float = 2.0,
                 read_frame=read_camera_frame):
        """`open_stream()` is a context manager yielding a `recv`, e.g. Printer.open_camera."""
        self._open, self._read = open_stream, read_frame
        self.idle_after, self.retry_delay = idle_after, retry_delay
        self._cond = threading.Condition()
        self._frame: bytes | None = None
        self._stamp = 0.0
        self._seq = 0
        self._wanted_until = 0.0
        self._thread: threading.Thread | None = None
        self.error: str | None = None

    def _touch(self) -> None:
        with self._cond:
            self._wanted_until = time.time() + self.idle_after
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True)
                self._thread.start()

    def _wanted(self) -> bool:
        with self._cond:
            if time.time() < self._wanted_until:
                return True
            self._thread = None  # decided under the lock, so _touch can't miss the exit
            return False

    def _run(self) -> None:
        while self._wanted():
            try:
                with self._open() as recv:
                    while self._wanted():
                        frame = self._read(recv)
                        with self._cond:
                            self._frame, self._stamp, self.error = frame, time.time(), None
                            self._seq += 1
                            self._cond.notify_all()
                    return
            except (PrinterError, OSError) as e:
                with self._cond:
                    self.error = str(e)
                    self._cond.notify_all()
                time.sleep(self.retry_delay)

    def status(self) -> dict:
        """How the camera is doing, without touching it: the age in seconds of the newest picture
        (None if there has been none) and the last error (None once a picture arrives again)."""
        with self._cond:
            return {"age": time.time() - self._stamp if self._stamp else None, "error": self.error,
                    "running": self._thread is not None}

    def peek(self) -> tuple[bytes | None, int]:
        """The newest frame and its sequence number, without waiting. Keeps the feed alive."""
        self._touch()
        with self._cond:
            return self._frame, self._seq

    def frame(self, max_age: float = 5.0, timeout: float = 12.0) -> bytes:
        """A frame no older than `max_age` seconds. Raises rather than return an old picture."""
        self._touch()
        deadline = time.time() + timeout
        with self._cond:
            while self._frame is None or time.time() - self._stamp > max_age:
                left = deadline - time.time()
                if left <= 0:
                    raise PrinterError(self.error or "The camera didn't send a picture in time.")
                self._cond.wait(min(left, 0.5))
            return self._frame
