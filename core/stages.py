"""
Test settings file and test stages
==================================
A test settings file (.toml) describes one whole test: thermocouples and their
names, power supply settings, trip limits, the steady-state criterion and a
list of STAGES. Each stage sets the heater power (W) and the Unistat setpoint
and runs UNTIL a condition is met; after a short hold (5 s by default, with the
finished stage's settings unchanged) the next stage starts.

An optional [end] section adds a last stage for safe venting: all power supply
outputs OFF, Unistat setpoint = T_amb + setpoint_offset_K, at most max_C (T_amb read when the stage
starts, then every 10 min the setpoint follows T_amb up or down),
until the sensors listed in [end] sensors (no list: every sensor except T_amb) are above the live
T_amb reading and below max_C. Then the test is complete and the TVAC can be vented. After the last
stage the window switches everything off, saves the log and ends the test.

This file has no window code: the window applies what it decides.

    load_plan(path)       reads and checks a file -> Plan (or PlanError with every problem listed)
    StageRunner           which stage runs, is its condition met, pause / resume / next
    PowerRegulator        heater voltage for a target power (W)

See test_settings_example.toml for the file format.
"""
import math
import time
import tomllib
from pathlib import Path

from .config import LOGGER_CHANNELS, RIGOL_CHANNELS, RIGOL_LIMITS


class PlanError(ValueError):
    """The test settings file has problems; str(e) lists all of them."""


#===========================================================
#   THE PLAN (what the file says)
#===========================================================

class Stage:

    def __init__(self, number, name, power, setpoint, until):
        self.number = number            # 1, 2, 3 ...
        self.name = name
        self.power = power              # {rigol channel: W}; a channel not listed (or 0 W) is OFF
        self.setpoint = setpoint        # Unistat setpoint °C, or None = Unistat not touched
        self.until = until              # {"kind": "steady_state" | "duration" | "above" | "below" | "manual" | "end", ...}
        self.is_end = until.get("kind") == "end"   # the [end] stage: safe venting

    #===========================================================

    def until_text(self):
        return until_text(self.until)

    #===========================================================

    def summary(self):
        if self.is_end:
            u = self.until
            uni = (f"Unistat {self.setpoint:g} °C" if self.setpoint is not None else
                   f"Unistat at T_amb {u['offset']:+g} K, at most {u['max']:g} °C (follows T_amb every 10 min)")
            return (f"Stage {self.number} \"{self.name}\": all power supply outputs OFF, {uni}, "
                    f"until {self.until_text()} (do not vent before)")
        heat = ", ".join(f"CH{ch} {w:g} W" for ch, w in self.power.items() if w > 0) or "heaters OFF"
        uni = f"Unistat {self.setpoint:g} °C" if self.setpoint is not None else "Unistat unchanged"
        return f"Stage {self.number} \"{self.name}\": {heat}, {uni}, until {self.until_text()}"


#===========================================================

def channels_text(channels):
    """[1, 2, 3, 5] -> "CH1-CH3, CH5"."""
    runs = []
    for c in sorted(channels):
        if runs and c == runs[-1][1] + 1:
            runs[-1][1] = c
        else:
            runs.append([c, c])
    return ", ".join(f"CH{a}" if a == b else f"CH{a}-CH{b}" for a, b in runs)


#===========================================================

def until_text(u):
    """Plain words for an end condition."""
    if u["kind"] in ("any", "all"):
        joiner = " OR " if u["kind"] == "any" else " AND "
        return "(" + joiner.join(until_text(p) for p in u["parts"]) + ")"
    if u["kind"] == "steady_state":
        return "steady state on " + ", ".join(f"CH{c}" for c in u["sensors"])
    if u["kind"] == "duration":
        sec = u["seconds"]
        return (f"{sec / 3600:g} h" if sec >= 3600 else f"{sec / 60:g} min" if sec >= 60 else f"{sec:g} s") + " elapsed"
    if u["kind"] in ("above", "below"):
        return f"CH{u['sensor']} {u['kind']} {u['value']:g} °C"
    if u["kind"] == "end":
        return f"{channels_text(u['sensors'])} above T_amb (CH{u['ambient']}) and below {u['max']:g} °C"
    return "manual (Next stage)"


