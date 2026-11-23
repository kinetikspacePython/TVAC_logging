"""
Pressure logger - Pfeiffer Vacuum RS-485 protocol (OmniControl / DigiLine / TC 400 bus)

Polls parameter 740 (Pressure) from one device on the RS-485 bus, logs it to CSV
and shows a live plot (log scale).
Run from VS Code (edit USER SETTINGS, then Run) or from the command line.
Stop by closing the plot window or with Ctrl+C - every line is flushed to disk
immediately, so nothing is lost.

Requires:  pip install pyserial matplotlib
"""
import csv
import datetime as dt
import os
import sys
import threading
import time
from collections import deque

import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.animation import FuncAnimation
import serial  # pyserial

# ============================================================================
# USER SETTINGS
# ============================================================================
PORT = "COM3"            # USB/RS-485 converter port (Device Manager -> Ports)
BAUD = 9600              # Pfeiffer default: 9600, 8N1
ADDRESS = 1              # RS-485 address of the gauge/device (check in OmniControl menu)
PARAM = 740              # 740 = Pressure [hPa] (Pfeiffer parameter list)
INTERVAL_S = 1.0         # logging interval [s]
OUT_DIR = os.path.dirname(os.path.abspath(__file__))

PLOT_UNIT = "hPa"        # "hPa" (= mbar) or "Pa"
PLOT_WINDOW_MIN = 0      # show only the last N minutes; 0 = whole test
PLOT_REFRESH_MS = 1000   # plot refresh period [ms]
# ============================================================================


def checksum(s: str) -> str:
    """Pfeiffer checksum: sum of ASCII codes of all preceding chars, mod 256, 3 digits."""
    return f"{sum(s.encode('ascii')) % 256:03d}"


def build_query(address: int, param: int) -> bytes:
    body = f"{address:03d}00{param:03d}02=?"
    return (body + checksum(body) + "\r").encode("ascii")


def parse_response(raw: bytes, address: int, param: int) -> str:
    """Return the data field of a valid response, else raise ValueError."""
    s = raw.decode("ascii", errors="replace").strip("\r\n")
    if len(s) < 13:
        raise ValueError(f"short reply: {s!r}")
    body, cs = s[:-3], s[-3:]
    if checksum(body) != cs:
        raise ValueError(f"checksum mismatch: {s!r}")
    if int(body[0:3]) != address or int(body[5:8]) != param:
        raise ValueError(f"reply from other address/parameter: {s!r}")
    n = int(body[8:10])
    data = body[10:10 + n]
    if data in ("NO_DEF", "_RANGE", "_LOGIC"):
        raise ValueError(f"device error: {data}")
    return data


def decode_u_expo_new(data: str) -> float:
    """u_expo_new: 4-digit mantissa (x.xxx) + 2-digit exponent offset by 20.
    e.g. '100023' -> 1.000e3 ; '150016' -> 1.500e-4"""
    mant = int(data[0:4]) / 1000.0
    expo = int(data[4:6]) - 20
    return mant * 10.0 ** expo


def read_pressure(ser: serial.Serial) -> tuple[float, str]:
    ser.reset_input_buffer()
    ser.write(build_query(ADDRESS, PARAM))
    raw = ser.read_until(b"\r")
    if not raw:
        raise TimeoutError("no reply")
    data = parse_response(raw, ADDRESS, PARAM)
    return decode_u_expo_new(data), data


