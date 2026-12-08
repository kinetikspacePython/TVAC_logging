"""
TVAC monitor: GL840 temperatures, Rigol DP832 heater control, failsafe, alarm and camera.

    py -3.14 tvac_monitor.py                      # uses settings.toml next to this file
    py -3.14 tvac_monitor.py other_settings.toml  # uses another settings file
"""
import os
import sys
import time
import queue
import tomllib
import threading
import logging as log
from pathlib import Path

import pyqtgraph as pg
from pyqtgraph.Qt import QtCore, QtGui, QtWidgets

# ---------------- settings file ----------------
SETTINGS_FILE = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).with_name("settings.toml")
try:
    with open(SETTINGS_FILE, "rb") as f:
        cfg = tomllib.load(f)
except FileNotFoundError:
    sys.exit(f"Settings file not found: {SETTINGS_FILE}")


def repo_path(key):
    """Driver folder from [repos]; relative paths count from the settings file's folder. Empty = installed package."""
    value = cfg.get("repos", {}).get(key, "")
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute():
        path = (SETTINGS_FILE.parent / path).resolve()
    if not path.is_dir():
        sys.exit(f"[repos] {key} = '{value}' -> folder not found: {path}")
    return path


# put the two driver folders first on the import path, then import the drivers from there
for key in ("graphtec", "rigol"):
    path = repo_path(key)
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
    import cv2                            # USB camera (pip install opencv-python)
except ImportError:
    cv2 = None

try:
    import winsound                       # Windows: real two-tone beep
except ImportError:
    winsound = None                       # other systems: Qt system beep

# ---------------- settings (values from settings.toml) ----------------
GRAPHTEC_IP = cfg["graphtec"]["ip"]
GRAPHTEC_PERIOD = cfg["graphtec"].get("period_s", 1.0)
TC_CHANNELS = cfg["graphtec"]["channels"]

RIGOL_IP = cfg["rigol"]["ip"]
RIGOL_NAME = cfg["rigol"].get("name", "PSU 1")
RIGOL_CHANNELS = cfg["rigol"]["channels"]
SAFE_CHANNEL = cfg["rigol"]["heater_channel"]
rigol_channel_settings = {int(ch): dict(v) for ch, v in cfg["rigol"]["channel_settings"].items()}

T_MAX = cfg["failsafe"]["t_max"]
WARN_MARGIN = cfg["failsafe"].get("warn_margin", 5.0)
MAX_DATA_AGE = cfg["failsafe"].get("max_data_age_s", 5.0)

CAMERA_INDEX = cfg["camera"]["index"] if cfg.get("camera", {}).get("enabled", False) else None
CAMERA_FPS = cfg.get("camera", {}).get("fps", 15)
SNAPSHOT_DIR = cfg.get("camera", {}).get("snapshot_dir", "snapshots")

# ---------------- logging: console + event log in the window ----------------
log_formatter = log.Formatter(
    fmt="{asctime}.{msecs:03.0f} - [{levelname}] [{name}] {message}",
    style="{",
    datefmt="%Y-%m-%d %H:%M:%S",
)
rootLogger = log.getLogger()
consoleHandler = log.StreamHandler()
consoleHandler.setFormatter(log_formatter)
rootLogger.addHandler(consoleHandler)
rootLogger.setLevel("INFO")

ev = log.getLogger("TVAC")                # operator events: shown in the window's event log
gui_log_queue = queue.Queue()


class GuiLogHandler(log.Handler):
    """Collects events and warnings for the window (any thread -> queue -> GUI thread)."""

    def emit(self, record):
        if record.levelno >= log.WARNING or record.name == "TVAC":
            gui_log_queue.put(record)


rootLogger.addHandler(GuiLogHandler())

log.info(f"Settings: {SETTINGS_FILE.resolve()}")
log.info(f"GL840 driver: {Path(gl840.__file__).resolve()}")
log.info(f"Rigol driver: {Path(rigol_dp832.__file__).resolve()}")


# ---------------- alarm sound ----------------
class Alarm:
    """Beeps every second while active, until the operator silences it."""

    def __init__(self):
        self.active = False
        self.silenced = False

    def set_active(self, active):
        if active and not self.active:
            self.silenced = False         # a new alarm always sounds again
        self.active = active

    @property
    def sounding(self):
        return self.active and not self.silenced

    def tick(self):
        if not self.sounding:
            return
        if winsound:
            threading.Thread(target=self._beep, daemon=True).start()
        else:
            QtWidgets.QApplication.beep()

    @staticmethod
    def _beep():
        winsound.Beep(1800, 250)
        winsound.Beep(1200, 250)


