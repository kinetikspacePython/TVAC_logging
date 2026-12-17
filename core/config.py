"""
Settings, driver repos and shared basics
========================================
Reads settings.toml, checks the driver repos (git version), imports the GL840
and Rigol drivers and sets up logging. Every other part of the monitor takes
its constants from here.

    1. Settings file       read settings.toml
    2. Driver repos        find gl840.py / rigol_dp832.py, check their git version
    3. Settings values     turn settings.toml into simple constants
    4. Logging             console + event log in the window
"""
import os
import sys
import queue
import tomllib
import subprocess
import logging as log
from pathlib import Path


#===========================================================
#   1. SETTINGS FILE
#   Default: settings.toml next to main.py.
#   Another one:  py main.py other_settings.toml
#===========================================================

ROOT = Path(__file__).resolve().parent.parent           # folder that holds main.py

_args = [a for a in sys.argv[1:] if a.endswith(".toml")]
SETTINGS_FILE = Path(_args[0]) if _args else ROOT / "settings.toml"

try:
    with open(SETTINGS_FILE, "rb") as f:
        cfg = tomllib.load(f)
except FileNotFoundError:
    sys.exit(f"Settings file not found: {SETTINGS_FILE}")
except tomllib.TOMLDecodeError as e:
    sys.exit(f"Mistake in {SETTINGS_FILE}: {e}\n"
             f"    Check that line for a missing or extra quote \", bracket or =.")

BASE_DIR = SETTINGS_FILE.resolve().parent               # relative paths in settings.toml start here


#===========================================================
#   2. DRIVER REPOS
#   The GL840 and Rigol drivers live in their own git repos.
#   [repos] in settings.toml says where, and optionally which
#   version (tag / branch / commit) must be checked out.
#===========================================================

def find_git():
    """git on PATH, else the one inside GitHub Desktop or Git for Windows, else [repos] git_exe."""
    import glob
    import shutil

    exe = cfg.get("repos", {}).get("git_exe", "")
    if exe:
        return exe
    if shutil.which("git"):
        return "git"

    local = os.environ.get("LOCALAPPDATA", "")
    candidates = sorted(glob.glob(os.path.join(local, "GitHubDesktop", "app-*", "resources",
                                               "app", "git", "cmd", "git.exe")), reverse=True)
    candidates += [r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files (x86)\Git\cmd\git.exe"]
    return next((c for c in candidates if os.path.isfile(c)), None)


#===========================================================

GIT_EXE = None


def git(path, *args):
    """Runs one git command in a repo folder and returns its output."""
    global GIT_EXE
    if GIT_EXE is None:
        GIT_EXE = find_git()
        if GIT_EXE is None:
            sys.exit("git not found, but [repos] asks for a 'ref' to check the driver versions.\n"
                     "    Install Git for Windows (git-scm.com), or set git_exe under [repos]\n"
                     "    to the path of git.exe, or set ref = \"\" to skip the version check.")
    try:
        r = subprocess.run([GIT_EXE, "-C", str(path), *args], capture_output=True, text=True)
    except FileNotFoundError:
        sys.exit(f"git not found at '{GIT_EXE}'. Check git_exe under [repos] in {SETTINGS_FILE}.")
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip())
    return r.stdout.strip()


#===========================================================

def check_repo_version(key, path, ref, allow_dirty):
    """Stops the program unless the repo is checked out exactly at `ref`."""
    try:
        head = git(path, "rev-parse", "HEAD")
    except RuntimeError:
        sys.exit(f"[repos.{key}] {path} is not a git repository, but a ref '{ref}' is set.")

    try:
        wanted = git(path, "rev-parse", f"{ref}^{{commit}}")
    except RuntimeError:
        sys.exit(f"[repos.{key}] ref '{ref}' not found in {path}. Try: git -C \"{path}\" fetch --tags")

    now = git(path, "describe", "--tags", "--always", "--dirty")
    if head != wanted:
        sys.exit(f"[repos.{key}] {path} is at '{now}', but settings ask for '{ref}'.\n"
                 f"    Fix: git -C \"{path}\" checkout {ref}")

    if git(path, "status", "--porcelain", "--untracked-files=no") and not allow_dirty:
        sys.exit(f"[repos.{key}] {path} is at '{ref}' but has uncommitted changes ('{now}').\n"
                 f"    Commit or stash them, or set allow_dirty = true for development.")

    return f"{ref} ({now}, commit {head[:8]})"


