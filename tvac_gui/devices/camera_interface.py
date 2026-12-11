"""
Camera
======
Reads pictures from a USB camera on this PC, or from camera_server.py on
another PC (MJPEG stream), in a background thread. The window shows the
newest picture.

Connect tries once. If the camera drops later, it retries every retry_s
(settings.toml) until Disconnect. snapshot() saves the current picture with
the date, time and a short text written on it.
"""
import sys
import time
import threading
import logging as log

from ..settings import CAMERA_RETRY, SNAPSHOT_DIR, ev, err

try:
    import cv2                                   # pip install opencv-python
except ImportError:
    cv2 = None


class Camera:

    def __init__(self, source):
        self.source = source                     # number = USB, "http://..." = network stream
        self.log = log.getLogger("Camera")
        self.state = "connecting"                # connecting / connected / reconnecting / failed
        self._frame = None
        self.last_frame_time = 0.0
        self._lock = threading.Lock()
        self._running = False

    #===========================================================

    def start(self):
        self._running = True
        threading.Thread(target=self._run, name="Camera", daemon=True).start()

    #===========================================================

    def stop(self):
        self._running = False

    #===========================================================

    def latest(self):
        """Copy of the newest picture, or None."""
        with self._lock:
            return None if self._frame is None else self._frame.copy()

    #===========================================================

    def age(self):
        """Seconds since the last picture."""
        return float("inf") if self.last_frame_time == 0 else time.time() - self.last_frame_time

    #===========================================================

    def snapshot(self, why, text=""):
        """Saves the current picture to SNAPSHOT_DIR with date, time and `text` on it. Returns the path."""
        frame = self.latest()
        if frame is None:
            ev.warning("Snapshot not saved: no picture from the camera.")
            return None
        label = f"{time.strftime('%Y-%m-%d %H:%M:%S')}   {text}".strip()
        cv2.rectangle(frame, (0, 0), (frame.shape[1], 34), (0, 0, 0), -1)
        cv2.putText(frame, label, (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)

        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        path = SNAPSHOT_DIR / f"{time.strftime('%Y%m%d_%H%M%S')}_{why}.png"
        cv2.imwrite(str(path), frame)
        ev.info(f"Snapshot saved: {path}")
        return path

    #===========================================================

    def _store(self, frame):
        with self._lock:
            self._frame = frame
            self.last_frame_time = time.time()
        if self.state != "connected":
            self.log.info(f"Camera {self.source}: picture OK")
            self.state = "connected"

    #===========================================================

    def _run(self):
        while self._running:
            try:
                if isinstance(self.source, str):
                    self._run_stream()
                else:
                    self._run_usb()
            except Exception as e:
                if not self._running:
                    break
                if self.last_frame_time == 0:            # never worked: one try only, then give up
                    self.log.warning(f"Camera {self.source}: cannot connect: {err(e)}")
                    self.state = "failed"
                    self._running = False
                    break
                if self.state != "reconnecting":         # it worked before and dropped: retry slowly
                    self.log.warning(f"Camera {self.source}: lost ({err(e)}). "
                                     f"Retrying every {CAMERA_RETRY:.0f} s.")
                    self.state = "reconnecting"
            for _ in range(int(CAMERA_RETRY * 10)):     # wait, but stop at once on Disconnect
                if not self._running:
                    break
                time.sleep(0.1)

    #===========================================================

    def _run_usb(self):
        backend = cv2.CAP_DSHOW if sys.platform.startswith("win") else cv2.CAP_ANY   # DSHOW opens fast on Windows
        cap = cv2.VideoCapture(self.source, backend)
        try:
            if not cap.isOpened():
                raise ConnectionError("cannot open USB camera (cable? number?)")
            while self._running:
                ok, frame = cap.read()
                if not ok:
                    raise ConnectionError("USB camera stopped sending pictures")
                self._store(frame)
        finally:
            cap.release()

    #===========================================================

    def _run_stream(self):
        """MJPEG stream: cut the JPEG pictures out of the byte stream and decode them."""
        import numpy as np
        import urllib.request

        JPEG_START, JPEG_END = b"\xff\xd8", b"\xff\xd9"
        with urllib.request.urlopen(self.source, timeout=5) as r:
            buf = b""
            while self._running:
                chunk = r.read1(65536)
                if not chunk:
                    raise ConnectionError("stream ended (camera PC stopped?)")
                buf += chunk

                start = buf.find(JPEG_START)
                end = buf.find(JPEG_END, start + 2) if start >= 0 else -1
                while start >= 0 and end >= 0:
                    frame = cv2.imdecode(np.frombuffer(buf[start:end + 2], np.uint8), cv2.IMREAD_COLOR)
                    buf = buf[end + 2:]
                    if frame is not None:
                        self._store(frame)
                    start = buf.find(JPEG_START)
                    end = buf.find(JPEG_END, start + 2) if start >= 0 else -1

                if len(buf) > 10_000_000:                # something is wrong: start over
                    buf = b""
