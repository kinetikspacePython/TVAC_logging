"""
Failsafe rules
==============
All safety decisions of the GUI in one place, with no window code.
The window asks these questions every second and, when check() reports a new
trip, switches OFF all Rigol outputs and the Unistat's temperature control.

The rules:
  1. TRIP if any watched thermocouple is above the upper trip limit or below
     the lower trip limit (always, even with the heaters off).
  2. TRIP if the GL840 is connected but sent no fresh data for max_data_age_s
     while a failsafe channel is ON (heating without knowing the temperature
     is not safe).
     A failsafe channel found ON when the Rigol connects (left on when the
     window was closed) does not trip while the GL840 is not connected yet:
     the window shows a red "not monitored" warning until you connect it.
  3. After a trip everything stays OFF. Re-arming is only possible with fresh
     data and every channel at least rearm_margin inside both limits.
     Re-arming never switches anything ON.
  4. A failsafe channel can only be switched ON with both trip limits set, the
     GL840 connected, fresh data, the failsafe not tripped and every channel
     inside both limits. A test can only start with both limits set.

Both limits start EMPTY (None) when the GUI opens: they are set in the window or
come from a test settings file. "Watched" = the selected thermocouples (TC_CHANNELS).
"""
from .config import WARN_MARGIN, REARM_MARGIN, MAX_DATA_AGE, HEATER_CHANNELS


class Failsafe:

    def __init__(self):
        self.limit = None                        # °C, upper trip limit; None = not set yet
        self.limit_low = None                    # °C, lower trip limit; None = not set yet
        self.channels = list(HEATER_CHANNELS)    # Rigol channels a heater may be on (locked without limits)
        self.tripped = False
        self.reason = ""

    #===========================================================

    @property
    def limits_set(self):
        return self.limit is not None and self.limit_low is not None

    #===========================================================
    #   TEMPERATURE CHECKS
    #===========================================================

    def is_over(self, t):
        """True if t is above the upper trip limit."""
        return t is not None and self.limit is not None and t > self.limit

    #===========================================================

    def is_under(self, t):
        """True if t is below the lower trip limit."""
        return t is not None and self.limit_low is not None and t < self.limit_low

    #===========================================================

    def is_outside(self, t):
        return self.is_over(t) or self.is_under(t)

    #===========================================================

    def is_warning(self, t):
        """True if t is within warn_margin of either limit (tiles turn orange)."""
        if t is None:
            return False
        return ((self.limit is not None and t > self.limit - WARN_MARGIN) or
                (self.limit_low is not None and t < self.limit_low + WARN_MARGIN))

    #===========================================================

    def rearm_band(self):
        """(low, high): all channels must be inside this band to re-arm."""
        low = None if self.limit_low is None else self.limit_low + REARM_MARGIN
        high = None if self.limit is None else self.limit - REARM_MARGIN
        return low, high

    #===========================================================
    #   RULES 1 + 2: TRIP
    #===========================================================

    def trip_reason(self, state, data_age, heaters_on, gl_connected):
        """Why it should trip now, or None. state = {channel: °C or None} of the watched thermocouples."""
        values = {ch: v for ch, v in state.items() if v is not None}
        over = {ch: v for ch, v in values.items() if self.is_over(v)}
        if over:
            ch, v = max(over.items(), key=lambda kv: kv[1])
            return f"CH{ch} {v:.1f} °C above the {self.limit:g} °C upper limit"
        under = {ch: v for ch, v in values.items() if self.is_under(v)}
        if under:
            ch, v = min(under.items(), key=lambda kv: kv[1])
            return f"CH{ch} {v:.1f} °C below the {self.limit_low:g} °C lower limit"
        if gl_connected and heaters_on and data_age > MAX_DATA_AGE:
            return f"no GL840 data for {data_age:.0f} s"
        return None

    #===========================================================

    def check(self, state, data_age, heaters_on, gl_connected):
        """Called every second. Returns the reason if THIS call trips (once per trip), else None."""
        if self.tripped:
            return None
        reason = self.trip_reason(state, data_age, heaters_on, gl_connected)
        if reason:
            self.tripped, self.reason = True, reason
        return reason

    #===========================================================
    #   RULE 3: RE-ARM
    #===========================================================

    def rearm_blocker(self, connected, state, data_age):
        """None if it may be re-armed now, otherwise what still has to happen."""
        if not self.limits_set:
            return "Set both trip limits first."
        if not connected:
            return "Connect the GL840 first."
        if data_age > MAX_DATA_AGE:
            return "Waiting for fresh data from the GL840."
        low, high = self.rearm_band()
        values = {ch: v for ch, v in state.items() if v is not None}
        hot = {ch: v for ch, v in values.items() if v >= high}
        if hot:
            ch, v = max(hot.items(), key=lambda kv: kv[1])
            return (f"Wait until all channels are below {high:.1f} °C "
                    f"(CH{ch} is at {v:.1f} °C, {v - high:.1f} °C to go).")
        cold = {ch: v for ch, v in values.items() if v <= low}
        if cold:
            ch, v = min(cold.items(), key=lambda kv: kv[1])
            return (f"Wait until all channels are above {low:.1f} °C "
                    f"(CH{ch} is at {v:.1f} °C, {low - v:.1f} °C to go).")
        return None

    #===========================================================

    def rearm(self):
        """Clears the trip. Does NOT switch anything on."""
        self.tripped, self.reason = False, ""

    #===========================================================
    #   RULE 4: MAY A FAILSAFE CHANNEL GO ON?
    #===========================================================

    def heater_lock_reason(self, connected, state, data_age):
        """None if failsafe channels may be switched ON, otherwise a short reason why not."""
        if not self.limits_set:
            return "set both trip limits first"
        if not connected:
            return "GL840 not connected"
        if self.tripped:
            return "failsafe tripped, re-arm first"
        if data_age > MAX_DATA_AGE:
            return "no fresh GL840 data"
        values = [v for v in state.values() if v is not None]
        if values and max(values) >= self.limit:
            return f"{max(values):.1f} °C at or above the upper limit"
        if values and min(values) <= self.limit_low:
            return f"{min(values):.1f} °C at or below the lower limit"
        return None
