# Calibration tools

Interactive operator programs that calibrate one station's sensors against a
reference and save the result to `saved_data/calibration/WH-station<n>.json`.
Run them on the Pi (commands are in the
[main README](../../README.md#station-checks-and-calibration)).

Not here: reading calibration during tests
(`sensors/water_temp_calibration_loader.py`, `power/acs37800_calibration.py`).

## Modules

| Module | Role |
|---|---|
| `power_calibration.py` | Voltage and current calibration of the ACS37800 (`--calibration-dir`) |
| `flow_rate_calibration.py` | Flow sensor at zero and at normal flow, against the SBN234 display (`--station`) |
| `hot_water_temp_calibration.py` | Hot-water temperature, three reference checks (`--station`) |
| `cold_water_temp_calibration.py` | Shared cold-water temperature, three faucet checks; WH-station1 only |
| `calibration_session.py` | Shared helpers: save one section of `<station>.json` atomically, read a timed console value, release hardware |
| `calibration_backup.py` | Back up the current station file before a save and keep only the newest backup |

## Notes

- Tools that open the valve or read sensors build them through
  `valve.build_gpio_valve`, `station.station_adc_builder` or
  `cold_water.station_sensor_source`.
- Calibration files are public and tracked. Heater identity is replaced by
  `equipment_id`; see `station/calibration_metadata.py` and
  [saved_data/equipment/README.md](../../saved_data/equipment/README.md).
- Backups are named `WH-station<n>_<time>.json.save` and are git-ignored.
- Prompts are part of the operator procedure: keep their text and order when
  refactoring.
