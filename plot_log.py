"""
Plot (or export) a TVAC log made with the monitor's Start test button.

    py plot_log.py TVAC_records/TVAC_test_10122026/TVAC_test_10122026_113340.db    # plot a test record
    py plot_log.py                                  # plot the newest record (searches TVAC_records too)
    py plot_log.py <file> --csv                     # also write the samples as CSV (for Excel)
    py plot_log.py <file> --info                    # print the tests and all events
    py plot_log.py <file> --test 2                  # only test 2 of a database with several tests

Shows temperatures (with their names, and the Unistat if it was connected) and PSU power over time,
both trip limits, when each PSU channel was ON (shaded), when the failsafe tripped (red lines), where
each test starts (grey lines) and where each stage of a test settings file starts (blue lines).
Saves a PNG next to the log.
Also reads the older *_data.csv logs.
Needs: pip install matplotlib
"""
import csv
import sys
import json
import sqlite3
from datetime import datetime
from pathlib import Path

import matplotlib.dates as mdates
import matplotlib.pyplot as plt


#===========================================================
#   LOADING
#===========================================================

def find_log(args):
    files = [a for i, a in enumerate(args) if not a.startswith("--") and (i == 0 or args[i - 1] != "--test")]
    if files:
        return Path(files[0])
    here = Path(__file__).parent
    logs = sorted([*here.glob("**/TVAC_test_*.db"), *here.glob("**/tvac_*.db")], key=lambda p: p.stat().st_mtime) \
        or sorted(here.glob("*_data.csv"))
    if not logs:
        sys.exit("No log found. Give the file name: py plot_log.py <file>")
    return logs[-1]


#===========================================================

def load_db(path):
    """Returns (rows as dicts, info dict, events list, tests list) from a monitor database."""
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    rows = [dict(r) for r in db.execute("SELECT * FROM samples ORDER BY time_unix")]
    info = {r["key"]: r["value"] for r in db.execute("SELECT key, value FROM info")}
    events = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY time_unix")]
    has_tests = db.execute("SELECT 1 FROM sqlite_master WHERE name='tests'").fetchone()
    tests = [dict(r) for r in db.execute("SELECT * FROM tests ORDER BY test_no")] if has_tests else []
    db.close()
    return rows, info, events, tests


#===========================================================

def channel_names(tests):
    """{'ch14': 'bearing inner', ...}: the newest name of each channel over all tests."""
    names = {}
    for t in tests:
        for ch, name in json.loads(t.get("thermocouple_names") or "{}").items():
            if name:
                names[f"ch{ch}"] = name
    return names


#===========================================================

def load_csv(path):
    """Older logs: CSV with the same values, column names slightly different."""
    with open(path, encoding="utf-8") as f:
        raw = list(csv.DictReader(f))
    rows = []
    for r in raw:
        row = {}
        for k, v in r.items():
            key = k.replace("CH", "ch").replace("PSU", "psu").replace("Tmax", "tmax").replace("limit_degC", "limit_degC")
            row[key] = (float(v) if v not in ("", None) and k != "time" else v) if k != "time" else v
        rows.append(row)
    return rows, {}, [], []


#===========================================================

def column(rows, name):
    return [r.get(name) if r.get(name) is not None and r.get(name) != "" else float("nan") for r in rows]


#===========================================================
#   EXPORT / INFO
#===========================================================