# ---------------- USB camera ----------------
class Camera:
    """Reads frames from a USB camera in a background thread; the window shows the latest one."""

    def __init__(self, index):
        self.index = index
        self.log = log.getLogger("Camera")
        self._frame = None
        self.last_frame_time = 0.0
        self._lock = threading.Lock()
        self._running = False

    def start(self):
        self._running = True
        threading.Thread(target=self._run, name="Camera", daemon=True).start()

    def stop(self):
        self._running = False

    def _run(self):
        backend = cv2.CAP_DSHOW if sys.platform.startswith("win") else cv2.CAP_ANY   # DSHOW opens fast on Windows
        cap = cv2.VideoCapture(self.index, backend)
        if not cap.isOpened():
            self.log.warning(f"Cannot open USB camera {self.index}. Check the cable or CAMERA_INDEX.")
            return
        self.log.info(f"USB camera {self.index} opened")
        while self._running:
            ok, frame = cap.read()
            if ok:
                with self._lock:
                    self._frame = frame
                    self.last_frame_time = time.time()
            else:
                time.sleep(0.5)
        cap.release()

    def latest(self):
        with self._lock:
            return None if self._frame is None else self._frame.copy()

    def age(self):
        return float("inf") if self.last_frame_time == 0 else time.time() - self.last_frame_time


# ---------------- small widgets ----------------
TILE_STYLE = {                            # background, border
    "normal": ("#e8f5e9", "#43a047"),
    "warn": ("#fff3e0", "#fb8c00"),
    "alarm": ("#ffebee", "#e53935"),
    "off": ("#f2f2f2", "#9e9e9e"),
}


class Tile(QtWidgets.QFrame):
    """A box with a title, a big value and an optional small line under it."""

    def __init__(self, title, color=None):
        super().__init__()
        self.setObjectName("tile")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(0)
        swatch = f"<span style='color:{color}'>&#9632;</span> " if color else ""
        self.title = QtWidgets.QLabel(f"{swatch}{title}")
        self.value = QtWidgets.QLabel("---")
        self.sub = QtWidgets.QLabel("")
        f = self.value.font()
        f.setPointSize(20)
        f.setBold(True)
        self.value.setFont(f)
        for w in (self.title, self.value, self.sub):
            lay.addWidget(w)
        self.set("---", "off")

    def set(self, text, state, sub=""):
        self.value.setText(text)
        self.sub.setText(sub)
        self.sub.setVisible(bool(sub))
        bg, border = TILE_STYLE[state]
        self.setStyleSheet(f"#tile {{background:{bg}; border:2px solid {border}; border-radius:8px;}}"
                           f"#tile QLabel {{color:#222; background:transparent; border:none;}}")


def button(text, color):
    b = QtWidgets.QPushButton(text)
    b.setMinimumHeight(40)
    b.setStyleSheet(f"QPushButton {{background:{color}; color:white; font-weight:bold; border-radius:6px;"
                    f" padding:6px 12px;}} QPushButton:disabled {{background:#c8c8c8; color:#777;}}")
    return b


# ---------------- main window ----------------
PALETTE = ["#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd", "#8c564b", "#e377c2", "#17becf"]
PSU_COLORS = ["#7f7f7f", "#d62728", "#1f77b4", "#2ca02c"]
VIEW_SPANS = {"Last 5 min": 300, "Last 30 min": 1800, "Last 2 h": 7200, "All": None, "Manual": None}


