"""
Failsafe rules
==============
All safety decisions of the monitor in one place, with no window code.
The window asks these questions every second and switches the failsafe
channels of the Rigol OFF when check() reports a new trip.

The rules:
  1. TRIP if any watched thermocouple is above the trip limit (always, even
     with the heaters off).
  2. TRIP if the GL840 is connected but sent no fresh data for max_data_age_s
     while a failsafe channel is ON (heating without knowing the temperature
     is not safe).
     A failsafe channel found ON when the Rigol connects (left on when the
     window was closed) does not trip while the GL840 is not connected yet:
     the window shows a red "not monitored" warning until you connect it.
  3. After a trip the failsafe channels stay OFF. Re-arming is only possible
     with fresh data and every channel at least rearm_margin below the limit.
     Re-arming never switches anything ON.
  4. A failsafe channel can only be switched ON with the GL840 connected,
     fresh data, the failsafe not tripped and every channel below the limit.

"Watched" = the thermocouple channels currently selected (TC_CHANNELS).
Limits and margins come from [failsafe] in settings.toml.
"""
from .settings import T_MAX, WARN_MARGIN, REARM_MARGIN, MAX_DATA_AGE, HEATER_CHANNELS


class Failsafe:

    def __init__(self):
        self.limit = T_MAX                       # °C, trip limit (Set in the window changes it)
        self.channels = list(HEATER_CHANNELS)    # Rigol channels switched OFF on a trip
        self.tripped = False
        self.reason = ""

    #===========================================================
    #   TEMPERATURE CHECKS
    #===========================================================

    def is_over(self, t):
        """True if t is above the trip limit."""
        return t is not None and t > self.limit

    #===========================================================

    def is_warning(self, t):
        """True if t is within warn_margin of the limit (tiles turn orange)."""
        return t is not None and t > self.limit - WARN_MARGIN

    #===========================================================

    def rearm_level(self):
        """All channels must be below this to re-arm."""
        return self.limit - REARM_MARGIN

    #===========================================================
    #   RULES 1 + 2: TRIP
    #===========================================================

    def trip_reason(self, t_max, data_age, heaters_on, gl_connected):
        """Why it should trip now, or None."""
        if self.is_over(t_max):
            return f"T {t_max:.1f} °C above {self.limit:.0f} °C limit"
        if gl_connected and heaters_on and data_age > MAX_DATA_AGE:
            return f"no GL840 data for {data_age:.0f} s"
        return None

    #===========================================================

    def check(self, t_max, data_age, heaters_on, gl_connected):
        """Called every second. Returns the reason if THIS call trips (once per trip), else None."""
        if self.tripped:
            return None
        reason = self.trip_reason(t_max, data_age, heaters_on, gl_connected)
        if reason:
            self.tripped, self.reason = True, reason
        return reason

    #===========================================================
    #   RULE 3: RE-ARM
    #===========================================================

    def rearm_blocker(self, connected, state, data_age):
        """None if it may be re-armed now, otherwise what still has to happen.
        state = {channel: °C or None} of the watched thermocouples."""
        if not connected:
            return "Connect the GL840 first."
        if data_age > MAX_DATA_AGE:
            return "Waiting for fresh data from the GL840."
        need = self.rearm_level()
        hot = {ch: v for ch, v in state.items() if v is not None and v >= need}
        if hot:
            ch, v = max(hot.items(), key=lambda kv: kv[1])
            return (f"Wait until all channels are below {need:.1f} °C "
                    f"(CH{ch} is at {v:.1f} °C, {v - need:.1f} °C to go).")
        return None

    #===========================================================

    def rearm(self):
        """Clears the trip. Does NOT switch anything on."""
        self.tripped, self.reason = False, ""

    #===========================================================
    #   RULE 4: MAY A FAILSAFE CHANNEL GO ON?
    #===========================================================

    def heater_lock_reason(self, connected, t_max, data_age):
        """None if failsafe channels may be switched ON, otherwise a short reason why not."""
        if not connected:
            return "GL840 not connected"
        if self.tripped:
            return "failsafe tripped, re-arm first"
        if data_age > MAX_DATA_AGE:
            return "no fresh GL840 data"
        if t_max is not None and t_max >= self.limit:
            return f"{t_max:.1f} °C at or above the limit"
        return None