#===========================================================

class Plan:

    def __init__(self):
        self.path = None
        self.text = ""                   # the whole file, stored in the test database
        self.name = ""
        self.limit = None                # °C upper trip limit
        self.limit_low = None            # °C lower trip limit
        self.channels = []               # thermocouple channels, in order
        self.names = {}                  # {channel: name}
        self.rigol = {}                  # {rigol channel: {"voltage", "current", "ovp", "ocp"}}
        self.failsafe_channels = []      # rigol channels that heat
        self.power_tolerance = 1.0       # %, the heater voltage is only changed when the power is further off
        self.steady_window = 5 * 3600.0  # s
        self.steady_average = 60.0       # s
        self.steady_band = 0.5           # K, max - min of the 1-minute means over the window (ECSS-style)
        self.stage_hold = 5.0            # s between a stage's condition being met and the next stage starting
        self.stages = []

    #===========================================================

    @property
    def uses_unistat(self):
        return any(st.setpoint is not None or st.is_end for st in self.stages)

    #===========================================================

    def summary(self):
        lines = [f"Test: {self.name}", f"File: {self.path.name}",
                 f"Trip limits: {self.limit_low:g} … {self.limit:g} °C",
                 "Thermocouples: " + ", ".join(f"CH{c}" + (f" {self.names[c]}" if self.names.get(c) else "")
                                               for c in self.channels),
                 "Power supply:"]
        for ch, s in self.rigol.items():
            lines.append(f"      CH{ch}: start {s['voltage']:g} V, current limit {s['current']:g} A, "
                         f"OVP {s['ovp']:g} V, OCP {s['ocp']:g} A"
                         + ("   (heater, failsafe)" if ch in self.failsafe_channels else ""))
        lines.append(f"Heater power held within ±{self.power_tolerance:g} % of each stage's value")
        lines.append(f"Steady state: every {self.steady_average:g} s mean within {self.steady_band:g} K "
                     f"(max - min) over the last {self.steady_window / 3600:g} h, on each listed sensor")
        if self.stage_hold > 0 and len(self.stages) > 1:
            lines.append(f"Between stages: {self.stage_hold:g} s hold with the finished stage's settings unchanged")
        lines += [st.summary() for st in self.stages]
        if self.stages and self.stages[-1].is_end:
            lines.append("When the end condition is met: test complete, the TVAC can be vented. "
                         "Unistat temperature control OFF, log saved, test ended.")
        else:
            lines.append("After the last stage: all power supply outputs OFF, Unistat temperature control OFF, "
                         "log saved, test ended.")
        return "\n".join(lines)


#===========================================================
#   READING AND CHECKING THE FILE
#===========================================================

