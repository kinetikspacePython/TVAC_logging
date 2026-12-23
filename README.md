# TVAC logging (TVAC monitor) v2026.0.4

GUI for TVAC tests. It reads thermocouples from a **Graphtec GL840** and controls a **Rigol DP832** power supply (heaters) and a **Huber Unistat** (compressor). It trips everything OFF outside the trip limits and logs every test to an SQLite database. It can also run a whole test from a test settings file, stage by stage.

## Folder layout

```
TVAC_logging/
    main.py                      the window: start the GUI with this
    settings.toml                IPs, channels, driver folders, camera, logging
    test_settings_example.toml   example test settings file (stages)
    plot_log.py                  plot or export a test record
    camera_server.py             streams a USB camera from another PC
    core/
        config.py                reads settings.toml, checks the driver repos, logging
        failsafe.py              safety rules (trip, re-arm, heater lock)
        stages.py                test settings file, stages, heater power regulation
        datalog.py               SQLite test records
        widgets.py               tiles, buttons, colours, alarm sound
        devices/                 one interface per instrument (GL840, Rigol, Unistat, camera)
```

The instrument drivers live in their own git repositories, next to this folder:

```
graphtec_gl840/   gl840.py
rigol_dp832/      rigol_dp832.py
huber_unistat/    huber_unistat.py
```

`[repos]` in `settings.toml` says where they are and which version (`ref`) must be checked out. The GUI refuses to start if a driver repo is at a different version or has uncommitted changes. `allow_dirty = true` allows that for development.

## Requirements

- Windows PC on the same network as the instruments
- Python 3.11 or newer
- `pip install pyqtgraph numpy PySide6` (PyQt6 works too)
- Optional: `pip install opencv-python` (camera), `pip install matplotlib` (plot_log.py)
- Git (on PATH, GitHub Desktop or Git for Windows) for the driver version check

## Start

```powershell
py main.py                      # uses settings.toml next to main.py
py main.py other_settings.toml  # uses another settings file
```

Then press **Connect** for the GL840, the Rigol and the Unistat. Connecting changes nothing on the instruments.

## Settings (`settings.toml`)

| Section | What it holds |
|---|---|
| `[repos]` | driver folders and their required version |
| `[graphtec]` | GL840 IP, thermocouple channels, °C/h window; `[graphtec.names]` holds the channel names (right-click a tile to rename) |
| `[rigol]` | Rigol IP, heater (failsafe) channels, expected V / I / OVP / OCP |
| `[failsafe]` | re-arm margin, warning margin, maximum GL840 data age |
| `[unistat]` | Unistat IP, read period, `min_on_s` / `min_off_s` compressor protection (300 s) |
| `[camera]` | USB camera number or `camera_server.py` address |
| `[logging]` | data folder and sample period |

On the Unistat's Pilot ONE, set **Interfaces > Ethernet > Remote Access = Always on**.

## Running a test

### Without a test file (logging only)

1. Set the **upper and lower trip limits** in the Failsafe box. Both start empty, and no test can start without them.
2. Press **Start test**. Everything is logged. You switch the outputs by hand.

### With a test settings file (stages)

1. Press **Load test file** and pick the file. Its channels, names, trip limits and Rigol settings are applied, so you can check them in the window. Nothing is switched ON yet.
2. Press **Start test**. If the compressor has not stood still for `min_off_s` yet, the GUI asks whether to start it now or wait. The heaters stay OFF until the Unistat temperature control is ON, so both start together.
3. The stages run one after another:
   - Each stage holds the **heater power** (W) by adjusting the Rigol voltage. The power is held within ±`power_tolerance_pct` (1 %).
   - Each stage sets the **Unistat setpoint** and runs **until** its condition is met. If the Unistat is still OFF, the stage's time (duration, steady state) counts from the moment it is ON.
   - When a condition is met, the stage's settings stay as they are for **5 s** (`hold_between_stages_s`), then the next stage starts.
   - **Pause** switches the heaters off and holds the stage. **Resume** starts the stage again. If the Unistat was still waiting to start, it also waits for Resume.
   - **Next stage** ends the current stage by hand.
4. After the last stage, the GUI switches all outputs and the Unistat temperature control OFF, saves the log and ends the test.

### End conditions (`until`)

```toml
until = { steady_state = [18, 20] }         # steady state on these sensors, see below
until = { duration_h = 2 }                  # also duration_min, duration_s
until = { sensor = 12, above = 25.0 }       # or below
until = "manual"                            # only Next stage ends it
until = { any = [ {...}, {...} ] }          # whichever comes first
until = { all = [ {...}, {...} ] }          # all at the same time
```

### Steady state

