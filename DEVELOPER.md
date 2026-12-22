# Developer guide

This repository is the Python software for four Raspberry Pi water-heater test
stations (`WH-station1` to `WH-station4`). It turns a test schedule into a run
that drives a CTA-2045 controller, records power and water-draw data, and
produces a report and plots. Operator instructions are in
[README.md](README.md); this file is for developers and coding agents.

- [Architecture](#architecture)
- [How a test run flows](#how-a-test-run-flows)
- [Part guides](#part-guides)
- [Repository layout](#repository-layout)
- [Development workflow](#development-workflow)
- [Conventions](#conventions)

## Architecture

Each part of a test is its own process. Processes talk through files in two
folders, not through sockets or shared memory: the GUI's run folder
(`runtime_logs/gui_runs/<gui run id>/`) and the result folder
(`saved_data/conformance_runs/WH-<n>/<run>/`).

```mermaid
flowchart LR
    browser([Operator browser]) -->|"HTTP over SSH tunnel"| gui["schedule_gui<br/>(software/gui)"]
    gui -->|"writes schedule.csv, status.json,<br/>stop_requested.json, starts detached"| worker["gui_run_worker"]
    worker -->|"starts, SIGINT on stop"| runner["conformance_test_runner"]
    runner -->|"runner_stage.json,<br/>runner_progress.json"| worker
    worker -->|"updates status.json"| gui
    runner -->|"starts first, stops last"| power["wh_power_monitor"]
    runner -->|"writes controller schedule.csv,<br/>stdin 'z' at shutdown"| cta["cta2045_controller<br/>(C++, separate repo)"]
    runner -->|"one process per draw"| draw["water_draw_monitor"]
    cold["cold_water service<br/>(WH-station1 only)"] -->|"cold-water snapshots,<br/>SSH for stations 2-4"| draw
    power -->|"power.csv"| run[("result folder")]
    cta -->|"cta_events.csv,<br/>cta_commodity.csv"| run
    draw -->|"water_draw_N.csv / .log"| run
    run -->|"tailed during the run"| runner
    run -->|"report + plots at run end"| outputs["reporting + plots<br/>(xlsx, png)"]
    run -->|"Live and Data pages"| gui
```

Notes on the diagram:

- `make run` and `make run-water` start the runner directly, without the GUI
  or worker. The runner then writes no stage or progress files.
- The runner reads `power.csv` and `cta_events.csv` while they grow, and
  reads each draw's `WATER_DRAW_STOPPED` log line after the draw ends.
- After the report and plots, the runner commits the result folder to the
  `saved_data/conformance_runs/` Git repository and pushes it.
- Station hardware (MAX1238 ADC, valve GPIO, ACS37800 power chip) sits below
  the monitors. See [sensors](software/sensors/README.md) for the layering.

## How a test run flows

1. **Schedule.** The GUI or the workbook importer produces a canonical CSV.
   `scheduling` parses and validates it into `ScheduleEvent` rows.
2. **Preflight.** `station/hardware_preflight.py` checks the platform, the
   CTA binary and serial port, the I2C bus and devices, the results folder,
   the schedule, and the sensor and power configuration. Water preflight also
   reads a sensor snapshot and holds the valve GPIO LOW.
3. **Launch.** The GUI copies the schedule, writes `status.json` and starts
   `gui_run_worker`, which starts the runner with `--run-hardware`.
4. **Setup.** The runner creates the result folder, archives the schedule and
   public equipment and calibration snapshots, starts the power monitor and
   waits for `power.csv`, compiles the CTA schedule for a start 15 s ahead,
   and starts the CTA controller.
5. **Main loop** (every 0.2 s). It checks child processes, tails `power.csv`
   and `cta_events.csv`, starts water draws at their times or when the
   previous draw's recovery releases them, and publishes progress.
6. **Shutdown.** It stops any active draw, sends `z` (Run Normal) to the CTA
   controller, then stops the power monitor.
7. **Outputs.** Unless the run was stopped, it builds the report and plots,
   then publishes the result folder with Git.

The detailed sequence and the draw state machines are in
[software/runtime/README.md](software/runtime/README.md).

## Part guides

| Part | What it covers |
|---|---|
| [docs/schedules.md](docs/schedules.md) | Schedule rules as operators see them (draw types, TBD, FHR) |
| [software/runtime](software/runtime/README.md) | The test runner (`conformance_test_runner.py`), its draw-release helpers, and the manual draw workflow |
| [software/gui](software/gui/README.md) | Browser GUI, HTTP routes, preview mode, the detached run worker |
| [software/gui/gui_schedules](software/gui/gui_schedules/README.md) | Shared schedule CSVs saved by the GUI |
| [software/gui/static](software/gui/static/README.md) | Vendored uPlot browser files |
| [software/scheduling](software/scheduling/README.md) | Schedule parsing, validation, CTA compilation, XLSX import |
| [software/monitoring](software/monitoring/README.md) | Water-draw and power monitor processes and their CSV and stdout formats |
| [software/cta](software/cta/README.md) | CTA-2045 operational states and device information |
| [software/reporting](software/reporting/README.md) | Report workbook, event timeline, Live/Data page data |
| [software/plots](software/plots/README.md) | Run plots; [paper figures](software/plots/paper/README.md) |
| [software/sensors](software/sensors/README.md) | Sensor reading and conversion, with the hardware layering diagram |
| [software/adc](software/adc/README.md) | MAX1238 ADC driver, builder and diagnostics |
| [software/valve](software/valve/README.md) | Valve protocol, GPIO driver and diagnostic |
| [software/power](software/power/README.md) | ACS37800 power-chip driver and calibration |
| [software/cold_water](software/cold_water/README.md) | Shared cold-water sensor service on WH-station1 |
| [software/station](software/station/README.md) | Station identity, hardware map, equipment and calibration records, preflight |
| [software/calibration_tools](software/calibration_tools/README.md) | Interactive sensor and power calibration |
| [software/commands](software/commands/README.md) | Operator commands behind `bin/` |
| [software/common](software/common/README.md) | Paths, Pacific time and small shared helpers |
| [diagnostics](diagnostics/README.md) | Standalone ACS37800 hardware scripts |
| [saved_data](saved_data/README.md) | Calibration, equipment and result data; [equipment records](saved_data/equipment/README.md) |
| [tests](tests/README.md) | Automated tests and their rules |

## Repository layout

```text
bin/                 shell wrappers for operator commands
diagnostics/         standalone hardware diagnostic scripts and saved results
docs/                operator documentation that is too long for README.md
saved_data/          calibration, equipment and comparison data; results repo (ignored)
software/            the Python package (one subpackage per part, see above)
  conformance_test_runner.py   the test runner entry point
  schedules/         default workbook and its canonical CSV
systemd/             cold-water socket service units (WH-station1)
tests/               unittest suite
runtime_logs/        GUI run status and preview files (created at run time, ignored)
```

The CTA-2045 controller is a separate C++ repository checked out next to this
one on each Pi (`../cta_2045_controller`). `software/common/paths.py` holds
its expected paths.

## Development workflow

**Setup.** Python 3.9 or newer. Install the dependencies from
`requirements.txt` (`pip install -r requirements.txt`) or
`pip install -e .` (from `pyproject.toml`, which is the source of truth). On a
Pi also install `RPi.GPIO` (`pip install -e '.[pi]'`).

**Tests.** Run from the repository root:

```bash
python3 -m unittest discover -s tests     # or: make test
python3 -m compileall -q software diagnostics tests
```

On NixOS, pip-installed numpy cannot load `libstdc++`, so use:

```bash
nix-shell -p 'python3.withPackages (ps: [ ps.matplotlib ps.smbus2 ])' \
  --run 'python3 -m unittest discover -s tests'
```

Without matplotlib and smbus2, about 60 tests fail on import. Tests never
touch hardware; see [tests/README.md](tests/README.md).

**GUI without a station.** `make schedule-gui-preview` serves the GUI with
hardware actions disabled and separate files under `runtime_logs/gui_preview/`.
See [software/gui/README.md](software/gui/README.md#preview-mode).

**Ongoing cleanup.** While `REFACTOR_HANDOFF.md` exists, read it first. It
lists files that must not be edited until another branch lands, and the
planned split of `conformance_test_runner.py` into `software/runtime/`.

## Conventions

- **Keep behavior.** Refactors must keep the same processes, CLI flags, files
  written, CSV columns and stdout lines. Many stdout lines are protocols that
  other code, tests or operators parse, for example `WATER_DRAW_READY`,
  `WATER_DRAW_TEMP_ARMED {json}` and `WATER_DRAW_STOPPED {json}` (read back
  from draw logs), `CONFORMANCE_TEST_ERROR` (read by the GUI worker),
  `SCHEDULE_GUI_READY` and `GIT_PUBLISH_*`. Grep for a prefix before changing
  it. Change architecture only when it can be tested
  on a station.
- **Locally testable.** Every change must be checkable on a laptop with
  hardware fakes (stub `smbus2` / `RPi.GPIO`). Do not change subprocess launch
  commands; the runner launches the power monitor by file path.
- **Python 3.9.** The Pis run 3.9: use `from __future__ import annotations`,
  no `match`, no runtime `X | Y` types.
- **Imports.** Absolute `from software...` imports. Import `smbus2` and
  `RPi.GPIO` only inside builders and drivers, so packages import on any
  computer (`tests/test_package_api.py` checks this).
- **Entry points.** Every module with a `__main__` block starts with the same
  shim so it also runs by file path:

  ```python
  if __package__ in (None, ""):
      sys.path.insert(0, str(Path(__file__).resolve().parents[N]))  # repo root
  ```

  `tests/test_entry_points.py` runs `--help` for each one both ways. Add new
  entry points to `bin/` or the Makefile when operators need them.
- **Time.** Human-readable times are Pacific (`software/common/pacific_time.py`).
- **Files shared between processes** are written atomically (temporary file
  plus `os.replace`). CSV logs are append-only.
- **Docstrings.** A short module docstring saying what the module is for, and
  Google-style docstrings on public functions. Aim for functions under about
  50 lines.
- **Commits.** One logical change per commit.