class TvacMonitor(QtWidgets.QMainWindow):
    def __init__(self, gl, dp):
        super().__init__()
        self.gl, self.dp = gl, dp
        self.t_max = T_MAX
        self.tripped = False
        self.trip_reason = ""
        self.alarm = Alarm()
        self.rigol_cmd = {ch: False for ch in RIGOL_CHANNELS}   # commanded output state
        self.times = []
        self.tdata = {ch: [] for ch in TC_CHANNELS}
        self.pdata = {ch: [] for ch in RIGOL_CHANNELS}
        self.flash = False
        self.colors = {ch: QtGui.QColor(PALETTE[i % len(PALETTE)]) for i, ch in enumerate(TC_CHANNELS)}

        self.setWindowTitle("TVAC monitor")
        self.resize(1400, 860)
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        root = QtWidgets.QVBoxLayout(central)

        # banner: failsafe state, readable from across the room
        self.banner = QtWidgets.QLabel()
        self.banner.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.banner.setMinimumHeight(56)
        bf = self.banner.font()
        bf.setPointSize(18)
        bf.setBold(True)
        self.banner.setFont(bf)
        root.addWidget(self.banner)

        split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        root.addWidget(split, stretch=1)
        split.addWidget(self._build_left_panel())
        split.addWidget(self._build_plots())
        split.setSizes([400, 1000])

        # event log
        self.event_log = QtWidgets.QPlainTextEdit()
        self.event_log.setReadOnly(True)
        self.event_log.setMaximumBlockCount(500)
        self.event_log.setFixedHeight(130)
        logbox = QtWidgets.QGroupBox("Event log")
        QtWidgets.QVBoxLayout(logbox).addWidget(self.event_log)
        root.addWidget(logbox)

        self.timer = QtCore.QTimer()
        self.timer.timeout.connect(self.tick)
        self.timer.start(1000)

        # camera panel (a dock: it can be moved, resized or pulled out as its own window)
        self.camera = None
        if CAMERA_INDEX is not None:
            self._build_camera_dock()

    # ----- layout -----
    def _build_left_panel(self):
        panel = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(panel)

        tc_box = QtWidgets.QGroupBox("Thermocouples")
        grid = QtWidgets.QGridLayout(tc_box)
        self.tc_tiles = {}
        for i, ch in enumerate(TC_CHANNELS):
            self.tc_tiles[ch] = Tile(f"CH{ch}", self.colors[ch].name())
            grid.addWidget(self.tc_tiles[ch], i // 2, i % 2)
        lay.addWidget(tc_box)

        st_box = QtWidgets.QGroupBox("Status")
        row = QtWidgets.QHBoxLayout(st_box)
        self.tile_max = Tile("Max temperature")
        self.tile_age = Tile("Logger data age")
        row.addWidget(self.tile_max)
        row.addWidget(self.tile_age)
        lay.addWidget(st_box)

        psu_box = QtWidgets.QGroupBox("Power supply (Rigol DP832)")
        row = QtWidgets.QHBoxLayout(psu_box)
        self.psu_tiles = {}
        for ch in RIGOL_CHANNELS:
            label = f"CH{ch} (heater)" if ch == SAFE_CHANNEL else f"CH{ch}"
            self.psu_tiles[ch] = Tile(label)
            row.addWidget(self.psu_tiles[ch])
        lay.addWidget(psu_box)

        ctl_box = QtWidgets.QGroupBox("Controls")
        g = QtWidgets.QGridLayout(ctl_box)
        self.btn_on = button(f"Heater ON (CH{SAFE_CHANNEL})", "#2e7d32")
        self.btn_off = button("Heater OFF", "#616161")
        self.btn_silence = button("Silence alarm", "#ef6c00")
        self.btn_rearm = button("Re-arm failsafe", "#1565c0")
        self.btn_on.clicked.connect(self.heater_on)
        self.btn_off.clicked.connect(self.heater_off)
        self.btn_silence.clicked.connect(self.silence)
        self.btn_rearm.clicked.connect(self.rearm)
        g.addWidget(self.btn_on, 0, 0)
        g.addWidget(self.btn_off, 0, 1)
        g.addWidget(self.btn_silence, 1, 0)
        g.addWidget(self.btn_rearm, 1, 1)

        g.addWidget(QtWidgets.QLabel("Trip limit"), 2, 0)
        self.spin_limit = QtWidgets.QDoubleSpinBox()
        self.spin_limit.setRange(0, 200)
        self.spin_limit.setDecimals(1)
        self.spin_limit.setSingleStep(1)
        self.spin_limit.setSuffix(" °C")
        self.spin_limit.setValue(self.t_max)
        self.spin_limit.valueChanged.connect(self.set_limit)
        g.addWidget(self.spin_limit, 2, 1)

        g.addWidget(QtWidgets.QLabel("Plot view"), 3, 0)
        self.view = QtWidgets.QComboBox()
        self.view.addItems(list(VIEW_SPANS))
        self.view.setCurrentText("Last 30 min")
        g.addWidget(self.view, 3, 1)
        lay.addWidget(ctl_box)

        lay.addStretch(1)
        return panel

    def _build_plots(self):
        pg.setConfigOptions(antialias=True)
        box = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)

        self.tplot = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem()}, background="w")
        self.tplot.setLabel("left", "Temperature", "°C")
        self.tplot.showGrid(x=True, y=True, alpha=0.3)
        self.tplot.addLegend(offset=(10, 10), brush=pg.mkBrush(255, 255, 255, 210))
        self.limit_line = pg.InfiniteLine(
            pos=self.t_max, angle=0, pen=pg.mkPen("r", width=2, style=QtCore.Qt.PenStyle.DashLine),
            label="Trip {value:.0f} °C", labelOpts={"position": 0.97, "color": "r", "anchors": [(1, 1), (1, 1)]})
        self.tplot.addItem(self.limit_line)
        self.tcurves = {ch: self.tplot.plot(pen=pg.mkPen(self.colors[ch], width=2), name=f"CH{ch}")
                        for ch in TC_CHANNELS}

        self.vplot = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem()}, background="w")
        self.vplot.setLabel("left", "PSU power", "W")
        self.vplot.showGrid(x=True, y=True, alpha=0.3)
        self.vplot.addLegend(offset=(10, 10), brush=pg.mkBrush(255, 255, 255, 210))
        self.vplot.setXLink(self.tplot)
        self.vcurves = {ch: self.vplot.plot(pen=pg.mkPen(PSU_COLORS[i % len(PSU_COLORS)], width=2), name=f"PSU CH{ch}")
                        for i, ch in enumerate(RIGOL_CHANNELS)}

        for p in (self.tplot, self.vplot):
            p.getAxis("left").setWidth(70)
            p.setClipToView(True)
            p.setDownsampling(auto=True, mode="peak")
            p.getViewBox().setAutoVisible(y=True)
            p.getViewBox().sigRangeChangedManually.connect(lambda *_: self.view.setCurrentText("Manual"))

        box.addWidget(self.tplot)
        box.addWidget(self.vplot)
        box.setSizes([600, 220])
        return box

    def _build_camera_dock(self):
        dock = QtWidgets.QDockWidget("Camera", self)
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        self.cam_view = QtWidgets.QLabel("Starting camera ...")
        self.cam_view.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.cam_view.setMinimumSize(320, 240)
        self.cam_view.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Ignored)
        self.cam_view.setStyleSheet("background:#111; color:#ccc; border-radius:6px;")
        self.btn_snap = button("Snapshot", "#455a64")
        self.btn_snap.clicked.connect(lambda: self.snapshot("manual"))
        lay.addWidget(self.cam_view, stretch=1)
        lay.addWidget(self.btn_snap)
        dock.setWidget(w)
        self.addDockWidget(QtCore.Qt.DockWidgetArea.RightDockWidgetArea, dock)
        self.resizeDocks([dock], [480], QtCore.Qt.Orientation.Horizontal)

        if cv2 is None:
            self.cam_view.setText("OpenCV not installed\npip install opencv-python")
            self.btn_snap.setEnabled(False)
            return
        self.camera = Camera(CAMERA_INDEX)
        self.camera.start()
        self.cam_timer = QtCore.QTimer()
        self.cam_timer.timeout.connect(self.update_camera)
        self.cam_timer.start(int(1000 / CAMERA_FPS))

    def update_camera(self):
        frame = self.camera.latest()
        if frame is None or self.camera.age() > 3:
            self.cam_view.setText("No picture from the camera")
            return
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        h, w, _ = rgb.shape
        img = QtGui.QImage(rgb.data, w, h, 3 * w, QtGui.QImage.Format.Format_RGB888)
        pix = QtGui.QPixmap.fromImage(img).scaled(
            self.cam_view.size(), QtCore.Qt.AspectRatioMode.KeepAspectRatio,
            QtCore.Qt.TransformationMode.SmoothTransformation)
        self.cam_view.setPixmap(pix)

    def snapshot(self, why):
        """Saves the current picture with date, time and max temperature written on it."""
        if self.camera is None:
            return
        frame = self.camera.latest()
        if frame is None:
            ev.warning("Snapshot not saved: no picture from the camera.")
            return
        t_max = self.gl.max_temperature()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        text = f"{stamp}   Tmax {t_max:.2f} C" if t_max is not None else stamp
        cv2.rectangle(frame, (0, 0), (frame.shape[1], 34), (0, 0, 0), -1)
        cv2.putText(frame, text, (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        path = os.path.join(SNAPSHOT_DIR, f"{time.strftime('%Y%m%d_%H%M%S')}_{why}.png")
        cv2.imwrite(path, frame)
        ev.info(f"Snapshot saved: {path}")

    # ----- Rigol helpers -----
    def rigol_on(self, ch):
        self.dp.On(ch)
        self.rigol_cmd[ch] = True

    def rigol_off(self, ch):
        self.dp.Off(ch)
        self.rigol_cmd[ch] = False

    def rigol_measure(self, ch):
        """Measured (voltage [V], current [A]) of a Rigol channel.
        TODO: adapt to your RigolDP832 class, e.g. return self.dp.state[ch]["voltage"], self.dp.state[ch]["current"]"""
        return float("nan"), float("nan")

    # ----- operator actions -----
    def heater_on(self):
        t = self.gl.max_temperature()
        if self.tripped:
            ev.warning("Heater ON refused: failsafe is tripped. Re-arm it first.")
        elif self.gl.data_age() > MAX_DATA_AGE:
            ev.warning("Heater ON refused: no fresh data from the GL840.")
        elif t is not None and t >= self.t_max:
            ev.warning(f"Heater ON refused: {t:.1f} °C is at or above the {self.t_max:.0f} °C limit.")
        else:
            self.rigol_on(SAFE_CHANNEL)
            ev.info(f"Heater ON (Rigol CH{SAFE_CHANNEL}) by operator")

    def heater_off(self):
        self.rigol_off(SAFE_CHANNEL)
        ev.info(f"Heater OFF (Rigol CH{SAFE_CHANNEL}) by operator")

    def silence(self):
        self.alarm.silenced = True
        ev.info("Alarm silenced by operator")

    def rearm(self):
        t = self.gl.max_temperature()
        if t is not None and t > self.t_max:
            ev.warning(f"Cannot re-arm: {t:.1f} °C is still above the {self.t_max:.0f} °C limit.")
        elif self.gl.data_age() > MAX_DATA_AGE:
            ev.warning("Cannot re-arm: no fresh data from the GL840.")
        else:
            self.tripped, self.trip_reason = False, ""
            ev.info("Failsafe re-armed. Heater stays OFF until you switch it on.")

    def set_limit(self, value):
        self.t_max = value
        self.limit_line.setValue(value)
        ev.info(f"Trip limit set to {value:.1f} °C")

    # ----- every second -----
    def tick(self):
        now = time.time()
        state = self.gl.get_state()
        t_max = self.gl.max_temperature()
        age = self.gl.data_age()
        over = t_max is not None and t_max > self.t_max

        # failsafe
        if not self.tripped:
            reason = None
            if over:
                reason = f"T {t_max:.1f} °C above {self.t_max:.0f} °C limit"
            elif age > MAX_DATA_AGE:
                reason = f"no GL840 data for {age:.0f} s"
            if reason:
                self.rigol_off(SAFE_CHANNEL)
                self.tripped, self.trip_reason = True, reason
                ev.critical(f"FAILSAFE: {reason} -> Rigol CH{SAFE_CHANNEL} OFF")
                self.snapshot("trip")                            # picture of the moment it tripped

        # alarm sound: on a trip, and whenever a channel is above the limit
        self.alarm.set_active(self.tripped or over)
        self.alarm.tick()

        self.gl.print_state()
        self.dp.print_state(channel_id_list=RIGOL_CHANNELS)

        # plots
        self.times.append(now)
        for ch in TC_CHANNELS:
            self.tdata[ch].append(state[ch] if state[ch] is not None else float("nan"))
            self.tcurves[ch].setData(self.times, self.tdata[ch], connect="finite")
        for ch in RIGOL_CHANNELS:
            v, i = self.rigol_measure(ch)
            self.pdata[ch].append(v * i)                         # P = U x I
            self.vcurves[ch].setData(self.times, self.pdata[ch], connect="finite")
        mode = self.view.currentText()
        if mode != "Manual":
            span = VIEW_SPANS[mode]
            start = self.times[0] if span is None else max(self.times[0], now - span)
            self.tplot.setXRange(start, now + 1, padding=0.02)
            self.tplot.enableAutoRange(axis="y")
            self.vplot.enableAutoRange(axis="y")

        self.update_panel(state, t_max, age, over)
        self.drain_log()

    def update_panel(self, state, t_max, age, over):
        for ch, tile in self.tc_tiles.items():
            v = state[ch]
            if v is None:
                tile.set("---", "off", "no reading")
            elif v > self.t_max:
                tile.set(f"{v:.2f} °C", "alarm", "above limit")
            elif v > self.t_max - WARN_MARGIN:
                tile.set(f"{v:.2f} °C", "warn", f"{self.t_max - v:.1f} °C to limit")
            else:
                tile.set(f"{v:.2f} °C", "normal")

        if t_max is None:
            self.tile_max.set("---", "off")
        else:
            st = "alarm" if over else "warn" if t_max > self.t_max - WARN_MARGIN else "normal"
            self.tile_max.set(f"{t_max:.2f} °C", st, f"limit {self.t_max:.0f} °C")
        self.tile_age.set(f"{age:.0f} s" if age != float("inf") else "---",
                          "alarm" if age > MAX_DATA_AGE else "normal", f"trip after {MAX_DATA_AGE:.0f} s")

        for ch, tile in self.psu_tiles.items():
            v, i = self.rigol_measure(ch)
            on = self.rigol_cmd[ch]
            meas = "" if v != v else f"{v * i:.2f} W   ({v:.2f} V, {i:.3f} A)"   # v != v -> NaN, not wired yet
            tile.set("ON" if on else "OFF", "normal" if on else "off", meas)

        # banner
        if self.tripped:
            self.flash = not self.flash if self.alarm.sounding else False
            bg = "#b71c1c" if self.flash else "#e53935"
            text = f"FAILSAFE TRIPPED: {self.trip_reason}  -  heater OFF"
        elif over:
            bg, text = "#e53935", "ABOVE LIMIT"
        else:
            heater = "ON" if self.rigol_cmd[SAFE_CHANNEL] else "OFF"
            bg, text = "#2e7d32", f"Failsafe armed  -  limit {self.t_max:.0f} °C  -  heater {heater}"
        self.banner.setText(text)
        self.banner.setStyleSheet(f"background:{bg}; color:white; border-radius:8px;")

        # buttons only active when they make sense
        self.btn_on.setEnabled(not self.tripped and not self.rigol_cmd[SAFE_CHANNEL])
        self.btn_off.setEnabled(self.rigol_cmd[SAFE_CHANNEL])
        self.btn_silence.setEnabled(self.alarm.sounding)
        self.btn_rearm.setEnabled(self.tripped)

    def drain_log(self):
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

    def closeEvent(self, event):
        answer = QtWidgets.QMessageBox.question(
            self, "Stop TVAC monitor", "Stop monitoring and switch the heater OFF?")
        if answer == QtWidgets.QMessageBox.StandardButton.Yes:
            event.accept()
        else:
            event.ignore()


def build():
    gl = GraphtecGL840(ip=GRAPHTEC_IP, channels=TC_CHANNELS, name="GL840", period=GRAPHTEC_PERIOD)
    dp = RigolDP832(ip=RIGOL_IP, settings_dict=rigol_channel_settings, name=RIGOL_NAME)
    app = pg.mkQApp("TVAC monitor")
    gl.start_loop()
    dp.start_loop()
    win = TvacMonitor(gl, dp)
    for ch in RIGOL_CHANNELS:                    # start with every output OFF
        win.rigol_off(ch)
    ev.info("Monitor started. All Rigol outputs OFF. Press 'Heater ON' to start heating.")
    win.show()
    return app, win, gl


def main():
    app, win, gl = build()
    try:
        app.exec()
    finally:
        win.rigol_off(SAFE_CHANNEL)              # always leave the heater off
        if win.camera:
            win.camera.stop()
        time.sleep(3)                            # let the Rigol loop send OFF
        gl.stop_loop()
        log.info("Stopped, OFF command sent to Rigol CH%d", SAFE_CHANNEL)


if __name__ == "__main__":
    main()
