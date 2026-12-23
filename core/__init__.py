"""
TVAC GUI building blocks. Start the GUI with main.py, not from here.

    config.py                        settings.toml, driver repos (git check), constants, channel names, logging
    failsafe.py                      all safety rules (trip, re-arm, when a heater may go ON), no window code
    stages.py                        test settings file, test stages, heater power regulation, no window code
    datalog.py                       SQLite test records: TVAC_records/TVAC_test_DDMMYYYY/TVAC_test_DDMMYYYY_hhmmss.db
    widgets.py                       tiles, buttons, number fields, colours, alarm sound
    devices/                         one file per instrument
        graphtec_interface.py        GL840: connect, channels, readings, °C/h
        rigol_interface.py           Rigol DP832: connect, one command at a time, ON/OFF, PSU settings, measurements
        unistat_interface.py         Huber Unistat: connect, readings, setpoint and temperature control ON/OFF
        camera_interface.py          USB camera or camera_server.py stream, snapshots
"""

__version__ = "v2026.0.5"          # also the git tag of this version
