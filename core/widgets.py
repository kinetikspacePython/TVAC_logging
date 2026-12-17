"""
Small widgets
=============
Coloured tiles, buttons, colours and the alarm sound used by the window.
"""
import threading

from pyqtgraph.Qt import QtCore, QtGui, QtWidgets

try:
    import winsound                              # Windows: real two-tone beep
except ImportError:
    winsound = None                              # other systems: Qt system beep


#===========================================================
#   COLOURS
#===========================================================

TILE_STYLE = {                     # background, border
    "normal": ("#e8f5e9", "#43a047"),
    "warn":   ("#fff3e0", "#fb8c00"),
    "alarm":  ("#ffebee", "#e53935"),
    "off":    ("#f2f2f2", "#9e9e9e"),
}

# 20 distinct colours: each logger channel always keeps the same colour (CH1 = first, ...)
PALETTE    = ["#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd", "#8c564b", "#e377c2", "#17becf",
              "#bcbd22", "#7f7f7f", "#393b79", "#ad494a", "#637939", "#8c6d31", "#7b4173", "#3182bd",
              "#e6550d", "#31a354", "#756bb1", "#de2d26"]
PSU_COLORS = ["#7f7f7f", "#d62728", "#1f77b4", "#2ca02c"]

# plot view choices: seconds shown (None = everything / don't follow)
VIEW_SPANS = {"Last 5 min": 300, "Last 30 min": 1800, "Last 2 h": 7200, "All": None, "Manual": None}


#===========================================================
#   TILE
#===========================================================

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
        self.title.setWordWrap(True)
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

    def set_title(self, html):
        self.title.setText(html)

    #===========================================================

    def make_clickable(self, callback, tooltip="", right_click=None):
        """Calls callback() on a left click and right_click() on a right click (hand cursor + tooltip)."""
        self._on_click = callback
        self._on_right_click = right_click
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.setToolTip(tooltip)

    #===========================================================

    def mousePressEvent(self, event):
        left = event.button() == QtCore.Qt.MouseButton.LeftButton
        right = event.button() == QtCore.Qt.MouseButton.RightButton
        if left and getattr(self, "_on_click", None):
            self._on_click()
        elif right and getattr(self, "_on_right_click", None):
            self._on_right_click()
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
#   BUTTON
#===========================================================

def button(text, color, height=36):
    """A coloured push button that turns grey when disabled."""
    b = QtWidgets.QPushButton(text)
    b.setMinimumHeight(height)
    b.setStyleSheet(f"QPushButton {{background:{color}; color:white; font-weight:bold; border-radius:6px;"
                    f" padding:4px 10px;}} QPushButton:disabled {{background:#c8c8c8; color:#777;}}")
    return b


#===========================================================
#   NUMBER BOX
#===========================================================

class NumberBox(QtWidgets.QDoubleSpinBox):
    """A plain number field: no up/down arrows, the mouse wheel does nothing, the value is
    taken when you press Enter or leave the field (typing "23" never applies 2 first)."""

    def __init__(self, value, low, high, decimals=1, suffix=""):
        super().__init__()
        self.setButtonSymbols(QtWidgets.QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.setKeyboardTracking(False)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
        self.setRange(low, high)
        self.setDecimals(decimals)
        self.setSuffix(suffix)
        self.setValue(value)

    def wheelEvent(self, event):
        event.ignore()                           # scrolling the panel never changes a value


class LimitField(QtWidgets.QLineEdit):
    """A number field that may be EMPTY (= not set). value() is a float or None.
    Empty is shown as grey "not set"; anything that is not a number cannot be typed."""

    def __init__(self, low, high, decimals=1):
        super().__init__()
        validator = QtGui.QDoubleValidator(low, high, decimals)
        validator.setNotation(QtGui.QDoubleValidator.Notation.StandardNotation)
        validator.setLocale(QtCore.QLocale.c())  # always a point, never a comma
        self.setValidator(validator)
        self.setPlaceholderText("not set")
        self.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight)

    def value(self):
        text = self.text().strip()
        if not text or not self.hasAcceptableInput():
            return None
        return round(float(text), 1)

    def setValue(self, value):
        self.setText("" if value is None else f"{value:.1f}")


#===========================================================
#   ALARM
#   Beeps every second while active, until silenced.
#===========================================================

class Alarm:

    def __init__(self):
        self.active = False
        self.silenced = False

    #===========================================================

    def set_active(self, active):
        if active and not self.active:
            self.silenced = False                # a new alarm always sounds again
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
