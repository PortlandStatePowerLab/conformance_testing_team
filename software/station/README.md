# Station

## Purpose

Facts and checks about one physical station: which station this Pi is, how
its hardware is wired, which heater is installed, and whether it is ready to
run a test.

## Contains

| Module | Role |
|---|---|
| `station_hardware_map.py` | I2C buses and addresses (MAX1238 bus 1 `0x35`, ACS37800 bus 1 `0x60`), ADC channels (0 hot, 1 cold, 2 flow, 3 future, 4 ambient), valve GPIO17, ACS37800 DIO GPIOs 18 and 26, installed part identities |
| `station_identity.py` | Station number from the hostname (`WH-station<n>`); results folder `WH-<n>` (or the results root for an unknown host) |
| `station_adc_builder.py` | `build_station_adc()`: build the MAX1238 with this station's bus and address |
| `equipment_metadata.py` | Equipment identity for reports and plots; generate public equipment records from private ones; `fhr_release_on_element_cut_out`. CLI refreshes all public records |
| `calibration_metadata.py` | Public calibration snapshots without private heater identity (allowlisted fields) |
| `hardware_preflight.py` | Preflight checks (`make preflight`, `make preflight-water`, the GUI's preflight) |

Equipment and calibration record rules are in
[saved_data/equipment/README.md](../../saved_data/equipment/README.md).

## Preflight

`run_preflight()` returns one `PreflightCheck(name, ok, details)` per check:
platform, Python `smbus2`, CTA controller binary, CTA serial port, I2C bus,
results folder writable, schedule, outside-communication mode, sensor
configuration, power configuration, MAX1238 and ACS37800 present. With
`--water` it also checks `RPi.GPIO`, reads a station sensor snapshot, and
sets the valve GPIO LOW before releasing it. It never opens the valve. The
GUI streams the checks as NDJSON.

`hardware_preflight.py` must not be edited until an open branch lands (see
`REFACTOR_HANDOFF.md`).

## Does not belong here

- Hardware drivers, conversion math, or command-line code other than the
  preflight and equipment-refresh entry points.

## Role rules

A hardware map names installed connections; it does not access hardware.
A station builder supplies those connection details to a generic builder.

## Usage

`station_hardware_map`, `station_identity`, `equipment_metadata` and
`calibration_metadata` are safe to import on a non-Pi computer.