The steady-state check follows ECSS-E-ST-31C, clause 3.2.1.32: the temperature variation over a defined period is below a defined value. In the GUI, for **each** sensor listed in `steady_state`:

- the temperatures are averaged into **1-minute means** (`average_s = 60`), which keeps single noisy readings out;
- over the **last 5 h** (`window_h = 5`), the band of those means (**max − min**) must be **below 0.5 K** (`max_variation_K = 0.5`).

The check starts once the stage has run for 5 h, and it needs readings for at least 90 % of the minutes in the window. The stage ends the first moment every listed sensor is inside its band. The stage row shows the band of each sensor, for example "CH18 0.32 K, CH20 0.61 K; band < 0.5 K over 5 h".

Test-plan wording that matches the GUI:

> Each plateau shall be held until thermal steady state is reached, defined as a variation (max − min) of the 1-minute mean temperature of each sensor T1 … Tn of less than 0.5 K over the last 5 hours.

Older test files with `max_rate_K_per_h = 0.1` still load. The GUI turns that value into a band: 0.1 K/h × 5 h = 0.5 K.

### End stage for venting (`[end]`, optional)

The `[end]` stage runs after the last stage:

- All power supply outputs go OFF.
- The Unistat is set to **T_amb + 5 °C** (`setpoint_offset_K = 5`), but never above `max_C` (40 °C), with T_amb read when the stage starts. Every 10 min the GUI reads T_amb again and moves the setpoint to the new T_amb + 5 °C, up or down, still at most `max_C`. Changes under 0.2 K are skipped, and temperature control stays ON.
- The banner is **orange, "DO NOT VENT"**, until the sensors listed in `sensors` are above the current T_amb reading and below `max_C`. For example, `sensors = [1, 2, 3, 4, 5, 6, 7, 8, 9]` leaves the chamber walls out. Without this line, every sensor except T_amb counts.
- Then the banner turns **blue, "TEST COMPLETE: VENTING ALLOWED"**, and the test ends.

It needs a thermocouple named `"T_amb"` in `[thermocouples]`, or `ambient_sensor = <channel>`. See the bottom of `test_settings_example.toml`.

## Failsafe

A **trip** switches off all Rigol outputs and the Unistat temperature control, sounds the alarm, takes a camera snapshot and pauses the stages. It happens when:

- any thermocouple goes above the upper limit or below the lower limit, or
- the GL840 data is older than `max_data_age_s`.

To continue after a trip, **Re-arm** once all channels are back inside the limits by `rearm_margin`, then press **Resume**.

## Data

Each test is saved in `TVAC_records/TVAC_test_DDMMYYYY/TVAC_test_DDMMYYYY_hhmmss.db`. The database stores:

- the samples: temperatures, PSU, trip limits, Unistat, stage number
- all events
- the settings and the whole test settings file

```powershell
py plot_log.py                  # plot the newest record
py plot_log.py <file.db> --csv  # also export the samples as CSV
py plot_log.py <file.db> --info # list the tests and events
```

## Camera

To use a camera on another PC, run `py camera_server.py` on that PC. Then set `[camera] source = "http://<ip>:8080/video"`.

## Versions

The version is in `core/__init__.py` (`__version__`) and is shown in the window title. Tag each release in git with the same name:

```powershell
git tag -a v2026.0.5 -m "heaters start with the Unistat, plot fix, venting sensors"
git push origin v2026.0.5
```

| Version | Main changes |
|---|---|
| v2026.0.5 | The heaters stay OFF until the Unistat temperature control is ON, so both start together (test start and Resume). The stage's time counts from then. Pause cancels a waiting Unistat start. Plots: with more than 3000 samples in view, the newest samples (up to 1499, about 25 min) were not drawn. Now they are. Recorded data was not affected. `[end]` stage: `sensors = [...]` chooses which sensors must be above T_amb and below `max_C` before venting. Without it, every sensor except T_amb counts, as before. |
| v2026.0.4 | Steady state as an ECSS-style band: max − min of the 1-minute means < 0.5 K over the last 5 h (`max_variation_K`). `[end]` stage: Unistat at T_amb + 5 °C (`setpoint_offset_K`), at most `max_C`. README added. |
| v2026.0.3 | `core/` layout and `main.py`. Huber Unistat in the GUI with its own driver repo. Upper and lower trip limits, both required. A trip switches off all outputs and the Unistat. Test settings files with stages, `any` / `all` conditions, heater power regulation (±1 %), Pause / Resume / Next stage. Compressor minimum ON/OFF times, check that the Unistat really started, Clear warning button. Load test file before Start test. 5 s hold between stages. `[end]` venting stage. Faster plots on long tests. |
| v2026.0.2 | `tvac_gui` layout, names in settings.toml, TVAC_records, °C/h with 3 decimals |
| v2026.0.1 | earlier version |
