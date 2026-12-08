"""
TVAC monitor
============
Reads thermocouples from a Graphtec GL840, controls a Rigol DP832 power supply,
switches the heaters off when it gets too hot (failsafe), beeps, logs data and
shows a camera picture.

Start it with:
    py tvac_monitor.py                        # uses settings.toml next to this file
    py tvac_monitor.py other_settings.toml    # uses another settings file

Everything you may want to change (IPs, channels, limits, camera, driver folders)
is in settings.toml, not in this file.

How this file is organised (top to bottom):
    1. Settings file           read settings.toml
    2. Driver repos            find gl840.py / rigol_dp832.py, check their git version
    3. Settings values         turn settings.toml into simple constants
    4. Logging                 console + event log in the window
    5. Alarm                   the beeping
    6. Camera                  USB camera or network stream
    7. Data log                SQLite database: samples + events + test info
    8. Small widgets           tiles and buttons
    9. Main window             layout, connections, safety, buttons, update every second
   10. Start                   build the window and run
"""
import os
import sys
import time
import queue
import sqlite3
import tomllib
import threading
import subprocess
import logging as log
from pathlib import Path

import pyqtgraph as pg
from pyqtgraph.Qt import QtCore, QtGui, QtWidgets


#===========================================================
#   1. SETTINGS FILE
#===========================================================

SETTINGS_FILE = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).with_name("settings.toml")

try:
    with open(SETTINGS_FILE, "rb") as f:
        cfg = tomllib.load(f)
except FileNotFoundError:
    sys.exit(f"Settings file not found: {SETTINGS_FILE}")
except tomllib.TOMLDecodeError as e:
    sys.exit(f"Mistake in {SETTINGS_FILE}: {e}\n"
             f"    Check that line for a missing or extra quote \", bracket or =.")

BASE_DIR = SETTINGS_FILE.resolve().parent      # relative paths in settings.toml start here


#===========================================================
#   2. DRIVER REPOS
#   The GL840 and Rigol drivers live in their own git repos.
#   [repos] in settings.toml says where, and optionally which
#   version (tag / branch / commit) must be checked out.
#===========================================================

def find_git():
    """git on PATH, else the one inside GitHub Desktop or Git for Windows, else [repos] git_exe."""
    import glob
    import shutil

    exe = cfg.get("repos", {}).get("git_exe", "")
    if exe:
        return exe
    if shutil.which("git"):
        return "git"

    local = os.environ.get("LOCALAPPDATA", "")
    candidates = sorted(glob.glob(os.path.join(local, "GitHubDesktop", "app-*", "resources",
                                               "app", "git", "cmd", "git.exe")), reverse=True)
    candidates += [r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files (x86)\Git\cmd\git.exe"]
    return next((c for c in candidates if os.path.isfile(c)), None)


#===========================================================

GIT_EXE = None


def git(path, *args):
    """Runs one git command in a repo folder and returns its output."""
    global GIT_EXE
    if GIT_EXE is None:
        GIT_EXE = find_git()
        if GIT_EXE is None:
            sys.exit("git not found, but [repos] asks for a 'ref' to check the driver versions.\n"
                     "    Install Git for Windows (git-scm.com), or set git_exe under [repos]\n"
                     "    to the path of git.exe, or set ref = \"\" to skip the version check.")
    try:
        r = subprocess.run([GIT_EXE, "-C", str(path), *args], capture_output=True, text=True)
    except FileNotFoundError:
        sys.exit(f"git not found at '{GIT_EXE}'. Check git_exe under [repos] in {SETTINGS_FILE}.")
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip())
    return r.stdout.strip()


#===========================================================

def check_repo_version(key, path, ref, allow_dirty):
    """Stops the program unless the repo is checked out exactly at `ref`."""
    try:
        head = git(path, "rev-parse", "HEAD")
    except RuntimeError:
        sys.exit(f"[repos.{key}] {path} is not a git repository, but a ref '{ref}' is set.")

    try:
        wanted = git(path, "rev-parse", f"{ref}^{{commit}}")
    except RuntimeError:
        sys.exit(f"[repos.{key}] ref '{ref}' not found in {path}. Try: git -C \"{path}\" fetch --tags")

    now = git(path, "describe", "--tags", "--always", "--dirty")
    if head != wanted:
        sys.exit(f"[repos.{key}] {path} is at '{now}', but settings ask for '{ref}'.\n"
                 f"    Fix: git -C \"{path}\" checkout {ref}")

    if git(path, "status", "--porcelain", "--untracked-files=no") and not allow_dirty:
        sys.exit(f"[repos.{key}] {path} is at '{ref}' but has uncommitted changes ('{now}').\n"
                 f"    Commit or stash them, or set allow_dirty = true for development.")

    return f"{ref} ({now}, commit {head[:8]})"


#===========================================================

def repo_path(key):
    """Folder of one driver from [repos.<key>], after the version check. None = use the pip-installed driver."""
    entry = cfg.get("repos", {}).get(key, "")
    if isinstance(entry, str):                       # short form:  graphtec = "../gl840-repo"
        entry = {"path": entry}

    value, ref = entry.get("path", ""), entry.get("ref", "")
    if not value:
        return None, "installed package"

    path = Path(value)
    if not path.is_absolute():
        path = (BASE_DIR / path).resolve()
    if not path.is_dir():
        sys.exit(f"[repos.{key}] path = '{value}' -> folder not found: {path}")

    version = check_repo_version(key, path, ref, entry.get("allow_dirty", False)) if ref else "no ref checked"
    return path, version


#===========================================================
#   Import the drivers from the folders above

DRIVER_VERSIONS = {}
for key in ("graphtec", "rigol"):
    path, DRIVER_VERSIONS[key] = repo_path(key)
    if path is not None:
        sys.path.insert(0, str(path))

try:
    import gl840
    import rigol_dp832
except ModuleNotFoundError as e:
    sys.exit(f"Cannot import driver '{e.name}'. Check the folders in [repos] of {SETTINGS_FILE}.")

from gl840 import GraphtecGL840
from rigol_dp832 import RigolDP832

try:
    import cv2                                       # camera (pip install opencv-python)
except ImportError:
    cv2 = None

try:
    import winsound                                  # Windows: real two-tone beep
except ImportError:
    winsound = None                                  # other systems: Qt system beep


#===========================================================
#   3. SETTINGS VALUES
#===========================================================

def folder(value):
    """Absolute path; relative ones start at the settings file's folder."""
    p = Path(value)
    return p if p.is_absolute() else BASE_DIR / p


# GL840 data logger
GRAPHTEC_IP     = cfg["graphtec"]["ip"]
GRAPHTEC_PORT   = cfg["graphtec"].get("port", 8023)
GRAPHTEC_PERIOD = cfg["graphtec"].get("period_s", 1.0)
TC_CHANNELS     = cfg["graphtec"]["channels"]

# Rigol power supply
RIGOL_IP        = cfg["rigol"]["ip"]
RIGOL_NAME      = cfg["rigol"].get("name", "PSU 1")
RIGOL_CHANNELS  = cfg["rigol"]["channels"]
RIGOL_GAP       = cfg["rigol"].get("command_gap_s", 0.15)    # pause after every Rigol call
RIGOL_SETTLE    = cfg["rigol"].get("settle_s", 1.5)          # pause after connecting, before the first command
_heaters        = cfg["rigol"].get("heater_channels", cfg["rigol"].get("heater_channel", []))
HEATER_CHANNELS = [_heaters] if isinstance(_heaters, int) else list(_heaters)
RIGOL_SETTINGS  = {int(ch): dict(v) for ch, v in cfg["rigol"]["channel_settings"].items()}

