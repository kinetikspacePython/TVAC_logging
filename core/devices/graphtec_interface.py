"""
GL840 interface
===============
The part of the monitor that works with the Graphtec GL840 driver (gl840.py):
connect in the background, change channels, give the latest readings and the
temperature change in °C/h (mean of the last minute minus the same minute a chosen time ago).

The driver itself reads the logger every period_s in its own thread and
reconnects by itself if the network drops; this file only reads the values
it already has, so nothing here talks to the logger directly.
"""
import time
import threading

import numpy as np

from ..config import (GraphtecGL840, GRAPHTEC_IP, GRAPHTEC_PORT, GRAPHTEC_PERIOD, TC_CHANNELS, RATE_WINDOW, RATE_AVERAGE,
                       ev, err)


MAX_RATE_WINDOW = 24 * 3600                      # s, readings kept for the °C/h (longest window you can pick)


class GraphtecInterface:

    def __init__(self):
        self.driver = None                       # GraphtecGL840, None = not connected
        self.connecting = False
        self.connected_at = None                 # time Connect succeeded
        self._result = None                      # set by the background connect: driver, or False
        self.clear_history()                     # readings of the last 24 h, for the °C/h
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
            self.clear_history()
            ev.info("GL840 connected")
        return True

    #===========================================================

    def disconnect(self):
        driver, self.driver = self.driver, None
        self.clear_history()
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
        """Keeps each new reading once (readings() is called many times per reading), at most 2 per second."""
        if self._n and t_read - self._t[self._n - 1] < 0.5:
            return
        if self._n == len(self._t):              # buffer full: drop what is older than the longest window
            keep = self._t[:self._n] >= t_read - MAX_RATE_WINDOW
            k = int(keep.sum())
            if k > len(self._t) // 2:            # still more than half full: make it bigger
                self._t = np.resize(self._t, 2 * len(self._t))
                self._v = np.resize(self._v, (2 * len(self._v), 20))
            self._t[:k], self._v[:k] = self._t[:self._n][keep], self._v[:self._n][keep]
            self._n = k
        self._t[self._n] = t_read
        self._v[self._n] = [np.nan if state.get(ch) is None else state[ch] for ch in range(1, 21)]
        self._n += 1

    #===========================================================

    def clear_history(self):
        self._t = np.zeros(4096)                 # reading times
        self._v = np.full((4096, 20), np.nan)    # °C of CH1..CH20 (NaN = no reading)
        self._n = 0

    #===========================================================

    def rates(self, window=None, average=None):
        """{channel: (°C/h or None, seconds between the two averaged minutes)}:

            (mean of the last minute  -  mean of the same minute `window` earlier) / window

        window  = the tiles' "°C/h over the last" (rate_window) unless given (the steady-state check
                  of a test stage passes its own); average = rate_average_s unless given.
        The minute = the average time (shorter for very short windows: at most half of the window).
        Averaging keeps single noisy readings out. Just after connecting there is less than the window:
        then the first minute of readings is used as the old one."""
        result = {ch: (None, 0) for ch in TC_CHANNELS}
        if self._n < 2:
            return result
        window = self.rate_window if window is None else window
        avg = min(RATE_AVERAGE if average is None else average, window / 2)
        # Only the two minutes are looked at (found by binary search in the sorted times), so this costs
        # the same with 1 h or 24 h of readings kept.
        t_all = self._t[:self._n]
        t_last = t_all[-1]
        old_end = max(t_last - window, t_all[0] + avg)                # end of the old minute
        i_new = int(np.searchsorted(t_all, t_last - avg))              # the last minute: i_new … end
        i_old0 = int(np.searchsorted(t_all, old_end - avg))            # the minute one window earlier
        i_old1 = int(np.searchsorted(t_all, old_end, side="right"))
        for ch in TC_CHANNELS:
            v_new, v_old = self._v[i_new:self._n, ch - 1], self._v[i_old0:i_old1, ch - 1]
            ok_new, ok_old = ~np.isnan(v_new), ~np.isnan(v_old)
            if not ok_new.any() or not ok_old.any():
                continue
            span = t_all[i_new:][ok_new].mean() - t_all[i_old0:i_old1][ok_old].mean()   # = window with enough data
            if span < 1:
                continue
            result[ch] = (float((v_new[ok_new].mean() - v_old[ok_old].mean()) / span * 3600), span)
        return result

    #===========================================================

    def variation(self, window, average, channels=None):
        """{channel: (band K or None, covered s)}: the steady-state check of a test stage.

            band = max - min of the `average`-second means over the last `window` seconds

        (ECSS-E-ST-31C 3.2.1.32: the temperature variation over a defined period below a defined value.)
        The means keep single noisy readings out. covered = time from the first to the last mean that
        has readings; a period without readings shows as fewer means (see the stage's coverage check)."""
        chans = TC_CHANNELS if channels is None else channels
        result = {ch: (None, 0.0) for ch in chans}
        if self._n < 2 or average <= 0:
            return result
        t_all = self._t[:self._n]
        t_last = t_all[-1]
        i0 = int(np.searchsorted(t_all, t_last - window))
        t = t_all[i0:]
        nbins = max(int(np.ceil(window / average)), 1)
        b = np.minimum(((t - (t_last - window)) // average).astype(int), nbins - 1)
        for ch in chans:
            v = self._v[i0:self._n, ch - 1]
            ok = ~np.isnan(v)
            if not ok.any():
                continue
            counts = np.bincount(b[ok], minlength=nbins)
            sums = np.bincount(b[ok], weights=v[ok], minlength=nbins)
            have = counts > 0
            means = sums[have] / counts[have]
            used = np.nonzero(have)[0]
            covered = (used[-1] - used[0] + 1) * average if len(used) else 0.0
            full = have.sum() >= 0.9 * nbins             # at most 10 % of the means missing
            result[ch] = (float(means.max() - means.min()) if full else None, float(min(covered, window)))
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
