"""
Unistat interface
=================
The part of the GUI that works with the Huber Unistat driver (huber_unistat.py,
its own repo): connect in the background, give the latest readings, and write
the two things the GUI may change:

    set_setpoint(°C)        only from a test stage
    set_control(on/off)     ON from a test stage; OFF on a failsafe trip, at the end of a
                            test and on Stop test ("compressor off")

Compressor protection (settings.toml [unistat] min_on_s / min_off_s):
    request_on()   ON only once control has been OFF, and the compressor has been seen
                   standing still, for min_off_s; until then it waits
    request_off()  OFF only once control has been ON for min_on_s; until then it waits
    cancel_on()    drops a waiting ON (stages paused)
    off_now()      a failsafe trip: OFF at once, whatever the times
    running()      True once control is ON and the status shows it: the stages switch the
                   heaters ON only then, so both start together
    service()      call every second: sends a waiting ON / OFF when it is due
The times come from the GUI's own writes and from the status read every period_s
(control bit and compressor bit; a change on the Unistat panel counts too). The
Unistat cannot be asked how long ago its compressor stopped, so at connect the
GUI does not know: it then counts from the moment of connecting (the safe side).

Check (check_command): after the GUI switched temperature control ON or OFF, the
status must show it within COMMAND_CHECK_S, and must stay so. If not, the window
pauses the stages (ON expected) or shouts in the event log (OFF expected).

There are no Unistat buttons in the window: nothing else writes to it.
Every write goes into the event log (and so into the test database).

The driver reads the Unistat every period_s in its own thread and reconnects by
itself if the network drops. On the Pilot ONE: Menu > Interfaces > Ethernet >
Remote Access = Always On.
"""
import time
import threading

from ..config import (HuberUnistat, UNISTAT_IP, UNISTAT_PORT, UNISTAT_PERIOD, UNISTAT_RETRY,
                      UNISTAT_MIN_ON, UNISTAT_MIN_OFF, ev, err)


COMMAND_CHECK_S = 15.0                   # s the Unistat gets to show a commanded ON / OFF in its status