def load_plan(path):
    """Reads a test settings file. Raises PlanError listing every problem found."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
        data = tomllib.loads(text)
    except OSError as e:
        raise PlanError(f"Cannot read {path}: {e}") from None
    except tomllib.TOMLDecodeError as e:
        raise PlanError(f"Mistake in {path.name}: {e}\nCheck that line for a missing quote, bracket or =.") from None

    plan, problems = Plan(), []
    plan.path, plan.text = path, text

    def number(value, where):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            problems.append(f"{where}: must be a number, not {value!r}")
            return None
        return float(value)

    # [test]
    plan.name = str(data.get("test", {}).get("name", "")).strip()
    if not plan.name:
        problems.append('[test] name is missing (e.g. name = "Bearing conductance, run 1")')
    if "hold_between_stages_s" in data.get("test", {}):
        hold = number(data["test"]["hold_between_stages_s"], "[test] hold_between_stages_s")
        if hold is not None and not 0 <= hold <= 600:
            problems.append(f"[test] hold_between_stages_s = {hold:g}: use 0 … 600 s")
        elif hold is not None:
            plan.stage_hold = hold

    # [failsafe]
    fs = data.get("failsafe", {})
    if "t_max" not in fs or "t_min" not in fs:
        problems.append("[failsafe] needs both t_max (upper trip limit) and t_min (lower trip limit), in °C")
    else:
        plan.limit, plan.limit_low = number(fs["t_max"], "[failsafe] t_max"), number(fs["t_min"], "[failsafe] t_min")
        if plan.limit is not None and plan.limit_low is not None and plan.limit_low >= plan.limit:
            problems.append(f"[failsafe] t_min ({plan.limit_low:g}) must be below t_max ({plan.limit:g})")

    # [thermocouples]
    tcs = data.get("thermocouples", {})
    if not tcs:
        problems.append('[thermocouples] is missing (e.g. 1 = "T1 bearing inner ring")')
    for key, name in tcs.items():
        try:
            ch = int(key)
        except ValueError:
            problems.append(f"[thermocouples] {key!r}: must be a channel number 1-20")
            continue
        if ch not in LOGGER_CHANNELS:
            problems.append(f"[thermocouples] CH{ch}: the GL840 has CH1-CH20")
            continue
        plan.channels.append(ch)
        plan.names[ch] = str(name)

    # [rigol]
    rg = data.get("rigol", {})
    plan.failsafe_channels = [int(c) for c in rg.get("failsafe_channels", [])]
    if "power_tolerance_pct" in rg:
        tol = number(rg["power_tolerance_pct"], "[rigol] power_tolerance_pct")
        if tol is not None and not 0.1 <= tol <= 20:
            problems.append(f"[rigol] power_tolerance_pct = {tol:g}: use 0.1 … 20 % (below about 0.5 % the "
                            f"Rigol's current reading may be too coarse to hold it)")
        elif tol is not None:
            plan.power_tolerance = tol
    for ch in plan.failsafe_channels:
        if ch not in RIGOL_CHANNELS:
            problems.append(f"[rigol] failsafe_channels: CH{ch} does not exist (the DP832 has CH1-CH3)")
    for key, s in rg.get("channel_settings", {}).items():
        ch = int(key)
        if ch not in RIGOL_CHANNELS:
            problems.append(f"[rigol.channel_settings.{key}]: the DP832 has CH1-CH3")
            continue
        missing = [k for k in ("voltage", "current", "ovp", "ocp") if k not in s]
        if missing:
            problems.append(f"[rigol.channel_settings.{ch}] is missing {', '.join(missing)}")
            continue
        vals = {k: number(s[k], f"[rigol.channel_settings.{ch}] {k}") for k in ("voltage", "current", "ovp", "ocp")}
        if None in vals.values():
            continue
        vmax, imax, ovpmax, ocpmax = RIGOL_LIMITS[ch]
        for k, top in (("voltage", vmax), ("current", imax), ("ovp", ovpmax), ("ocp", ocpmax)):
            if not 0 <= vals[k] <= top:
                problems.append(f"[rigol.channel_settings.{ch}] {k} = {vals[k]:g} outside 0 … {top:g}")
        if vals["ovp"] < vals["voltage"]:
            problems.append(f"[rigol.channel_settings.{ch}] ovp {vals['ovp']:g} V is below the start voltage "
                            f"{vals['voltage']:g} V")
        plan.rigol[ch] = vals
    for ch in plan.failsafe_channels:
        if ch not in plan.rigol:
            problems.append(f"[rigol] heater CH{ch} has no [rigol.channel_settings.{ch}]")

    # [steady_state]
    ss = data.get("steady_state", {})
    if "window_h" in ss:
        plan.steady_window = (number(ss["window_h"], "[steady_state] window_h") or 5) * 3600
    if "average_s" in ss:
        plan.steady_average = number(ss["average_s"], "[steady_state] average_s") or 60
    if "max_variation_K" in ss:
        plan.steady_band = number(ss["max_variation_K"], "[steady_state] max_variation_K") or 0.5
    elif "max_rate_K_per_h" in ss:                         # older files: a rate over the window = a band
        rate = number(ss["max_rate_K_per_h"], "[steady_state] max_rate_K_per_h") or 0.1
        plan.steady_band = rate * plan.steady_window / 3600
    if plan.steady_band is not None and not 0.01 <= plan.steady_band <= 20:
        problems.append(f"[steady_state] max_variation_K = {plan.steady_band:g}: use 0.01 … 20 K")
    if plan.steady_average > plan.steady_window / 10:
        problems.append(f"[steady_state] average_s ({plan.steady_average:g} s) must be at most a tenth of "
                        f"window_h ({plan.steady_window / 3600:g} h)")

    # [[stage]]
    stages = data.get("stage", [])
    if not stages:
        problems.append("No [[stage]] found: a test settings file needs at least one stage")
    for i, st in enumerate(stages, start=1):
        where = f"[[stage]] {i}"
        name = str(st.get("name", f"Stage {i}"))
        power = {}
        for key, w in st.get("heater_power_W", {}).items():
            ch = int(key)
            w = number(w, f"{where} heater_power_W CH{ch}")
            if w is None:
                continue
            if ch not in plan.failsafe_channels:
                problems.append(f"{where}: CH{ch} heats but is not in [rigol] failsafe_channels")
            if w < 0:
                problems.append(f"{where}: CH{ch} power must be 0 W or more")
            power[ch] = w
        setpoint = st.get("unistat_setpoint_C")
        if setpoint is not None:
            setpoint = number(setpoint, f"{where} unistat_setpoint_C")
        until = _read_until(st.get("until"), where, plan, problems)
        plan.stages.append(Stage(i, name, power, setpoint, until))

    # [end]  (optional): last stage for safe venting
    if "end" in data:
        end = data["end"]
        if not isinstance(end, dict):
            problems.append("[end] must be a section ([end] on its own line, then its settings)")
            end = {}
        if "ambient_sensor" in end:
            amb = end["ambient_sensor"]
            if isinstance(amb, bool) or not isinstance(amb, int) or amb not in plan.channels:
                problems.append(f"[end] ambient_sensor = {amb!r}: must be one of the [thermocouples] channels")
                amb = None
        else:
            found = [c for c in plan.channels if plan.names.get(c, "").strip().lower() == "t_amb"]
            amb = found[0] if len(found) == 1 else None
            if not found:
                problems.append('[end] needs a thermocouple named "T_amb" in [thermocouples] '
                                '(or ambient_sensor = <channel> in [end])')
            elif len(found) > 1:
                problems.append("[end]: more than one thermocouple is named T_amb ("
                                + ", ".join(f"CH{c}" for c in found) + ")")
        top = number(end.get("max_C", 40.0), "[end] max_C")
        offset = number(end.get("setpoint_offset_K", 5.0), "[end] setpoint_offset_K")
        if offset is not None and not 0 <= offset <= 20:
            problems.append(f"[end] setpoint_offset_K = {offset:g}: use 0 … 20 K")
            offset = None
        if "setpoint_margin_K" in end:
            problems.append("[end] setpoint_margin_K is no longer used: the Unistat is set to T_amb + "
                            "setpoint_offset_K (default 5 K). Remove that line.")
        if top is not None and plan.limit is not None and top >= plan.limit:
            problems.append(f"[end] max_C ({top:g}) must be below the upper trip limit t_max ({plan.limit:g})")
        if amb is not None and len(plan.channels) < 2:
            problems.append("[end]: there must be at least one thermocouple besides T_amb")
        sensors = end.get("sensors", [c for c in plan.channels if c != amb])    # no list: all except T_amb
        if (not isinstance(sensors, list) or not sensors
                or any(isinstance(c, bool) or not isinstance(c, int) for c in sensors)):
            problems.append(f"[end] sensors = {sensors!r}: must be a list of channel numbers, e.g. [1, 2, 3]")
        else:
            missing = [c for c in sensors if c not in plan.channels]
            if missing:
                problems.append(f"[end] sensors {missing} are not in [thermocouples]")
            if amb in sensors:
                problems.append(f"[end] sensors: CH{amb} is T_amb itself, remove it from the list")
        if amb is not None and top is not None and offset is not None:
            u = {"kind": "end", "ambient": amb, "max": top, "offset": offset, "sensors": sensors}
            plan.stages.append(Stage(len(plan.stages) + 1, str(end.get("name", "End: temperature stabilisation")),
                                     {}, None, u))

    if problems:
        raise PlanError(f"{path.name} has {len(problems)} problem(s):\n  - " + "\n  - ".join(problems))
    return plan


#===========================================================

UNTIL_HELP = ('{ steady_state = [1, 2] }, { duration_h = 2 }, { sensor = 3, above = 40 }, "manual", '
              'or several: { any = [ {...}, {...} ] } (whichever comes first) / { all = [ {...}, {...} ] } (all at once)')


def _read_until(u, where, plan, problems):
    """The stage's end condition from the file, as {"kind": ...}. any / all hold a list of conditions."""
    if u is None:
        problems.append(f"{where}: 'until' is missing, e.g. " + UNTIL_HELP)
        return {"kind": "manual"}
    if u == "manual" or (isinstance(u, dict) and set(u) == {"manual"} and u["manual"]):
        return {"kind": "manual"}
    if not isinstance(u, dict):
        problems.append(f"{where}: 'until' must be one of " + UNTIL_HELP)
        return {"kind": "manual"}

    # several conditions
    combos = [k for k in ("any", "all") if k in u]
    if combos:
        if len(u) != 1:
            problems.append(f"{where}: put every condition inside the {combos[0]} = [ ... ] list, nothing next to it")
            return {"kind": "manual"}
        kind = combos[0]
        items = u[kind]
        if not isinstance(items, list) or len(items) < 2:
            problems.append(f"{where}: {kind} = [ ... ] needs a list of at least two conditions")
            return {"kind": "manual"}
        parts = []
        for n, item in enumerate(items, start=1):
            if isinstance(item, dict) and ("any" in item or "all" in item):
                problems.append(f"{where}: {kind} item {n}: any / all cannot be nested")
                continue
            if item == "manual" or (isinstance(item, dict) and item.get("manual")):
                problems.append(f"{where}: {kind} item {n}: \"manual\" cannot be combined (Next stage always works)")
                continue
            parts.append(_read_until(item, f"{where} {kind} item {n}", plan, problems))
        return {"kind": kind, "parts": parts}

    # one condition: exactly one kind of key
    found = [name for name, keys in (("steady_state", {"steady_state"}),
                                     ("duration", {"duration_h", "duration_min", "duration_s"}),
                                     ("sensor", {"sensor", "above", "below"})) if keys & set(u)]
    if len(found) > 1:
        problems.append(f"{where}: one 'until' holds two conditions ({' and '.join(found)}); "
                        f"to use both write until = {{ any = [ {{...}}, {{...}} ] }} or {{ all = [ ... ] }}")
        return {"kind": "manual"}
    known = {"steady_state", "duration_h", "duration_min", "duration_s", "sensor", "above", "below"}
    unknown = set(u) - known
    if unknown:
        problems.append(f"{where}: 'until' has unknown key(s) {sorted(unknown)}; use " + UNTIL_HELP)
        return {"kind": "manual"}
    if "steady_state" in u:
        sensors = [int(c) for c in u["steady_state"]]
        missing = [c for c in sensors if c not in plan.channels]
        if not sensors:
            problems.append(f"{where}: steady_state needs at least one sensor")
        if missing:
            problems.append(f"{where}: steady_state sensors {missing} are not in [thermocouples]")
        return {"kind": "steady_state", "sensors": sensors}
    units = [k for k in ("duration_h", "duration_min", "duration_s") if k in u]
    if units:
        if len(units) > 1:
            problems.append(f"{where}: use only one of duration_h / duration_min / duration_s")
        factor = {"duration_h": 3600, "duration_min": 60, "duration_s": 1}[units[0]]
        return {"kind": "duration", "seconds": float(u[units[0]]) * factor}
    if "sensor" in u and (("above" in u) != ("below" in u)):
        sensor = int(u["sensor"])
        if sensor not in plan.channels:
            problems.append(f"{where}: sensor CH{sensor} is not in [thermocouples]")
        kind = "above" if "above" in u else "below"
        return {"kind": kind, "sensor": sensor, "value": float(u[kind])}
    problems.append(f"{where}: 'until' not understood: {u} (a sensor needs exactly one of above / below)")
    return {"kind": "manual"}