#===========================================================

def repo_path(key):
    """Folder of one driver from [repos.<key>], after the version check. None = normal Python import."""
    entry = cfg.get("repos", {}).get(key, "")
    if isinstance(entry, str):                           # short form:  graphtec = "../gl840-repo"
        entry = {"path": entry}

    value, ref = entry.get("path", ""), entry.get("ref", "")
    if not value:
        return None, "installed package"

    path = Path(value)
    if not path.is_absolute():
        path = (BASE_DIR / path).resolve()
    if not path.is_dir():
        sys.exit(f"[repos.{key}] path = '{value}' -> folder not found: {path}")

    version = check_repo_version(key, path, ref, entry.get("allow_dirty", False)) if ref else "no ref checked"
    return path, version


#===========================================================
#   Import the drivers from the folders above

DRIVER_VERSIONS = {}
for _key in ("graphtec", "rigol", "huber"):
    _path, DRIVER_VERSIONS[_key] = repo_path(_key)
    if _path is not None:
        sys.path.insert(0, str(_path))

try:
    import gl840
    import rigol_dp832
    import huber_unistat
except ModuleNotFoundError as e:
    sys.exit(f"Cannot import driver '{e.name}'. Check the folders in [repos] of {SETTINGS_FILE}.")

from gl840 import GraphtecGL840                          # noqa: E402  (used by devices/graphtec_interface.py)
from rigol_dp832 import RigolDP832                       # noqa: E402  (used by devices/rigol_interface.py)
from huber_unistat import HuberUnistat                   # noqa: E402  (used by devices/unistat_interface.py)


#===========================================================
#   3. SETTINGS VALUES
#===========================================================

def folder(value):
    """Absolute path; relative ones start at the settings file's folder."""
    p = Path(value)
    return p if p.is_absolute() else BASE_DIR / p


# GL840 data logger (channels = start value; the window's Select channels button can change them)
GRAPHTEC_IP     = cfg["graphtec"]["ip"]
GRAPHTEC_PORT   = cfg["graphtec"].get("port", 8023)
GRAPHTEC_PERIOD = cfg["graphtec"].get("period_s", 1.0)
TC_CHANNELS     = list(cfg["graphtec"]["channels"])      # one list object, changed in place by Select channels
RATE_WINDOW     = cfg["graphtec"].get("rate_window_s", 10.0)  # s: °C/h = change over this time
RATE_AVERAGE    = cfg["graphtec"].get("rate_average_s", 60.0) # s: both ends of that change are averaged over this

# Thermocouple names (e.g. "bearing inner ring"): [graphtec.names] in settings.toml.
# Renaming in the window writes them back there (only that block of the file changes).
TC_NAMES        = {int(ch): str(n) for ch, n in cfg["graphtec"].get("names", {}).items()}
_OLD_NAMES_FILE = BASE_DIR / "channel_names.toml"            # earlier versions kept the names there
LOGGER_CHANNELS = range(1, 21)                           # the GL840 has CH1 .. CH20