class UnistatInterface:

    def __init__(self):
        self.driver = None                       # HuberUnistat, None = not connected
        self.connecting = False
        self._result = None                      # set by the background connect: driver, or False
        self._seen = {"error": 0, "warning": 0}  # for "error appeared / cleared" events
        self._done = []                          # (tag, ok) of writes sent in the background
        self._lock = threading.Lock()
        self.control = None                      # temperature control ON / OFF as last seen, None = unknown
        self.changed_at = 0.0                    # when it last changed (for min_on_s / min_off_s)
        self.pending = None                      # (due time, True=ON / False=OFF, why, tag) waiting for its time
        self._trust_readings_at = 0.0            # readings older than this may still show the state before our write
        self.compressor_seen_on = 0.0            # last time the status showed the compressor running
        self.expected = None                     # control state the GUI last commanded (None = nothing to check)
        self.expected_since = 0.0
        self.mismatch_reported = False
        self.unknown_since_connect = False       # True until a real ON/OFF change has been seen since connecting
        self.min_off = UNISTAT_MIN_OFF

    #===========================================================

    @property
    def enabled(self):
        """False if settings.toml has no [unistat] ip: then the GUI shows no Unistat at all."""
        return bool(UNISTAT_IP)

    @property
    def connected(self):
        return self.driver is not None

    @property
    def state(self):
        """not connected / connecting / connected / reconnecting (for the Connections box)."""
        if self.connecting:
            return "connecting"
        if self.driver is None:
            return "not connected"
        return "connected" if self.driver.online else "reconnecting"

    #===========================================================
    #   CONNECT / DISCONNECT
    #===========================================================

    def connect(self):
        """Starts a connect in the background; poll() picks up the result."""
        if self.driver or self.connecting or not self.enabled:
            return
        self.connecting = True
        ev.info(f"Connecting to Unistat at {UNISTAT_IP}:{UNISTAT_PORT} ...")
        threading.Thread(target=self._connect_worker, daemon=True).start()

    #===========================================================

    def _connect_worker(self):
        try:
            hu = HuberUnistat(UNISTAT_IP, port=UNISTAT_PORT, name="Unistat", period=UNISTAT_PERIOD,
                              retry=UNISTAT_RETRY)
            hu.start_loop()
            self._result = hu
        except Exception as e:
            ev.warning(f"Unistat: {err(e)}")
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
            ev.info("Unistat connected. Nothing changed on it.")
        return True

    #===========================================================

    def disconnect(self):
        """Stops reading. Changes nothing on the Unistat (it keeps running as it is)."""
        driver, self.driver = self.driver, None
        self.control, self.pending, self.expected = None, None, None   # unknown again until the next connect
        if driver:
            threading.Thread(target=driver.close, daemon=True).start()
            ev.info("Unistat disconnected (left running as it is)")

    #===========================================================

    def stop(self):
        """At shutdown: stop reading. The Unistat is left as it is."""
        if self.driver:
            self.driver.close()

    #===========================================================
    #   READINGS
    #===========================================================

    def readings(self):
        """(values dict, data age in s). values is empty when not connected. Keys:
        setpoint, internal, process (°C or None), pump_mbar, error, warning,
        control_on, circulation_on, compressor_on, freeze_protection, min_setpoint, max_setpoint."""
        if self.driver is None:
            return {}, float("inf")
        values = self.driver.get_state()
        self._report_changes(values)
        now = time.time()
        on = values.get("control_on")
        if on is not None and self.control is None:
            # first reading after connect: the Unistat cannot tell since when it is ON / OFF, so count
            # from now (the safe side: a stage waits min_off_s before switching it ON)
            self.control, self.changed_at = on, now
            self.compressor_seen_on = now
            self.unknown_since_connect = not on
        elif on is not None and on != self.control and now >= self._trust_readings_at:
            self.control, self.changed_at = on, now              # changed on the Unistat panel
            self.unknown_since_connect = False
        if values.get("compressor_on"):
            self.compressor_seen_on = now
        return values, self.driver.data_age()

    #===========================================================

    def _report_changes(self, values):
        """Event log entry when an error or warning appears or clears on the Unistat."""
        for key, word in (("error", "ERROR"), ("warning", "warning")):
            new = int(values.get(key) or 0)
            old = self._seen[key]
            if new and new != old:
                (ev.error if key == "error" else ev.warning)(f"Unistat {word} {new} (see the Unistat display)")
            elif old and not new:
                ev.info(f"Unistat {word} {old} cleared")
            self._seen[key] = new

    #===========================================================

    def print_state(self):
        if self.driver:
            self.driver.print_state()

    #===========================================================

    def running(self, values):
        """True if temperature control is ON: commanded (or set on the panel) and shown in the status."""
        return self.driver is not None and bool(self.control) and bool(values.get("control_on"))

    #===========================================================
    #   WRITES (stages, trip, end of test only)
    #   The window sends them with in_background() so it never waits for the network;
    #   take_results() then says which ones failed.
    #===========================================================

    def in_background(self, tag, *writes):
        """Runs writes = (method name, args...) one after the other in a thread, stopping at the first
        failure. take_results() later gives (tag, True/False)."""
        def work():
            ok = all(getattr(self, name)(*args) for name, *args in writes)
            with self._lock:
                self._done.append((tag, ok))
        threading.Thread(target=work, daemon=True).start()

    #===========================================================

    def take_results(self):
        with self._lock:
            done, self._done = self._done, []
        return done

    #===========================================================

    def set_setpoint(self, celsius, why):
        """True if the Unistat accepted it. Failures are logged as errors."""
        if self.driver is None:
            ev.error(f"Unistat setpoint {celsius:g} °C ({why}) NOT set: Unistat not connected")
            return False
        try:
            self.driver.set_setpoint(celsius)
        except Exception as e:
            ev.error(f"Unistat setpoint {celsius:g} °C ({why}) NOT set: {err(e)}")
            return False
        ev.info(f"Unistat setpoint {celsius:g} °C ({why})")
        return True

    #===========================================================

    def set_control(self, on, why):
        """Temperature control ON / OFF. True if the Unistat accepted it. Failures are logged as critical
        for OFF (someone must switch it off on the panel)."""
        word = "ON" if on else "OFF"
        if self.driver is None:
            (ev.error if on else ev.critical)(f"Unistat temperature control {word} ({why}) NOT sent: "
                                              f"Unistat not connected" + ("" if on else " - switch it off on its panel!"))
            return False
        try:
            self.driver.set_control(on)
            self.control, self.changed_at = on, time.time()
            self.expected, self.expected_since, self.mismatch_reported = on, self.changed_at, False
            self.unknown_since_connect = False
            self._trust_readings_at = self.changed_at + 2 * UNISTAT_PERIOD + 3   # until a full read after the write
        except Exception as e:
            (ev.error if on else ev.critical)(f"Unistat temperature control {word} ({why}) FAILED: {err(e)}"
                                              + ("" if on else " - switch it off on its panel!"))
            return False
        ev.info(f"Unistat temperature control {word} ({why})")
        return True

    #===========================================================

    def clear_warning(self):
        """Operator: delete the Unistat's stored warning number (in the background; the next read shows it)."""
        if self.driver is None:
            return
        number = self._seen.get("warning", 0)

        def work():
            try:
                left = self.driver.clear_warning()
            except Exception as e:
                ev.warning(f"Unistat warning {number} not cleared: {err(e)}")
                return
            if left:
                ev.warning(f"Unistat warning {number} cleared by operator, but the Unistat still reports "
                           f"warning {left}: the cause is still there (see the Unistat display)")
            else:
                ev.info(f"Unistat warning {number} cleared by operator")
        threading.Thread(target=work, daemon=True).start()

    #===========================================================
    #   COMPRESSOR PROTECTION: minimum ON and OFF times
    #===========================================================

    def wait_left(self, on):
        """Seconds until temperature control may be switched to `on` (0 = now)."""
        if self.control is None or self.control == on:
            return 0.0
        now = time.time()
        if on:          # OFF long enough, and the compressor standing still long enough
            return max(0.0, self.changed_at + UNISTAT_MIN_OFF - now, self.compressor_seen_on + UNISTAT_MIN_OFF - now)
        return max(0.0, self.changed_at + UNISTAT_MIN_ON - now)

    #===========================================================

    def check_command(self, values):
        """Text once if the status disagrees with the last commanded ON / OFF for longer than
        COMMAND_CHECK_S (did not start, did not stop, or stopped by itself / on the panel), else None.
        Returns (expected state, text)."""
        if self.expected is None or not values or self.mismatch_reported:
            return None
        on = values.get("control_on")
        if on is None or on == self.expected or time.time() - self.expected_since < COMMAND_CHECK_S:
            return None
        self.mismatch_reported = True
        extra = []
        if values.get("error"):
            extra.append(f"error {int(values['error'])}")
        if values.get("warning"):
            extra.append(f"warning {int(values['warning'])}")
        why = f" ({', '.join(extra)}, see the Unistat display)" if extra else ""
        if self.expected:
            return True, f"Unistat temperature control is OFF although the GUI switched it ON{why}"
        return False, f"Unistat temperature control is still ON although the GUI switched it OFF{why}"

    #===========================================================

    def request_on(self, setpoint, why, tag="stage", force=False):
        """Setpoint at once; temperature control ON at once or, if it went OFF less than min_off_s ago,
        when that time is over. force=True: the operator chose to start it now anyway.
        A waiting OFF is cancelled (control simply stays ON)."""
        self.pending = None
        left = self.wait_left(True)
        if force and left > 0:
            ev.warning(f"Unistat temperature control ON now ({why}): operator chose not to wait the last "
                       f"{left:.0f} s of the compressor minimum OFF time")
            left = 0
        if left <= 0:
            self.in_background(tag, ("set_setpoint", setpoint, why), ("set_control", True, why))
            return
        self.in_background(tag, ("set_setpoint", setpoint, why))
        self.pending = (time.time() + left, True, why, tag)
        ev.info(f"Unistat temperature control ON at {self._clock(left)} ({why}): compressor minimum "
                f"OFF time {UNISTAT_MIN_OFF:g} s")

    #===========================================================

    def cancel_on(self, why):
        """Drops a waiting ON, so the Unistat does not start by itself. A waiting OFF stays."""
        if self.pending is not None and self.pending[1]:
            self.pending = None
            ev.info(f"Unistat: waiting temperature control ON cancelled ({why})")

    #===========================================================

    def request_off(self, why, tag="end"):
        """Temperature control OFF at once or, if it went ON less than min_on_s ago, when that time is over."""
        self.pending = None
        left = self.wait_left(False)
        if left <= 0:
            self.in_background(tag, ("set_control", False, why))
            return
        self.pending = (time.time() + left, False, why, tag)
        ev.info(f"Unistat temperature control OFF at {self._clock(left)} ({why}): compressor minimum "
                f"run time {UNISTAT_MIN_ON:g} s")

    #===========================================================

    def off_now(self, why, tag="trip"):
        """Failsafe: OFF at once, ignoring the minimum times."""
        self.pending = None
        self.in_background(tag, ("set_control", False, why))

    #===========================================================

    def service(self):
        """Every second: sends a waiting ON / OFF once it is due."""
        if self.pending is None or time.time() < self.pending[0]:
            return
        _, on, why, tag = self.pending
        self.pending = None
        if self.driver is None:
            (ev.error if on else ev.critical)(f"Unistat temperature control {'ON' if on else 'OFF'} ({why}) NOT "
                                              f"sent: Unistat not connected" + ("" if on else " - switch it off on its panel!"))
            return
        self.in_background(tag, ("set_control", on, why))

    #===========================================================

    def pending_text(self):
        """'OFF at 14:23:05' etc. for the tile, or ''."""
        if self.pending is None:
            return ""
        due, on, _, _ = self.pending
        return f"control {'ON' if on else 'OFF'} at {time.strftime('%H:%M:%S', time.localtime(due))} (compressor protection)"

    @staticmethod
    def _clock(seconds):
        return time.strftime("%H:%M:%S", time.localtime(time.time() + seconds)) + f", in {seconds:.0f} s"