# Failsafe
T_MAX           = cfg["failsafe"]["t_max"]
WARN_MARGIN     = cfg["failsafe"].get("warn_margin", 5.0)
REARM_MARGIN    = cfg["failsafe"].get("rearm_margin", 2.0)
MAX_DATA_AGE    = cfg["failsafe"].get("max_data_age_s", 5.0)

# Camera:  a number = USB camera on this PC,  "http://<ip>:8080/video" = camera_server.py on another PC
_cam            = cfg.get("camera", {})
CAMERA_SOURCE   = _cam.get("source", _cam.get("index", 0)) if _cam.get("enabled", False) else None
CAMERA_FPS      = _cam.get("fps", 15)
CAMERA_RETRY    = _cam.get("retry_s", 10)               # s between reconnect tries after the camera dropped
CAMERA_WIDTH    = _cam.get("panel_width", 320)
SNAPSHOT_DIR    = folder(_cam.get("snapshot_dir", "snapshots"))

# Data log
_logcfg         = cfg.get("logging", {})
DATA_DIR        = folder(_logcfg.get("data_dir", "."))
LOG_PERIOD      = 1.0 / _logcfg["rate_hz"] if "rate_hz" in _logcfg else _logcfg.get("period_s", 1.0)
LOG_PERIOD      = max(LOG_PERIOD, 0.05)                 # at most 20 samples per second


#===========================================================
#   4. LOGGING
#   Everything goes to the console. Operator events ("TVAC")
#   and warnings also go to the event log in the window and,
#   while logging, to the events file.
#===========================================================

rootLogger = log.getLogger()
rootLogger.setLevel("INFO")

consoleHandler = log.StreamHandler()
consoleHandler.setFormatter(log.Formatter(
    fmt="{asctime}.{msecs:03.0f} - [{levelname}] [{name}] {message}",
    style="{",
    datefmt="%Y-%m-%d %H:%M:%S",
))
rootLogger.addHandler(consoleHandler)

ev = log.getLogger("TVAC")                           # operator events
gui_log_queue = queue.Queue()                        # any thread -> event log in the window


def is_event(record):
    return record.levelno >= log.WARNING or record.name == "TVAC"


#===========================================================

class GuiLogHandler(log.Handler):
    """Puts events and warnings in a queue; the window shows them."""

    def emit(self, record):
        if is_event(record):
            gui_log_queue.put(record)


rootLogger.addHandler(GuiLogHandler())

log.info(f"Settings: {SETTINGS_FILE.resolve()}")
log.info(f"GL840 driver: {Path(gl840.__file__).resolve()}  [{DRIVER_VERSIONS['graphtec']}]")
log.info(f"Rigol driver: {Path(rigol_dp832.__file__).resolve()}  [{DRIVER_VERSIONS['rigol']}]")


#===========================================================

def err(e):
    """Short readable error text, e.g. 'ConnectionRefusedError: ...'."""
    return f"{type(e).__name__}: {e}"


#===========================================================
#   5. ALARM
#   Beeps every second while active, until silenced.
#===========================================================

class Alarm:

    def __init__(self):
        self.active = False
        self.silenced = False

    #===========================================================

    def set_active(self, active):
        if active and not self.active:
            self.silenced = False                    # a new alarm always sounds again
        self.active = active

    #===========================================================

    @property
    def sounding(self):
        return self.active and not self.silenced

    #===========================================================

    def tick(self):
        """Called once a second: one beep if sounding."""
        if not self.sounding:
            return
        if winsound:
            threading.Thread(target=self._beep, daemon=True).start()
        else:
            QtWidgets.QApplication.beep()

    #===========================================================

    @staticmethod
    def _beep():
        winsound.Beep(1800, 250)
        winsound.Beep(1200, 250)


#===========================================================
#   6. CAMERA
#   Reads pictures in a background thread; the window shows
#   the newest one. Connect tries once. If the camera drops
#   later, it retries every CAMERA_RETRY s until Disconnect.
#===========================================================

class Camera:

    def __init__(self, source):
        self.source = source                         # number = USB, "http://..." = network stream
        self.log = log.getLogger("Camera")
        self.state = "connecting"                    # connecting / connected / reconnecting / failed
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

                if len(buf) > 10_000_000:            # something is wrong: start over
                    buf = b""


#===========================================================
#   7. DATA LOG
#   Start log -> one SQLite database in DATA_DIR:
#       tvac_<date>_<time>.db
#   with three tables:
#       samples   one row every LOG_PERIOD (temperatures, PSU, failsafe)
#       events    every event and warning (ON/OFF, trips, ...)
#       info      test details: settings file, driver versions, limits
#   Every row is saved at once (safe if the PC crashes).
#   Open it with plot_log.py, DB Browser for SQLite, Excel
#   (via plot_log.py --csv) or pandas.read_sql.
#===========================================================

class DataLog:

    def __init__(self):
        self.active = False
        self.rows = 0
        self.start_time = None
        self.path = None
        self._db = None
        self._lock = threading.Lock()                # events arrive from several threads
        self._handler = None
        self._columns = []

    #===========================================================

    def start(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.path = DATA_DIR / f"tvac_{time.strftime('%Y%m%d_%H%M%S')}.db"
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")  # fast, and safe if the PC crashes

        # samples: one column per value
        cols = [("time_unix", "REAL"), ("time", "TEXT"), ("elapsed_s", "REAL")]
        cols += [(f"ch{ch}_degC", "REAL") for ch in TC_CHANNELS]
        for ch in RIGOL_CHANNELS:
            cols += [(f"psu{ch}_on", "INTEGER"), (f"psu{ch}_V", "REAL"), (f"psu{ch}_A", "REAL"), (f"psu{ch}_W", "REAL")]
        cols += [("tmax_degC", "REAL"), ("limit_degC", "REAL"), ("failsafe_tripped", "INTEGER")]
        self._columns = [c for c, _ in cols]
        self._db.execute(f"CREATE TABLE samples ({', '.join(f'{c} {t}' for c, t in cols)})")
        self._db.execute("CREATE TABLE events (time_unix REAL, time TEXT, level TEXT, source TEXT, message TEXT)")
        self._db.execute("CREATE TABLE info (key TEXT PRIMARY KEY, value TEXT)")

        # info: everything needed to understand this test later
        info = {
            "started": time.strftime("%Y-%m-%d %H:%M:%S"),
            "settings_file": str(SETTINGS_FILE.resolve()),
            "settings_toml": SETTINGS_FILE.read_text(encoding="utf-8"),
            "gl840_driver": DRIVER_VERSIONS["graphtec"],
            "rigol_driver": DRIVER_VERSIONS["rigol"],
            "thermocouple_channels": ", ".join(map(str, TC_CHANNELS)),
            "psu_channels": ", ".join(map(str, RIGOL_CHANNELS)),
            "heater_channels": ", ".join(map(str, HEATER_CHANNELS)),
            "trip_limit_degC": str(T_MAX),
            "log_period_s": str(LOG_PERIOD),
        }
        self._db.executemany("INSERT INTO info VALUES (?, ?)", info.items())
        self._db.commit()

        # events: same messages as the event log panel
        self._handler = _DbEventHandler(self)
        rootLogger.addHandler(self._handler)

        self.active, self.rows, self.start_time = True, 0, time.time()
        ev.info(f"Logging started: {self.path.name} in {DATA_DIR}, one sample every {LOG_PERIOD:g} s")
        if LOG_PERIOD < GRAPHTEC_PERIOD:
            ev.warning(f"Log period {LOG_PERIOD:g} s is shorter than the GL840 read period {GRAPHTEC_PERIOD:g} s: "
                       f"temperatures will repeat between reads.")

    #===========================================================

    @staticmethod
    def _time_text(t):
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) + f".{int((t % 1) * 1000):03d}"

    #===========================================================

    def write(self, now, state, psu, t_max, tripped):
        """One sample. psu = {ch: (on, V, A)}. None / NaN are stored as NULL."""
        if not self.active:
            return

        def val(x):
            return None if x is None or x != x else x               # x != x is True only for NaN

        row = [now, self._time_text(now), round(now - self.start_time, 3)]
        row += [val(state.get(ch)) for ch in TC_CHANNELS]
        for ch in RIGOL_CHANNELS:
            on, v, a = psu[ch]
            v, a = val(v), val(a)
            row += [int(on), v, a, None if v is None or a is None else v * a]
        row += [val(t_max), T_MAX, int(tripped)]

        with self._lock:
            self._db.execute(f"INSERT INTO samples VALUES ({', '.join('?' * len(row))})", row)
            self._db.commit()
        self.rows += 1

    #===========================================================

    def add_event(self, record):
        if not self.active:
            return
        with self._lock:
            self._db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?)",
                             (record.created, self._time_text(record.created), record.levelname,
                              record.name, record.getMessage()))
            self._db.commit()

    #===========================================================

    def stop(self):
        if not self.active:
            return
        ev.info(f"Logging stopped: {self.rows} samples in {self.path.name}")
        self.active = False
        rootLogger.removeHandler(self._handler)
        with self._lock:
            self._db.close()


