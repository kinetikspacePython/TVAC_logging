# TVAC logging (TVAC monitor) v2026.0.3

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
2. Press **Start test**. If the compressor has not stood still for `min_off_s` yet, the GUI asks whether to start it now or wait.
3. The stages run one after another:
   - Each stage holds the **heater power** (W) by adjusting the Rigol voltage. The power is held within ±`power_tolerance_pct` (1 %).
   - Each stage sets the **Unistat setpoint** and runs **until** its condition is met.
   - When a condition is met, the stage's settings stay as they are for **5 s** (`hold_between_stages_s`), then the next stage starts.
   - **Pause** switches the heaters off and holds the stage. **Resume** starts the stage again.
   - **Next stage** ends the current stage by hand.
4. After the last stage, the GUI switches all outputs and the Unistat temperature control OFF, saves the log and ends the test.

### End conditions (`until`)

```toml
until = { steady_state = [18, 20] }         # |rate| < max_rate_K_per_h over window_h on these sensors
until = { duration_h = 2 }                  # also duration_min, duration_s
until = { sensor = 12, above = 25.0 }       # or below
until = "manual"                            # only Next stage ends it
until = { any = [ {...}, {...} ] }          # whichever comes first
until = { all = [ {...}, {...} ] }          # all at the same time
```

### End stage for venting (`[end]`, optional)

The `[end]` stage runs after the last stage:

- All power supply outputs go OFF.
- The Unistat setpoint follows where the sensors are:
  - a sensor below T_amb: `max_C − setpoint_margin_K` (35 °C)
  - a sensor above `max_C`: T_amb
  - sensors on both sides: halfway between the two
- The setpoint changes at most every 10 min, and temperature control stays ON.
- The banner is **orange, "DO NOT VENT"**, until every sensor except T_amb is above the current T_amb reading and below `max_C`.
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
git tag -a v2026.0.3 -m "stages, Unistat control, end stage"
git push origin v2026.0.3
```

| Version | Main changes |
|---|---|
| v2026.0.3 | `core/` layout and `main.py`. Huber Unistat in the GUI with its own driver repo. Upper and lower trip limits, both required. A trip switches off all outputs and the Unistat. Test settings files with stages, `any` / `all` conditions, heater power regulation (±1 %), Pause / Resume / Next stage. Compressor minimum ON/OFF times, check that the Unistat really started, Clear warning button. Load test file before Start test. 5 s hold between stages. `[end]` venting stage. Faster plots on long tests. |
| v2026.0.2 | `tvac_gui` layout, names in settings.toml, TVAC_records, °C/h with 3 decimals |
| v2026.0.1 | earlier version |