# Rigol power supply
RIGOL_IP        = cfg["rigol"]["ip"]
RIGOL_NAME      = cfg["rigol"].get("name", "PSU 1")
RIGOL_CHANNELS  = [1, 2, 3]                              # the DP832 has three outputs
RIGOL_GAP       = cfg["rigol"].get("command_gap_s", 0.15)    # pause after every Rigol call
_heaters        = cfg["rigol"].get("heater_channels", cfg["rigol"].get("heater_channel", []))
HEATER_CHANNELS = [_heaters] if isinstance(_heaters, int) else list(_heaters)   # failsafe channels at start
# expected V / I / OVP / OCP: on connect the monitor reads what the Rigol really has and warns if it differs
RIGOL_SETTINGS  = {int(ch): dict(v) for ch, v in cfg["rigol"].get("channel_settings", {}).items()}

# DP832 limits per channel: (max voltage, max current, max OVP, max OCP)
RIGOL_LIMITS    = {1: (30.0, 3.0, 33.0, 3.3), 2: (30.0, 3.0, 33.0, 3.3), 3: (5.0, 3.0, 5.5, 3.3)}

# Failsafe margins
# The trip limits are NOT set here: both start empty and are set in the window or by a test settings file.
WARN_MARGIN     = cfg["failsafe"].get("warn_margin", 5.0)
REARM_MARGIN    = cfg["failsafe"].get("rearm_margin", 2.0)
MAX_DATA_AGE    = cfg["failsafe"].get("max_data_age_s", 5.0)

# Camera:  a number = USB camera on this PC,  "http://<ip>:8080/video" = camera_server.py on another PC
_cam            = cfg.get("camera", {})
CAMERA_SOURCE   = _cam.get("source", _cam.get("index", 0)) if _cam.get("enabled", False) else None
CAMERA_FPS      = _cam.get("fps", 15)
CAMERA_RETRY    = _cam.get("retry_s", 10)                # s between reconnect tries after the camera dropped
CAMERA_WIDTH    = _cam.get("panel_width", 320)
SNAPSHOT_DIR    = folder(_cam.get("snapshot_dir", "snapshots"))

# Unistat (Huber, Pilot ONE). No [unistat] ip in settings.toml = no Unistat row in the window.
_uni            = cfg.get("unistat", {})
UNISTAT_IP      = _uni.get("ip", "")
UNISTAT_PORT    = _uni.get("port", 8101)
UNISTAT_PERIOD  = _uni.get("period_s", 2.0)             # s between full reads
UNISTAT_RETRY   = _uni.get("retry_s", 5.0)              # s between reconnect tries after a drop
UNISTAT_MIN_ON  = _uni.get("min_on_s", 300.0)           # s temperature control stays ON at least (end of test / stop)
UNISTAT_MIN_OFF = _uni.get("min_off_s", 300.0)          # s temperature control stays OFF at least before ON again

# Data log
_logcfg         = cfg.get("logging", {})
DATA_DIR        = folder(_logcfg.get("data_dir", "."))
LOG_PERIOD      = 1.0 / _logcfg["rate_hz"] if "rate_hz" in _logcfg else _logcfg.get("period_s", 1.0)
LOG_PERIOD      = max(LOG_PERIOD, 0.05)                  # at most 20 samples per second


#===========================================================
#   4. LOGGING
#   Everything goes to the console. Operator events ("TVAC")
#   and warnings also go to the event log in the window and,
#   during a test, into the test database.
#===========================================================

rootLogger = log.getLogger()
rootLogger.setLevel("INFO")

consoleHandler = log.StreamHandler()
consoleHandler.setFormatter(log.Formatter(
    fmt="{asctime}.{msecs:03.0f} - [{levelname}] [{name}] {message}",
    style="{",
    datefmt="%Y-%m-%d %H:%M:%S",
))
rootLogger.addHandler(consoleHandler)

ev = log.getLogger("TVAC")                               # operator events
gui_log_queue = queue.Queue()                            # any thread -> event log in the window


def is_event(record):
    return record.levelno >= log.WARNING or record.name == "TVAC"


#===========================================================

class GuiLogHandler(log.Handler):
    """Puts events and warnings in a queue; the window shows them."""

    def emit(self, record):
        if is_event(record):
            gui_log_queue.put(record)