#===========================================================
#   RUNNING THE STAGES
#===========================================================

class StageRunner:
    """Which stage runs and whether its condition is met. The window applies the outputs.

    state: "running", "paused" (operator, trip or a refused output; reason in pause_reason) or "done".
    The condition clock restarts when a stage starts and on every resume, so steady state is always
    judged on a full window inside the current stage.

    When a condition is met and another stage follows, the runner HOLDS for plan.stage_hold seconds
    (hold_until set, state still "running"): the finished stage's outputs stay as they are, and the
    next stage starts when the hold is over. Pause, Next stage or a new stage cancel the hold.

    waiting = True while a stage that sets the Unistat waits for its temperature control to be ON: the
    heaters stay OFF and no condition is judged. begin_outputs() ends it and starts the stage's clock."""

    def __init__(self, plan):
        self.plan = plan
        self.index = 0
        self.state = "running"
        self.pause_reason = ""
        self.stage_started = None        # time the stage (or its last resume) started
        self.met_text = ""               # which condition ended the stage (for the event log)
        self.met_since = None
        self.hold_until = None           # time the next stage starts, while holding between stages
        self.waiting = False             # heaters wait for the Unistat (they start together)

    #===========================================================

    @property
    def stage(self):
        return self.plan.stages[self.index]

    @property
    def is_last(self):
        return self.index == len(self.plan.stages) - 1

    #===========================================================

    def start_stage(self, index, now=None):
        self.index, self.state, self.pause_reason = index, "running", ""
        self.stage_started = now or time.time()
        self.hold_until = None
        self.waiting = False

    def begin_outputs(self, now=None):
        """The Unistat runs: the heaters may go ON and the stage's clock starts now."""
        self.waiting = False
        self.stage_started = now or time.time()

    def pause(self, reason):
        if self.state == "running":
            self.state, self.pause_reason = "paused", reason
            self.hold_until = None       # on Resume this stage starts again and must meet its condition again
            self.waiting = False

    def resume(self, now=None):
        self.state, self.pause_reason = "running", ""
        self.stage_started = now or time.time()
        self.hold_until = None

    def begin_hold(self, now=None):
        self.hold_until = (now or time.time()) + self.plan.stage_hold

    @property
    def holding(self):
        return self.hold_until is not None

    def hold_left(self, now=None):
        return 0.0 if self.hold_until is None else max(self.hold_until - (now or time.time()), 0.0)

    def finish(self):
        self.state = "done"

    #===========================================================

    def elapsed(self, now=None):
        return 0.0 if self.stage_started is None else (now or time.time()) - self.stage_started

    #===========================================================

    def check(self, state, rates_fn, now=None):
        """(met, progress text). state = {ch: °C};
        rates_fn(window, average, channels) -> {ch: (band K or None, covered s)} (GraphtecInterface.variation).
        When met, self.met_text says which condition ended the stage."""
        now = now or time.time()
        met, text, which = self._check(self.stage.until, state, rates_fn, self.elapsed(now))
        self.met_text = which if met else ""
        return met, text

    #===========================================================

    def _check(self, u, state, rates_fn, elapsed):
        """(met, progress text, text of what was met) for one condition or an any / all list."""
        if u["kind"] in ("any", "all"):
            results = [self._check(p, state, rates_fn, elapsed) for p in u["parts"]]
            progress = "  |  ".join(r[1] for r in results)
            if u["kind"] == "any":
                hit = [r[2] for r in results if r[0]]
                return bool(hit), progress, " and ".join(hit)
            return all(r[0] for r in results), progress, until_text(u)
        if u["kind"] == "manual":
            return False, "waiting for Next stage", ""
        if u["kind"] == "end":
            amb = state.get(u["ambient"])
            if amb is None:
                return False, f"no reading from T_amb (CH{u['ambient']})", until_text(u)
            watched = u["sensors"]
            out = [c for c in watched if state.get(c) is None or not amb < state[c] < u["max"]]
            text = (f"T_amb {amb:.2f} °C  |  {len(watched) - len(out)}/{len(watched)} sensors "
                    f"({channels_text(watched)}) above T_amb and below {u['max']:g} °C")
            if out:
                shown = [f"CH{c} " + ("-" if state.get(c) is None else f"{state[c]:.2f} °C") for c in out[:4]]
                text += "  (waiting for " + ", ".join(shown) + (" …" if len(out) > 4 else "") + ")"
            return not out, text, until_text(u)
        if u["kind"] == "duration":
            left = u["seconds"] - elapsed
            return left <= 0, f"{_hm(max(left, 0))} left", until_text(u)
        if u["kind"] in ("above", "below"):
            v = state.get(u["sensor"])
            met = v is not None and (v > u["value"] if u["kind"] == "above" else v < u["value"])
            now_text = f"{v:.2f}" if v is not None else "-"
            return met, f"CH{u['sensor']} {now_text} °C (waiting for {u['kind']} {u['value']:g} °C)", until_text(u)

        # steady state: a full window inside this stage, then on every sensor the 1-minute means of the
        # whole window lie within the band (max - min < steady_band)
        plan = self.plan
        need = plan.steady_window
        if elapsed < need:
            return False, f"steady state can be judged in {_hm(need - elapsed)}", until_text(u)
        bands = rates_fn(plan.steady_window, plan.steady_average, u["sensors"])
        ok, shown = [], []
        for c in u["sensors"]:
            band, covered = bands.get(c, (None, 0))
            if band is not None and band < plan.steady_band and covered >= 0.95 * plan.steady_window:
                ok.append(c)
            shown.append(f"CH{c} " + ("no data" if band is None else f"{band:.2f} K"))
        text = (f"steady on {len(ok)}/{len(u['sensors'])} sensors ({', '.join(shown)}; "
                f"band < {plan.steady_band:g} K over {plan.steady_window / 3600:g} h)")
        return len(ok) == len(u["sensors"]), text, until_text(u)


