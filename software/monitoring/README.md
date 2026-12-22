# Monitoring

The two measurement processes the runner starts during a test. Each one
writes a CSV in the result folder and prints status lines to stdout, which
the runner sends to a log file.

Not here: deciding when draws start (the [runner](../runtime/README.md)),
sensor conversion ([sensors](../sensors/README.md)) or the power chip driver
([power](../power/README.md)).

## Modules

| Module | Role |
|---|---|
| `water_draw_monitor.py` | One fail-safe water draw: open the valve, sample sensors every 0.5 s, stop by rule, close the valve, write `<event_id>.csv` |
| `draw_stop_rules.py` | One stop-rule object per draw type (volume, cut-in, temp drop setpoint/peak/cutoff); the shared safety stops stay in `water_draw_monitor.py` |
| `wh_power_monitor.py` | Change-driven ACS37800 power logging to `power.csv` until signaled |

## Water draw monitor

```mermaid
flowchart LR
    runner["runner"] -->|"CLI args"| draw["water_draw_monitor"]
    draw -->|"build_station_sensor_session"| sensors["cold_water.station_sensor_source<br/>(local sensors + Pi 1 cold)"]
    draw -->|"build_gpio_valve"| valve["valve (GPIO17)"]
    draw -->|"rows"| csv[("event_id.csv")]
    draw -->|"WATER_DRAW_* lines"| log[("event_id.log")]
```

Without `--enable-output` it is a dry run: it writes one row with stop reason
`output_disabled` and never opens the valve.

**Draw types and stop rules** (`--draw-type`, `--stop-rule`):

| Type / rule | Stops when |
|---|---|
| `volume` | accumulated volume reaches `--target-gal` |
| `cut_in` | the runner terminates it (cut-in OpState), or Max time |
| `temp_drop`, rule `setpoint` | once armed (outlet reached the arm threshold, logged as `WATER_DRAW_TEMP_ARMED`), outlet at or below `--temp-set-f` minus `--temp-drop-f` for 20 consecutive samples |
| `temp_drop`, rule `peak` | outlet at or below this draw's peak (from 15 s) minus `--temp-drop-f` for 20 consecutive samples (FHR Temp Drop) |
| `temp_drop`, rule `cutoff` | after 30 s, first outlet reading at or below `--stop-temp-f` (FHR Final) |

Every draw also stops at `--max-run-minutes` (default 10), on low flow
(under 0.05 GPM for 20 s), on sensor errors (20 invalid temperature samples
for temp_drop), or on SIGINT/SIGTERM. For temp_drop, reaching Max time is a
normal stop (`time_limit_reached`, exit 0).

**Stop reasons** in the CSV: `target_reached`, `temperature_threshold_reached`,
`max_runtime`, `time_limit_reached` (temp_drop), `low_flow`, `sensor_error`,
`temperature_sensor_unavailable`, `terminated`, `output_disabled`.

**Exit codes:** 0 success, 2 max runtime, 3 low flow, 4 sensor error,
5 terminated.

**Stdout lines** (each followed by JSON): `WATER_DRAW_DRY_RUN`,
`WATER_DRAW_READY`, `WATER_DRAW_VALVE_OPEN`, `WATER_DRAW_TEMP_ARMED`,
`WATER_DRAW_STOPPED`, and `WATER_DRAW_ERROR` on stderr. The runner,
`reporting.run_data` and `plots.water_draw_temperature` read
`WATER_DRAW_STOPPED` (peak, stop temperature, `exceeded_cutoff_in_min_run`)
back from the log, so keep its fields stable.

**CSV columns:** `event_id, timestamp_pacific, draw_elapsed_seconds, status,
stop_reason, valve_state, target_volume_gal, accumulated_volume_gal, flow_gpm`,
hot/cold/ambient temperatures in °C and °F, raw counts for each channel,
`cold_source_station, cold_source_timestamp_pacific`.

The valve cannot open until a fresh cold-water snapshot arrives (see
[cold_water](../cold_water/README.md)). Any error closes the valve.

## Power monitor

Reads the ACS37800 every second and writes a row only when something changes:
current by 0.10 A, power by 40 W, voltage by 5 V, the heater turns on or off
(0.1 A), an I2C error starts or ends, or 60 s pass (`--heartbeat-seconds`,
minimum 60). `record_reason` lists the causes joined by `|`.

**CSV columns:** `timestamp_pacific, monitor_elapsed_seconds, status,
record_reason, voltage_rms, current_rms, real_power, reactive_power,
apparent_power, power_factor`. Values have three decimals; no raw registers.

When ready it prints `POWER_MONITOR_READY {"output_csv": ..., ...}`. The
runner waits for the CSV file itself, not this line.

`--calibrate` runs the interactive power calibration first and exits if it
is cancelled or fails. Without `--output-csv` it writes
`saved_data/power_data_<time>.csv`.

The runner launches this module by file path
(`python3 software/monitoring/wh_power_monitor.py`). Keep that working.