rootLogger.addHandler(GuiLogHandler())

log.info(f"Settings: {SETTINGS_FILE.resolve()}")
log.info(f"GL840 driver: {Path(gl840.__file__).resolve()}  [{DRIVER_VERSIONS['graphtec']}]")
log.info(f"Rigol driver: {Path(rigol_dp832.__file__).resolve()}  [{DRIVER_VERSIONS['rigol']}]")
log.info(f"Huber driver: {Path(huber_unistat.__file__).resolve()}  [{DRIVER_VERSIONS['huber']}]")


#===========================================================

def _toml_string(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def save_tc_names():
    """Writes TC_NAMES into the [graphtec.names] block of the settings file. Nothing else in the file
    changes (comments included); the file is only replaced if the result reads back correctly."""
    original = SETTINGS_FILE.read_text(encoding="utf-8")
    before = tomllib.loads(original)                        # the file as it is now (it may have been edited)
    lines = original.splitlines()
    block = ["[graphtec.names]                  # thermocouple names; right-click a tile in the window to rename"]
    block += [f"{ch} = {_toml_string(TC_NAMES[ch])}" for ch in sorted(TC_NAMES) if TC_NAMES[ch]]

    def is_header(line):
        return line.lstrip().startswith("[")

    def header_name(line):
        return line.strip().lstrip("[").split("]")[0].strip()

    start = next((i for i, l in enumerate(lines) if is_header(l) and header_name(l) == "graphtec.names"), None)
    if start is not None:                                   # replace the existing block
        end = next((i for i in range(start + 1, len(lines)) if is_header(lines[i])), len(lines))
        while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
            end -= 1                                        # keep comments that belong to the next section
        lines[start:end] = block
    else:                                                   # new block at the end of [graphtec]
        g = next(i for i, l in enumerate(lines) if is_header(l) and header_name(l) == "graphtec")
        end = next((i for i in range(g + 1, len(lines)) if is_header(lines[i])), len(lines))
        for i in range(g + 1, end):                         # an inline  names = { ... }  line would clash
            if lines[i].split("#")[0].replace(" ", "").startswith("names={"):
                lines[i] = "# " + lines[i] + "   (moved to [graphtec.names])"
        while end > g + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
            end -= 1
        lines[end:end] = ["", *block]

    text = "\n".join(lines) + "\n"
    new = tomllib.loads(text)                               # must still be valid and say the same as before
    if {int(k): v for k, v in new["graphtec"].get("names", {}).items()} != {c: n for c, n in TC_NAMES.items() if n}:
        raise ValueError("names did not read back correctly")
    def without_names(c):
        return {**c, "graphtec": {k: v for k, v in c["graphtec"].items() if k != "names"}}
    if without_names(new) != without_names(before):
        raise ValueError("other settings would change")
    tmp = SETTINGS_FILE.with_name(SETTINGS_FILE.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, SETTINGS_FILE)


#===========================================================
#   Names from older versions (channel_names.toml): move them into settings.toml once

if _OLD_NAMES_FILE.exists():
    try:
        with open(_OLD_NAMES_FILE, "rb") as f:
            _old = {int(ch): str(n) for ch, n in tomllib.load(f).items()}
        for _ch, _n in _old.items():
            TC_NAMES.setdefault(_ch, _n)                    # a name already in settings.toml wins
        save_tc_names()
        _OLD_NAMES_FILE.rename(_OLD_NAMES_FILE.with_name("channel_names_old.toml.bak"))
        print(f"Channel names moved from {_OLD_NAMES_FILE.name} into {SETTINGS_FILE.name}.")
    except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
        print(f"Could not move the names from {_OLD_NAMES_FILE.name}: {e}")


#===========================================================

def err(e):
    """Short readable error text, e.g. 'ConnectionRefusedError: ...'."""
    return f"{type(e).__name__}: {e}"
