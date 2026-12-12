"""
TVAC GUI
========
Reads thermocouples from a Graphtec GL840, controls a Rigol DP832 power supply,
switches the failsafe channels off when it gets too hot, beeps, logs data and
shows a camera picture.

Start it with:
    py TVAC_GUI_main.py                        # uses settings.toml next to this file
    py TVAC_GUI_main.py other_settings.toml    # uses another settings file

Everything you may want to change (IPs, channels, limits, camera, driver folders)
is in settings.toml, not in the code.

This file is only the window. The work is done in the tvac_gui folder:
    settings.py                      settings.toml, driver repos, constants, channel names, logging
    failsafe.py                      all safety rules (trip, re-arm, heater lock)
    datalog.py                       SQLite test records in TVAC_records/
    widgets.py                       tiles, buttons, number boxes, colours, alarm sound
    devices/graphtec_interface.py    GL840: connect, channels, readings, °C/h
    devices/rigol_interface.py       Rigol: connect, one command at a time, ON/OFF, PSU settings
    devices/camera_interface.py      USB camera or camera_server.py stream

How this file is organised (top to bottom):
    Layout          build the window
    Camera          show the picture, snapshots
    Connections     Connect / Disconnect buttons
    Safety          heaters on/off, failsafe check
    Buttons         operator actions and dialogs
    Every second    tick(): read, failsafe, update the window
    Closing         confirm, switch everything off
"""
import time
import queue
import sqlite3
import logging as log

import pyqtgraph as pg
from pyqtgraph.Qt import QtCore, QtGui, QtWidgets

from tvac_gui.settings import (SETTINGS_FILE, DRIVER_VERSIONS, TC_CHANNELS, LOGGER_CHANNELS, GRAPHTEC_IP,
                           RIGOL_IP, RIGOL_CHANNELS, RIGOL_LIMITS, T_MAX, MAX_DATA_AGE, CAMERA_SOURCE,
                           CAMERA_FPS, CAMERA_RETRY, CAMERA_WIDTH, DATA_DIR, LOG_PERIOD, RATE_WINDOW,
                           TC_NAMES, save_tc_names, ev, gui_log_queue, err)
from tvac_gui.devices.graphtec_interface import GraphtecInterface, MAX_RATE_WINDOW
from tvac_gui.devices.rigol_interface import RigolInterface
from tvac_gui.failsafe import Failsafe
from tvac_gui.devices.camera_interface import Camera, cv2
from tvac_gui.datalog import DataLog, todays_databases, describe
from tvac_gui.widgets import Tile, button, NumberBox, Alarm, PALETTE, PSU_COLORS, VIEW_SPANS


UNITS = {"s": 1, "min": 60, "h": 3600}                       # units of the °C/h window


