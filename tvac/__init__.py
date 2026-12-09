"""
TVAC monitor building blocks. Start the monitor with tvac_monitor.py, not from here.

    settings.py   settings.toml, driver repos (git check), constants, logging
    graphtec.py   GL840 interface: connect, channels, readings
    rigol.py      Rigol interface: connect, one command at a time, ON/OFF, PSU settings, measurements
    failsafe.py   all safety rules (trip, re-arm, when a heater may go ON), no window code
    camera.py     USB camera or camera_server.py stream, snapshots
    datalog.py    SQLite test log
    widgets.py    tiles, buttons, colours, alarm sound
"""
