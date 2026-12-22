# Power

Driver and calibration for the ACS37800 power-monitoring chip on the station
PCB (I2C bus 1, address `0x60`; addresses are in
`software/station/station_hardware_map.py`).

Not here: the logging process ([monitoring/wh_power_monitor.py](../monitoring/README.md#power-monitor))
or the operator calibration command
([calibration_tools](../calibration_tools/README.md)).

## Modules

| Module | Role |
|---|---|
| `acs37800_driver.py` | Register access over `smbus2` and conversion of raw values to volts, amps, watts and power factor |
| `acs37800_calibration.py` | Load and save the power section of `saved_data/calibration/WH-station<n>.json`, and the interactive capture used by `--calibrate` and `power_calibration` |

## Calibration record

The power calibration stores its coefficients with the heater's
`equipment_id`. Before measuring, recalibration compares the saved ID with the
current heater's ID (the private equipment record wins). A mismatch or a
missing ID warns and asks whether to continue; Enter cancels. Saving backs up
the previous file (`calibration_tools/calibration_backup.py`) and keeps the
temperature and flow sections. Details are in
[saved_data/equipment/README.md](../../saved_data/equipment/README.md#power-recalibration-identity-confirmation).

Standalone register tools for this chip are in [diagnostics/](../../diagnostics/README.md).