class TvacMonitor(QtWidgets.QMainWindow):

    def __init__(self):
        super().__init__()

        # devices and rules
        self.gl = GraphtecInterface()
        self.rigol = RigolInterface()
        self.failsafe = Failsafe()
        self.alarm = Alarm()
        self.camera = None                                   # Camera, None = not connected
        self.datalog = DataLog()

        # data for the window
        self.psu_real = {ch: None for ch in RIGOL_CHANNELS}  # what the Rigol reports
        self.times = []
        self.tdata = {ch: [] for ch in TC_CHANNELS}
        self.pdata = {ch: [] for ch in RIGOL_CHANNELS}
        self.tc_shown = {ch: True for ch in TC_CHANNELS}     # click a thermocouple tile to hide/show its line
        self.last_state = {ch: None for ch in TC_CHANNELS}
        self.last_rates = {}                                 # °C/h per channel (tvac_gui/devices/graphtec_interface.py)
        self.keep_outputs = False                            # chosen when closing the window
        self.flash = False
        self.colors = {ch: QtGui.QColor(PALETTE[(ch - 1) % len(PALETTE)]) for ch in LOGGER_CHANNELS}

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
        """Start/Stop test and plot view: always visible under the banner."""
        bar = QtWidgets.QHBoxLayout()

        self.btn_log = button("Start test", "#2e7d32", 32)
        self.btn_log.setMinimumWidth(120)
        self.btn_log.clicked.connect(self.toggle_test)
        self.lbl_log = QtWidgets.QLabel("No test running")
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
        lay = QtWidgets.QVBoxLayout(box)

        self.btn_channels = button("Select channels", "#455a64", 28)
        self.btn_channels.clicked.connect(self.choose_channels)

        # °C/h window: number + unit. Only changes what the tiles show, so it can be changed any time.
        value, unit = self.split_duration(RATE_WINDOW)
        self.rate_value = NumberBox(value, 0.1, 999, decimals=1)
        self.rate_value.setFixedWidth(60)
        self.rate_unit = QtWidgets.QComboBox()
        self.rate_unit.addItems(list(UNITS))
        self.rate_unit.setCurrentText(unit)
        tip = ("°C/h on the tiles = (mean of the last minute - mean of the same minute this long ago) / this time.\n"
               "E.g. 5 h: +0.1 °C/h means the sensor changed 0.5 °C in the last 5 h.\n"
               "2 s to 24 h. Display only: can be changed during a test.")
        for w in (self.rate_value, self.rate_unit):
            w.setToolTip(tip)
        self.rate_value.valueChanged.connect(lambda _: self.set_rate_window())
        self.rate_unit.currentTextChanged.connect(lambda _: self.set_rate_window())

        top = QtWidgets.QHBoxLayout()
        top.addWidget(QtWidgets.QLabel("°C/h over the last"))
        top.addWidget(self.rate_value)
        top.addWidget(self.rate_unit)
        top.addStretch(1)
        top.addWidget(self.btn_channels)
        lay.addLayout(top)

        self.tc_grid = QtWidgets.QGridLayout()
        lay.addLayout(self.tc_grid)
        self.tc_tiles = {}
        self.tile_max = Tile("Max temperature", size=18)
        self.tile_age = Tile("Logger data age", size=18)
        self._fill_thermocouple_grid()
        return box

    #===========================================================

    def _fill_thermocouple_grid(self):
        """(Re)builds the tiles for the channels in TC_CHANNELS, 3 per row, max/age tiles below."""
        for tile in self.tc_tiles.values():
            self.tc_grid.removeWidget(tile)
            tile.deleteLater()
        self.tc_tiles = {}

        for i, ch in enumerate(TC_CHANNELS):
            self.tc_tiles[ch] = Tile("", size=18)
            self.tc_tiles[ch].make_clickable(lambda c=ch: self.toggle_thermocouple(c),
                                             "Left click: hide / show in the plot\nRight click: rename",
                                             right_click=lambda c=ch: self.rename_channel(c))
            self.tc_grid.addWidget(self.tc_tiles[ch], i // 3, i % 3)
        self.update_tc_titles()

        row = (len(TC_CHANNELS) + 2) // 3
        self.tc_grid.addWidget(self.tile_max, row, 0)
        self.tc_grid.addWidget(self.tile_age, row, 1)

    #===========================================================

    def tc_label(self, ch):
        """'CH14' or 'CH14 bearing inner' (plain text, for the legend and messages)."""
        name = TC_NAMES.get(ch, "")
        return f"CH{ch} {name}" if name else f"CH{ch}"

    #===========================================================

    def update_tc_titles(self):
        """Tile titles: colour square, channel, name in bold."""
        for ch, tile in self.tc_tiles.items():
            name = TC_NAMES.get(ch, "")
            tile.set_title(f"<span style='color:{self.colors[ch].name()}'>&#9632;</span> CH{ch}"
                           + (f"  <b>{name.replace('<', '&lt;')}</b>" if name else ""))

    #===========================================================

    def _build_psu_box(self):
        """All three outputs: a tile with ON / OFF each, Edit outputs for V / I / OVP / OCP / failsafe, ALL OFF."""
        box = QtWidgets.QGroupBox("Power supply (Rigol DP832)")
        lay = QtWidgets.QVBoxLayout(box)

        self.btn_psu_settings = button("Edit outputs", "#455a64", 28)
        self.btn_psu_settings.clicked.connect(self.edit_psu_settings)
        top = QtWidgets.QHBoxLayout()
        top.addStretch(1)
        top.addWidget(self.btn_psu_settings)
        lay.addLayout(top)

        g = QtWidgets.QGridLayout()
        lay.addLayout(g)
        self.psu_tiles, self.btn_ch_on, self.btn_ch_off = {}, {}, {}
        for i, ch in enumerate(RIGOL_CHANNELS):
            self.psu_tiles[ch] = Tile("", size=15)
            self.btn_ch_on[ch] = button("ON", "#2e7d32", 28)
            self.btn_ch_off[ch] = button("OFF", "#616161", 28)
            self.btn_ch_on[ch].clicked.connect(lambda _=False, c=ch: self.channel_on(c))
            self.btn_ch_off[ch].clicked.connect(lambda _=False, c=ch: self.channel_off(c))

            buttons = QtWidgets.QHBoxLayout()
            buttons.addWidget(self.btn_ch_on[ch])
            buttons.addWidget(self.btn_ch_off[ch])
            col = QtWidgets.QVBoxLayout()
            col.addWidget(self.psu_tiles[ch])
            col.addLayout(buttons)
            g.addLayout(col, 0, i)

        self.btn_all_off = button("ALL OUTPUTS OFF", "#c62828", 34)
        self.btn_all_off.clicked.connect(self.all_off)
        g.addWidget(self.btn_all_off, 1, 0, 1, len(RIGOL_CHANNELS))
        self.update_psu_titles()
        return box

    #===========================================================

    def update_psu_titles(self):
        """Tile titles: channel, failsafe mark, set voltage and current."""
        for ch, tile in self.psu_tiles.items():
            s = self.rigol.settings.get(ch)                  # read from the Rigol on connect
            mark = " <span style='color:#c62828'><b>failsafe</b></span>" if ch in self.failsafe.channels else ""
            setp = f"{s['voltage']:g} V / {s['current']:g} A" if s else "- V / - A"
            tile.set_title(f"<b>CH{ch}</b>{mark}<br><span style='color:#555'>{setp}</span>")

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

        # trip limit: typing changes nothing until Set is pressed and confirmed
        row = QtWidgets.QHBoxLayout()
        row.addWidget(QtWidgets.QLabel("Trip limit"))
        self.spin_limit = NumberBox(self.failsafe.limit, -50, 300, decimals=1, suffix=" °C")
        self.spin_limit.valueChanged.connect(lambda _: self.update_limit_widgets())
        row.addWidget(self.spin_limit, stretch=1)
        self.btn_set_limit = button("Set", "#1565c0", 28)
        self.btn_set_limit.clicked.connect(self.set_limit)
        row.addWidget(self.btn_set_limit)
        g.addLayout(row, 1, 0, 1, 2)

        self.lbl_limit = QtWidgets.QLabel("")
        g.addWidget(self.lbl_limit, 2, 0, 1, 2)

        self.lbl_rearm = QtWidgets.QLabel("")
        self.lbl_rearm.setWordWrap(True)
        g.addWidget(self.lbl_rearm, 3, 0, 1, 2)
        self.update_limit_widgets()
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
            pos=self.failsafe.limit, angle=0, pen=pg.mkPen("r", width=2, style=QtCore.Qt.PenStyle.DashLine),
            label="Trip {value:.0f} °C", labelOpts={"position": 0.97, "color": "r", "anchors": [(1, 1), (1, 1)]})
        self.tplot.addItem(self.limit_line)
        self.tcurves = {}
        for ch in TC_CHANNELS:
            self._add_curve(ch)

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

    def _add_curve(self, ch):
        """One temperature line. Clicking its legend entry also hides/shows it."""
        self.tcurves[ch] = self.tplot.plot(pen=pg.mkPen(self.colors[ch], width=2), name=self.tc_label(ch))
        self.tcurves[ch].visibleChanged.connect(lambda c=ch: self.line_visibility_changed(c))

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
        _, t_max, _ = self.gl.readings()
        self.camera.snapshot(why, f"Tmax {t_max:.2f} C" if t_max is not None else "")

    #===========================================================
    #   CONNECTIONS
    #   Only when the operator presses Connect. The connect runs
    #   in a background thread so the window never freezes; the
    #   result is picked up by poll_connections().
    #===========================================================

    def toggle_gl840(self):
        if not self.gl.connected:
            self.gl.connect()
            return
        if self.heaters_on():
            self.heaters_off()
            ev.warning("Heaters switched OFF: no temperature monitoring without the GL840.")
        self.gl.disconnect()

    #===========================================================

    def toggle_rigol(self):
        if self.rigol.connected:
            self.rigol.disconnect()
            self.update_psu_titles()
        else:
            self.rigol.connect()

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
        self.gl.poll()
        if self.rigol.poll():
            self.update_psu_titles()
            self.tick()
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

        show(self.lbl_gl, "GL840", self.gl.connected, self.gl.connecting, GRAPHTEC_IP)
        show(self.lbl_dp, "Rigol", self.rigol.connected, self.rigol.connecting, RIGOL_IP)
        for btn, device in ((self.btn_gl, self.gl), (self.btn_dp, self.rigol)):
            btn.setText("Disconnect" if device.connected else "Connect")
            btn.setEnabled(not device.connecting)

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
    #   SAFETY
    #   The rules are in tvac_gui/failsafe.py; here they are applied
    #   to the real Rigol outputs.
    #===========================================================

    def heaters_on(self):
        """True if any failsafe channel is commanded ON."""
        return any(self.rigol.cmd.get(ch) for ch in self.failsafe.channels)

    #===========================================================

    def heaters_off(self):
        for ch in self.failsafe.channels:
            self.rigol.off(ch)

    #===========================================================

    def heater_lock_reason(self):
        _, t_max, age = self.gl.readings()
        return self.failsafe.heater_lock_reason(self.gl.connected, t_max, age)

    #===========================================================

    def rearm_blocker(self):
        state, _, age = self.gl.readings()
        return self.failsafe.rearm_blocker(self.gl.connected, state, age)

    #===========================================================

    def check_failsafe(self, t_max, age):
        """Trips (failsafe channels OFF) if too hot, or if the data stops while a heater is on."""
        reason = self.failsafe.check(t_max, age, self.heaters_on(), self.gl.connected)
        if reason is None:
            return
        self.heaters_off()
        ev.critical(f"FAILSAFE: {reason} -> heater channel(s) {self.failsafe.channels} OFF")
        self.snapshot("trip")                                # picture of the moment it tripped

    #===========================================================
    #   OPERATOR ACTIONS (buttons)
    #===========================================================

    def channel_on(self, ch):
        if not self.rigol.connected:
            ev.warning(f"CH{ch} ON refused: the Rigol is not connected.")
            return
        if ch in self.failsafe.channels:
            why = self.heater_lock_reason()
            if why:
                ev.warning(f"CH{ch} (heater) ON refused: {why}.")
                return
        if self.rigol.on(ch):
            ev.info(f"Rigol CH{ch} ON by operator")

    #===========================================================

    def channel_off(self, ch):
        self.rigol.off(ch)
        ev.info(f"Rigol CH{ch} OFF by operator")

    #===========================================================

    def all_off(self):
        self.rigol.all_off()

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
        self.failsafe.rearm()
        self.alarm.set_active(False)
        ev.info("Failsafe re-armed. Heaters stay OFF until you switch them on.")
        self.tick()

    #===========================================================

    def set_limit(self):
        """Set pressed: confirm, then use the new trip limit (for this session; settings.toml keeps its value)."""
        new, old = round(self.spin_limit.value(), 1), self.failsafe.limit
        if new == old:
            return
        msg = f"Change the trip limit from {old:.1f} °C to {new:.1f} °C?"
        _, t, _ = self.gl.readings()
        if t is not None and t > new:
            msg += f"\n\nWarning: {t:.1f} °C is already above {new:.1f} °C. The failsafe will trip at once."
        answer = QtWidgets.QMessageBox.question(self, "Change trip limit", msg)
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            self.spin_limit.setValue(old)                    # back to the active value
            return
        ev.info(f"Trip limit changed from {old:.1f} °C to {new:.1f} °C by operator")
        self.failsafe.limit = new
        self.limit_line.setValue(new)
        self.update_limit_widgets()
        self.tick()

    #===========================================================

    def update_limit_widgets(self):
        limit = self.failsafe.limit
        pending = round(self.spin_limit.value(), 1) != limit
        self.btn_set_limit.setEnabled(pending)
        note = f"settings file: {T_MAX:.1f} °C" if limit != T_MAX else f"from {SETTINGS_FILE.name}"
        text = f"Active: <b>{limit:.1f} °C</b> ({note}), re-arm below <b>{self.failsafe.rearm_level():.1f} °C</b>"
        if pending:
            text += "<br><span style='color:#c62828'>Press Set to use the new value.</span>"
        self.lbl_limit.setText(text)

    #===========================================================

    def choose_channels(self):
        """Select channels pressed: pick logger channels CH1..CH20 (only while no test runs)."""
        if self.datalog.active:
            QtWidgets.QMessageBox.information(self, "Channels", "Stop the test before changing channels.")
            return

        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("Select thermocouple channels")
        lay = QtWidgets.QVBoxLayout(dlg)
        lay.addWidget(QtWidgets.QLabel("Tick the channels to read, show, log and watch with the failsafe.\n"
                                       "The names are optional (e.g. 'bearing inner ring')."))

        grid = QtWidgets.QGridLayout()
        grid.setHorizontalSpacing(8)
        boxes, name_fields = {}, {}
        for ch in LOGGER_CHANNELS:
            boxes[ch] = QtWidgets.QCheckBox(f"CH{ch}")
            boxes[ch].setChecked(ch in TC_CHANNELS)
            name_fields[ch] = QtWidgets.QLineEdit(TC_NAMES.get(ch, ""))
            name_fields[ch].setPlaceholderText("name")
            name_fields[ch].setMinimumWidth(170)
            row, col = (ch - 1) % 10, 3 * ((ch - 1) // 10)       # CH1-10 left, CH11-20 right
            grid.addWidget(boxes[ch], row, col)
            grid.addWidget(name_fields[ch], row, col + 1)
        grid.setColumnMinimumWidth(2, 20)
        lay.addLayout(grid)

        quick = QtWidgets.QHBoxLayout()
        for text, state in (("All", True), ("None", False)):
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(lambda _=False, st=state: [x.setChecked(st) for x in boxes.values()])
            quick.addWidget(b)
        quick.addStretch(1)
        lay.addLayout(quick)
        lay.addWidget(self._ok_cancel(dlg))

        if not self.run_dialog(dlg):
            return
        chosen = [ch for ch in LOGGER_CHANNELS if boxes[ch].isChecked()]
        if not chosen:
            QtWidgets.QMessageBox.warning(self, "Channels", "Select at least one channel.")
            return
        self.set_names({ch: f.text().strip() for ch, f in name_fields.items()})
        self.apply_channels(chosen)

    #===========================================================

    def apply_channels(self, chosen):
        """Switches to a new set of thermocouple channels: tiles, plot lines, GL840 reads, failsafe."""
        if chosen == TC_CHANNELS:
            return
        added = [ch for ch in chosen if ch not in TC_CHANNELS]
        removed = [ch for ch in TC_CHANNELS if ch not in chosen]
        self.gl.set_channels(chosen)                         # also changes TC_CHANNELS for every file

        # plot lines: remove old ones, add new ones (with an empty past)
        for ch in removed:
            self.tplot.removeItem(self.tcurves.pop(ch))
            self.tdata.pop(ch, None)
            self.tc_shown.pop(ch, None)
        for ch in added:
            self._add_curve(ch)
            self.tdata[ch] = [float("nan")] * len(self.times)
            self.tc_shown[ch] = True

        self.refresh_legend()

        self.last_state = {ch: self.last_state.get(ch) for ch in chosen}
        self._fill_thermocouple_grid()
        ev.info(f"Thermocouple channels changed to {', '.join(f'CH{c}' for c in chosen)}"
                + (f"  (added {added})" if added else "") + (f"  (removed {removed})" if removed else ""))
        self.tick()

    #===========================================================

    def refresh_legend(self):
        """Legend in channel order, with the names."""
        legend = self.tplot.plotItem.legend
        legend.clear()
        for ch in sorted(self.tcurves):
            legend.addItem(self.tcurves[ch], self.tc_label(ch))

    #===========================================================

    def rename_channel(self, ch):
        """Right click on a tile: give the channel a name (also during a test; the rename is logged)."""
        name = self.ask_text(f"Rename CH{ch}", f"Name for CH{ch} (empty = no name):", TC_NAMES.get(ch, ""))
        if name is not None:
            self.set_names({ch: name})

    #===========================================================

    def ask_text(self, title, label, text):
        """Text input dialog; None = Cancel. (Separate function so tests can replace it.)"""
        new, ok = QtWidgets.QInputDialog.getText(self, title, label, text=text)
        return new.strip() if ok else None

    #===========================================================

    def set_names(self, names):
        """Changes channel names {ch: name}, saves them to channel_names.toml and logs each change."""
        changed = False
        for ch, name in names.items():
            old = TC_NAMES.get(ch, "")
            if name == old:
                continue
            TC_NAMES[ch] = name
            ev.info(f"CH{ch} renamed: '{old}' -> '{name}'" if old else f"CH{ch} named '{name}'")
            changed = True
        if not changed:
            return
        self.datalog.update_names(TC_NAMES)
        try:
            save_tc_names()
        except OSError as e:
            ev.warning(f"Names not saved to file: {err(e)}")
        self.update_tc_titles()
        for ch, curve in self.tcurves.items():
            curve.opts["name"] = self.tc_label(ch)
        self.refresh_legend()

    #===========================================================

    def edit_psu_settings(self):
        """Edit outputs pressed: V / I / OVP / OCP and failsafe per channel. Applied only after OK + Yes."""
        if self.datalog.active:
            QtWidgets.QMessageBox.information(self, "Power supply", "Stop the test before changing the power supply.")
            return
        if not self.rigol.connected:
            QtWidgets.QMessageBox.information(self, "Power supply", "Connect the Rigol first: the settings are "
                                                                    "read from it and sent to it.")
            return

        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("Edit power supply outputs")
        lay = QtWidgets.QVBoxLayout(dlg)
        grid = QtWidgets.QGridLayout()
        for col, text in enumerate(["", "Failsafe", "Voltage [V]", "Current [A]", "OVP [V]", "OCP [A]"]):
            grid.addWidget(QtWidgets.QLabel(f"<b>{text}</b>"), 0, col)

        def spin(value, top, decimals):
            box = NumberBox(value, 0, top, decimals)
            box.setMinimumWidth(80)
            return box

        rows = {}
        for r, ch in enumerate(RIGOL_CHANNELS, start=1):
            s = self.rigol.settings[ch]
            vmax, imax, ovpmax, ocpmax = RIGOL_LIMITS[ch]
            fs = QtWidgets.QCheckBox()
            fs.setChecked(ch in self.failsafe.channels)
            v = spin(s["voltage"], vmax, 3)
            a = spin(s["current"], imax, 3)
            ovp = spin(s.get("ovp", vmax * 1.1), ovpmax, 3)
            ocp = spin(s.get("ocp", imax * 1.1), ocpmax, 3)
            grid.addWidget(QtWidgets.QLabel(f"<b>CH{ch}</b>"), r, 0)
            for col, w in enumerate((fs, v, a, ovp, ocp), start=1):
                grid.addWidget(w, r, col)
            rows[ch] = (fs, v, a, ovp, ocp)
        lay.addLayout(grid)

        note = QtWidgets.QLabel("Failsafe channels are switched OFF when the trip limit is exceeded, and can "
                                "only be switched ON when it is safe.\nCH1/CH2: max 30 V, 3 A.   CH3: max 5 V, 3 A.")
        note.setStyleSheet("color:#555")
        lay.addWidget(note)
        lay.addWidget(self._ok_cancel(dlg))

        if not self.run_dialog(dlg):
            return

        new_settings, new_failsafe = {}, []
        for ch, (fs, v, a, ovp, ocp) in rows.items():
            new_settings[ch] = {"voltage": round(v.value(), 3), "current": round(a.value(), 3),
                                "ovp": round(ovp.value(), 3), "ocp": round(ocp.value(), 3)}
            if fs.isChecked():
                new_failsafe.append(ch)
        self.apply_psu_settings(new_settings, new_failsafe)

    #===========================================================

    def apply_psu_settings(self, new_settings, new_failsafe):
        """Shows what changes, warns about odd values, asks Yes/No, then uses (and sends) the new settings."""
        lines, warnings, changed = [], [], []
        for ch in RIGOL_CHANNELS:
            old, new = self.rigol.settings[ch], new_settings[ch]
            diffs = [f"{k} {old.get(k, '-')} -> {new[k]}" for k in ("voltage", "current", "ovp", "ocp")
                     if old.get(k) != new[k]]
            if (ch in self.failsafe.channels) != (ch in new_failsafe):
                diffs.append("failsafe " + ("ON" if ch in new_failsafe else "OFF"))
            if diffs:
                lines.append(f"CH{ch}: " + ", ".join(diffs))
                changed.append(ch)
            if new["ovp"] < new["voltage"]:
                warnings.append(f"CH{ch}: OVP {new['ovp']:g} V is below the voltage {new['voltage']:g} V "
                                f"- the output would switch off at once.")
            if new["ocp"] < new["current"]:
                warnings.append(f"CH{ch}: OCP {new['ocp']:g} A is below the current limit {new['current']:g} A "
                                f"- the Rigol switches off at {new['ocp']:g} A before the current limit is reached.")
        if not changed:
            return

        msg = "Apply these power supply settings?\n\n" + "\n".join(lines)
        if warnings:
            msg += "\n\nWarning:\n" + "\n".join(warnings)
        msg += "\n\nThe new values are sent to the Rigol now."
        answer = QtWidgets.QMessageBox.question(self, "Power supply settings", msg)
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return

        self.rigol.settings.clear()
        self.rigol.settings.update(new_settings)             # same dict the driver got at connect
        self.failsafe.channels[:] = new_failsafe
        for line in lines:
            ev.info(f"Power supply settings changed: {line}")
        for ch in changed:
            self.rigol.apply(ch)
        self.update_psu_titles()
        self.tick()

    #===========================================================

    @staticmethod
    def _ok_cancel(dlg):
        box = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok |
                                         QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(dlg.accept)
        box.rejected.connect(dlg.reject)
        return box

    #===========================================================

    def run_dialog(self, dlg):
        """Shows a dialog and returns True for OK (separate function so tests can replace it)."""
        return dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted

    #===========================================================

    def set_rate_window(self):
        """'°C/h over the last' changed: tiles use the new window at once (24 h of readings are kept)."""
        seconds = self.rate_value.value() * UNITS[self.rate_unit.currentText()]
        seconds = min(max(seconds, 2), MAX_RATE_WINDOW)
        if seconds == self.gl.rate_window:
            return
        self.gl.rate_window = seconds
        ev.info(f"°C/h now over the last {self.duration_text(seconds)}")
        self.update_tiles(*self.tile_inputs)

    #===========================================================

    @staticmethod
    def split_duration(seconds):
        """3600 -> (1, 'h'), 300 -> (5, 'min'), 10 -> (10, 's'): the unit that reads best."""
        for unit in ("h", "min"):
            if seconds >= UNITS[unit] and seconds % (UNITS[unit] / 10) == 0:
                return seconds / UNITS[unit], unit
        return seconds, "s"

    #===========================================================

    @classmethod
    def duration_text(cls, seconds):
        value, unit = cls.split_duration(round(seconds) if seconds >= 10 else round(seconds, 1))
        return f"{value:g} {unit}"

    #===========================================================

    def toggle_thermocouple(self, ch):
        """Tile clicked: hides or shows that line. The failsafe always watches every channel."""
        self.tcurves[ch].setVisible(not self.tcurves[ch].isVisible())

    #===========================================================

    def line_visibility_changed(self, ch):
        """A line was hidden or shown (tile click or legend click): grey or colour the tile to match."""
        if ch not in self.tcurves or ch not in self.tc_tiles:    # channel just removed
            return
        self.tc_shown[ch] = self.tcurves[ch].isVisible()
        self.update_tc_tile(ch, self.last_state.get(ch))

    #===========================================================

    def toggle_test(self):
        """Start test: confirm, then log and lock channels + PSU settings. Stop test: confirm, unlock."""
        if self.datalog.active:
            answer = QtWidgets.QMessageBox.question(
                self, "Stop test", "Stop the test?\n\nLogging stops and channels and power supply settings "
                                   "can be changed again. The outputs stay as they are.")
            if answer != QtWidgets.QMessageBox.StandardButton.Yes:
                return
            self.log_timer.stop()
            self.datalog.stop()
            ev.info("Test stopped")
        else:
            psu = "\n".join(f"      CH{ch}: {s['voltage']:g} V, {s['current']:g} A"
                            + (f", OVP {s['ovp']:g} V" if "ovp" in s else "")
                            + (f", OCP {s['ocp']:g} A" if "ocp" in s else "")
                            + ("   (failsafe)" if ch in self.failsafe.channels else "")
                            for ch, s in self.rigol.settings.items()) or "      (Rigol not connected)"
            msg = ("Start the test?\n\n"
                   "While the test runs:\n"
                   "  - all data is logged\n"
                   "  - thermocouple channels cannot be added or removed\n"
                   "  - power supply settings and failsafe channels cannot be changed\n\n"
                   f"Thermocouples: {', '.join(self.tc_label(c) for c in TC_CHANNELS)}\n"
                   f"Trip limit: {self.failsafe.limit:.1f} °C\n"
                   f"Power supply:\n{psu}")
            existing = todays_databases()
            choice = self.ask_start(msg, existing[-1] if existing else None)
            if choice is None:
                return
            try:
                self.datalog.start(self.failsafe.limit, self.rigol.settings, self.failsafe.channels, TC_NAMES,
                                   append_to=existing[-1] if choice == "append" else None)
                ev.info("Test started: thermocouple channels, power supply settings and failsafe channels locked")
                self.log_sample()                            # first sample right away
                self.log_timer.start(int(LOG_PERIOD * 1000))
            except (OSError, sqlite3.Error) as e:
                ev.error(f"Cannot start the test log in {DATA_DIR}: {err(e)}")
        self.tick()                                          # banner and locked buttons update at once

    #===========================================================

    def ask_start(self, msg, existing):
        """'new' = new database, 'append' = add to `existing` (today's newest), None = do not start.
        (Separate function so tests can replace it.)"""
        if existing is None:
            answer = QtWidgets.QMessageBox.question(self, "Start test", msg)
            return "new" if answer == QtWidgets.QMessageBox.StandardButton.Yes else None

        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Icon.Question)
        box.setWindowTitle("Start test")
        box.setText(msg)
        box.setInformativeText(f"Today's folder already has a database:\n{describe(existing)}\n\n"
                               f"Add this test to it, or start a new database?")
        append = box.addButton("Add to this database", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        new = box.addButton("New database", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("Cancel", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(append)
        box.setEscapeButton(cancel)
        box.exec()
        return {append: "append", new: "new"}.get(box.clickedButton())

    #===========================================================

    def psu_values(self):
        """{ch: (commanded ON, V, A)} and {ch: real state} from the Rigol driver's stored values."""
        psu, real = {}, {}
        for ch in RIGOL_CHANNELS:
            v, a, real[ch] = self.rigol.measure(ch) if self.rigol.connected else (None, None, None)
            psu[ch] = (self.rigol.cmd[ch], v, a)
        return psu, real

    #===========================================================

    def log_sample(self):
        """Every LOG_PERIOD: stores the newest values (already measured by the drivers, no extra traffic)."""
        state, t_max, _ = self.gl.readings()
        psu, _ = self.psu_values()
        try:
            self.datalog.write(time.time(), state, psu, t_max, self.failsafe.limit, self.failsafe.tripped)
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
        state, t_max, age = self.gl.readings()
        over = self.failsafe.is_over(t_max)
        self.last_state = state

        # 2. failsafe and alarm
        self.check_failsafe(t_max, age)
        self.alarm.set_active(self.failsafe.tripped or over)
        self.alarm.tick()

        # 3. console (stored values only, no extra device traffic)
        self.gl.print_state()
        self.rigol.print_state()

        # 4. PSU values for the window (the data log has its own timer)
        psu, self.psu_real = self.psu_values()

        # 5. window
        self.update_plots(now, state, psu)
        self.tile_inputs = (state, t_max, age, over, psu)    # kept so a setting change can redraw the tiles
        self.update_tiles(*self.tile_inputs)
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
        fs = self.failsafe

        # thermocouples
        self.last_rates = self.gl.rates()
        for ch in self.tc_tiles:
            self.update_tc_tile(ch, state[ch])

        # max temperature and data age
        if t_max is None:
            self.tile_max.set("---", "off")
        else:
            st = "alarm" if over else "warn" if fs.is_warning(t_max) else "normal"
            self.tile_max.set(f"{t_max:.2f} °C", st, f"limit {fs.limit:.0f} °C")
        if not self.gl.connected:
            self.tile_age.set("---", "off", "not connected")
        else:
            self.tile_age.set(f"{age:.0f} s" if age != float("inf") else "---",
                              "alarm" if age > MAX_DATA_AGE else "normal", f"limit {MAX_DATA_AGE:.0f} s")

        # power supply
        lock = self.heater_lock_reason()
        for ch, tile in self.psu_tiles.items():
            on, v, a = psu[ch]
            if not self.rigol.connected:
                tile.set("---", "off", "not connected")
                continue
            meas = "" if v is None or v != v else f"{v * a:.2f} W  ({v:.2f} V, {a:.3f} A)"
            real = self.psu_real.get(ch)                     # what the Rigol itself reports
            if real == "OFF" and on:
                tile.set("OFF", "warn", "switched off by the Rigol itself (OCP/OVP?)")
            elif real == "ON" and not on:
                tile.set("ON", "alarm", "ON although commanded OFF (front panel?)")
            elif not on and ch in fs.channels and lock:
                tile.set("OFF", "off", f"locked: {lock}")    # tells why ON is grey
            else:
                tile.set("ON" if on else "OFF", "normal" if on else "off", meas)

    #===========================================================

    def update_tc_tile(self, ch, v):
        """One thermocouple tile: value, change in °C/h (tvac_gui/devices/graphtec_interface.py), and a note. Hidden from the plot = grey, but the
        value is still shown (and it still turns red above the limit: the failsafe watches it anyway)."""
        tile = self.tc_tiles[ch]
        shown = self.tc_shown[ch]
        rate, span = self.last_rates.get(ch, (None, 0))
        trend = f"{round(rate, 3) + 0.0:+.3f} °C/h" if rate is not None else "- °C/h"   # + 0.0: no "-0.000"
        if rate is not None and span < 0.9 * self.gl.rate_window:          # window not full yet
            trend += f" (last {self.duration_text(span)})"
        hidden = "hidden from plot (click to show)"
        if v is None:
            tile.set("---", "off", "no reading" if shown else hidden)
        elif self.failsafe.is_over(v):
            tile.set(f"{v:.2f} °C", "alarm", f"{trend}\nabove limit" + ("" if shown else f", {hidden}"))
        elif not shown:
            tile.set(f"{v:.2f} °C", "off", f"{trend}\n{hidden}")
        elif self.failsafe.is_warning(v):
            tile.set(f"{v:.2f} °C", "warn", f"{trend}\n{self.failsafe.limit - v:.1f} °C to limit")
        else:
            tile.set(f"{v:.2f} °C", "normal", trend)

    #===========================================================

    def update_banner(self, age, over):
        fs = self.failsafe
        heaters = "ON" if self.heaters_on() else "OFF"
        if fs.tripped:
            self.flash = not self.flash if self.alarm.sounding else False
            bg = "#b71c1c" if self.flash else "#e53935"
            text = f"FAILSAFE TRIPPED: {fs.reason}  -  heaters OFF"
        elif over:
            bg, text = "#e53935", "ABOVE LIMIT"
        elif self.heaters_on() and not self.gl.connected:
            self.flash = not self.flash
            bg = "#b71c1c" if self.flash else "#e53935"
            on = ", ".join(f"CH{ch}" for ch in self.failsafe.channels if self.rigol.cmd.get(ch))
            text = f"Heater {on} is ON but NOT monitored  -  connect the GL840"
        elif not self.gl.connected or not self.rigol.connected:
            missing = " and ".join(n for n, d in (("GL840", self.gl), ("Rigol", self.rigol)) if not d.connected)
            bg, text = "#616161", f"Not connected: {missing}  -  heaters locked OFF"
        elif age > MAX_DATA_AGE:
            bg, text = "#ef6c00", f"No GL840 data for {age:.0f} s (reconnecting)  -  heaters locked OFF"
        else:
            bg, text = "#2e7d32", f"Failsafe armed  -  limit {fs.limit:.0f} °C  -  heaters {heaters}"

        if self.datalog.active:
            text += "  -  TEST RUNNING"
        self.banner.setText(text)
        self.banner.setStyleSheet(f"background:{bg}; color:white; border-radius:8px;")

    #===========================================================

    def update_buttons(self):
        """Buttons are only clickable when they make sense; tooltips say why not."""
        lock = self.heater_lock_reason()
        connected = self.rigol.connected
        for ch in RIGOL_CHANNELS:
            on = self.rigol.cmd[ch]
            heater_locked = ch in self.failsafe.channels and lock is not None
            self.btn_ch_on[ch].setEnabled(connected and not on and not heater_locked)
            self.btn_ch_off[ch].setEnabled(connected and on)
            if not connected:
                self.btn_ch_on[ch].setToolTip("Rigol not connected")
            elif heater_locked:
                self.btn_ch_on[ch].setToolTip(f"Heater locked: {lock}")
            else:
                self.btn_ch_on[ch].setToolTip("")
        self.btn_all_off.setEnabled(connected and any(self.rigol.cmd.values()))

        self.btn_silence.setEnabled(self.alarm.sounding)
        self.btn_rearm.setEnabled(self.failsafe.tripped)
        running = self.datalog.active                        # a test locks channels and PSU settings
        self.btn_channels.setEnabled(not running)
        self.btn_channels.setToolTip("Locked while the test runs" if running
                                     else "Choose which logger channels (CH1-CH20) to use")
        self.btn_psu_settings.setEnabled(not running and connected)
        self.btn_psu_settings.setToolTip("Locked while the test runs" if running
                                         else "Connect the Rigol first" if not connected
                                         else "Voltage, current, OVP, OCP and failsafe per channel")
        if self.failsafe.tripped:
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
            self.btn_log.setText("Stop test")
            self.btn_log.setStyleSheet(self.btn_log.styleSheet().replace("#2e7d32", "#c62828"))
            self.lbl_log.setText(f"<span style='color:#c62828'>&#9679; TEST {d.test_no} RUNNING</span>  "
                                 f"{d.path.parent.name}/{d.path.name}   "
                                 f"{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}   "
                                 f"{d.rows} samples, every {LOG_PERIOD:g} s")
        else:
            self.btn_log.setText("Start test")
            self.btn_log.setStyleSheet(self.btn_log.styleSheet().replace("#c62828", "#2e7d32"))
            self.lbl_log.setText(f"No test running (logs every {LOG_PERIOD:g} s when started)" if d.path is None
                                 else f"Last test: {d.path.name}")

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
        choice = self.ask_close()
        if choice is None:
            event.ignore()
            return
        self.keep_outputs = choice == "keep"
        event.accept()

    #===========================================================

    def ask_close(self):
        """'off' = switch all outputs OFF, 'keep' = leave the Rigol as it is, None = do not close.
        (Separate function so tests can replace it.)"""
        test = "\n\nThe running test will be stopped and its log closed." if self.datalog.active else ""
        on = [ch for ch, is_on in self.rigol.cmd.items() if is_on] if self.rigol.connected else []
        if not on:                                           # nothing ON: a simple question
            answer = QtWidgets.QMessageBox.question(self, "Close TVAC monitor", "Close the TVAC monitor?" + test)
            return "off" if answer == QtWidgets.QMessageBox.StandardButton.Yes else None

        outputs = ", ".join(f"CH{ch}" + (" (failsafe)" if ch in self.failsafe.channels else "") for ch in on)
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        box.setWindowTitle("Close TVAC monitor")
        box.setText(f"Rigol outputs ON: {outputs}" + test)
        box.setInformativeText("Keep ON = the heaters keep running but NOTHING watches the temperature "
                               "until you start the monitor and connect again (connecting does not "
                               "switch them off).")
        off = box.addButton("Switch all OFF and close", QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
        keep = box.addButton("Keep outputs ON and close", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("Cancel", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)                         # Enter by mistake does not close
        box.setEscapeButton(cancel)
        box.exec()
        return {off: "off", keep: "keep"}.get(box.clickedButton())

    #===========================================================

    def shutdown(self):
        """Runs after the window closed: log closed, outputs OFF, threads stopped."""
        self.log_timer.stop()
        self.datalog.stop()
        self.rigol.shutdown(keep_outputs=self.keep_outputs)
        if self.camera:
            self.camera.stop()
        self.gl.stop()
        log.info("Stopped.")


#===========================================================
#   START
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
