"""
TVAC GUI
========
Reads thermocouples from a Graphtec GL840, controls a Rigol DP832 power supply
and a Huber Unistat (compressor), trips everything OFF outside the trip limits,
beeps, logs data, shows a camera picture and runs a test from a test settings
file stage by stage.

Start it with:
    py main.py                        # uses settings.toml next to this file
    py main.py other_settings.toml    # uses another settings file

What you may want to change (IPs, channels, camera, driver folders) is in
settings.toml. A test (channels, names, PSU settings, trip limits, stages) is
in a test settings file, see test_settings_example.toml.

This file is only the window. The work is done in the core folder:
    config.py                        settings.toml, driver repos, constants, channel names, logging
    failsafe.py                      all safety rules (trip, re-arm, heater lock)
    stages.py                        test settings file, test stages, heater power
    datalog.py                       SQLite test records in TVAC_records/
    widgets.py                       tiles, buttons, number fields, colours, alarm sound
    devices/graphtec_interface.py    GL840: connect, channels, readings, °C/h
    devices/rigol_interface.py       Rigol: connect, one command at a time, ON/OFF, PSU settings
    devices/unistat_interface.py     Huber Unistat: connect, readings, setpoint, control ON/OFF
    devices/camera_interface.py      USB camera or camera_server.py stream

How this file is organised (top to bottom):
    Layout          build the window
    Camera          show the picture, snapshots
    Connections     Connect / Disconnect buttons
    Safety          heaters on/off, failsafe check and trip
    Buttons         operator actions and dialogs
    Test            load a test file, start / stop, stages
    Every second    tick(): read, failsafe, stages, update the window
    Closing         confirm, switch everything off
"""
import math
import time
import queue
import sqlite3
import logging as log

import pyqtgraph as pg
from pyqtgraph.Qt import QtCore, QtGui, QtWidgets

from core.config import (SETTINGS_FILE, DRIVER_VERSIONS, TC_CHANNELS, LOGGER_CHANNELS, GRAPHTEC_IP,
                           RIGOL_IP, RIGOL_CHANNELS, RIGOL_LIMITS, MAX_DATA_AGE, CAMERA_SOURCE,
                           CAMERA_FPS, CAMERA_RETRY, CAMERA_WIDTH, DATA_DIR, LOG_PERIOD, RATE_WINDOW,
                           TC_NAMES, save_tc_names, UNISTAT_IP, UNISTAT_PERIOD, ev, gui_log_queue, err)
from core.devices.graphtec_interface import GraphtecInterface, MAX_RATE_WINDOW
from core.devices.rigol_interface import RigolInterface
from core.devices.unistat_interface import UnistatInterface
from core.failsafe import Failsafe
from core.devices.camera_interface import Camera, cv2
from core.datalog import DataLog, todays_databases, describe
from core.widgets import Tile, button, NumberBox, LimitField, Alarm, PlotHistory, PALETTE, PSU_COLORS, VIEW_SPANS
from core import __version__
from core.stages import (load_plan, PlanError, StageRunner, PowerRegulator, channels_text,
                         END_CHECK_S, END_DEADBAND_K)


UNITS = {"s": 1, "min": 60, "h": 3600}                       # units of the °C/h window