#===========================================================

class _DbEventHandler(log.Handler):
    """Sends events and warnings into the events table while logging."""

    def __init__(self, datalog):
        super().__init__()
        self.datalog = datalog

    def emit(self, record):
        if is_event(record):
            self.datalog.add_event(record)


#===========================================================
#   8. SMALL WIDGETS
#===========================================================

TILE_STYLE = {                     # background, border
    "normal": ("#e8f5e9", "#43a047"),
    "warn":   ("#fff3e0", "#fb8c00"),
    "alarm":  ("#ffebee", "#e53935"),
    "off":    ("#f2f2f2", "#9e9e9e"),
}

PALETTE    = ["#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd", "#8c564b", "#e377c2", "#17becf"]
PSU_COLORS = ["#7f7f7f", "#d62728", "#1f77b4", "#2ca02c"]
VIEW_SPANS = {"Last 5 min": 300, "Last 30 min": 1800, "Last 2 h": 7200, "All": None, "Manual": None}


class Tile(QtWidgets.QFrame):
    """A coloured box: title, big value, small line under it."""

    def __init__(self, title, color=None, size=20):
        super().__init__()
        self.setObjectName("tile")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(0)

        swatch = f"<span style='color:{color}'>&#9632;</span> " if color else ""
        self.title = QtWidgets.QLabel(f"{swatch}{title}")
        self.value = QtWidgets.QLabel("---")
        self.sub = QtWidgets.QLabel("")
        self.sub.setWordWrap(True)

        f = self.value.font()
        f.setPointSize(size)
        f.setBold(True)
        self.value.setFont(f)

        for w in (self.title, self.value, self.sub):
            lay.addWidget(w)
        self.set("---", "off")

    #===========================================================

    def make_clickable(self, callback, tooltip=""):
        """Calls callback() when the tile is clicked (hand cursor + tooltip)."""
        self._on_click = callback
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.setToolTip(tooltip)

    #===========================================================

    def mousePressEvent(self, event):
        if getattr(self, "_on_click", None) and event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._on_click()
        super().mousePressEvent(event)

    #===========================================================

    def set(self, text, state, sub=""):
        """state: normal (green), warn (orange), alarm (red), off (grey)."""
        self.value.setText(text)
        self.sub.setText(sub)
        self.sub.setVisible(bool(sub))
        bg, border = TILE_STYLE[state]
        self.setStyleSheet(f"#tile {{background:{bg}; border:2px solid {border}; border-radius:8px;}}"
                           f"#tile QLabel {{color:#222; background:transparent; border:none;}}")


#===========================================================

def button(text, color, height=36):
    """A coloured push button that turns grey when disabled."""
    b = QtWidgets.QPushButton(text)
    b.setMinimumHeight(height)
    b.setStyleSheet(f"QPushButton {{background:{color}; color:white; font-weight:bold; border-radius:6px;"
                    f" padding:4px 10px;}} QPushButton:disabled {{background:#c8c8c8; color:#777;}}")
    return b


#===========================================================
#   9. MAIN WINDOW
#===========================================================

