# Commands

## Purpose

User-invoked Python entrypoints that parse arguments, construct dependencies, call diagnostics or workflows, and choose exit codes.

## Contains

| Module | `bin/` wrapper | Calls |
|---|---|---|
| `check_sensors_command.py` | `bin/sensor-check` | `sensors.sensor_diagnostic` with the station ADC |
| `check_valve_command.py` | `bin/valve-check` | `valve.valve_diagnostic` with the GPIO valve |
| `run_water_draw_command.py` | `bin/wh-draw` | `runtime.run_controlled_water_draw` with the station sensor session and valve |
| `check_adc_raw_command.py` | `bin/adc-raw` | `adc.adc_raw_diagnostic`; `--bus` / `--address` override the hardware map |
| `check_adc_acquisition_command.py` | `bin/adc-acquisition-compare` | `adc.adc_acquisition_diagnostic` with the station ADC |

Each `bin/` script changes to the repository root and runs
`python3 -m software.commands.<module>`.

## Does not belong here

- Reusable conversion math, hardware driver implementations, or workflow loops.

## Role rules

A command is a user-invoked Python entrypoint. It calls subsystem diagnostics or runtime workflows.

## Usage

Prefer the matching `bin/` command. Python module form is `python3 -m software.commands.<command_name>`.

## Safety notes

Some commands open I2C devices or actuate GPIO. Read `--help` before running a hardware command.