class TvacMonitor(QtWidgets.QMainWindow):

    def __init__(self):
        super().__init__()

        # devices and rules
        self.gl = GraphtecInterface()
        self.rigol = RigolInterface()
        self.unistat = UnistatInterface()                    # hidden if settings.toml has no [unistat] ip
        self.failsafe = Failsafe()
        self.alarm = Alarm()
        self.camera = None                                   # Camera, None = not connected
        self.datalog = DataLog()
        self.plan = None                                     # loaded test settings file (core/stages.py)
        self.runner = None                                   # StageRunner while a test with stages runs
        self.regulator = PowerRegulator()                    # heater power (W) of the running stage
        self.stage_progress = ""
        self.ended_text = ""                                 # how the last test with stages ended
        self.vent_ok = False                                 # [end] stage met: blue "venting allowed" banner
        self.end_checked = 0.0                               # [end] stage: last time T_amb was checked

        # data for the window
        self.psu_real = {ch: None for ch in RIGOL_CHANNELS}  # what the Rigol reports
        # plot history: thermocouple channels (int keys), "psu<ch>" and "uni_<key>" (Unistat lines)
        self.history = PlotHistory(list(TC_CHANNELS) + [f"psu{ch}" for ch in RIGOL_CHANNELS]
                                   + ["uni_internal", "uni_setpoint"])
        self.uni_values, self.uni_age = {}, float("inf")     # latest Unistat readings
        self.tc_shown = {ch: True for ch in TC_CHANNELS}     # click a thermocouple tile to hide/show its line
        self.last_state = {ch: None for ch in TC_CHANNELS}
        self.last_rates = {}                                 # °C/h per channel (core/devices/graphtec_interface.py)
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
        self.setWindowTitle(f"TVAC monitor {__version__}")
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
        self.show_limits()                                   # empty fields, no limit lines yet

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
        """Start/Stop test and plot view, and below them the stage row (only while stages run)."""
        outer = QtWidgets.QVBoxLayout()
        bar = QtWidgets.QHBoxLayout()
        outer.addLayout(bar)

        self.btn_log = button("Start test", "#2e7d32", 32)
        self.btn_log.setMinimumWidth(120)
        self.btn_log.clicked.connect(self.toggle_test)
        self.btn_load = button("Load test file", "#1565c0", 32)
        self.btn_load.setMinimumWidth(130)
        self.btn_load.setToolTip("Load a test settings file: its channels, names, trip limits and power supply "
                                 "settings are shown in the window. Start test then runs its stages.")
        self.btn_load.clicked.connect(self.load_or_unload)
        self.lbl_log = QtWidgets.QLabel("No test running")
        bar.addWidget(self.btn_load)
        bar.addWidget(self.btn_log)
        bar.addWidget(self.lbl_log)
        bar.addStretch(1)

        bar.addWidget(QtWidgets.QLabel("Plot view"))
        self.view = QtWidgets.QComboBox()
        self.view.addItems(list(VIEW_SPANS))
        self.view.setCurrentText("Last 30 min")
        bar.addWidget(self.view)

        self.stage_bar = QtWidgets.QFrame()
        self.stage_bar.setStyleSheet("QFrame { background:#e3f2fd; border-radius:6px; }")
        row = QtWidgets.QHBoxLayout(self.stage_bar)
        row.setContentsMargins(8, 4, 8, 4)
        self.lbl_stage = QtWidgets.QLabel("")
        self.lbl_stage.setWordWrap(True)
        self.btn_pause = button("Pause", "#ef6c00", 30)
        self.btn_pause.setToolTip("Pause: heaters OFF, the stage waits. Resume: the stage starts again "
                                  "(its condition is judged again from then on).")
        self.btn_pause.clicked.connect(self.pause_or_resume)
        self.btn_next = button("Next stage", "#1565c0", 30)
        self.btn_next.setToolTip("End this stage now and start the next one")
        self.btn_next.clicked.connect(self.next_stage)
        row.addWidget(self.lbl_stage, stretch=1)
        row.addWidget(self.btn_pause)
        row.addWidget(self.btn_next)
        self.stage_bar.hide()
        outer.addWidget(self.stage_bar)
        return outer

    #===========================================================

    def _build_left_panel(self):
        panel = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(panel)
        lay.addWidget(self._build_connections_box())
        lay.addWidget(self._build_thermocouple_box())
        lay.addWidget(self._build_psu_box())
        if self.unistat.enabled:
            lay.addWidget(self._build_unistat_box())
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

        self.lbl_uni, self.btn_uni = None, None
        if self.unistat.enabled:
            self.lbl_uni = QtWidgets.QLabel()
            self.btn_uni = button("Connect", "#1565c0", 30)
            self.btn_uni.clicked.connect(self.toggle_unistat)
            g.addWidget(self.lbl_uni, 2, 0)
            g.addWidget(self.btn_uni, 2, 1)

        self.lbl_cam, self.btn_cam = None, None
        if CAMERA_SOURCE is not None:
            self.lbl_cam = QtWidgets.QLabel()
            self.btn_cam = button("Connect", "#1565c0", 30)
            self.btn_cam.clicked.connect(self.toggle_camera)
            g.addWidget(self.lbl_cam, 3, 0)
            g.addWidget(self.btn_cam, 3, 1)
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
            tile.hide()                                      # gone at once, deleted at the next event loop pass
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

    def _build_unistat_box(self):
        """Compressor (Unistat): one wide tile. Only test stages, trips and the end of a test write to it."""
        box = QtWidgets.QGroupBox("Compressor (Unistat)")
        lay = QtWidgets.QVBoxLayout(box)
        self.tile_uni = Tile("Unistat internal temperature", size=18)
        lay.addWidget(self.tile_uni)
        row = QtWidgets.QHBoxLayout()
        row.addStretch(1)
        self.btn_uni_clear = button("Clear warning", "#ef6c00", 28)
        self.btn_uni_clear.setToolTip("The Unistat keeps the last warning number even after you acknowledged it on "
                                      "its panel. This deletes it (read it on the Unistat display first).")
        self.btn_uni_clear.clicked.connect(self.clear_unistat_warning)
        row.addWidget(self.btn_uni_clear)
        lay.addLayout(row)
        return box

    #===========================================================

    def clear_unistat_warning(self):
        number = int(self.uni_values.get("warning") or 0)
        if not number:
            return
        answer = QtWidgets.QMessageBox.question(
            self, "Clear Unistat warning", f"Clear Unistat warning {number}?\n\nRead what it means on the Unistat "
                                           f"display first. If its cause is still there, the warning comes back.")
        if answer == QtWidgets.QMessageBox.StandardButton.Yes:
            self.unistat.clear_warning()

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

        # trip limits: empty at start; typing changes nothing until Set is pressed and confirmed
        row = QtWidgets.QHBoxLayout()
        self.edit_limit_low = LimitField(-200, 300)
        self.edit_limit = LimitField(-200, 300)
        for label, field in (("Lower", self.edit_limit_low), ("Upper", self.edit_limit)):
            row.addWidget(QtWidgets.QLabel(label))
            field.setFixedWidth(75)
            field.textChanged.connect(lambda _: self.update_limit_widgets())
            field.returnPressed.connect(self.set_limit)
            row.addWidget(field)
            row.addWidget(QtWidgets.QLabel("°C"))
            row.addSpacing(6)
        row.addStretch(1)
        self.btn_set_limit = button("Set", "#1565c0", 28)
        self.btn_set_limit.clicked.connect(self.set_limit)
        row.addWidget(self.btn_set_limit)
        g.addLayout(row, 1, 0, 1, 2)

        self.lbl_limit = QtWidgets.QLabel("")
        g.addWidget(self.lbl_limit, 2, 0, 1, 2)

        self.lbl_limit.setWordWrap(True)
        self.lbl_rearm = QtWidgets.QLabel("")
        self.lbl_rearm.setWordWrap(True)
        g.addWidget(self.lbl_rearm, 3, 0, 1, 2)
        return box

    #===========================================================

    def _build_plots(self):
        """Temperatures on top, PSU power below, same time axis."""
        pg.setConfigOptions(antialias=True)
        box = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)

        self.tplot = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem()}, background="w")
        self.tplot.setLabel("left", "Temperature", "°C")
        self.tplot.addLegend(offset=(10, 10), brush=pg.mkBrush(255, 255, 255, 210))
        # trip limit lines: hidden until the limits are set
        self.limit_line = pg.InfiniteLine(
            pos=0, angle=0, pen=pg.mkPen("r", width=2, style=QtCore.Qt.PenStyle.DashLine),
            label="Upper trip {value:.0f} °C", labelOpts={"position": 0.97, "color": "r", "anchors": [(1, 1), (1, 1)]})
        self.limit_low_line = pg.InfiniteLine(
            pos=0, angle=0, pen=pg.mkPen("#1565c0", width=2, style=QtCore.Qt.PenStyle.DashLine),
            label="Lower trip {value:.0f} °C",
            labelOpts={"position": 0.97, "color": "#1565c0", "anchors": [(1, 0), (1, 0)]})
        for line in (self.limit_line, self.limit_low_line):
            line.hide()
            self.tplot.addItem(line, ignoreBounds=True)          # a far-away limit does not squash the plot
        self.tcurves = {}
        for ch in TC_CHANNELS:
            self._add_curve(ch)
        self.ucurves = {}
        if self.unistat.enabled:
            self.ucurves["internal"] = self.tplot.plot(
                pen=pg.mkPen("#000000", width=2, style=QtCore.Qt.PenStyle.DashLine), name="Unistat internal")
            self.ucurves["setpoint"] = self.tplot.plot(
                pen=pg.mkPen("#7f7f7f", width=1.5, style=QtCore.Qt.PenStyle.DotLine), name="Unistat setpoint")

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
        # in Manual view the lines are redrawn for the new range at once (otherwise at the next second)
        self.tplot.sigXRangeChanged.connect(lambda *_: self.redraw_curves() if self.view.currentText() == "Manual"
                                            else None)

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

    def toggle_unistat(self):
        if self.unistat.connected:
            self.unistat.disconnect()
        else:
            self.unistat.connect()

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
        self.unistat.poll()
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

        if self.lbl_uni is not None:
            dot, text = {"connecting":   ("#fb8c00", "connecting ..."),
                         "connected":    ("#2e7d32", f"connected ({UNISTAT_IP})"),
                         "reconnecting": ("#fb8c00", "lost, reconnecting ...")
                         }.get(self.unistat.state, ("#9e9e9e", "not connected"))
            self.lbl_uni.setText(f"<span style='color:{dot}; font-size:14pt'>&#9679;</span> <b>Unistat</b>  {text}")
            self.btn_uni.setText("Disconnect" if self.unistat.connected else "Connect")
            self.btn_uni.setEnabled(not self.unistat.connecting)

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
    #   The rules are in core/failsafe.py; here they are applied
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
        state, _, age = self.gl.readings()
        return self.failsafe.heater_lock_reason(self.gl.connected, state, age)

    #===========================================================

    def rearm_blocker(self):
        state, _, age = self.gl.readings()
        return self.failsafe.rearm_blocker(self.gl.connected, state, age)

    #===========================================================

    def outputs_active(self):
        """True if a heater is ON, or test stages are driving the Unistat (then lost data must trip too)."""
        driving = self.runner is not None and bool(self.uni_values.get("control_on"))
        return self.heaters_on() or driving

    #===========================================================

    def check_failsafe(self, state, age):
        """Trips outside the trip limits, or if the data stops while outputs are active.
        A trip switches OFF every Rigol output and the Unistat's temperature control, and pauses the stages."""
        reason = self.failsafe.check(state, age, self.outputs_active(), self.gl.connected)
        if reason is None:
            return
        self.regulator.clear()
        self.rigol.all_off()
        what = "all Rigol outputs OFF"
        if self.unistat.connected:
            self.unistat.off_now("failsafe trip")            # a trip does not wait for the compressor times
            what += ", Unistat temperature control OFF"
        ev.critical(f"FAILSAFE: {reason} -> {what}")
        if self.runner and self.runner.state == "running":
            self.runner.pause(f"failsafe trip ({reason})")
            ev.warning(f"Test stages PAUSED at stage {self.runner.stage.number}: re-arm, then press Resume.")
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
        if self.runner and self.runner.state == "running":
            self.pause_run("ALL OUTPUTS OFF pressed")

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
        if self.runner and self.runner.state == "paused":
            ev.info(f"Failsafe re-armed. Everything stays OFF: press Resume to start stage "
                    f"{self.runner.stage.number} again, or Stop test.")
        else:
            ev.info("Failsafe re-armed. Heaters stay OFF until you switch them on.")
        self.tick()

    #===========================================================

    def set_limit(self):
        """Set pressed: confirm, then use both trip limits (for this session; nothing is saved to a file)."""
        new_hi, new_lo = self.edit_limit.value(), self.edit_limit_low.value()
        old_hi, old_lo = self.failsafe.limit, self.failsafe.limit_low
        if (new_hi, new_lo) == (old_hi, old_lo):
            return
        if new_hi is None or new_lo is None:
            QtWidgets.QMessageBox.warning(self, "Trip limits", "Fill in both the lower and the upper trip limit.")
            return
        if new_lo >= new_hi:
            QtWidgets.QMessageBox.warning(self, "Trip limits",
                                          f"The lower limit ({new_lo:.1f} °C) must be below the upper "
                                          f"limit ({new_hi:.1f} °C).")
            return

        def text(v):
            return "not set" if v is None else f"{v:.1f} °C"
        msg = (f"Set the trip limits?\n\nUpper: {text(old_hi)} -> {new_hi:.1f} °C\n"
               f"Lower: {text(old_lo)} -> {new_lo:.1f} °C")
        state, _, _ = self.gl.readings()
        outside = {ch: v for ch, v in state.items() if v is not None and not new_lo <= v <= new_hi}
        if outside:
            ch, v = next(iter(outside.items()))
            msg += (f"\n\nWarning: CH{ch} is already at {v:.1f} °C, outside these limits. The failsafe will "
                    f"trip at once and switch everything OFF.")
        answer = QtWidgets.QMessageBox.question(self, "Trip limits", msg)
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            self.show_limits()                                # back to the active values
            return
        self.use_limits(new_lo, new_hi, "by operator")
        self.tick()

    #===========================================================

    def use_limits(self, low, high, why):
        old_lo, old_hi = self.failsafe.limit_low, self.failsafe.limit
        self.failsafe.limit_low, self.failsafe.limit = low, high
        ev.info(f"Trip limits set {why}: lower {low:.1f} °C, upper {high:.1f} °C"
                + (f" (were {old_lo:.1f} / {old_hi:.1f} °C)" if old_lo is not None and old_hi is not None else ""))
        self.show_limits()

    #===========================================================

    def show_limits(self):
        """Fields and plot lines show the active limits."""
        for field, line, value in ((self.edit_limit, self.limit_line, self.failsafe.limit),
                                   (self.edit_limit_low, self.limit_low_line, self.failsafe.limit_low)):
            field.setValue(value)
            line.setVisible(value is not None)
            if value is not None:
                line.setValue(value)
        self.update_limit_widgets()

    #===========================================================

    def update_limit_widgets(self):
        fs = self.failsafe
        pending = (self.edit_limit.value(), self.edit_limit_low.value()) != (fs.limit, fs.limit_low)
        self.btn_set_limit.setEnabled(pending)
        if fs.limits_set:
            low, high = fs.rearm_band()
            text = (f"Active: <b>{fs.limit_low:.1f} … {fs.limit:.1f} °C</b>, "
                    f"re-arm between <b>{low:.1f}</b> and <b>{high:.1f} °C</b>")
        else:
            text = ("<span style='color:#c62828'><b>Trip limits not set.</b> Both are needed to start a test "
                    "and to switch a heater ON.</span>")
        if pending:
            text += "<br><span style='color:#c62828'>Press Set to use the new values.</span>"
        self.lbl_limit.setText(text)

    #===========================================================

    def choose_channels(self):
        """Select channels pressed: pick logger channels CH1..CH20 (only while no test runs)."""
        if self.datalog.active:
            QtWidgets.QMessageBox.information(self, "Channels", "Stop the test before changing channels.")
            return
        if self.plan is not None:
            QtWidgets.QMessageBox.information(self, "Channels", "The channels come from the loaded test file: "
                                                                "unload it first.")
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
            self.history.remove_key(ch)
            self.tc_shown.pop(ch, None)
        for ch in added:
            self._add_curve(ch)
            self.history.add_key(ch)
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
        for key, curve in self.ucurves.items():
            legend.addItem(curve, f"Unistat {key}")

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
        if self.plan is not None:
            QtWidgets.QMessageBox.information(self, "Power supply", "The power supply settings come from the loaded "
                                                                    "test file: unload it first.")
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

        note = QtWidgets.QLabel("A failsafe trip switches every output OFF. Failsafe channels (heaters) can "
                                "only be switched ON with both trip limits set and when it is safe.\nCH1/CH2: max 30 V, 3 A.   CH3: max 5 V, 3 A.")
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

    #===========================================================
    #   TEST: START / STOP, TEST SETTINGS FILE, STAGES
    #===========================================================

    def toggle_test(self):
        """Start test: with a test settings file (stages) or without one. Stop test: confirm, then stop."""
        if self.datalog.active:
            self.stop_test()
        else:
            self.start_test()
        self.tick()                                          # banner and locked buttons update at once

    #===========================================================

    def stop_test(self):
        if self.runner is not None:
            left = self.unistat.wait_left(False) if self.unistat.connected else 0
            uni = ("the Unistat temperature control goes OFF" if left <= 0 else
                   f"the Unistat temperature control goes OFF in {left:.0f} s, once the compressor has run "
                   f"its minimum time")
            answer = QtWidgets.QMessageBox.question(
                self, "Stop test", f"Stop the test \"{self.plan.name}\" now (stage {self.runner.stage.number} "
                                   f"of {len(self.plan.stages)})?\n\nAll power supply outputs go OFF at once, "
                                   f"{uni}, and the log is saved and closed.")
            if answer == QtWidgets.QMessageBox.StandardButton.Yes:
                self.finish_test("stopped by operator")
            return
        answer = QtWidgets.QMessageBox.question(
            self, "Stop test", "Stop the test?\n\nLogging stops and channels and power supply settings "
                               "can be changed again. The outputs stay as they are.")
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self.log_timer.stop()
        self.datalog.stop()
        ev.info("Test stopped")

    #===========================================================

    def start_test(self):
        """Start test: runs the loaded test file's stages, or (no file loaded) a test that only logs."""
        plan = self.plan
        force_unistat = False
        if plan is not None:
            why = self.plan_blocker(plan)
            if why:
                ev.warning(f"Test \"{plan.name}\" not started: {why}")
                QtWidgets.QMessageBox.warning(self, "Cannot start this test", why)
                return
            msg = ("Start this test?\n\n" + plan.summary() + "\n\n"
                   "Logging starts and stage 1 begins. Until the test ends, channels and power supply "
                   "settings are locked and the heater outputs are run by the stages.")
            first = plan.stages[0]
            left = self.unistat.wait_left(True) if first.setpoint is not None else 0
            if left > 0:
                choice = self.ask_compressor(left)
                if choice is None:
                    return
                force_unistat = choice == "now"
                if not force_unistat:
                    msg += (f"\n\nThe heaters stay OFF until the compressor has been off for "
                            f"{self.unistat.min_off:g} s. Then the Unistat and the heaters start together.")
        else:
            if not self.failsafe.limits_set:
                QtWidgets.QMessageBox.information(
                    self, "Start test", "Set both trip limits (Failsafe box) before starting a test.")
                return
            psu = "\n".join(f"      CH{ch}: {s['voltage']:g} V, {s['current']:g} A"
                            + (f", OVP {s['ovp']:g} V" if "ovp" in s else "")
                            + (f", OCP {s['ocp']:g} A" if "ocp" in s else "")
                            + ("   (failsafe)" if ch in self.failsafe.channels else "")
                            for ch, s in self.rigol.settings.items()) or "      (Rigol not connected)"
            msg = ("Start the test without a test file (no stages)?\n\n"
                   "While the test runs:\n"
                   "  - all data is logged\n"
                   "  - thermocouple channels cannot be added or removed\n"
                   "  - power supply settings and failsafe channels cannot be changed\n\n"
                   f"Thermocouples: {', '.join(self.tc_label(c) for c in TC_CHANNELS)}\n"
                   f"Trip limits: {self.failsafe.limit_low:.1f} … {self.failsafe.limit:.1f} °C\n"
                   f"Power supply:\n{psu}\n\n"
                   "(To run stages, press Load test file first.)")

        existing = todays_databases()
        choice = self.ask_start(msg, existing[-1] if existing else None)
        if choice is None:
            return
        try:
            self.datalog.start((self.failsafe.limit_low, self.failsafe.limit), self.rigol.settings,
                               self.failsafe.channels, TC_NAMES,
                               append_to=existing[-1] if choice == "append" else None, plan=plan)
        except (OSError, sqlite3.Error) as e:
            ev.error(f"Cannot start the test log in {DATA_DIR}: {err(e)}")
            return
        ev.info("Test started: thermocouple channels, power supply settings and failsafe channels locked")
        self.ended_text = ""
        self.vent_ok = False
        if plan:
            self.runner = StageRunner(plan)
            ev.info(f"Test \"{plan.name}\" from {plan.path.name}: {len(plan.stages)} stage(s)")
            self.enter_stage(0, force_unistat)
        self.log_sample()                                    # first sample right away
        self.log_timer.start(int(LOG_PERIOD * 1000))

    #===========================================================

    def ask_compressor(self, left):
        """The Unistat may not have stood still long enough. 'now' = switch it ON anyway, 'wait' = start the
        test and switch it ON when the time is over, None = do not start. (Separate function for tests.)"""
        minimum = self.unistat.min_off
        if self.unistat.unknown_since_connect:
            why = (f"The Unistat was connected only {minimum - left:.0f} s ago. Its status cannot tell how long "
                   f"the compressor has been standing still, and it should stand still for at least "
                   f"{minimum:.0f} s before it starts again.")
        else:
            why = (f"The Unistat compressor stopped only {minimum - left:.0f} s ago. It should stand still for "
                   f"at least {minimum:.0f} s before it starts again.")
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        box.setWindowTitle("Start the compressor?")
        box.setText(why)
        box.setInformativeText(f"Start the compressor now anyway, or wait {left:.0f} s? The heater starts together "
                               f"with the Unistat in both cases. If you wait, both start by themselves and the "
                               f"heater stays OFF until then.\n\n"
                               f"Only start now if you know it has been off long enough.")
        now = box.addButton("Start compressor now", QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
        wait = box.addButton(f"Wait {left:.0f} s", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("Cancel", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(wait)
        box.setEscapeButton(cancel)
        box.exec()
        return {now: "now", wait: "wait"}.get(box.clickedButton())

    #===========================================================

    def ask_plan_path(self):
        """File dialog for the test settings file; None = cancel. (Separate function so tests can replace it.)"""
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Test settings file", str(SETTINGS_FILE.parent),
                                                        "Test settings (*.toml);;All files (*)")
        return path or None

    #===========================================================

    def load_or_unload(self):
        if self.datalog.active:
            return
        if self.plan is not None:
            ev.info(f"Test file {self.plan.path.name} unloaded (the settings it applied stay as they are)")
            self.plan = None
            self.tick()
            return
        path = self.ask_plan_path()
        if not path:
            return
        try:
            plan = load_plan(path)
        except PlanError as e:
            ev.warning(f"Test settings file not loaded: {e}")
            QtWidgets.QMessageBox.warning(self, "Test settings file", str(e))
            return
        if (plan.rigol or plan.failsafe_channels) and not self.rigol.connected:
            QtWidgets.QMessageBox.warning(self, "Load test file",
                                          "Connect the Rigol first: the file's power supply settings are sent "
                                          "to it when the file is loaded.")
            return
        answer = QtWidgets.QMessageBox.question(
            self, "Load test file", "Load this test file?\n\n" + plan.summary() + "\n\n"
            "The channels, names, trip limits and power supply settings are applied now, so you can check "
            "them in the window. The heater outputs go OFF; nothing is switched ON and the Unistat is not "
            "touched. Press Start test to run the stages.")
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self.apply_plan(plan)
        self.plan = plan
        self.vent_ok = False
        ev.info(f"Test file {plan.path.name} loaded: \"{plan.name}\", {len(plan.stages)} stage(s). "
                f"Channels and power supply settings locked until you unload it.")
        self.tick()

    #===========================================================

    def plan_blocker(self, plan):
        """None if this test can start now, otherwise what has to happen first."""
        if not self.gl.connected:
            return "Connect the GL840 first."
        if (plan.rigol or plan.failsafe_channels) and not self.rigol.connected:
            return "Connect the Rigol first: the file has power supply settings."
        if plan.uses_unistat:
            if not self.unistat.enabled:
                return "The stages set the Unistat, but settings.toml has no [unistat] ip."
            if not self.unistat.connected:
                return "Connect the Unistat first: the stages set its temperature."
            lo, hi = self.uni_values.get("min_setpoint"), self.uni_values.get("max_setpoint")
            for st in plan.stages:
                if st.setpoint is None:
                    continue
                if (lo is not None and st.setpoint < lo) or (hi is not None and st.setpoint > hi):
                    return (f"Stage {st.number} sets the Unistat to {st.setpoint:g} °C, outside its own setpoint "
                            f"limits {lo:g} … {hi:g} °C (set on the Unistat).")
        if self.failsafe.tripped:
            return "The failsafe is tripped: re-arm it first."
        state, _, _ = self.gl.readings()
        for ch, v in state.items():
            if v is not None and not plan.limit_low < v < plan.limit:
                return (f"CH{ch} is at {v:.1f} °C, outside the file's trip limits "
                        f"{plan.limit_low:g} … {plan.limit:g} °C: it would trip at once.")
        return None

    #===========================================================

    def apply_plan(self, plan):
        """Uses the file's channels, names, trip limits and power supply settings (the test is about to start)."""
        self.set_names({ch: plan.names[ch] for ch in plan.channels})
        self.apply_channels(sorted(plan.channels))
        self.use_limits(plan.limit_low, plan.limit, f"from {plan.path.name}")
        for ch in plan.failsafe_channels:                    # heaters start OFF; the first stage switches them
            if self.rigol.cmd.get(ch):
                self.rigol.off(ch)
        self.failsafe.channels[:] = plan.failsafe_channels
        for ch, st in plan.rigol.items():
            self.rigol.settings[ch] = dict(st)
            self.rigol.apply(ch)
            ev.info(f"Rigol CH{ch} set from {plan.path.name}: {st['voltage']:g} V, {st['current']:g} A, "
                    f"OVP {st['ovp']:g} V, OCP {st['ocp']:g} A")
        self.update_psu_titles()

    #===========================================================

    def enter_stage(self, index, force_unistat=False):
        self.runner.start_stage(index)
        st = self.runner.stage
        ev.info(f"STAGE {st.number}/{len(self.plan.stages)} started: {st.summary()}")
        self.apply_stage_outputs(force_unistat)

    #===========================================================

    def apply_stage_outputs(self, force_unistat=False):
        """Switches the Unistat and the heaters as the running stage says. Pauses if something refuses.
        In a stage that sets the Unistat, the heaters go ON together with it: they stay OFF until its
        temperature control is ON (wait_for_unistat)."""
        st, n = self.runner.stage, self.runner.stage.number
        if st.is_end:
            self.apply_end_stage(st)
            return
        if any(w > 0 for w in st.power.values()):
            why = self.heater_lock_reason()
            if why:                                          # then the Unistat is not started either
                self.pause_run(f"heaters cannot go ON: {why}")
                return
        if st.setpoint is not None:
            self.unistat.request_on(st.setpoint, f"stage {n}", force=force_unistat)  # else waits min_off_s
            if not self.unistat.running(self.uni_values):
                self.runner.waiting = True
                self.regulator.clear()
                self.heaters_off()
                self.stage_progress = "waiting for the Unistat"
                ev.info(f"Stage {n}: heaters stay OFF until the Unistat temperature control is ON")
                return
        self.apply_heaters(st)

    #===========================================================

    def wait_for_unistat(self):
        """Every second while a stage waits for the Unistat: once its temperature control is ON, the heaters
        go ON and the stage's clock starts. (check_unistat pauses if the Unistat does not start.)"""
        r = self.runner
        if not self.unistat.connected:
            self.pause_run("the Unistat is not connected")
        elif self.unistat.running(self.uni_values):
            r.begin_outputs()
            self.stage_progress = "starting"
            ev.info(f"Stage {r.stage.number}: Unistat temperature control is ON, the stage's clock starts now")
            self.apply_heaters(r.stage)

    #===========================================================

    def apply_heaters(self, st):
        """Switches the heaters to the stage's power. Pauses if something refuses."""
        n = st.number
        targets = {ch: w for ch, w in st.power.items() if w > 0}
        for ch in self.plan.failsafe_channels:
            if ch not in targets and self.rigol.cmd.get(ch):
                self.rigol.off(ch)
                ev.info(f"Rigol CH{ch} OFF (stage {n}: 0 W)")
        if targets:
            why = self.heater_lock_reason()
            if why:
                self.pause_run(f"heaters cannot go ON: {why}")
                return
            for ch, w in targets.items():
                if not self.rigol.cmd.get(ch):
                    if not self.rigol.on(ch):
                        self.pause_run(f"Rigol CH{ch} did not switch ON")
                        return
                    ev.info(f"Rigol CH{ch} ON (stage {n}, holding {w:g} W)")
        self.regulator.set_targets(targets, self.plan.power_tolerance)

    #===========================================================

    def apply_end_stage(self, st):
        """[end] stage: every power supply output OFF, Unistat at T_amb + setpoint_offset_K, with T_amb read
        when the stage starts. The setpoint then stays fixed (a Resume keeps it)."""
        u = st.until
        self.regulator.clear()
        if any(self.rigol.cmd.get(ch) for ch in RIGOL_CHANNELS):
            self.rigol.all_off()
        if st.setpoint is None:
            state, _, _ = self.gl.readings()
            amb = state.get(u["ambient"])
            if amb is None:
                self.pause_run(f"no reading from T_amb (CH{u['ambient']}) to set the Unistat")
                return
            wanted = round(amb + u["offset"], 1)
            st.setpoint = min(wanted, u["max"])              # never above max_C
            self.end_checked = time.time()
            why = (f"T_amb {u['offset']:+g} K" if st.setpoint == wanted else
                   f"T_amb {u['offset']:+g} K = {wanted:g} °C is above max_C, so max_C")
            ev.info(f"END STAGE: all power supply outputs OFF. T_amb (CH{u['ambient']}) {amb:.2f} °C, Unistat "
                    f"setpoint {st.setpoint:g} °C ({why}). Waiting for temperature stabilisation: "
                    f"DO NOT VENT the TVAC.")
        self.unistat.request_on(st.setpoint, f"stage {st.number}")

    #===========================================================

    def follow_end_setpoint(self, st, state):
        """[end] stage, every END_CHECK_S: the Unistat setpoint follows T_amb (up or down) to
        T_amb + setpoint_offset_K, at most max_C. Changes under END_DEADBAND_K are skipped so the
        reading's last digit does not move it. Temperature control stays ON."""
        if time.time() - self.end_checked < END_CHECK_S:
            return
        self.end_checked = time.time()
        u = st.until
        amb = state.get(u["ambient"])
        if amb is None:
            return
        new = min(round(amb + u["offset"], 1), u["max"])
        if abs(new - st.setpoint) >= END_DEADBAND_K:
            word = "rose" if new > st.setpoint else "dropped"
            cap = ", capped at max_C" if new == u["max"] else ""
            ev.info(f"END STAGE: T_amb {word} to {amb:.2f} °C: Unistat setpoint {st.setpoint:g} -> {new:g} °C "
                    f"(T_amb {u['offset']:+g} K{cap})")
            st.setpoint = new
            self.unistat.request_on(new, f"stage {st.number}")

    #===========================================================

    def pause_run(self, reason):
        """Stages wait, heaters OFF. The Unistat keeps its setpoint (a trip has already switched it off).
        If it was still waiting to start, it does not start until Resume."""
        if self.runner is None or self.runner.state != "running":
            return
        self.runner.pause(reason)
        self.regulator.clear()
        self.heaters_off()
        self.unistat.cancel_on("stages paused")
        ev.warning(f"Test stages PAUSED at stage {self.runner.stage.number}: {reason}. Heaters OFF. "
                   f"Press Resume to start the stage again, or Stop test.")

    #===========================================================

    def pause_or_resume(self):
        r = self.runner
        if r is None:
            return
        if r.state == "running":
            self.pause_run("paused by operator")
        elif r.state == "paused":
            if self.failsafe.tripped:
                QtWidgets.QMessageBox.information(self, "Resume", "Re-arm the failsafe first.")
                return
            if r.stage.setpoint is not None and not self.unistat.connected:
                QtWidgets.QMessageBox.information(self, "Resume", "Connect the Unistat first.")
                return
            r.resume()
            ev.info(f"Test stages RESUMED: stage {r.stage.number} starts again "
                    f"(its condition is judged from now on)")
            self.apply_stage_outputs()
        self.tick()

    #===========================================================

    def next_stage(self):
        r = self.runner
        if r is None:
            return
        nxt = ("end the test (all outputs OFF, Unistat temperature control OFF, log saved)" if r.is_last
               else f"start stage {r.stage.number + 1}: {self.plan.stages[r.index + 1].summary()}")
        question = f"End stage {r.stage.number} \"{r.stage.name}\" now and {nxt}?"
        if r.stage.is_end:
            question = ("End the test now (Unistat temperature control OFF, log saved)?\n\n"
                        "The temperatures have NOT stabilised yet. Do not vent the TVAC until "
                        f"{channels_text(r.stage.until['sensors'])} are above T_amb and below the end limit.")
        answer = QtWidgets.QMessageBox.question(self, "Next stage", question)
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        ev.info(f"STAGE {r.stage.number} ended by operator (Next stage)")
        if r.is_last:
            self.finish_test("last stage ended by operator")
        else:
            self.enter_stage(r.index + 1)
        self.tick()

    #===========================================================

    def step_stages(self, state, psu):
        """Every second while stages run: hold the heater power, then check the stage's condition."""
        r = self.runner
        for tag, ok in self.unistat.take_results():
            if tag == "stage" and not ok and r is not None and r.state == "running":
                self.pause_run("the Unistat did not take the stage setting")
        if r is None or r.state != "running" or self.failsafe.tripped:
            return
        if r.waiting:                                        # heaters OFF, no condition judged yet
            self.wait_for_unistat()
            return
        self.regulate(psu)                                   # also during the hold: the stage's power is kept
        if r.holding:                                        # condition met: finished stage's settings held
            left = r.hold_left()
            if left > 0:
                self.stage_progress = (f"<b>{r.met_text} reached</b>, stage {r.stage.number + 1} starts in "
                                       f"{math.ceil(left):.0f} s (settings of stage {r.stage.number} held)")
                return
            self.stage_progress = "starting"
            self.enter_stage(r.index + 1)
            return
        if r.stage.is_end and r.stage.setpoint is not None:
            self.follow_end_setpoint(r.stage, state)
        met, self.stage_progress = r.check(state, self.gl.variation)
        if not met:
            return
        if r.is_last and r.stage.is_end:
            ev.info(f"STAGE {r.stage.number} done: {r.met_text}. TEST COMPLETE: the TVAC can be vented.")
            self.finish_test("test complete, the TVAC can be vented")
            self.vent_ok = True
            self.ended_text = ("<span style='color:#2e7d32'><b>TEST COMPLETE: the TVAC can be vented.</b></span> "
                               + self.ended_text)
            box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Information, "Test complete",
                                        f"Test complete: {channels_text(r.stage.until['sensors'])} are above T_amb and below "
                                        f"{r.stage.until['max']:g} °C.\n\n"
                                        "You can proceed with venting the TVAC.", parent=self)
            box.setModal(False)
            box.show()
        elif r.is_last:
            ev.info(f"STAGE {r.stage.number} done: {r.met_text} reached")
            self.finish_test("all stages done")
        elif self.plan.stage_hold > 0:
            ev.info(f"STAGE {r.stage.number} done: {r.met_text} reached. Stage {r.stage.number + 1} starts in "
                    f"{self.plan.stage_hold:g} s; until then the settings of stage {r.stage.number} stay as they are")
            r.begin_hold()
            self.stage_progress = (f"<b>{r.met_text} reached</b>, stage {r.stage.number + 1} starts in "
                                   f"{self.plan.stage_hold:g} s (settings of stage {r.stage.number} held)")
        else:
            ev.info(f"STAGE {r.stage.number} done: {r.met_text} reached")
            self.enter_stage(r.index + 1)

    #===========================================================

    def regulate(self, psu):
        """Every few seconds: new voltage for each heater so that it gives the stage's power."""
        reg, now = self.regulator, time.time()
        if not reg.targets or now - reg.last_step < reg.STEP_S:
            return
        reg.last_step = now
        before = dict(reg.notes)
        for ch, target in reg.targets.items():
            on, v, a = psu[ch]
            if not on or ch not in self.rigol.settings:
                continue
            start = self.plan.rigol.get(ch, {}).get("voltage") if self.plan else None
            new = reg.new_voltage(ch, target, self.rigol.settings[ch]["voltage"], v, a, self.rigol.settings[ch], start)
            if new is not None and self.rigol.set_voltage(ch, new):
                self.update_psu_titles()
        for ch, note in reg.notes.items():
            if before.get(ch) != note:
                ev.warning(f"Rigol CH{ch}: {note}")

    #===========================================================

    def check_unistat(self):
        """Every second: does the Unistat's status (read every period_s) match what the GUI commanded?"""
        problem = self.unistat.check_command(self.uni_values)
        if problem is None:
            return
        expected_on, text = problem
        if not expected_on:
            ev.critical(text + " - switch it off on its panel!")
            return
        ev.error(text)
        if self.runner and self.runner.state == "running" and self.runner.stage.setpoint is not None:
            self.pause_run("the Unistat is not running")

    #===========================================================

    def finish_test(self, why):
        """End of a test with stages: everything OFF, last sample, log closed."""
        self.regulator.clear()
        self.rigol.all_off()
        uni = ""
        if self.unistat.connected:
            self.unistat.request_off(f"end of test: {why}")   # waits until it has run min_on_s
            left = self.unistat.wait_left(False)
            uni = (", Unistat temperature control OFF" if left <= 0 else
                   f", Unistat temperature control OFF in {left:.0f} s (compressor minimum run time)")
        n = self.runner.stage.number if self.runner else "-"
        ev.info(f"TEST ENDED ({why}) at stage {n}: all power supply outputs OFF{uni}")
        if self.runner:
            self.runner.finish()
        self.log_sample()
        self.log_timer.stop()
        path = self.datalog.path
        self.datalog.stop()
        self.ended_text = (f"Test \"{self.plan.name}\" ended {time.strftime('%H:%M')} ({why}), "
                           f"saved in {path.name}")
        self.runner, self.plan = None, None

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
            uni, _ = self.unistat.readings()
            stage = self.runner.stage.number if self.runner else None
            self.datalog.write(time.time(), state, psu, t_max, (self.failsafe.limit_low, self.failsafe.limit),
                               self.failsafe.tripped, uni, stage)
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
        outside = any(self.failsafe.is_outside(v) for v in state.values())
        self.last_state = state
        self.uni_values, self.uni_age = self.unistat.readings()

        # 2. failsafe and alarm
        self.check_failsafe(state, age)
        self.alarm.set_active(self.failsafe.tripped or outside)
        self.alarm.tick()

        # 3. console (stored values only, no extra device traffic)
        self.gl.print_state()
        self.rigol.print_state()

        # 4. PSU values (the data log has its own timer), then the test stages and a waiting Unistat ON / OFF
        psu, self.psu_real = self.psu_values()
        self.check_unistat()
        self.step_stages(state, psu)
        self.unistat.service()

        # 5. window
        self.update_plots(now, state, psu)
        self.update_unistat_tile()
        self.tile_inputs = (state, t_max, age, outside, psu)  # kept so a setting change can redraw the tiles
        self.update_tiles(*self.tile_inputs)
        self.update_banner(age, outside)
        self.update_stage_bar()
        self.update_buttons()
        self.update_log_widgets()
        self.drain_log()

    #===========================================================
    #   UPDATE THE WINDOW
    #===========================================================

    def update_plots(self, now, state, psu):
        """Adds this second to the plot history, moves the view, then draws only what is in view."""
        values = {ch: state[ch] for ch in TC_CHANNELS}
        for ch in RIGOL_CHANNELS:
            _, v, a = psu[ch]
            values[f"psu{ch}"] = v * a if v is not None and a is not None else None
        fresh = self.uni_age < 3 * UNISTAT_PERIOD + 2
        for key in self.ucurves:
            values[f"uni_{key}"] = self.uni_values.get(key) if fresh else None
        self.history.append(now, values)

        mode = self.view.currentText()
        if mode != "Manual":
            span = VIEW_SPANS[mode]
            first = self.history.first_time()
            start = first if span is None else max(first, now - span)
            self.tplot.setXRange(start, now + 1, padding=0.02)
        self.redraw_curves()
        if mode != "Manual":
            self.tplot.enableAutoRange(axis="y")
            self.pplot.enableAutoRange(axis="y")

    #===========================================================

    def redraw_curves(self):
        """Gives every line only the samples in view (thinned if there are very many)."""
        h = self.history
        if not h.n:
            return
        x0, x1 = self.tplot.getViewBox().viewRange()[0]
        keys = ([ch for ch in self.tcurves if ch in h.y] + [f"psu{ch}" for ch in self.pcurves]
                + [f"uni_{key}" for key in self.ucurves])
        t, ys = h.view(h.window(x0, x1), keys)
        for ch, curve in self.tcurves.items():
            if ch in ys:
                curve.setData(t, ys[ch], connect="finite")
        for ch, curve in self.pcurves.items():
            curve.setData(t, ys[f"psu{ch}"], connect="finite")
        for key, curve in self.ucurves.items():
            curve.setData(t, ys[f"uni_{key}"], connect="finite")

    #===========================================================

    def update_tiles(self, state, t_max, age, outside, psu):
        fs = self.failsafe

        # thermocouples
        self.last_rates = self.gl.rates()
        for ch in self.tc_tiles:
            self.update_tc_tile(ch, state[ch])

        # max / min temperature and data age
        values = [v for v in state.values() if v is not None]
        if not values:
            self.tile_max.set("---", "off")
        else:
            t_max, t_min = max(values), min(values)
            st = ("alarm" if outside else "warn" if fs.is_warning(t_max) or fs.is_warning(t_min) else "normal")
            limits = (f"limits {fs.limit_low:g} … {fs.limit:g} °C" if fs.limits_set else "trip limits NOT SET")
            self.tile_max.set(f"{t_max:.2f} °C", st, f"min {t_min:.2f} °C  ·  {limits}")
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
            elif ch in self.regulator.targets:
                note = self.regulator.notes.get(ch)
                tile.set("ON", "warn" if note else "normal",
                         f"{meas}\nstage: {self.regulator.targets[ch]:g} W" + (f" ({note})" if note else ""))
            else:
                tile.set("ON" if on else "OFF", "normal" if on else "off", meas)

    #===========================================================

    def update_unistat_tile(self):
        """Compressor tile: internal temperature big; setpoint, state, errors below."""
        if not self.unistat.enabled:
            return
        u, age = self.uni_values, self.uni_age
        if not self.unistat.connected:
            self.tile_uni.set("---", "off", "not connected")
            return
        if not u:
            self.tile_uni.set("---", "off", "waiting for data ...")
            return

        def temp(x):
            return f"{x:.2f} °C" if x is not None else "-"

        running = "control ON" if u.get("control_on") else "control OFF"
        comp = "compressor ON" if u.get("compressor_on") else "compressor OFF"
        process = temp(u.get("process")) if u.get("process") is not None else "no sensor"
        pump = f"{u['pump_mbar']:.0f} mbar" if u.get("pump_mbar") is not None else "-"
        sub = f"setpoint {temp(u.get('setpoint'))}  ·  {running}  ·  {comp}\nprocess {process}  ·  pump {pump}"

        waiting = self.unistat.pending_text()
        if waiting:
            sub += f"\n{waiting}"
        if u.get("error"):
            state, sub = "alarm", f"ERROR {int(u['error'])} (see Unistat display)\n" + sub
        elif age > 3 * UNISTAT_PERIOD + 2:
            state, sub = "warn", f"no new data for {age:.0f} s\n" + sub
        elif u.get("warning"):
            state, sub = "warn", f"warning {int(u['warning'])} (see Unistat display)\n" + sub
        else:
            state = "normal" if u.get("control_on") else "off"
        self.tile_uni.set(temp(u.get("internal")), state, sub)

    #===========================================================

    def update_tc_tile(self, ch, v):
        """One thermocouple tile: value, change in °C/h (core/devices/graphtec_interface.py), and a note. Hidden from the plot = grey, but the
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
        elif self.failsafe.is_outside(v):
            where = "above the upper limit" if self.failsafe.is_over(v) else "below the lower limit"
            tile.set(f"{v:.2f} °C", "alarm", f"{trend}\n{where}" + ("" if shown else f", {hidden}"))
        elif not shown:
            tile.set(f"{v:.2f} °C", "off", f"{trend}\n{hidden}")
        elif self.failsafe.is_warning(v):
            fs = self.failsafe
            gap = min(x for x in (None if fs.limit is None else fs.limit - v,
                                  None if fs.limit_low is None else v - fs.limit_low) if x is not None)
            tile.set(f"{v:.2f} °C", "warn", f"{trend}\n{gap:.1f} °C to a limit")
        else:
            tile.set(f"{v:.2f} °C", "normal", trend)

    #===========================================================

    def update_banner(self, age, outside):
        fs = self.failsafe
        heaters = "ON" if self.heaters_on() else "OFF"
        if fs.tripped:
            self.flash = not self.flash if self.alarm.sounding else False
            bg = "#b71c1c" if self.flash else "#e53935"
            text = f"FAILSAFE TRIPPED: {fs.reason}  -  all outputs OFF"
        elif outside:
            bg, text = "#e53935", "OUTSIDE TRIP LIMITS"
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
        elif not fs.limits_set:
            bg, text = "#616161", "Trip limits not set  -  heaters locked OFF"
        else:
            bg, text = "#2e7d32", f"Failsafe armed  -  {fs.limit_low:g} … {fs.limit:g} °C  -  heaters {heaters}"

        if self.runner is not None:
            r = self.runner
            text += (f"  -  STAGE {r.stage.number}/{len(self.plan.stages)}" if r.state == "running"
                     else "  -  STAGES PAUSED")
            if r.waiting:
                text += "  -  WAITING FOR UNISTAT"
            if r.stage.is_end and bg == "#2e7d32":          # only when nothing more urgent is shown
                bg = "#ef6c00"
                text = (f"DO NOT VENT  -  waiting for {channels_text(r.stage.until['sensors'])} to stabilise"
                        f"  -  {text}")
            elif r.stage.is_end:
                text += "  -  DO NOT VENT"
        elif self.datalog.active:
            text += "  -  TEST RUNNING"
        elif self.vent_ok and bg == "#2e7d32":
            bg, text = "#1565c0", f"TEST COMPLETE: VENTING ALLOWED  -  {text}"
        self.banner.setText(text)
        self.banner.setStyleSheet(f"background:{bg}; color:white; border-radius:8px;")

    #===========================================================

    def update_buttons(self):
        """Buttons are only clickable when they make sense; tooltips say why not."""
        lock = self.heater_lock_reason()
        connected = self.rigol.connected
        staged = self.plan.failsafe_channels if self.runner is not None else []   # run by the stages
        for ch in RIGOL_CHANNELS:
            on = self.rigol.cmd[ch]
            heater_locked = ch in self.failsafe.channels and lock is not None
            self.btn_ch_on[ch].setEnabled(connected and not on and not heater_locked and ch not in staged)
            self.btn_ch_off[ch].setEnabled(connected and on and ch not in staged)
            self.btn_ch_off[ch].setToolTip("Run by the test stages (ALL OUTPUTS OFF still works)"
                                           if ch in staged else "")
            if not connected:
                self.btn_ch_on[ch].setToolTip("Rigol not connected")
            elif ch in staged:
                self.btn_ch_on[ch].setToolTip("Run by the test stages: use Pause / Resume")
            elif heater_locked:
                self.btn_ch_on[ch].setToolTip(f"Heater locked: {lock}")
            else:
                self.btn_ch_on[ch].setToolTip("")
        self.btn_all_off.setEnabled(connected and any(self.rigol.cmd.values()))

        if self.unistat.enabled:
            self.btn_uni_clear.setEnabled(self.unistat.connected and bool(self.uni_values.get("warning")))
        self.btn_silence.setEnabled(self.alarm.sounding)
        self.btn_rearm.setEnabled(self.failsafe.tripped)
        running = self.datalog.active                        # a test locks channels and PSU settings
        loaded = self.plan is not None                       # ... and so does a loaded test file
        locked = "Locked while the test runs" if running else "Set by the loaded test file (unload it to change)"
        self.btn_channels.setEnabled(not running and not loaded)
        self.btn_channels.setToolTip(locked if running or loaded
                                     else "Choose which logger channels (CH1-CH20) to use")
        self.btn_psu_settings.setEnabled(not running and not loaded and connected)
        self.btn_psu_settings.setToolTip(locked if running or loaded
                                         else "Connect the Rigol first" if not connected
                                         else "Voltage, current, OVP, OCP and failsafe per channel")
        self.btn_load.setEnabled(not running)
        self.btn_load.setText("Unload test file" if loaded and not running else "Load test file")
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
            self.lbl_log.setText(self.ended_text or (f"No test running (logs every {LOG_PERIOD:g} s when started)"
                                                     if d.path is None else f"Last test: {d.path.name}"))

    #===========================================================

    def update_stage_bar(self):
        r = self.runner
        self.stage_bar.setVisible(self.plan is not None)
        if self.plan is None:
            return
        if r is None:                                        # loaded, not started: show what will run
            stages = "<br>".join(st.summary() for st in self.plan.stages)
            self.lbl_stage.setText(f"<b>Loaded: {self.plan.name}</b> ({self.plan.path.name}) &nbsp;·&nbsp; "
                                   f"press <b>Start test</b> to run<br>{stages}")
            self.btn_pause.hide()
            self.btn_next.hide()
            return
        self.btn_pause.show()
        self.btn_next.show()
        st, n = r.stage, len(self.plan.stages)
        head = f"<b>{self.plan.name}</b> &nbsp; Stage <b>{st.number}/{n}</b> \"{st.name}\""
        if r.state == "paused":
            body = f"<span style='color:#c62828'><b>PAUSED</b>: {r.pause_reason}</span>"
            if st.is_end:
                body += "<br><span style='color:#c62828'><b>Do not vent the TVAC.</b></span>"
        elif st.is_end:
            uni = "-" if st.setpoint is None else f"{st.setpoint:g} °C"
            body = (f"<span style='color:#ef6c00'><b>Waiting for temperature stabilisation: DO NOT VENT the TVAC"
                    f"</b></span><br>Unistat {uni} &nbsp;·&nbsp; {self.stage_progress} &nbsp;·&nbsp; "
                    f"waiting {self.duration_text(r.elapsed())}")
        elif r.waiting:
            heat = "heaters and Unistat start together" if any(w > 0 for w in st.power.values()) else "Unistat starts"
            when = (f"at {time.strftime('%H:%M:%S', time.localtime(self.unistat.pending[0]))} (compressor protection)"
                    if self.unistat.pending else "now (waiting for the Unistat to report ON)")
            body = (f"until {st.until_text()} &nbsp;·&nbsp; stage time starts with the Unistat"
                    f"<br><span style='color:#ef6c00'><b>Waiting</b>: {heat} {when}</span>")
        else:
            body = (f"until {st.until_text()} &nbsp;·&nbsp; {self.stage_progress} &nbsp;·&nbsp; "
                    f"stage running {self.duration_text(r.elapsed())}")
        waiting = self.unistat.pending_text()
        if waiting and not r.waiting:
            body += f"<br><span style='color:#ef6c00'>Unistat: {waiting}</span>"
        self.lbl_stage.setText(f"{head}<br>{body}")
        self.btn_pause.setText("Resume" if r.state == "paused" else "Pause")
        self.btn_pause.setEnabled(r.state == "running" or not self.failsafe.tripped)
        self.btn_next.setEnabled(not self.failsafe.tripped)
        self.btn_next.setText("End test" if r.is_last else "Next stage")
        self.btn_next.setToolTip("End the last stage now: all OFF, log saved" if r.is_last
                                 else "End this stage now and start the next one")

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
        if self.unistat.pending is not None:
            test += (f"\n\nThe Unistat is waiting: {self.unistat.pending_text()}. Closing switches it now "
                     f"(\"Keep\" leaves it as it is).")
        if self.runner is not None:
            test += ("\nThe test stages stop. \"Switch all OFF\" also switches the Unistat temperature "
                     "control OFF; \"Keep\" leaves the Unistat as it is.")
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
        if self.runner is not None:
            ev.warning(f"Window closed during stage {self.runner.stage.number}: the test stages stop")
            if not self.keep_outputs and self.unistat.connected:
                self.unistat.set_control(False, "window closed during a test")
        elif self.unistat.pending is not None and not self.keep_outputs and self.unistat.connected:
            ev.warning("Window closed before the compressor minimum time was over: Unistat switched now")
            _, on, why, _ = self.unistat.pending
            self.unistat.pending = None
            if not on:
                self.unistat.set_control(False, why + ", window closed")
        self.datalog.stop()
        self.rigol.shutdown(keep_outputs=self.keep_outputs)
        self.unistat.stop()                                  # otherwise left as it is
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
    ev.info(f"TVAC monitor {__version__}")
    ev.info(f"Drivers: GL840 {DRIVER_VERSIONS['graphtec']}, Rigol {DRIVER_VERSIONS['rigol']}, "
            f"Huber {DRIVER_VERSIONS['huber']}")
    ev.info("Trip limits are empty: set both (Failsafe box) or press Load test file.")
    ev.info("Press Connect to connect the GL840, the Rigol" + (" and the Unistat." if UNISTAT_IP else "."))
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
