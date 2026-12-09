"""
GL840 interface
===============
The part of the monitor that works with the Graphtec GL840 driver (gl840.py):
connect in the background, change channels, give the latest readings and the
temperature trend in °C/h.

The driver itself reads the logger every period_s in its own thread and
reconnects by itself if the network drops; this file only reads the values
it already has, so nothing here talks to the logger directly.
"""
import time
import threading
from collections import deque

from .settings import (GraphtecGL840, GRAPHTEC_IP, GRAPHTEC_PORT, GRAPHTEC_PERIOD, TC_CHANNELS, RATE_WINDOW,
                       ev, err)


MAX_RATE_WINDOW = 3600                           # s, readings kept for the °C/h (longest window you can pick)


class GraphtecInterface:

    def __init__(self):
        self.driver = None                       # GraphtecGL840, None = not connected
        self.connecting = False
        self.connected_at = None                 # time Connect succeeded
        self._result = None                      # set by the background connect: driver, or False
        self.history = deque()                   # (reading time, {ch: °C}) of the last hour, for the °C/h
        self.rate_window = RATE_WINDOW           # s, can be changed in the window at any time

    #===========================================================

    @property
    def connected(self):
        return self.driver is not None

    #===========================================================
    #   CONNECT / DISCONNECT
    #===========================================================

    def connect(self):
        """Starts a connect in the background; poll() picks up the result."""
        if self.driver or self.connecting:
            return
        self.connecting = True
        ev.info(f"Connecting to GL840 at {GRAPHTEC_IP}:{GRAPHTEC_PORT} ...")
        threading.Thread(target=self._connect_worker, daemon=True).start()

    #===========================================================

    def _connect_worker(self):
        try:
            try:
                gl = GraphtecGL840(ip=GRAPHTEC_IP, channels=TC_CHANNELS, name="GL840",
                                   period=GRAPHTEC_PERIOD, port=GRAPHTEC_PORT)
            except TypeError:                    # older driver without a port option
                gl = GraphtecGL840(ip=GRAPHTEC_IP, channels=TC_CHANNELS, name="GL840", period=GRAPHTEC_PERIOD)
                ev.warning("GL840 driver has no 'port' option (older version?): using its default port.")
            gl.start_loop()                      # the driver reconnects by itself if the link drops
            self._result = gl
        except Exception as e:
            ev.warning(f"GL840: cannot connect to {GRAPHTEC_IP}:{GRAPHTEC_PORT}: {err(e)}")
            self._result = False

    #===========================================================

    def poll(self):
        """Call regularly from the window. True when a connect attempt has just finished."""
        if self._result is None:
            return False
        result, self._result = self._result, None
        self.connecting = False
        self.driver = result or None
        if self.driver:
            self.connected_at = time.time()
            self.history.clear()
            ev.info("GL840 connected")
        return True

    #===========================================================

    def disconnect(self):
        driver, self.driver = self.driver, None
        self.history.clear()
        if driver:
            threading.Thread(target=driver.stop_loop, daemon=True).start()
            ev.info("GL840 disconnected")

    #===========================================================

    def stop(self):
        """At shutdown: stop the driver's loop and wait for it."""
        if self.driver:
            self.driver.stop_loop()

    #===========================================================
    #   READINGS
    #===========================================================

    def readings(self):
        """(state {channel: °C or None}, highest °C or None, data age in s). Safe when not connected.
        Just after Connect, before the first reading, the age counts from the moment of connecting."""
        if not self.driver:
            return {ch: None for ch in TC_CHANNELS}, None, float("inf")

        state, t_max, age = self.driver.get_state(), self.driver.max_temperature(), self.driver.data_age()
        if age == float("inf"):
            age = time.time() - self.connected_at
        else:
            self._remember(time.time() - age, state)
        return state, t_max, age

    #===========================================================

    def _remember(self, t_read, state):
        """Keeps each new reading once (readings() is called many times per reading)."""
        if self.history and abs(self.history[-1][0] - t_read) < 0.05:
            return
        self.history.append((t_read, dict(state)))
        while self.history[0][0] < t_read - MAX_RATE_WINDOW:
            self.history.popleft()

    #===========================================================

    def rates(self):
        """{channel: °C/h or None}: slope of a straight line through the readings of the last rate_window s
        (a least-squares fit, so every reading in the window counts, not only the first and the last)."""
        result = {}
        newest = self.history[-1][0] if self.history else 0
        window = self.rate_window
        for ch in TC_CHANNELS:
            pts = [(t, s[ch]) for t, s in self.history if t >= newest - window and s.get(ch) is not None]
            if len(pts) < 3 or pts[-1][0] - pts[0][0] < window / 2:
                result[ch] = None                # not enough readings yet
                continue
            t_mean = sum(t for t, _ in pts) / len(pts)
            v_mean = sum(v for _, v in pts) / len(pts)
            num = sum((t - t_mean) * (v - v_mean) for t, v in pts)
            den = sum((t - t_mean) ** 2 for t, _ in pts)
            result[ch] = num / den * 3600 if den > 0 else None
        return result

    #===========================================================

    def print_state(self):
        if self.driver:
            self.driver.print_state()

    #===========================================================
    #   CHANNELS
    #===========================================================

    def set_channels(self, chosen):
        """Reads, shows and watches only `chosen` from now on."""
        TC_CHANNELS[:] = chosen                  # same list object: every file sees the change
        if self.driver:
            lock = getattr(self.driver, "_lock", None) or threading.Lock()
            with lock:
                self.driver.channels = list(chosen)
                self.driver.state = {ch: self.driver.state.get(ch) for ch in chosen}
