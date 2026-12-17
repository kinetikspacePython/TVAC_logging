"""
Test settings file and test stages
==================================
A test settings file (.toml) describes one whole test: thermocouples and their
names, power supply settings, trip limits, the steady-state criterion and a
list of STAGES. Each stage sets the heater power (W) and the Unistat setpoint
and runs UNTIL a condition is met; then the next stage starts. After the last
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
        self.until = until              # {"kind": "steady_state" | "duration" | "above" | "below" | "manual", ...}

    #===========================================================

    def until_text(self):
        return until_text(self.until)

    #===========================================================

    def summary(self):
        heat = ", ".join(f"CH{ch} {w:g} W" for ch, w in self.power.items() if w > 0) or "heaters OFF"
        uni = f"Unistat {self.setpoint:g} °C" if self.setpoint is not None else "Unistat unchanged"
        return f"Stage {self.number} \"{self.name}\": {heat}, {uni}, until {self.until_text()}"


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
        self.steady_max_rate = 0.1       # K/h
        self.stages = []

    #===========================================================

    @property
    def uses_unistat(self):
        return any(st.setpoint is not None for st in self.stages)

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
        lines.append(f"Steady state: |rate| < {self.steady_max_rate:g} K/h over {self.steady_window / 3600:g} h "
                     f"({self.steady_average:g} s means)")
        lines += [st.summary() for st in self.stages]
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
    if "max_rate_K_per_h" in ss:
        plan.steady_max_rate = number(ss["max_rate_K_per_h"], "[steady_state] max_rate_K_per_h") or 0.1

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
    judged on a full window inside the current stage."""

    def __init__(self, plan):
        self.plan = plan
        self.index = 0
        self.state = "running"
        self.pause_reason = ""
        self.stage_started = None        # time the stage (or its last resume) started
        self.met_text = ""               # which condition ended the stage (for the event log)
        self.met_since = None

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

    def pause(self, reason):
        if self.state == "running":
            self.state, self.pause_reason = "paused", reason

    def resume(self, now=None):
        self.state, self.pause_reason = "running", ""
        self.stage_started = now or time.time()

    def finish(self):
        self.state = "done"

    #===========================================================

    def elapsed(self, now=None):
        return 0.0 if self.stage_started is None else (now or time.time()) - self.stage_started

    #===========================================================

    def check(self, state, rates_fn, now=None):
        """(met, progress text). state = {ch: °C}; rates_fn(window, average) -> {ch: (K/h or None, span s)}.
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
        if u["kind"] == "duration":
            left = u["seconds"] - elapsed
            return left <= 0, f"{_hm(max(left, 0))} left", until_text(u)
        if u["kind"] in ("above", "below"):
            v = state.get(u["sensor"])
            met = v is not None and (v > u["value"] if u["kind"] == "above" else v < u["value"])
            now_text = f"{v:.2f}" if v is not None else "-"
            return met, f"CH{u['sensor']} {now_text} °C (waiting for {u['kind']} {u['value']:g} °C)", until_text(u)

        # steady state: a full window inside this stage, then |rate| below the limit on every sensor
        plan = self.plan
        need = plan.steady_window + plan.steady_average
        if elapsed < need:
            return False, f"steady state can be judged in {_hm(need - elapsed)}", until_text(u)
        rates = rates_fn(plan.steady_window, plan.steady_average)
        ok = [c for c in u["sensors"] if rates.get(c, (None, 0))[0] is not None
              and abs(rates[c][0]) < plan.steady_max_rate and rates[c][1] >= 0.95 * plan.steady_window]
        return len(ok) == len(u["sensors"]), f"steady on {len(ok)}/{len(u['sensors'])} sensors", until_text(u)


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
