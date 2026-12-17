"""
Data log (SQLite)
=================
Start test -> one SQLite database in a folder for that day:
    TVAC_records/TVAC_test_DDMMYYYY/TVAC_test_DDMMYYYY_hhmmss.db   (e.g. TVAC_test_10122026_113340.db)

All tests of one day go in that day's folder. If it already has a database,
the window asks whether to add the new test to it (same file, next test
number) or to start a new file next to it.

Tables:
    samples   one row every period_s: temperatures, PSU, both trip limits, failsafe,
              Unistat, test number, stage number (empty without a test settings file)
    events    every event and warning (ON/OFF, trips, stages, renames, ...), test number
    tests     one row per test in this file: start/stop, channels and their
              names, PSU settings, trip limits, settings.toml, the test settings
              file (name and whole text), driver versions
    info      the details of the first test (kept for older tools)
Every row is saved at once (safe if the PC crashes).
Open it with plot_log.py, DB Browser for SQLite, Excel (via plot_log.py --csv)
or pandas.read_sql.
"""
import json
import time
import sqlite3
import threading
import logging as log

from .config import (SETTINGS_FILE, DRIVER_VERSIONS, DATA_DIR, LOG_PERIOD, GRAPHTEC_PERIOD,
                       TC_CHANNELS, RIGOL_CHANNELS, rootLogger, ev, is_event)


#===========================================================

def todays_folder():
    """TVAC_records/TVAC_test_DDMMYYYY for today (TVAC_records = data_dir in settings.toml)."""
    return DATA_DIR / f"TVAC_test_{time.strftime('%d%m%Y')}"


#===========================================================

def todays_databases():
    """Databases already in today's folder, newest last."""
    folder = todays_folder()
    if not folder.is_dir():
        return []
    return sorted(folder.glob("TVAC_test_*.db"), key=lambda p: p.stat().st_mtime)


#===========================================================

def describe(path):
    """Short text about a database: tests, samples, last sample time."""
    try:
        db = sqlite3.connect(path)
        n, last = db.execute("SELECT COUNT(*), MAX(time_unix) FROM samples").fetchone()
        tests = db.execute("SELECT COUNT(*) FROM tests").fetchone()[0] if _has_table(db, "tests") else 1
        db.close()
    except sqlite3.Error:
        return path.name
    when = time.strftime("%H:%M", time.localtime(last)) if last else "-"
    return f"{path.name}  ({tests} test{'s' if tests != 1 else ''}, {n} samples, last at {when})"


#===========================================================

def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


#===========================================================

def _columns(db, table):
    return [r[1] for r in db.execute(f"PRAGMA table_info({table})")]


# Unistat columns in the samples table: (column name after "unistat_", type)
UNISTAT_COLUMNS = [("setpoint_degC", "REAL"), ("internal_degC", "REAL"), ("process_degC", "REAL"),
                   ("pump_mbar", "REAL"), ("control_on", "INTEGER"), ("compressor_on", "INTEGER"),
                   ("error", "INTEGER"), ("warning", "INTEGER")]
UNISTAT_KEYS = {"setpoint_degC": "setpoint", "internal_degC": "internal", "process_degC": "process"}


