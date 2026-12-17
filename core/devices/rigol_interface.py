"""
Rigol interface
===============
The part of the monitor that works with the Rigol DP832 driver (rigol_dp832.py):
connect in the background, send one command at a time (with a short pause
after each), switch outputs ON / OFF, apply V / I / OVP / OCP, give the latest
measurements.

Connect changes nothing on the Rigol: outputs that are ON stay ON, and the
V / I / OVP / OCP it has are read and shown. So closing the window with
"keep outputs" and opening it again does not interrupt a heater.

The driver measures V, I and the real output state every 0.5 s in its own
thread; measure() only reads those stored values (no extra Rigol traffic).
"""
import time
import threading

from ..config import (RigolDP832, RIGOL_IP, RIGOL_NAME, RIGOL_CHANNELS, RIGOL_GAP,
                       RIGOL_SETTINGS, ev, err)


class RigolInterface:

    def __init__(self):
        self.driver = None                       # RigolDP832, None = not connected
        self.connecting = False
        self._result = None                      # set by the background connect: driver, or False
        self.lock = threading.RLock()            # one Rigol call at a time
        self.cmd = {ch: False for ch in RIGOL_CHANNELS}  # what each output should be (read on connect)
        self.settings = {}                               # V / I / OVP / OCP per channel, read on connect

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
        ev.info(f"Connecting to Rigol at {RIGOL_IP} ...")
        threading.Thread(target=self._connect_worker, daemon=True).start()

    #===========================================================

    def _connect_worker(self):
        """Connects WITHOUT switching or changing anything, then reads what the Rigol has now."""
        try:
            with self.lock:
                try:
                    # command_gap: the driver's own measuring loop keeps the same pause as the window's
                    # commands (default 0.05 s was too short: -410 "Query INTERRUPTED" beeps)
                    dp = RigolDP832(ip=RIGOL_IP, name=RIGOL_NAME, channels=RIGOL_CHANNELS, keep_outputs=True,
                                    command_gap=RIGOL_GAP)
                except TypeError:
                    raise RuntimeError("rigol_dp832.py is too old: it would switch every output OFF on "
                                       "connect. Update it to the version with keep_outputs.") from None
                states, settings = {}, {}
                for ch in RIGOL_CHANNELS:
                    time.sleep(RIGOL_GAP)
                    states[ch] = dp.GetOutputState(ch) == "ON"
                    time.sleep(RIGOL_GAP)
                    settings[ch] = dp.read_settings(ch)
                dp.start_loop()
            self._result = (dp, states, settings)
        except Exception as e:
            ev.warning(f"Rigol: cannot connect to {RIGOL_IP}: {err(e)}")
            self._result = False

    #===========================================================

    def poll(self):
        """Call regularly from the window. True when a connect attempt has just finished."""
        if self._result is None:
            return False
        result, self._result = self._result, None
        self.connecting = False
        if not result:
            return True

        self.driver, states, settings = result
        self.cmd = states                        # outputs stay as they are: ON stays ON
        self.settings.clear()
        self.settings.update(settings)
        ev.info("Rigol connected, nothing changed: "
                + ", ".join(f"CH{ch} {'ON' if on else 'OFF'}" for ch, on in states.items()))
        for ch in RIGOL_CHANNELS:
            self._compare_with_settings_file(ch)
        return True

    #===========================================================

    def _compare_with_settings_file(self, ch):
        """Warns if what the Rigol has differs from [rigol.channel_settings] in settings.toml."""
        expected, now = RIGOL_SETTINGS.get(ch, {}), self.settings[ch]
        diffs = [f"{k} {now[k]:g} (settings.toml {expected[k]:g})" for k in ("voltage", "current", "ovp", "ocp")
                 if k in expected and abs(now[k] - expected[k]) > 0.001]
        if diffs:
            ev.warning(f"Rigol CH{ch} is set differently from settings.toml: {', '.join(diffs)}. "
                       f"Using what the Rigol has; Edit outputs changes it.")

    #===========================================================

    def disconnect(self):
        self.all_off()
        self.settings.clear()
        driver, self.driver = self.driver, None
        stop = getattr(driver, "stop_loop", None)
        if stop:
            threading.Timer(3, stop).start()     # give its loop time to send OFF first
        ev.info("Rigol disconnected")

    #===========================================================

    def shutdown(self, keep_outputs=False):
        """At shutdown: every output OFF (or left as it is), then stop talking to the Rigol."""
        if self.driver is None:
            return
        if keep_outputs:
            on = [f"CH{ch}" for ch, is_on in self.cmd.items() if is_on]
            ev.warning(f"Closing with the Rigol outputs left as they are ({', '.join(on) or 'all OFF'}). "
                       f"NO failsafe until the monitor is started and connected again!")
        else:
            for ch in RIGOL_CHANNELS:
                self.off(ch)
            time.sleep(1)
        with self.lock:
            self.driver.stop_loop()
            if hasattr(self.driver, "close"):
                self.driver.close()

    #===========================================================
    #   COMMANDS (one at a time)
    #===========================================================

    def call(self, method, *args, **kwargs):
        """Calls one driver function under the lock, with a pause after it. Errors are logged, then raised."""
        if self.driver is None:
            return None
        with self.lock:
            try:
                return getattr(self.driver, method)(*args, **kwargs)
            except Exception as e:
                ev.error(f"Rigol {method}{args}: {err(e)}")
                raise
            finally:
                time.sleep(RIGOL_GAP)

    #===========================================================

    def on(self, ch):
        """Switches one output ON. True if the command went out."""
        if self.driver is None:
            return False
        try:
            self.call("On", ch)
        except Exception:
            return False                         # already logged; output stays OFF
        self.cmd[ch] = True
        return True

    #===========================================================

    def off(self, ch):
        """Switches one output OFF. Never raises: a failure is shouted in the event log."""
        try:
            self.call("Off", ch)
        except Exception:
            ev.critical(f"Could NOT switch Rigol CH{ch} OFF - check the power supply by hand!")
        self.cmd[ch] = False

    #===========================================================

    def all_off(self):
        for ch in RIGOL_CHANNELS:
            self.off(ch)
        ev.info("All Rigol outputs OFF")

    #===========================================================

    def apply(self, ch):
        """Sends this channel's V / I / OVP / OCP from self.settings to the Rigol (if connected)."""
        if self.driver is None:
            return
        try:
            self.call("configure_with_dict", {ch: self.settings[ch]})
        except Exception:
            ev.critical(f"Could NOT send the new settings to Rigol CH{ch} - check the power supply!")

    def set_voltage(self, ch, volts):
        """New output voltage for one channel (the test stages hold a heater power this way).
        True if the Rigol took it. Not written to the event log each time: the samples table has V."""
        if self.driver is None:
            return False
        try:
            self.call("SetVoltage", ch, volts)
        except Exception:
            return False
        self.settings[ch]["voltage"] = volts
        return True

    #===========================================================

    #===========================================================
    #   MEASUREMENTS (stored by the driver, no Rigol traffic)
    #===========================================================

    def measure(self, ch):
        """(voltage V, current A, real output state 'ON' / 'OFF' / None)."""
        if self.driver is None or not hasattr(self.driver, "get_current_values"):
            return float("nan"), float("nan"), None
        values = self.driver.get_current_values([ch])[ch]
        return values["V"], values["I"], values.get("State")

    #===========================================================

    def print_state(self):
        if self.driver:
            self.driver.print_state(channel_id_list=RIGOL_CHANNELS)
