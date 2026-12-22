# Sensors

## Purpose

WH station sensor configuration, deterministic conversions, grouped measurement reading, and sensor diagnostics.

## Contains

- `__init__.py`: supported package exports: `SensorReader` and `SensorSnapshot`.
- `sensor_conversion_math.py`: deterministic signal and unit conversions (12-bit codes, 4.096 V reference,
    120 Ω shunt, 4-20 mA loops; nominal ranges -50..150 °C and 0.2..10.0 GPM).
- `sensor_configuration_loader.py`: optional configuration override loading and validation.
- `sensor_reader.py`: grouped ADC measurements and `SensorSnapshot`.
- `water_temp_calibration_loader.py`: hot/cold temperature offsets and flow corrections from
    `saved_data/calibration/WH-station<n>.json`.
- `sensor_diagnostic.py`: reusable sensor reporting check.

## Public API

Supported consumers import the sensor reader and snapshot through the package:

```python
from software.sensors import SensorReader, SensorSnapshot
```

Conversion math, configuration loading, channel assignments, diagnostics, and legacy sensor
helpers are not part of the supported sub-package API.

## Station hardware layering

How water-draw and check code reaches the sensors and the valve. The power
chip path is separate (see [power](../power/README.md)).

```mermaid
flowchart TB
    consumers["water_draw_monitor, calibration tools,<br/>bin/wh-draw, preflight"]
    source["cold_water/station_sensor_source.py<br/>build_station_sensor_session()"]
    client["cold_water client<br/>(Pi 1 snapshot service)"]
    reader["sensors/SensorReader"]
    conv["sensor_conversion_math +<br/>calibration loader"]
    adc["station_adc_builder → adc (MAX1238)"]
    map["station_hardware_map<br/>ch 0 hot, 1 cold, 2 flow, 4 ambient,<br/>valve GPIO17"]
    valve["valve/build_gpio_valve"]
    consumers -->|"sensor session"| source
    consumers -->|"valve"| valve
    source -->|"stations 2-4: local reader"| reader
    source -->|"cold fields (all stations)"| client
    reader -->|"injected ADC"| adc
    reader -->|"codes → units"| conv
    map -->|"channels"| reader
    map -->|"bus + address"| adc
    map -->|"VALVE_PIN"| valve
```

On WH-station1 the session reads the full snapshot from the local cold-water
socket service, which owns the only MAX1238 reader on that Pi. On stations
2-4 a `CompositeSensorReader` combines the local reader with Pi 1's cold
fields. When calibration is turned off (some calibration tools), station 1
reads its ADC directly.

## Does not belong here

- ADC construction, GPIO control, or command-line parsing.

## Role rules

A reader retrieves and processes measurements; conversion math has no hardware access; a configuration loader reads validated overrides.

## Usage

Portable consumers import `SensorReader` and `SensorSnapshot` through `software.sensors`.
Station assembly constructs and owns the ADC object and injects it into `SensorReader`.
Human operators normally run `bin/sensor-check`.

## Safety notes

Conversion and configuration modules are laptop-safe. The reader and diagnostic access hardware only through injected ADC objects.