class DataLog:

    def __init__(self):
        self.active = False
        self.rows = 0                            # samples of the running test
        self.start_time = None                   # start of the running test
        self.first_start = None                  # start of the first test in this file (elapsed_s counts from here)
        self.test_no = None
        self.path = None
        self._db = None
        self._lock = threading.Lock()            # events arrive from several threads
        self._handler = None
        self._sample_cols = []

    #===========================================================

    def start(self, limits, psu_settings, failsafe_channels, names, append_to=None, plan=None):
        """New database in today's folder, or the next test in `append_to`.
        limits = (lower, upper) °C; plan = the loaded test settings file (core/stages.py) or None."""
        folder = todays_folder()
        folder.mkdir(parents=True, exist_ok=True)
        self.path = append_to or self._new_file(folder)
        now = time.time()

        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")      # fast, and safe if the PC crashes
        self._make_tables()

        # samples: one column per value; a test with new channels adds their columns
        cols = [("time_unix", "REAL"), ("time", "TEXT"), ("elapsed_s", "REAL"), ("test_no", "INTEGER")]
        cols += [(f"ch{ch}_degC", "REAL") for ch in TC_CHANNELS]
        for ch in RIGOL_CHANNELS:
            cols += [(f"psu{ch}_on", "INTEGER"), (f"psu{ch}_V", "REAL"), (f"psu{ch}_A", "REAL"), (f"psu{ch}_W", "REAL")]
        cols += [("tmax_degC", "REAL"), ("limit_degC", "REAL"), ("limit_low_degC", "REAL"),
                 ("failsafe_tripped", "INTEGER")]
        cols += [(f"unistat_{key}", kind) for key, kind in UNISTAT_COLUMNS]
        cols += [("stage", "INTEGER")]
        have = _columns(self._db, "samples")
        if not have:
            self._db.execute(f"CREATE TABLE samples ({', '.join(f'{c} {t}' for c, t in cols)})")
        else:
            for c, t in cols:
                if c not in have:
                    self._db.execute(f"ALTER TABLE samples ADD COLUMN {c} {t}")
        self._sample_cols = [c for c, _ in cols]

        # test number and the time elapsed_s counts from
        last, first = self._db.execute("SELECT MAX(test_no), MIN(started_unix) FROM tests").fetchone()
        self.test_no = (last or 0) + 1
        self.first_start = first or now

        # tests: everything needed to understand this test later
        test = {
            "test_no": self.test_no,
            "started_unix": now,
            "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "thermocouple_channels": ", ".join(map(str, TC_CHANNELS)),
            "thermocouple_names": json.dumps({str(ch): names.get(ch, "") for ch in TC_CHANNELS}),
            "psu_channels": ", ".join(map(str, RIGOL_CHANNELS)),
            "failsafe_psu_channels": ", ".join(map(str, failsafe_channels)),
            "psu_settings": "; ".join(f"CH{ch}: " + ", ".join(f"{k} {v}" for k, v in st.items())
                                      for ch, st in psu_settings.items()),
            "trip_limit_degC_at_start": limits[1],
            "trip_limit_low_degC_at_start": limits[0],
            "log_period_s": LOG_PERIOD,
            "settings_file": str(SETTINGS_FILE.resolve()),
            "settings_toml": SETTINGS_FILE.read_text(encoding="utf-8"),
            "gl840_driver": DRIVER_VERSIONS["graphtec"],
            "rigol_driver": DRIVER_VERSIONS["rigol"],
            "huber_driver": DRIVER_VERSIONS.get("huber", ""),
            "test_settings_file": str(plan.path.resolve()) if plan else "",
            "test_settings_toml": plan.text if plan else "",
        }
        self._db.execute(f"INSERT INTO tests ({', '.join(test)}) VALUES ({', '.join('?' * len(test))})",
                         list(test.values()))
        if self.test_no == 1:                    # info: first test, as before
            info = {k: str(v) for k, v in test.items() if k not in ("test_no", "started_unix")}
            self._db.executemany("INSERT OR REPLACE INTO info VALUES (?, ?)", info.items())
        self._db.commit()

        # events: same messages as the event log panel
        self._handler = _DbEventHandler(self)
        rootLogger.addHandler(self._handler)

        self.active, self.rows, self.start_time = True, 0, now
        where = "added to" if append_to else "new database"
        ev.info(f"Logging started: test {self.test_no}, {where} {self.path.name} in {folder}, "
                f"one sample every {LOG_PERIOD:g} s")
        if LOG_PERIOD < GRAPHTEC_PERIOD:
            ev.warning(f"Log period {LOG_PERIOD:g} s is shorter than the GL840 read period {GRAPHTEC_PERIOD:g} s: "
                       f"temperatures will repeat between reads.")

    #===========================================================

    @staticmethod
    def _new_file(folder):
        """TVAC_test_DDMMYYYY_hhmmss.db (start date and time); one that already exists gets _2, _3, ..."""
        name = f"TVAC_test_{time.strftime('%d%m%Y_%H%M%S')}"
        path, n = folder / f"{name}.db", 2
        while path.exists():
            path, n = folder / f"{name}_{n}.db", n + 1
        return path

    #===========================================================

    def _make_tables(self):
        """Creates the tables a new file needs (an existing file keeps its own)."""
        db = self._db
        if not _has_table(db, "events"):
            db.execute("CREATE TABLE events (time_unix REAL, time TEXT, level TEXT, source TEXT, message TEXT, "
                       "test_no INTEGER)")
        elif "test_no" not in _columns(db, "events"):
            db.execute("ALTER TABLE events ADD COLUMN test_no INTEGER")
        db.execute("CREATE TABLE IF NOT EXISTS info (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS tests (test_no INTEGER PRIMARY KEY, started_unix REAL, started TEXT, "
                   "stopped TEXT, samples INTEGER, thermocouple_channels TEXT, thermocouple_names TEXT, "
                   "psu_channels TEXT, failsafe_psu_channels TEXT, psu_settings TEXT, "
                   "trip_limit_degC_at_start REAL, log_period_s REAL, settings_file TEXT, settings_toml TEXT, "
                   "gl840_driver TEXT, rigol_driver TEXT)")
        have = _columns(db, "tests")                     # files from older versions get the new columns
        for c, t in (("trip_limit_low_degC_at_start", "REAL"), ("huber_driver", "TEXT"),
                     ("test_settings_file", "TEXT"), ("test_settings_toml", "TEXT")):
            if c not in have:
                db.execute(f"ALTER TABLE tests ADD COLUMN {c} {t}")

    #===========================================================

    @staticmethod
    def _time_text(t):
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) + f".{int((t % 1) * 1000):03d}"

    #===========================================================

    def write(self, now, state, psu, t_max, limits, tripped, unistat=None, stage=None):
        """One sample. state = {ch: °C}, psu = {ch: (on, V, A)}, limits = (lower, upper) °C,
        unistat = values of the Unistat interface ({} when not connected), stage = stage number or None.
        None / NaN are stored as NULL."""
        if not self.active:
            return

        def val(x):
            return None if x is None or x != x else x               # x != x is True only for NaN

        row = [now, self._time_text(now), round(now - self.first_start, 3), self.test_no]
        row += [val(state.get(ch)) for ch in TC_CHANNELS]
        for ch in RIGOL_CHANNELS:
            on, v, a = psu[ch]
            v, a = val(v), val(a)
            row += [int(on), v, a, None if v is None or a is None else v * a]
        row += [val(t_max), limits[1], limits[0], int(tripped)]
        unistat = unistat or {}
        for key, kind in UNISTAT_COLUMNS:
            x = val(unistat.get(UNISTAT_KEYS.get(key, key)))
            row.append(int(x) if x is not None and kind == "INTEGER" else x)
        row.append(stage)

        with self._lock:
            self._db.execute(f"INSERT INTO samples ({', '.join(self._sample_cols)}) "
                             f"VALUES ({', '.join('?' * len(row))})", row)
            self._db.commit()
        self.rows += 1

    #===========================================================

    def add_event(self, record):
        if not self.active:
            return
        with self._lock:
            self._db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)",
                             (record.created, self._time_text(record.created), record.levelname,
                              record.name, record.getMessage(), self.test_no))
            self._db.commit()

    #===========================================================

    def update_names(self, names):
        """A channel was renamed during the test: the tests row keeps the newest names."""
        if not self.active:
            return
        with self._lock:
            self._db.execute("UPDATE tests SET thermocouple_names = ? WHERE test_no = ?",
                             (json.dumps({str(ch): names.get(ch, "") for ch in TC_CHANNELS}), self.test_no))
            self._db.commit()

    #===========================================================

    def stop(self):
        if not self.active:
            return
        ev.info(f"Logging stopped: test {self.test_no}, {self.rows} samples in {self.path.name}")
        self.active = False
        rootLogger.removeHandler(self._handler)
        with self._lock:
            self._db.execute("UPDATE tests SET stopped = ?, samples = ? WHERE test_no = ?",
                             (time.strftime("%Y-%m-%d %H:%M:%S"), self.rows, self.test_no))
            self._db.commit()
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