def export_csv(path, rows):
    out = path.with_suffix(".csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"Saved {out}")


#===========================================================

def print_info(info, events, tests):
    if tests:
        for t in tests:
            print(f"=== Test {t['test_no']} ===")
            for k, v in t.items():
                if k not in ("settings_toml", "test_settings_toml", "test_no", "started_unix"):
                    print(f"  {k}: {v}")
    else:
        print("=== Test info ===")
        for k, v in info.items():
            if k != "settings_toml":
                print(f"  {k}: {v}")
    print("=== Events ===")
    for e in events:
        print(f"  {e['time']}  [{e['level']}] [{e['source']}] {e['message']}")


#===========================================================
#   PLOT
#===========================================================

def plot(path, rows, names):
    t = [datetime.strptime(r["time"], "%Y-%m-%d %H:%M:%S.%f") for r in rows]
    tc_cols = sorted({c for r in rows[:1] for c in r if c.startswith("ch") and c.endswith("_degC")},
                     key=lambda c: int(c[2:-5]))
    psus = sorted({c.split("_")[0] for c in rows[0] if c.startswith("psu")})

    # a new test starts: no line across the pause, grey line + label
    starts = [i for i in range(1, len(rows)) if rows[i].get("test_no") != rows[i - 1].get("test_no")]
    for i in reversed(starts):
        gap = {k: None for k in rows[i]}
        rows.insert(i, gap)
        t.insert(i, t[i])

    fig, (ax_t, ax_p) = plt.subplots(2, 1, sharex=True, figsize=(13, 7.5),
                                     gridspec_kw={"height_ratios": [3, 1.2]})
    for c in tc_cols:
        label = c.replace("_degC", "").upper() + (f" {names[c.replace('_degC', '')]}" if c.replace("_degC", "") in names else "")
        ax_t.plot(t, column(rows, c), lw=1.6, label=label)
    ax_t.plot(t, column(rows, "limit_degC"), "r--", lw=1.2, label="Upper trip limit")
    if any(v == v for v in column(rows, "limit_low_degC")):    # older logs have no lower limit
        ax_t.plot(t, column(rows, "limit_low_degC"), "--", color="#1565c0", lw=1.2, label="Lower trip limit")
    for col, style, label in (("unistat_internal_degC", "k--", "Unistat internal"),
                              ("unistat_setpoint_degC", ":", "Unistat setpoint")):
        values = column(rows, col)
        if any(v == v for v in values):                     # skip if the Unistat was never logged
            ax_t.plot(t, values, style, color="black" if style == "k--" else "grey", lw=1.4, label=label)

    colors = plt.rcParams["axes.prop_cycle"].by_key()["color"]
    for i, p in enumerate(psus):
        c = colors[(i + 4) % len(colors)]
        on = [int(float(r.get(f"{p}_on") or 0)) == 1 for r in rows]
        ax_p.plot(t, column(rows, f"{p}_W"), color=c, lw=1.6, label=f"{p.upper()} power")
        ax_p.fill_between(t, 0, 1, where=on, step="post", color=c, alpha=0.12,
                          transform=ax_p.get_xaxis_transform(), label=f"{p.upper()} ON")

    for n, i in enumerate(starts):
        j = i + n + 1                                       # index after the inserted gap rows
        for ax in (ax_t, ax_p):
            ax.axvline(t[j], color="grey", lw=1.2, ls=":")
        ax_t.annotate(f"test {rows[j]['test_no']}", (t[j], 0), xycoords=("data", "axes fraction"),
                      xytext=(4, 4), textcoords="offset points", color="grey", fontsize=9)

    for i in range(1, len(rows)):                           # a new stage starts: blue line + number
        st, before = rows[i].get("stage"), rows[i - 1].get("stage")
        if st is not None and st != "" and st != before and rows[i].get("test_no") == rows[i - 1].get("test_no"):
            for ax in (ax_t, ax_p):
                ax.axvline(t[i], color="#1565c0", lw=1, ls="--", alpha=0.6)
            ax_t.annotate(f"stage {int(float(st))}", (t[i], 1), xycoords=("data", "axes fraction"),
                          xytext=(4, -28), textcoords="offset points", color="#1565c0", fontsize=9)

    tripped = [int(float(r["failsafe_tripped"] or 0)) == 1 for r in rows]
    for i in range(1, len(rows)):
        if tripped[i] and not tripped[i - 1]:
            for ax in (ax_t, ax_p):
                ax.axvline(t[i], color="red", lw=1.5)
            ax_t.annotate("failsafe trip", (t[i], 1), xycoords=("data", "axes fraction"),
                          xytext=(4, -14), textcoords="offset points", color="red", fontsize=9)

    ax_t.set_ylabel("Temperature [°C]")
    ax_p.set_ylabel("Power [W]")
    ax_p.set_xlabel("Time")
    for ax in (ax_t, ax_p):
        ax.grid(alpha=0.3)
        ax.legend(loc="upper left", fontsize=8, ncol=2)
    ax_p.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    minutes = (t[-1] - t[0]).total_seconds() / 60
    ax_t.set_title(f"{path.stem}   ({t[0]:%Y-%m-%d %H:%M} to {t[-1]:%H:%M}, {minutes:.0f} min, {len(rows)} samples)")
    fig.tight_layout()

    out = path.with_suffix(".png")
    fig.savefig(out, dpi=150)
    print(f"Saved {out}")
    plt.show()


#===========================================================
#   START
#===========================================================

def main():
    args = sys.argv[1:]
    path = find_log(args)
    rows, info, events, tests = load_db(path) if path.suffix == ".db" else load_csv(path)
    if "--test" in args:
        n = int(args[args.index("--test") + 1])
        rows = [r for r in rows if r.get("test_no") == n]
        events = [e for e in events if e.get("test_no") == n]
        tests = [t for t in tests if t["test_no"] == n]
        path = path.with_name(f"{path.stem}_test{n}{path.suffix}")     # PNG / CSV get their own name
    if not rows:
        sys.exit(f"{path.name} has no samples.")
    if "--info" in args:
        print_info(info, events, tests)
    if "--csv" in args:
        export_csv(path, rows)
    plot(path, rows, channel_names(tests))


if __name__ == "__main__":
    main()
