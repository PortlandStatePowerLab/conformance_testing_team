# Diagnostics

Standalone scripts for investigating the ACS37800 power chip on a station.
They are not used by tests or the runner. They talk to real hardware: run
them only on a Pi, with the load in a known state.

| File | Role |
|---|---|
| `power_chip_acs37800_diagnostics.py` | Read the chip configuration and live measurements, and save a JSON snapshot |
| `test_acs37800_shadow_gain.py` | Restore the shadow-register CRS_SNS field to code 4 (4x gain) and print IRMS for 10 s. Volatile; EEPROM is not changed. Start with the heater load off |
| `helpers_diagnostics/helper_power_diagnostics.py` | Shared helpers for the scripts above |
| `diagnostics_results/` | ACS37800 register snapshots from WH-station1, July 2026 |

Run them as modules from the repository root, for example
`python3 -m diagnostics.power_chip_acs37800_diagnostics --help`. Despite its
name, `test_acs37800_shadow_gain.py` is not a unit test.

For sensor, ADC and valve checks use the `bin/` commands instead (see
[software/commands](../software/commands/README.md)).