# ----------------------------------------------------------------------------
# Acquisition thread: reads the gauge, writes CSV, pushes points to the plot
# ----------------------------------------------------------------------------
class Logger(threading.Thread):
    def __init__(self, out_path: str):
        super().__init__(daemon=True)
        self.out_path = out_path
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.times = deque()      # datetime of each good reading
        self.values = deque()     # pressure in hPa
        self.last_status = "starting..."
        self.error = None         # fatal error (e.g. port not found)

    def run(self):
        try:
            with serial.Serial(PORT, BAUD, bytesize=8, parity="N", stopbits=1, timeout=1.0) as ser, \
                    open(self.out_path, "w", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["timestamp", "elapsed_s", "pressure_hPa", "pressure_Pa", "raw", "status"])
                t0 = time.monotonic()
                next_t = t0
                while not self.stop_event.is_set():
                    now_dt = dt.datetime.now()
                    now = now_dt.isoformat(timespec="milliseconds")
                    el = time.monotonic() - t0
                    try:
                        p, raw = read_pressure(ser)
                        w.writerow([now, f"{el:.2f}", f"{p:.4e}", f"{p * 100:.4e}", raw, "OK"])
                        print(f"{now}  {p:.3e} hPa")
                        with self.lock:
                            self.times.append(now_dt)
                            self.values.append(p)
                            self.last_status = "OK"
                    except (ValueError, TimeoutError, serial.SerialException) as e:
                        w.writerow([now, f"{el:.2f}", "", "", "", str(e)])
                        print(f"{now}  ERROR: {e}", file=sys.stderr)
                        with self.lock:
                            self.last_status = f"ERROR: {e}"
                    fh.flush()
                    next_t += INTERVAL_S
                    # wait() instead of sleep() so closing the window stops us immediately
                    self.stop_event.wait(max(0.0, next_t - time.monotonic()))
        except Exception as e:  # e.g. COM port missing / busy
            self.error = e
            print(f"FATAL: {e}", file=sys.stderr)

    def snapshot(self):
        with self.lock:
            return list(self.times), list(self.values), self.last_status


# ----------------------------------------------------------------------------
# Live plot (main thread)
# ----------------------------------------------------------------------------
def main():
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = os.path.join(OUT_DIR, f"pressure_log_{stamp}.csv")
    print(f"Port {PORT} @ {BAUD}, address {ADDRESS:03d}, parameter {PARAM}")
    print(f"Logging every {INTERVAL_S} s to {out_path}  (close plot or Ctrl+C to stop)\n")

    logger = Logger(out_path)
    logger.start()

    scale = 100.0 if PLOT_UNIT == "Pa" else 1.0

    fig, ax = plt.subplots(figsize=(10, 5.5))
    fig.canvas.manager.set_window_title(f"Pressure log - {os.path.basename(out_path)}")
    (line,) = ax.plot([], [], "-", lw=1.5, color="tab:blue")
    ax.set_yscale("log")
    ax.set_xlabel("Time")
    ax.set_ylabel(f"Pressure [{PLOT_UNIT}]")
    ax.grid(True, which="major", alpha=0.6)
    ax.grid(True, which="minor", alpha=0.2)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M:%S"))
    title = ax.set_title("Waiting for data...")
    fig.autofmt_xdate()
    fig.tight_layout()

    def update(_frame):
        if logger.error is not None:
            title.set_text(f"FATAL: {logger.error}")
            title.set_color("red")
            return line, title

        times, values, status = logger.snapshot()
        if PLOT_WINDOW_MIN > 0 and times:
            t_min = times[-1] - dt.timedelta(minutes=PLOT_WINDOW_MIN)
            i0 = next((i for i, t in enumerate(times) if t >= t_min), 0)
            times, values = times[i0:], values[i0:]

        if values:
            y = [v * scale for v in values]
            line.set_data(times, y)
            ax.set_xlim(times[0], times[-1] + dt.timedelta(seconds=max(INTERVAL_S, 1)))
            pos = [v for v in y if v > 0]
            if pos:
                ax.set_ylim(min(pos) / 2, max(pos) * 2)
            txt = f"p = {y[-1]:.3e} {PLOT_UNIT}   ({times[-1]:%H:%M:%S})"
            if status != "OK":
                txt += f"   |   {status}"
            title.set_text(txt)
            title.set_color("black" if status == "OK" else "red")
        else:
            title.set_text(f"Waiting for data...   {status}")
        return line, title

    anim = FuncAnimation(fig, update, interval=PLOT_REFRESH_MS, cache_frame_data=False)  # noqa: F841

    try:
        plt.show()          # blocks until the window is closed
    except KeyboardInterrupt:
        pass
    finally:
        logger.stop_event.set()
        logger.join(timeout=3)
        print(f"\nStopped. Data saved to {out_path}")


if __name__ == "__main__":
    main()