class TvacMonitor(QtWidgets.QMainWindow):

    def __init__(self):
        super().__init__()

        # devices (None = not connected)
        self.gl = None                                       # GL840 driver
        self.dp = None                                       # Rigol driver
        self.rigol_lock = threading.RLock()                  # one Rigol call at a time
        self._pending = {}                                   # results of background connects
        self._connecting = set()

        # failsafe
        self.t_max = T_MAX
        self.tripped = False
        self.trip_reason = ""
        self.alarm = Alarm()

        # data
        self.datalog = DataLog()
        self.rigol_cmd = {ch: False for ch in RIGOL_CHANNELS}   # what we told each output to do
        self.psu_real = {ch: None for ch in RIGOL_CHANNELS}     # what the Rigol reports
        self.times = []
        self.tdata = {ch: [] for ch in TC_CHANNELS}
        self.pdata = {ch: [] for ch in RIGOL_CHANNELS}
        self.tc_shown = {ch: True for ch in TC_CHANNELS}     # click a thermocouple tile to hide/show its line
        self.last_state = {ch: None for ch in TC_CHANNELS}
        self.flash = False
        self.colors = {ch: QtGui.QColor(PALETTE[i % len(PALETTE)]) for i, ch in enumerate(TC_CHANNELS)}

        self._build_window()

        # timers: everything once a second, connection results 5x a second
        self.timer = QtCore.QTimer()
        self.timer.timeout.connect(self.tick)
        self.timer.start(1000)
        self.conn_timer = QtCore.QTimer()
        self.conn_timer.timeout.connect(self.poll_connections)
        self.conn_timer.start(200)
        self.log_timer = QtCore.QTimer()                     # data log: own rate from settings.toml
        self.log_timer.timeout.connect(self.log_sample)

    #===========================================================
    #   LAYOUT
    #===========================================================

    def _build_window(self):
        self.setWindowTitle("TVAC monitor")
        self.resize(1500, 900)
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        root = QtWidgets.QVBoxLayout(central)

        root.addWidget(self._build_banner())
        root.addLayout(self._build_top_bar())

        split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        split.addWidget(self._build_left_panel())
        split.addWidget(self._build_plots())
        split.setSizes([480, 1020])
        root.addWidget(split, stretch=1)

        # right-hand panels: camera above event log
        self.view_menu = self.menuBar().addMenu("View")
        self.event_log = QtWidgets.QPlainTextEdit()
        self.event_log.setReadOnly(True)
        self.event_log.setMaximumBlockCount(1000)
        self.log_dock = self._dock("Event log", self.event_log)

        self.camera = None
        self.cam_dock = None
        if CAMERA_SOURCE is not None:
            self._build_camera_dock()
        reset = self.view_menu.addAction("Put panels back in place")
        reset.triggered.connect(self.reset_docks)

    #===========================================================

    def _build_banner(self):
        """Big coloured line at the top: failsafe state, readable from across the room."""
        self.banner = QtWidgets.QLabel()
        self.banner.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.banner.setMinimumHeight(52)
        f = self.banner.font()
        f.setPointSize(17)
        f.setBold(True)
        self.banner.setFont(f)
        return self.banner

    #===========================================================

    def _build_top_bar(self):
        """Start/Stop log and plot view: always visible under the banner."""
        bar = QtWidgets.QHBoxLayout()

        self.btn_log = button("Start log", "#2e7d32", 32)
        self.btn_log.setMinimumWidth(120)
        self.btn_log.clicked.connect(self.toggle_log)
        self.lbl_log = QtWidgets.QLabel("Not logging")
        bar.addWidget(self.btn_log)
        bar.addWidget(self.lbl_log)
        bar.addStretch(1)

        bar.addWidget(QtWidgets.QLabel("Plot view"))
        self.view = QtWidgets.QComboBox()
        self.view.addItems(list(VIEW_SPANS))
        self.view.setCurrentText("Last 30 min")
        bar.addWidget(self.view)
        return bar

    #===========================================================

    def _build_left_panel(self):
        panel = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(panel)
        lay.addWidget(self._build_connections_box())
        lay.addWidget(self._build_thermocouple_box())
        lay.addWidget(self._build_psu_box())
        lay.addWidget(self._build_failsafe_box())
        lay.addStretch(1)

        scroll = QtWidgets.QScrollArea()                     # scrolls on small screens
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(panel)
        scroll.setMinimumWidth(470)
        scroll.setMaximumWidth(600)                          # tiles keep a sensible size in full screen
        return scroll

    #===========================================================

    def _build_connections_box(self):
        box = QtWidgets.QGroupBox("Connections")
        g = QtWidgets.QGridLayout(box)

        self.lbl_gl = QtWidgets.QLabel()
        self.lbl_dp = QtWidgets.QLabel()
        self.btn_gl = button("Connect", "#1565c0", 30)
        self.btn_dp = button("Connect", "#1565c0", 30)
        self.btn_gl.clicked.connect(self.toggle_gl840)
        self.btn_dp.clicked.connect(self.toggle_rigol)

        g.addWidget(self.lbl_gl, 0, 0)
        g.addWidget(self.btn_gl, 0, 1)
        g.addWidget(self.lbl_dp, 1, 0)
        g.addWidget(self.btn_dp, 1, 1)

        self.lbl_cam, self.btn_cam = None, None
        if CAMERA_SOURCE is not None:
            self.lbl_cam = QtWidgets.QLabel()
            self.btn_cam = button("Connect", "#1565c0", 30)
            self.btn_cam.clicked.connect(self.toggle_camera)
            g.addWidget(self.lbl_cam, 2, 0)
            g.addWidget(self.btn_cam, 2, 1)
        g.setColumnStretch(0, 1)
        return box

    #===========================================================

    def _build_thermocouple_box(self):
        box = QtWidgets.QGroupBox("Thermocouples")
        g = QtWidgets.QGridLayout(box)

        self.tc_tiles = {}
        for i, ch in enumerate(TC_CHANNELS):
            self.tc_tiles[ch] = Tile(f"CH{ch}", self.colors[ch].name(), size=18)
            self.tc_tiles[ch].make_clickable(lambda c=ch: self.toggle_thermocouple(c),
                                             "Click to hide / show this channel in the plot")
            g.addWidget(self.tc_tiles[ch], i // 3, i % 3)

        row = (len(TC_CHANNELS) + 2) // 3
        self.tile_max = Tile("Max temperature", size=18)
        self.tile_age = Tile("Logger data age", size=18)
        g.addWidget(self.tile_max, row, 0)
        g.addWidget(self.tile_age, row, 1)
        return box

    #===========================================================

    def _build_psu_box(self):
        """One tile with ON / OFF per channel listed in settings.toml, plus ALL OFF."""
        box = QtWidgets.QGroupBox("Power supply (Rigol DP832)")
        g = QtWidgets.QGridLayout(box)

        self.psu_tiles, self.btn_ch_on, self.btn_ch_off = {}, {}, {}
        for i, ch in enumerate(RIGOL_CHANNELS):
            s = RIGOL_SETTINGS.get(ch, {})
            name = f"CH{ch} (heater)" if ch in HEATER_CHANNELS else f"CH{ch}"
            if s:
                name += f"  {s.get('voltage', '?')} V / {s.get('current', '?')} A"

            self.psu_tiles[ch] = Tile(name, size=16)
            self.btn_ch_on[ch] = button("ON", "#2e7d32", 30)
            self.btn_ch_off[ch] = button("OFF", "#616161", 30)
            self.btn_ch_on[ch].clicked.connect(lambda _=False, c=ch: self.channel_on(c))
            self.btn_ch_off[ch].clicked.connect(lambda _=False, c=ch: self.channel_off(c))

            buttons = QtWidgets.QHBoxLayout()
            buttons.addWidget(self.btn_ch_on[ch])
            buttons.addWidget(self.btn_ch_off[ch])
            col = QtWidgets.QVBoxLayout()
            col.addWidget(self.psu_tiles[ch])
            col.addLayout(buttons)
            g.addLayout(col, i // 2, i % 2)

        self.btn_all_off = button("ALL OUTPUTS OFF", "#c62828", 34)
        self.btn_all_off.clicked.connect(self.all_off)
        g.addWidget(self.btn_all_off, (len(RIGOL_CHANNELS) + 1) // 2, 0, 1, 2)
        return box

    #===========================================================

    def _build_failsafe_box(self):
        box = QtWidgets.QGroupBox("Failsafe")
        g = QtWidgets.QGridLayout(box)

        self.btn_silence = button("Silence alarm", "#ef6c00")
        self.btn_rearm = button("Re-arm failsafe", "#1565c0")
        self.btn_silence.clicked.connect(self.silence)
        self.btn_rearm.clicked.connect(self.rearm)
        g.addWidget(self.btn_silence, 0, 0)
        g.addWidget(self.btn_rearm, 0, 1)

        info = QtWidgets.QLabel(f"Trip limit <b>{self.t_max:.1f} °C</b>, "
                                f"re-arm below <b>{self.t_max - REARM_MARGIN:.1f} °C</b>"
                                f"<br><span style='color:#777'>set in {SETTINGS_FILE.name}</span>")
        g.addWidget(info, 1, 0, 1, 2)

        self.lbl_rearm = QtWidgets.QLabel("")
        self.lbl_rearm.setWordWrap(True)
        g.addWidget(self.lbl_rearm, 2, 0, 1, 2)
        return box

    #===========================================================

    def _build_plots(self):
        """Temperatures on top, PSU power below, same time axis."""
        pg.setConfigOptions(antialias=True)
        box = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)

        self.tplot = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem()}, background="w")
        self.tplot.setLabel("left", "Temperature", "°C")
        self.tplot.addLegend(offset=(10, 10), brush=pg.mkBrush(255, 255, 255, 210))
        self.limit_line = pg.InfiniteLine(
            pos=self.t_max, angle=0, pen=pg.mkPen("r", width=2, style=QtCore.Qt.PenStyle.DashLine),
            label="Trip {value:.0f} °C", labelOpts={"position": 0.97, "color": "r", "anchors": [(1, 1), (1, 1)]})
        self.tplot.addItem(self.limit_line)
        self.tcurves = {ch: self.tplot.plot(pen=pg.mkPen(self.colors[ch], width=2), name=f"CH{ch}")
                        for ch in TC_CHANNELS}
        for ch, curve in self.tcurves.items():          # clicking the legend also hides/shows a line
            curve.visibleChanged.connect(lambda c=ch: self.line_visibility_changed(c))

        self.pplot = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem()}, background="w")
        self.pplot.setLabel("left", "PSU power", "W")
        self.pplot.addLegend(offset=(10, 10), brush=pg.mkBrush(255, 255, 255, 210))
        self.pplot.setXLink(self.tplot)
        self.pcurves = {ch: self.pplot.plot(pen=pg.mkPen(PSU_COLORS[i % len(PSU_COLORS)], width=2),
                                            name=f"PSU CH{ch}") for i, ch in enumerate(RIGOL_CHANNELS)}

        for p in (self.tplot, self.pplot):
            p.showGrid(x=True, y=True, alpha=0.3)
            p.getAxis("left").setWidth(70)
            p.setClipToView(True)
            p.setDownsampling(auto=True, mode="peak")
            p.getViewBox().setAutoVisible(y=True)
            # zooming or dragging by hand switches the view to "Manual" (stops following)
            p.getViewBox().sigRangeChangedManually.connect(lambda *_: self.view.setCurrentText("Manual"))

        box.addWidget(self.tplot)
        box.addWidget(self.pplot)
        box.setSizes([600, 220])
        return box

    #===========================================================

    def _dock(self, title, widget):
        """Right-hand panel without a close button. View menu shows/hides it."""
        dock = QtWidgets.QDockWidget(title, self)
        dock.setObjectName(title)
        dock.setWidget(widget)
        dock.setFeatures(QtWidgets.QDockWidget.DockWidgetFeature.DockWidgetMovable |
                         QtWidgets.QDockWidget.DockWidgetFeature.DockWidgetFloatable)
        self.addDockWidget(QtCore.Qt.DockWidgetArea.RightDockWidgetArea, dock)

        action = dock.toggleViewAction()
        action.setText(f"{title} panel")
        self.view_menu.addAction(action)
        return dock

    #===========================================================

    def _build_camera_dock(self):
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)

        self.cam_view = QtWidgets.QLabel("Starting camera ...")
        self.cam_view.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.cam_view.setMinimumSize(200, 150)
        self.cam_view.setFixedHeight(int(CAMERA_WIDTH * 3 / 4))         # follows the camera's ratio later
        self.cam_view.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
        self.cam_view.setStyleSheet("background:#111; color:#ccc; border-radius:6px;")

        self.btn_snap = button("Snapshot", "#455a64", 30)
        self.btn_snap.clicked.connect(lambda: self.snapshot("manual"))

        lay.addWidget(self.cam_view)
        lay.addWidget(self.btn_snap)
        lay.addStretch(1)

        self.cam_dock = self._dock("Camera", w)
        self.cam_dock.topLevelChanged.connect(
            lambda floating: self.cam_dock.resize(CAMERA_WIDTH + 20, int(CAMERA_WIDTH * 0.9)) if floating else None)
        self._arrange_docks()

        if cv2 is None:
            self.cam_view.setText("OpenCV not installed\npip install opencv-python")
            self.btn_snap.setEnabled(False)
            return
        self.cam_timer = QtCore.QTimer()
        self.cam_timer.timeout.connect(self.update_camera)
        self.cam_timer.start(int(1000 / CAMERA_FPS))

    #===========================================================

    def _arrange_docks(self):
        """Camera above the event log, camera panel as small as the picture."""
        self.splitDockWidget(self.cam_dock, self.log_dock, QtCore.Qt.Orientation.Vertical)
        self.resizeDocks([self.cam_dock], [CAMERA_WIDTH], QtCore.Qt.Orientation.Horizontal)
        self.resizeDocks([self.cam_dock], [int(CAMERA_WIDTH * 3 / 4) + 70], QtCore.Qt.Orientation.Vertical)

    #===========================================================

    def reset_docks(self):
        """View menu: bring hidden or floating panels back."""
        for d in (self.cam_dock, self.log_dock):
            if d is None:
                continue
            d.setFloating(False)
            d.show()
            self.addDockWidget(QtCore.Qt.DockWidgetArea.RightDockWidgetArea, d)
        if self.cam_dock:
            self._arrange_docks()

    #===========================================================
    #   CAMERA
    #===========================================================

    def update_camera(self):
        if self.camera is None:
            self.cam_view.setText("Camera not connected\n\nPress Connect next to Camera")
            self.btn_snap.setEnabled(False)
            return
        frame = self.camera.latest()
        if frame is None or self.camera.age() > 3:
            waiting = {"connecting": "Connecting ...",
                       "reconnecting": f"Camera lost, retrying every {CAMERA_RETRY:.0f} s ..."}
            self.cam_view.setText(f"{waiting.get(self.camera.state, 'No picture')}\n{CAMERA_SOURCE}")
            self.btn_snap.setEnabled(False)
            return
        self.btn_snap.setEnabled(True)

        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        h, w, _ = rgb.shape
        want = int(self.cam_view.width() * h / w)            # keep the camera's aspect ratio
        if abs(self.cam_view.height() - want) > 2:
            self.cam_view.setFixedHeight(want)

        img = QtGui.QImage(rgb.data, w, h, 3 * w, QtGui.QImage.Format.Format_RGB888)
        pix = QtGui.QPixmap.fromImage(img).scaled(
            self.cam_view.size(), QtCore.Qt.AspectRatioMode.KeepAspectRatio,
            QtCore.Qt.TransformationMode.SmoothTransformation)
        self.cam_view.setPixmap(pix)

    #===========================================================

    def snapshot(self, why):
        """Saves the current picture with date, time and max temperature written on it."""
        if self.camera is None:
            return
        frame = self.camera.latest()
        if frame is None:
            ev.warning("Snapshot not saved: no picture from the camera.")
            return

        t_max = self.gl.max_temperature() if self.gl else None
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        text = f"{stamp}   Tmax {t_max:.2f} C" if t_max is not None else stamp
        cv2.rectangle(frame, (0, 0), (frame.shape[1], 34), (0, 0, 0), -1)
        cv2.putText(frame, text, (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)

        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        path = SNAPSHOT_DIR / f"{time.strftime('%Y%m%d_%H%M%S')}_{why}.png"
        cv2.imwrite(str(path), frame)
        ev.info(f"Snapshot saved: {path}")

    #===========================================================
    #   CONNECTIONS
    #   Only when the operator presses Connect. The connect runs
    #   in a background thread so the window never freezes; the
    #   result is picked up by poll_connections().
    #===========================================================

    def toggle_gl840(self):
        if self.gl:
            self._disconnect_gl840()
            return

        self._connecting.add("gl")
        ev.info(f"Connecting to GL840 at {GRAPHTEC_IP}:{GRAPHTEC_PORT} ...")

        def work():
            try:
                try:
                    gl = GraphtecGL840(ip=GRAPHTEC_IP, channels=TC_CHANNELS, name="GL840",
                                       period=GRAPHTEC_PERIOD, port=GRAPHTEC_PORT)
                except TypeError:                            # older driver without a port option
                    gl = GraphtecGL840(ip=GRAPHTEC_IP, channels=TC_CHANNELS, name="GL840", period=GRAPHTEC_PERIOD)
                    ev.warning("GL840 driver has no 'port' option (older version?): using its default port.")
                gl.start_loop()                              # the driver reconnects by itself if the link drops
                self._pending["gl"] = gl
            except Exception as e:
                ev.warning(f"GL840: cannot connect to {GRAPHTEC_IP}:{GRAPHTEC_PORT}: {err(e)}")
                self._pending["gl"] = None

        threading.Thread(target=work, daemon=True).start()

    #===========================================================

    def _disconnect_gl840(self):
        if self.heaters_on():
            self.heaters_off()
            ev.warning("Heaters switched OFF: no temperature monitoring without the GL840.")
        gl, self.gl = self.gl, None
        threading.Thread(target=gl.stop_loop, daemon=True).start()
        ev.info("GL840 disconnected")

    #===========================================================

    def toggle_rigol(self):
        if self.dp:
            self._disconnect_rigol()
            return

        self._connecting.add("dp")
        ev.info(f"Connecting to Rigol at {RIGOL_IP} ...")

        def work():
            try:
                with self.rigol_lock:
                    try:                                     # new driver: measures only our channels
                        dp = RigolDP832(ip=RIGOL_IP, settings_dict=RIGOL_SETTINGS, name=RIGOL_NAME,
                                        channels=RIGOL_CHANNELS)
                    except TypeError:                        # older driver without these options
                        dp = RigolDP832(ip=RIGOL_IP, settings_dict=RIGOL_SETTINGS, name=RIGOL_NAME)
                    time.sleep(RIGOL_GAP)
                    dp.start_loop()
                    time.sleep(RIGOL_SETTLE)                 # let its loop start before we send anything
                    for ch in RIGOL_CHANNELS:                # start with every output OFF
                        dp.Off(ch)
                        time.sleep(RIGOL_GAP)
                self._pending["dp"] = dp
            except Exception as e:
                ev.warning(f"Rigol: cannot connect to {RIGOL_IP}: {err(e)}")
                self._pending["dp"] = None

        threading.Thread(target=work, daemon=True).start()

    #===========================================================

    def _disconnect_rigol(self):
        self.all_off()
        dp, self.dp = self.dp, None
        stop = getattr(dp, "stop_loop", None)
        if stop:
            threading.Timer(3, stop).start()                 # give its loop time to send OFF first
        ev.info("Rigol disconnected")

    #===========================================================

    def toggle_camera(self):
        if self.camera:
            self.camera.stop()
            self.camera = None
            ev.info("Camera disconnected")
        else:
            ev.info(f"Connecting to camera {CAMERA_SOURCE} ...")
            self.camera = Camera(CAMERA_SOURCE)
            self.camera.start()
        self.update_connection_widgets()

    #===========================================================

    def poll_connections(self):
        """Picks up finished connects (5x a second) and refreshes the Connections box."""
        if "gl" in self._pending:
            self.gl = self._pending.pop("gl")
            self._connecting.discard("gl")
            if self.gl:
                ev.info("GL840 connected")

        if "dp" in self._pending:
            self.dp = self._pending.pop("dp")
            self._connecting.discard("dp")
            self.rigol_cmd = {ch: False for ch in RIGOL_CHANNELS}
            if self.dp:
                ev.info("Rigol connected. All outputs OFF.")

        if self.camera and self.camera.state == "failed":   # the one connect try did not work
            self.camera = None

        self.update_connection_widgets()
        self.drain_log()

    #===========================================================

    def update_connection_widgets(self):
        def show(label, name, connected, busy, detail):
            if busy:
                dot, text = "#fb8c00", "connecting ..."
            elif connected:
                dot, text = "#2e7d32", f"connected ({detail})"
            else:
                dot, text = "#9e9e9e", "not connected"
            label.setText(f"<span style='color:{dot}; font-size:14pt'>&#9679;</span> <b>{name}</b>  {text}")

        show(self.lbl_gl, "GL840", self.gl is not None, "gl" in self._connecting, GRAPHTEC_IP)
        show(self.lbl_dp, "Rigol", self.dp is not None, "dp" in self._connecting, RIGOL_IP)
        for btn, device, key in ((self.btn_gl, self.gl, "gl"), (self.btn_dp, self.dp, "dp")):
            btn.setText("Disconnect" if device else "Connect")
            btn.setEnabled(key not in self._connecting)

        if self.lbl_cam is not None:
            state = self.camera.state if self.camera else None
            dot, text = {"connecting":   ("#fb8c00", "connecting ..."),
                         "connected":    ("#2e7d32", "connected"),
                         "reconnecting": ("#fb8c00", f"lost, retrying every {CAMERA_RETRY:.0f} s")
                         }.get(state, ("#9e9e9e", "not connected"))
            self.lbl_cam.setText(f"<span style='color:{dot}; font-size:14pt'>&#9679;</span> <b>Camera</b>  {text}")
            self.btn_cam.setText("Disconnect" if self.camera else "Connect")
            self.btn_cam.setEnabled(state != "connecting" and cv2 is not None)

    #===========================================================
    #   RIGOL
    #   Every call goes through rigol_call(): one at a time, with
    #   a short pause after it, so commands never overlap.
    #===========================================================

    def rigol_call(self, method, *args, **kwargs):
        """Returns the result, or raises nothing: errors are logged (the failsafe must keep running)."""
        if self.dp is None:
            return None
        with self.rigol_lock:
            try:
                return getattr(self.dp, method)(*args, **kwargs)
            except Exception as e:
                ev.error(f"Rigol {method}{args}: {err(e)}")
                raise
            finally:
                time.sleep(RIGOL_GAP)

    #===========================================================

    def rigol_on(self, ch):
        if self.dp is None:
            return
        try:
            self.rigol_call("On", ch)
            self.rigol_cmd[ch] = True
        except Exception:
            pass                                             # already logged; output stays OFF

    #===========================================================

    def rigol_off(self, ch):
        try:
            self.rigol_call("Off", ch)
        except Exception:
            ev.critical(f"Could NOT switch Rigol CH{ch} OFF - check the power supply by hand!")
        self.rigol_cmd[ch] = False

    #===========================================================

    def rigol_measure(self, ch):
        """Latest measured (voltage [V], current [A], output state 'ON'/'OFF'/None) from the driver's loop."""
        if self.dp is None or not hasattr(self.dp, "get_current_values"):
            return float("nan"), float("nan"), None
        values = self.dp.get_current_values([ch])[ch]       # no Rigol command: just the stored values
        return values["V"], values["I"], values.get("State")

    #===========================================================
    #   SAFETY CHECKS
    #===========================================================

    def heaters_on(self):
        return any(self.rigol_cmd.get(ch) for ch in HEATER_CHANNELS)

    #===========================================================

    def heaters_off(self):
        for ch in HEATER_CHANNELS:
            self.rigol_off(ch)

    #===========================================================

    def heater_lock_reason(self):
        """None if heaters may be switched on, otherwise a short reason why not."""
        if self.gl is None:
            return "GL840 not connected"
        if self.tripped:
            return "failsafe tripped, re-arm first"
        if self.gl.data_age() > MAX_DATA_AGE:
            return "no fresh GL840 data"
        t = self.gl.max_temperature()
        if t is not None and t >= self.t_max:
            return f"{t:.1f} °C at or above the limit"
        return None

    #===========================================================

    def rearm_blocker(self):
        """None if the failsafe may be re-armed now, otherwise what still has to happen."""
        if self.gl is None:
            return "Connect the GL840 first."
        if self.gl.data_age() > MAX_DATA_AGE:
            return "Waiting for fresh data from the GL840."
        need = self.t_max - REARM_MARGIN
        hot = {ch: v for ch, v in self.gl.get_state().items() if v is not None and v >= need}
        if hot:
            ch, v = max(hot.items(), key=lambda kv: kv[1])
            return (f"Wait until all channels are below {need:.1f} °C "
                    f"(CH{ch} is at {v:.1f} °C, {v - need:.1f} °C to go).")
        return None

    #===========================================================

    def check_failsafe(self, t_max, age):
        """Trips (heaters OFF) if too hot, or if the data stops while a heater is on."""
        if self.tripped:
            return
        reason = None
        if t_max is not None and t_max > self.t_max:
            reason = f"T {t_max:.1f} °C above {self.t_max:.0f} °C limit"
        elif self.heaters_on() and age > MAX_DATA_AGE:
            reason = f"no GL840 data for {age:.0f} s"
        if reason is None:
            return

        self.heaters_off()
        self.tripped, self.trip_reason = True, reason
        ev.critical(f"FAILSAFE: {reason} -> heater channel(s) {HEATER_CHANNELS} OFF")
        self.snapshot("trip")                                # picture of the moment it tripped

    #===========================================================
    #   OPERATOR ACTIONS (buttons)
    #===========================================================

    def channel_on(self, ch):
        if self.dp is None:
            ev.warning(f"CH{ch} ON refused: the Rigol is not connected.")
            return
        if ch in HEATER_CHANNELS:
            why = self.heater_lock_reason()
            if why:
                ev.warning(f"CH{ch} (heater) ON refused: {why}.")
                return
        self.rigol_on(ch)
        ev.info(f"Rigol CH{ch} ON by operator")

    #===========================================================

    def channel_off(self, ch):
        self.rigol_off(ch)
        ev.info(f"Rigol CH{ch} OFF by operator")

    #===========================================================

    def all_off(self):
        for ch in RIGOL_CHANNELS:
            self.rigol_off(ch)
        ev.info("All Rigol outputs OFF")

    #===========================================================

    def silence(self):
        self.alarm.silenced = True
        ev.info("Alarm silenced by operator")

    #===========================================================

    def rearm(self):
        why = self.rearm_blocker()
        if why:
            ev.warning(f"Cannot re-arm yet: {why}")
            QtWidgets.QMessageBox.information(self, "Cannot re-arm yet", why)
            return
        self.tripped, self.trip_reason = False, ""
        self.alarm.set_active(False)
        ev.info("Failsafe re-armed. Heaters stay OFF until you switch them on.")
        self.tick()

    #===========================================================

    def toggle_thermocouple(self, ch):
        """Tile clicked: hides or shows that line. The failsafe always watches every channel."""
        self.tcurves[ch].setVisible(not self.tcurves[ch].isVisible())

    #===========================================================

    def line_visibility_changed(self, ch):
        """A line was hidden or shown (tile click or legend click): grey or colour the tile to match."""
        self.tc_shown[ch] = self.tcurves[ch].isVisible()
        self.update_tc_tile(ch, self.last_state.get(ch))

    #===========================================================

    def toggle_log(self):
        if self.datalog.active:
            self.log_timer.stop()
            self.datalog.stop()
        else:
            try:
                self.datalog.start()
                self.log_sample()                            # first sample right away
                self.log_timer.start(int(LOG_PERIOD * 1000))
            except (OSError, sqlite3.Error) as e:
                ev.error(f"Cannot start logging in {DATA_DIR}: {err(e)}")
        self.update_log_widgets()

    #===========================================================

    def log_sample(self):
        """Every LOG_PERIOD: stores the newest values (already measured by the drivers, no extra traffic)."""
        if self.gl:
            state, t_max = self.gl.get_state(), self.gl.max_temperature()
        else:
            state, t_max = {ch: None for ch in TC_CHANNELS}, None
        psu = {}
        for ch in RIGOL_CHANNELS:
            v, a, _ = self.rigol_measure(ch) if self.dp else (None, None, None)
            psu[ch] = (self.rigol_cmd[ch], v, a)
        try:
            self.datalog.write(time.time(), state, psu, t_max, self.tripped)
        except sqlite3.Error as e:
            self.log_timer.stop()
            self.datalog.active = False
            ev.error(f"Data log stopped, cannot write: {err(e)}")

    #===========================================================
    #   EVERY SECOND
    #===========================================================

    def tick(self):
        now = time.time()

        # 1. read the latest values (the drivers' own threads keep them fresh)
        if self.gl:
            state, t_max, age = self.gl.get_state(), self.gl.max_temperature(), self.gl.data_age()
        else:
            state, t_max, age = {ch: None for ch in TC_CHANNELS}, None, float("inf")
        over = t_max is not None and t_max > self.t_max
        self.last_state = state

        # 2. failsafe and alarm
        self.check_failsafe(t_max, age)
        self.alarm.set_active(self.tripped or over)
        self.alarm.tick()

        # 3. console
        if self.gl:
            self.gl.print_state()
        if self.dp:
            self.dp.print_state(channel_id_list=RIGOL_CHANNELS)   # stored values only, no Rigol command

        # 4. PSU values for the window (the data log has its own timer)
        psu, self.psu_real = {}, {}
        for ch in RIGOL_CHANNELS:
            v, a, real = self.rigol_measure(ch) if self.dp else (None, None, None)
            psu[ch] = (self.rigol_cmd[ch], v, a)
            self.psu_real[ch] = real

        # 5. window
        self.update_plots(now, state, psu)
        self.update_tiles(state, t_max, age, over, psu)
        self.update_banner(age, over)
        self.update_buttons()
        self.update_log_widgets()
        self.drain_log()

    #===========================================================
    #   UPDATE THE WINDOW
    #===========================================================

    def update_plots(self, now, state, psu):
        self.times.append(now)
        for ch in TC_CHANNELS:
            self.tdata[ch].append(state[ch] if state[ch] is not None else float("nan"))
            self.tcurves[ch].setData(self.times, self.tdata[ch], connect="finite")
        for ch in RIGOL_CHANNELS:
            _, v, a = psu[ch]
            self.pdata[ch].append(v * a if v is not None and a is not None else float("nan"))
            self.pcurves[ch].setData(self.times, self.pdata[ch], connect="finite")

        mode = self.view.currentText()
        if mode != "Manual":
            span = VIEW_SPANS[mode]
            start = self.times[0] if span is None else max(self.times[0], now - span)
            self.tplot.setXRange(start, now + 1, padding=0.02)
            self.tplot.enableAutoRange(axis="y")
            self.pplot.enableAutoRange(axis="y")

    #===========================================================

    def update_tiles(self, state, t_max, age, over, psu):
        # thermocouples
        for ch in self.tc_tiles:
            self.update_tc_tile(ch, state[ch])

        # max temperature and data age
        if t_max is None:
            self.tile_max.set("---", "off")
        else:
            st = "alarm" if over else "warn" if t_max > self.t_max - WARN_MARGIN else "normal"
            self.tile_max.set(f"{t_max:.2f} °C", st, f"limit {self.t_max:.0f} °C")
        if self.gl is None:
            self.tile_age.set("---", "off", "not connected")
        else:
            self.tile_age.set(f"{age:.0f} s" if age != float("inf") else "---",
                              "alarm" if age > MAX_DATA_AGE else "normal", f"limit {MAX_DATA_AGE:.0f} s")

        # power supply
        lock = self.heater_lock_reason()
        for ch, tile in self.psu_tiles.items():
            on, v, a = psu[ch]
            if self.dp is None:
                tile.set("---", "off", "not connected")
                continue
            meas = "" if v is None or v != v else f"{v * a:.2f} W  ({v:.2f} V, {a:.3f} A)"
            real = self.psu_real.get(ch)                     # what the Rigol itself reports
            if real == "OFF" and on:
                tile.set("OFF", "warn", "switched off by the Rigol itself (OCP/OVP?)")
            elif real == "ON" and not on:
                tile.set("ON", "alarm", "ON although commanded OFF (front panel?)")
            elif not on and ch in HEATER_CHANNELS and lock:
                tile.set("OFF", "off", f"locked: {lock}")    # tells why ON is grey
            else:
                tile.set("ON" if on else "OFF", "normal" if on else "off", meas)

    #===========================================================

    def update_tc_tile(self, ch, v):
        """One thermocouple tile. Hidden from the plot = grey, but the value is still shown
        (and it still turns red above the limit: the failsafe watches it anyway)."""
        tile = self.tc_tiles[ch]
        shown = self.tc_shown[ch]
        hidden = "" if shown else "hidden from plot (click to show)"
        if v is None:
            tile.set("---", "off", "no reading" if shown else hidden)
        elif v > self.t_max:
            tile.set(f"{v:.2f} °C", "alarm", "above limit" if shown else f"above limit, {hidden}")
        elif not shown:
            tile.set(f"{v:.2f} °C", "off", hidden)
        elif v > self.t_max - WARN_MARGIN:
            tile.set(f"{v:.2f} °C", "warn", f"{self.t_max - v:.1f} °C to limit")
        else:
            tile.set(f"{v:.2f} °C", "normal")

    #===========================================================

    def update_banner(self, age, over):
        heaters = "ON" if self.heaters_on() else "OFF"
        if self.tripped:
            self.flash = not self.flash if self.alarm.sounding else False
            bg = "#b71c1c" if self.flash else "#e53935"
            text = f"FAILSAFE TRIPPED: {self.trip_reason}  -  heaters OFF"
        elif over:
            bg, text = "#e53935", "ABOVE LIMIT"
        elif self.gl is None or self.dp is None:
            missing = " and ".join(n for n, d in (("GL840", self.gl), ("Rigol", self.dp)) if d is None)
            bg, text = "#616161", f"Not connected: {missing}  -  heaters locked OFF"
        elif age > MAX_DATA_AGE:
            bg, text = "#ef6c00", f"No GL840 data for {age:.0f} s (reconnecting)  -  heaters locked OFF"
        else:
            bg, text = "#2e7d32", f"Failsafe armed  -  limit {self.t_max:.0f} °C  -  heaters {heaters}"

        if self.datalog.active:
            text += "  -  LOGGING"
        self.banner.setText(text)
        self.banner.setStyleSheet(f"background:{bg}; color:white; border-radius:8px;")

    #===========================================================

    def update_buttons(self):
        """Buttons are only clickable when they make sense; tooltips say why not."""
        lock = self.heater_lock_reason()
        for ch in RIGOL_CHANNELS:
            on = self.rigol_cmd[ch]
            heater_locked = ch in HEATER_CHANNELS and lock is not None
            self.btn_ch_on[ch].setEnabled(self.dp is not None and not on and not heater_locked)
            self.btn_ch_off[ch].setEnabled(self.dp is not None and on)
            if self.dp is None:
                self.btn_ch_on[ch].setToolTip("Rigol not connected")
            elif heater_locked:
                self.btn_ch_on[ch].setToolTip(f"Heater locked: {lock}")
            else:
                self.btn_ch_on[ch].setToolTip("")
        self.btn_all_off.setEnabled(self.dp is not None and any(self.rigol_cmd.values()))

        self.btn_silence.setEnabled(self.alarm.sounding)
        self.btn_rearm.setEnabled(self.tripped)
        if self.tripped:
            why = self.rearm_blocker()
            self.lbl_rearm.setText("<span style='color:#2e7d32'><b>Ready to re-arm.</b></span>" if why is None
                                   else f"<span style='color:#c62828'>{why}</span>")
        else:
            self.lbl_rearm.setText("")

    #===========================================================

    def update_log_widgets(self):
        d = self.datalog
        if d.active:
            secs = int(time.time() - d.start_time)
            self.btn_log.setText("Stop log")
            self.btn_log.setStyleSheet(self.btn_log.styleSheet().replace("#2e7d32", "#c62828"))
            self.lbl_log.setText(f"<span style='color:#c62828'>&#9679; REC</span>  {d.path.name}   "
                                 f"{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}   "
                                 f"{d.rows} samples, every {LOG_PERIOD:g} s")
        else:
            self.btn_log.setText("Start log")
            self.btn_log.setStyleSheet(self.btn_log.styleSheet().replace("#c62828", "#2e7d32"))
            self.lbl_log.setText(f"Not logging (every {LOG_PERIOD:g} s when started)" if d.path is None
                                 else f"Last: {d.path.name}")

    #===========================================================

    def drain_log(self):
        """Moves new events from the queue into the event log panel (colour by level)."""
        colors = {log.CRITICAL: "#c62828", log.ERROR: "#c62828", log.WARNING: "#ef6c00"}
        while True:
            try:
                r = gui_log_queue.get_nowait()
            except queue.Empty:
                break
            t = time.strftime("%H:%M:%S", time.localtime(r.created))
            c = colors.get(r.levelno, "#222")
            w = "bold" if r.levelno >= log.CRITICAL else "normal"
            self.event_log.appendHtml(f"<span style='color:{c}; font-weight:{w}'>{t}  [{r.name}]  "
                                      f"{r.getMessage()}</span>")

    #===========================================================
    #   CLOSING
    #===========================================================

    def closeEvent(self, event):
        msg = "Stop monitoring and switch all Rigol outputs OFF?"
        if self.datalog.active:
            msg += "\nThe running data log will be closed."
        answer = QtWidgets.QMessageBox.question(self, "Stop TVAC monitor", msg)
        if answer == QtWidgets.QMessageBox.StandardButton.Yes:
            event.accept()
        else:
            event.ignore()

    #===========================================================

    def shutdown(self):
        """Runs after the window closed: log closed, outputs OFF, threads stopped."""
        self.log_timer.stop()
        self.datalog.stop()
        if self.dp:
            for ch in RIGOL_CHANNELS:
                self.rigol_off(ch)
            time.sleep(3)                                    # let the Rigol loop send OFF
        if self.camera:
            self.camera.stop()
        if self.gl:
            self.gl.stop_loop()
        log.info("Stopped.")


#===========================================================
#   10. START
#===========================================================

def build():
    app = pg.mkQApp("TVAC monitor")
    win = TvacMonitor()
    ev.info(f"Drivers: GL840 {DRIVER_VERSIONS['graphtec']}, Rigol {DRIVER_VERSIONS['rigol']}")
    ev.info("Press Connect to connect the GL840 and the Rigol.")
    win.update_connection_widgets()
    win.tick()
    win.show()
    return app, win


#===========================================================

def main():
    app, win = build()
    try:
        app.exec()
    finally:
        win.shutdown()


if __name__ == "__main__":
    main()
