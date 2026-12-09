"""
Data log (SQLite)
=================
Start test -> one SQLite database in data_dir:
    tvac_<date>_<time>.db
with three tables:
    samples   one row every period_s (temperatures, PSU, failsafe)
    events    every event and warning (ON/OFF, trips, ...)
    info      test details: settings file, driver versions, limits, PSU settings
Every row is saved at once (safe if the PC crashes).
Open it with plot_log.py, DB Browser for SQLite, Excel (via plot_log.py --csv)
or pandas.read_sql.
"""
import time
import sqlite3
import threading
import logging as log

from .settings import (SETTINGS_FILE, DRIVER_VERSIONS, DATA_DIR, LOG_PERIOD, GRAPHTEC_PERIOD,
                       TC_CHANNELS, RIGOL_CHANNELS, rootLogger, ev, is_event)


class DataLog:

    def __init__(self):
        self.active = False
        self.rows = 0
        self.start_time = None
        self.path = None
        self._db = None
        self._lock = threading.Lock()            # events arrive from several threads
        self._handler = None

    #===========================================================

    def start(self, limit, psu_settings, failsafe_channels):
        """Creates the database. The values passed in are stored in the info table."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.path = DATA_DIR / f"tvac_{time.strftime('%Y%m%d_%H%M%S')}.db"
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")      # fast, and safe if the PC crashes

        # samples: one column per value
        cols = [("time_unix", "REAL"), ("time", "TEXT"), ("elapsed_s", "REAL")]
        cols += [(f"ch{ch}_degC", "REAL") for ch in TC_CHANNELS]
        for ch in RIGOL_CHANNELS:
            cols += [(f"psu{ch}_on", "INTEGER"), (f"psu{ch}_V", "REAL"), (f"psu{ch}_A", "REAL"), (f"psu{ch}_W", "REAL")]
        cols += [("tmax_degC", "REAL"), ("limit_degC", "REAL"), ("failsafe_tripped", "INTEGER")]
        self._db.execute(f"CREATE TABLE samples ({', '.join(f'{c} {t}' for c, t in cols)})")
        self._db.execute("CREATE TABLE events (time_unix REAL, time TEXT, level TEXT, source TEXT, message TEXT)")
        self._db.execute("CREATE TABLE info (key TEXT PRIMARY KEY, value TEXT)")

        # info: everything needed to understand this test later
        info = {
            "started": time.strftime("%Y-%m-%d %H:%M:%S"),
            "settings_file": str(SETTINGS_FILE.resolve()),
            "settings_toml": SETTINGS_FILE.read_text(encoding="utf-8"),
            "gl840_driver": DRIVER_VERSIONS["graphtec"],
            "rigol_driver": DRIVER_VERSIONS["rigol"],
            "thermocouple_channels": ", ".join(map(str, TC_CHANNELS)),
            "psu_channels": ", ".join(map(str, RIGOL_CHANNELS)),
            "failsafe_psu_channels": ", ".join(map(str, failsafe_channels)),
            "psu_settings": "; ".join(f"CH{ch}: " + ", ".join(f"{k} {v}" for k, v in st.items())
                                      for ch, st in psu_settings.items()),
            "trip_limit_degC_at_start": str(limit),
            "log_period_s": str(LOG_PERIOD),
        }
        self._db.executemany("INSERT INTO info VALUES (?, ?)", info.items())
        self._db.commit()

        # events: same messages as the event log panel
        self._handler = _DbEventHandler(self)
        rootLogger.addHandler(self._handler)

        self.active, self.rows, self.start_time = True, 0, time.time()
        ev.info(f"Logging started: {self.path.name} in {DATA_DIR}, one sample every {LOG_PERIOD:g} s")
        if LOG_PERIOD < GRAPHTEC_PERIOD:
            ev.warning(f"Log period {LOG_PERIOD:g} s is shorter than the GL840 read period {GRAPHTEC_PERIOD:g} s: "
                       f"temperatures will repeat between reads.")

    #===========================================================

    @staticmethod
    def _time_text(t):
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) + f".{int((t % 1) * 1000):03d}"

    #===========================================================

    def write(self, now, state, psu, t_max, limit, tripped):
        """One sample. state = {ch: °C}, psu = {ch: (on, V, A)}. None / NaN are stored as NULL."""
        if not self.active:
            return

        def val(x):
            return None if x is None or x != x else x               # x != x is True only for NaN

        row = [now, self._time_text(now), round(now - self.start_time, 3)]
        row += [val(state.get(ch)) for ch in TC_CHANNELS]
        for ch in RIGOL_CHANNELS:
            on, v, a = psu[ch]
            v, a = val(v), val(a)
            row += [int(on), v, a, None if v is None or a is None else v * a]
        row += [val(t_max), limit, int(tripped)]

        with self._lock:
            self._db.execute(f"INSERT INTO samples VALUES ({', '.join('?' * len(row))})", row)
            self._db.commit()
        self.rows += 1

    #===========================================================

    def add_event(self, record):
        if not self.active:
            return
        with self._lock:
            self._db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?)",
                             (record.created, self._time_text(record.created), record.levelname,
                              record.name, record.getMessage()))
            self._db.commit()

    #===========================================================

    def stop(self):
        if not self.active:
            return
        ev.info(f"Logging stopped: {self.rows} samples in {self.path.name}")
        self.active = False
        rootLogger.removeHandler(self._handler)
        with self._lock:
            self._db.close()


#===========================================================

class _DbEventHandler(log.Handler):
    """Sends events and warnings into the events table during a test."""

    def __init__(self, datalog):
        super().__init__()
        self.datalog = datalog

    def emit(self, record):
        if is_event(record):
            self.datalog.add_event(record)