END_CHECK_S = 600.0    # s, the [end] stage reads T_amb this often and moves the setpoint with it
END_DEADBAND_K = 0.2   # K, smaller changes of T_amb + offset are not sent to the Unistat


def _hm(seconds):
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d} h" if seconds >= 3600 else f"{seconds // 60} min {seconds % 60:02d} s"


#===========================================================
#   HEATER POWER
#===========================================================

class PowerRegulator:
    """Holds a heater at a target power (W) by changing the Rigol voltage.

    Every STEP_S the measured power is compared with the target. Inside the tolerance band
    (power_tolerance_pct, default ±1 %) NOTHING is sent: the voltage stays as it is. Outside it,
    the heater is treated as a resistor: P = V² / R, so with R = V / I measured now, the voltage
    for the target is V = sqrt(P · R). Each step may raise the voltage by at most 50 % (+0.5 V),
    and it never goes above 95 % of the channel's OVP. If even that is not enough (or the current
    limit is hit), the channel runs at what it can and notes[ch] says so."""

    STEP_S = 5.0                         # s between adjustments

    def __init__(self):
        self.targets = {}                # {channel: W}
        self.tolerance = 1.0             # %, no change while the power is this close to the target
        self.last_step = 0.0
        self.notes = {}                  # {channel: text}

    #===========================================================

    def set_targets(self, targets, tolerance=1.0):
        self.targets = {ch: w for ch, w in targets.items() if w > 0}
        self.tolerance = tolerance
        self.notes = {}
        self.last_step = 0.0             # adjust at the next call

    def clear(self):
        self.targets, self.notes = {}, {}

    #===========================================================

    def new_voltage(self, ch, target, v_set, v_meas, i_meas, settings, start=None):
        """Voltage to set now for one channel, or None to leave it. start = the file's start voltage."""
        v_max = 0.95 * settings["ovp"]
        start = min(settings["voltage"] if start is None else start, v_max)
        if v_meas is None or i_meas is None or v_meas != v_meas or i_meas != i_meas:
            return None                                   # no measurement yet
        if i_meas < 1e-3 or v_meas < 0.05:                # nothing flows yet: begin at the start voltage
            return start if v_set < start - 0.01 else None
        if abs(v_meas * i_meas - target) <= target * self.tolerance / 100:
            self.notes.pop(ch, None)
            return None                                   # inside the band: keep the voltage as it is
        r = v_meas / i_meas
        v = math.sqrt(target * r)
        v = min(v, v_set * 1.5 + 0.5, v_max)
        self.notes.pop(ch, None)
        if v >= v_max - 1e-6 and v_meas * i_meas < 0.97 * target:
            self.notes[ch] = f"{target:g} W not reachable: at 95 % of OVP ({v_max:.2f} V)"
        if i_meas >= 0.98 * settings["current"]:
            self.notes[ch] = f"at the current limit {settings['current']:g} A: power limited"
        return round(v, 3) if abs(v - v_set) > 0.005 else None
