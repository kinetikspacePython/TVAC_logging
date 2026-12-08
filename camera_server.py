"""
Streams a USB camera over the network (MJPEG over HTTP). Run it on the PC the camera is plugged into.

    py camera_server.py                          # camera 0, port 8080
    py camera_server.py --camera 1 --port 8080 --fps 15
    py camera_server.py --test                   # moving test picture, no camera needed

Then, from any PC on the network:
    http://<camera-pc-ip>:8080/              view in a browser
    http://<camera-pc-ip>:8080/video         the stream the TVAC monitor reads
    http://<camera-pc-ip>:8080/snapshot.jpg  one picture

Optional --token SECRET: every address then needs ?token=SECRET at the end.
Needs: pip install opencv-python
"""
import argparse
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import cv2
import numpy as np


class Grabber:
    """Reads the camera in a background thread and keeps the newest frame as JPEG."""

    def __init__(self, camera, width, height, quality, test=False):
        self.camera, self.width, self.height, self.quality, self.test = camera, width, height, quality, test
        self.jpeg = None
        self.frame_id = 0
        self.cond = threading.Condition()
        threading.Thread(target=self._run, daemon=True).start()

    def _open(self):
        backend = cv2.CAP_DSHOW if hasattr(cv2, "CAP_DSHOW") and __import__("sys").platform.startswith("win") \
            else cv2.CAP_ANY
        cap = cv2.VideoCapture(self.camera, backend)
        if self.width:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        return cap

    def _test_frame(self):
        img = np.zeros((480, 640, 3), np.uint8)
        x = int(320 + 250 * np.sin(time.time()))
        cv2.circle(img, (x, 240), 60, (0, 160, 255), -1)
        cv2.putText(img, time.strftime("TEST %H:%M:%S"), (20, 460), cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 255, 255), 2)
        time.sleep(1 / 25)
        return True, img

    def _run(self):
        cap = None
        while True:
            if self.test:
                ok, frame = self._test_frame()
            else:
                if cap is None or not cap.isOpened():
                    cap = self._open()
                    if not cap.isOpened():
                        print(f"Cannot open camera {self.camera}, retrying in 3 s ...")
                        time.sleep(3)
                        continue
                    print(f"Camera {self.camera} opened")
                ok, frame = cap.read()
                if not ok:
                    print("Camera read failed, reopening ...")
                    cap.release()
                    cap = None
                    time.sleep(1)
                    continue
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, self.quality])
            if ok:
                with self.cond:
                    self.jpeg = buf.tobytes()
                    self.frame_id += 1
                    self.cond.notify_all()


def make_handler(grabber, fps, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):         # one line per client, not per request
            pass

        def _allowed(self):
            if not token:
                return True
            if parse_qs(urlparse(self.path).query).get("token", [""])[0] == token:
                return True
            self.send_error(403, "wrong or missing token")
            return False

        def do_GET(self):
            path = urlparse(self.path).path
            if not self._allowed():
                return
            if path == "/video":
                self._stream()
            elif path == "/snapshot.jpg":
                with grabber.cond:
                    jpg = grabber.jpeg
                if jpg is None:
                    self.send_error(503, "no picture yet")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg)))
                self.end_headers()
                self.wfile.write(jpg)
            elif path == "/":
                q = f"?token={token}" if token else ""
                page = (f"<html><body style='margin:0;background:#111'>"
                        f"<img src='/video{q}' style='width:100%;height:100vh;object-fit:contain'></body></html>")
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(page.encode())
            else:
                self.send_error(404)

        def _stream(self):
            print(f"Client connected: {self.client_address[0]}")
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            last_id, period = -1, 1 / fps
            try:
                while True:
                    t0 = time.time()
                    with grabber.cond:
                        grabber.cond.wait_for(lambda: grabber.frame_id != last_id, timeout=5)
                        jpg, last_id = grabber.jpeg, grabber.frame_id
                    if jpg is None:
                        continue
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n"
                                     + f"Content-Length: {len(jpg)}\r\n\r\n".encode() + jpg + b"\r\n")
                    time.sleep(max(0.0, period - (time.time() - t0)))
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                print(f"Client left: {self.client_address[0]}")
    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--camera", type=int, default=0, help="USB camera number (default 0)")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--fps", type=float, default=15, help="max frames per second sent to each client")
    ap.add_argument("--width", type=int, default=1280, help="requested camera width (0 = camera default)")
    ap.add_argument("--height", type=int, default=720)
    ap.add_argument("--quality", type=int, default=80, help="JPEG quality 1-100")
    ap.add_argument("--token", default="", help="require ?token=... on every request")
    ap.add_argument("--test", action="store_true", help="moving test picture instead of a camera")
    args = ap.parse_args()

    grabber = Grabber(args.camera, args.width, args.height, args.quality, args.test)
    server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(grabber, args.fps, args.token))
    q = f"?token={args.token}" if args.token else ""
    ips = sorted({ip for ip in socket.gethostbyname_ex(socket.gethostname())[2] if not ip.startswith("127.")})
    print("Camera server running. Open from another PC:")
    for ip in ips or ["<this-pc-ip>"]:
        print(f"    http://{ip}:{args.port}/{q}            (browser)")
        print(f"    http://{ip}:{args.port}/video{q}       (TVAC monitor: [camera] source)")
    print("Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
