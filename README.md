# Water-Heater Conformance Test Station

This software runs DOE and CTA-2045 conformance tests on the water heaters
at the four Raspberry Pi test stations (`WH-station1` to `WH-station4`). A
browser GUI lets you load, write and validate a test schedule, check the
station hardware, start and stop a test, and watch live and saved data.

- [Open the GUI on a station](#open-the-gui-on-a-station)
- [Preview the GUI on your own computer](#preview-the-gui-on-your-own-computer)
- [Run a test from the GUI](#run-a-test-from-the-gui)
- [Live and Data pages](#live-and-data-pages)
- [Run a test from the command line](#run-a-test-from-the-command-line)
- [Results](#results)
- [Station checks and calibration](#station-checks-and-calibration)
- [Reading CTA command results](#reading-cta-command-results)
- [Writing schedules](docs/schedules.md) (separate page)

## Open the GUI on a station

1. From your computer, open an SSH tunnel to the Pi. Use local port
   5000 + the station number (5003 for station 3):

   ```bash
   ssh -L 5003:127.0.0.1:5000 pi@<Pi IP address>
   ```

2. On the Pi, start the GUI inside tmux:

   ```bash
   tmux new -s gui
   cd conformance_testing_team
   make schedule-gui
   ```

3. Open <http://127.0.0.1:5003/> in your browser (use your port number).

To leave the GUI running, press Ctrl+b then d. To return to it, run
`tmux attach -t gui`.

Why it works this way:

- tmux keeps the GUI running if your SSH connection drops.
- The GUI is not a systemd service on purpose: you start it when you need it
  instead of leaving it running all the time.
- The GUI listens only on the Pi's `127.0.0.1:5000`. The SSH tunnel reaches it
  without exposing the port on the network.
- The GUI exits after 168 hours (7 days) with no GET or POST request, in case
  someone forgets it. Polling from the Live and Data pages does not count, so
  a forgotten browser tab does not keep it alive. For a shorter session, pass
  decimal hours, for example
  `python3 -m software.gui.schedule_gui --idle-timeout-hours 0.2` (12 minutes).

## Preview the GUI on your own computer

You can open the GUI on a laptop to look at it or edit schedules, without a
station and without SSH. You need Python 3.9 or newer and the packages in
`requirements.txt` (`pip install -r requirements.txt`).

```bash
make schedule-gui-preview
# or: python3 -m software.gui.schedule_gui --preview
```

Then open <http://127.0.0.1:5000/>. A yellow banner marks preview mode.

- Preflight, Start Test and Get WH Info are disabled. Nothing touches hardware.
- Schedules and run status go to `runtime_logs/gui_preview/`, not to the shared
  `software/gui/gui_schedules/`. On first start the preview copies the shared
  schedules there, so your edits do not change them.
- The preview acts as `WH-station1`. Use `--hostname WH-station2` to act as
  another station.
- The equipment panel shows "not configured". Full equipment records live in
  `saved_data/private/equipment/` on the Pis only.
- The Data page lists runs only if you have the results repository checked
  out at `saved_data/conformance_runs/` (see [Results](#results)).

## Run a test from the GUI

1. Load a schedule from the shared list, or write a new one. The rules for
   each row are in [Writing schedules](docs/schedules.md).
2. Validate and save it. Saved schedules go to `software/gui/gui_schedules/`
   as `<test name>.csv` (see [its README](software/gui/gui_schedules/README.md)).
   The GUI does not read or change the XLSX workbook.
3. Run hardware preflight. The GUI picks water preflight when the schedule
   has an enabled water draw.
4. Click **Start Test**. A review dialog starts a 10-second countdown that you
   can cancel. Preflight must have passed within the last five minutes.

The GUI copies the schedule to its own launch folder and starts the test in a
background worker. Refreshing or closing the browser does not stop the test;
reopen the GUI to see its status again. Only one GUI test can run per station.

To stop a test, click the red **Stop Test** button (shown while the test is
launching, initializing or running) and confirm. The station then stops any
active water draw, returns the water heater to normal, and closes its
monitors and logs. A stopped test skips the final plots, report and automatic
publishing. Once the status shows `stopped`, **Delete stopped results**
(confirmed separately) removes that run's saved-result folder. The GUI keeps
its small status record for audit.

## Live and Data pages

Both pages are linked from the top navigation bar. They only read files the
test writes; they never use the CTA port, I2C bus or valve.

- **Live** (`/live`) appears while a test runs and updates every 5 seconds. It
  shows schedule progress (percent, phase, next event, remaining time), the
  current operational state and power (labelled element, compressor or idle),
  energy used and EnergyTake, the open water draw, CTA command results and
  link NAK counts, and warnings when power or OpState data stop arriving.
  Charts show stepped real power over an operational-state band,
  outlet/inlet/ambient temperature and flow during draws, and EnergyTake, on
  one Pacific-time axis with event markers. Drag to zoom; double-click to
  reset. When the test ends, the page links to the run on the Data page.
- **Data** (`/data`) lists this station's saved runs
  (`saved_data/conformance_runs/WH-<n>/`), newest first, with a name filter.
  Open a run (or link to `/data?run=<run name>`) to see the same charts and
  statistics, its water draws (with FHR release triggers and the outlet
  temperature check), its PNG plots, and downloads of its CSV files and
  `conformance_test_report.xlsx`.

Water temperature appears only during draws, because the outlet sensor is read
only while a draw runs. Power rows are written when power changes by 40 W or
more, and at least every 60 seconds.

## Run a test from the command line

Run these from the repository folder on the Pi. `make help` lists the
targets.

| Command | What it does |
|---|---|
| `make validate` | Import and validate the schedule without hardware |
| `make preflight` | Check CTA, power, I2C, schedule and station prerequisites |
| `make run` | Run preflight, then the hardware test with valve output **off** |
| `make preflight-water` | Also require a water draw and set GPIO17 LOW before releasing it |
| `make run-water` | Run water preflight, then the test with scheduled valve output **on** |
| `make run-water-configured SENSOR_CONFIGURATION=<file>` | `run-water` with a sensor-configuration file (`run-water-calibrated SENSOR_CALIBRATION=<file>` is an older alias) |
| `make report RUN_DIRECTORY=<run folder>` | Rebuild `conformance_test_report.xlsx` for a run |
| `make verify_plot FOLDER=<run folder>` | Make the state verification plot |
| `make all_plots FOLDER=<run folder>` | Make the verification, phase summary and water/power plots and the event timeline |
| `make schedule-gui` / `make schedule-gui-preview` | Start the GUI (see above) |
| `make test` | Run the automated tests (no hardware) |
| `make build_cta`, `run_cta`, `test_cta`, `schedule_cta`, `clean_cta` | Build or run the standalone CTA-2045 controller in `~/cta_2045_controller/dcs` |

Options you can add to the make commands:

- `SCHEDULE=<csv>` uses a saved CSV instead of the default workbook, for
  example `make run-water SCHEDULE=software/gui/gui_schedules/my_test.csv`.
  Run targets pass it to both preflight and the test, so the schedule you
  check is the schedule you run.
- `HEARTBEAT=false` runs the CTA controller in manual outside-communication
  mode (`make run-water HEARTBEAT=false`). The default is `HEARTBEAT=true`.
  `make check-heartbeat` checks the value.

By default the commands use the workbook
`software/schedules/conformance_test_schedule_main.xlsx`. Each run imports it
into `software/schedules/conformance_test_schedule.csv` and validates it. The
importer needs no Excel package on the Pi. To import without running a test:

```bash
python3 software/scheduling/xlsx_schedule_importer.py \
  software/schedules/conformance_test_schedule_main.xlsx \
  software/schedules/conformance_test_schedule.csv
```

The make targets call the test runner. You can also call it directly:

```bash
python3 software/conformance_test_runner.py                  # validate only
python3 software/conformance_test_runner.py --run-hardware   # valve output off
python3 software/conformance_test_runner.py --run-hardware --enable-water-output
```

Add `--no-publish-results` to keep a run local. Use `--help` for all options.

While a test runs, the terminal shows one progress line: percent complete,
elapsed and remaining time, current phase, next event and the final outcome.
If output is redirected to a file, it is written once per minute instead of
once per second.

The test stops if a required process exits or a water draw fails. On any
stop it closes the active water draw, returns the water heater to normal
operation, and stops the power monitor last.

WH-station1 owns the shared cold-water sensor used by all four stations. Its
setup is in [software/cold_water/README.md](software/cold_water/README.md).

## Results

Each hardware run finds its station number from the Pi hostname and creates a
new folder `saved_data/conformance_runs/WH-<n>/<schedule>_<date>_<time>_PDT`.
If the hostname is not a known station, the folder goes directly in
`saved_data/conformance_runs/`.

A run folder holds:

- the archived master schedule and the generated CTA schedules
- CTA event, commodity and device-information CSVs and the controller log
- `power.csv` and one CSV and log per water draw
- `orchestrator_events.csv` (the runner's own event log) and process logs
- `conformance_test_report.xlsx` with Event Timeline, Device Information,
  Master Schedule and Commodity Summary sheets
- PNG plots, including `water_draw_temperature.png` when the run recorded
  water flow and outlet temperature

The report and plots are made when the run ends. The source CSV files are not
changed. The timeline keeps the roughly 30-second operational-state readings;
commodity records stay at one minute.

`water_draw_temperature.png` has one panel per draw: outlet temperature and
flow against minutes since the valve opened, with matching vertical scales,
the recorded stop reason, the temperature threshold (when logged), command
shading, a blue water-draw region and an operational-state band. Power is
left out. To rebuild it:

```bash
python3 -m software.plots.water_draw_temperature <run folder>
```

Do not edit or replace files in a run folder while the test is running. For
example, replacing `cta_events.csv` with a copy can make the test replay old
events.

**Publishing.** `saved_data/conformance_runs/` is its own Git repository.
After the report and plots are made, the run commits only its own folder and
pushes it to that repository's `origin/main`. If the pull, authentication or
push fails, the run stays saved and committed on the Pi so it can be synced
later. `--no-publish-results` skips this.

**Times.** Run folder names and every human-readable timestamp use Pacific
time. ISO-8601 times end in `-07:00` (PDT) or `-08:00` (PST), never `Z`;
folder and file names include `PDT` or `PST`. `power.csv` values have three
decimal places and no raw register values (those are only in the power
diagnostic tools).

## Station checks and calibration

Run these on the Pi from the repository folder. Some open I2C devices or move
the valve; read `--help` first.

| Command | What it does |
|---|---|
| `bin/sensor-check [--watch]` | Read the water sensors once, or continuously |
| `bin/valve-check` | Pulse the valve open for 0.25 s; `--state off` only closes it |
| `bin/wh-draw --target-gal <gal>` | One manual commissioning water draw |
| `bin/adc-raw [--watch]` | Read raw MAX1238 ADC channels |
| `bin/adc-acquisition-compare` | Compare grouped and single ADC reads |
| `python3 -m software.calibration_tools.power_calibration` | Calibrate the power sensor's voltage and current |
| `python3 -m software.calibration_tools.flow_rate_calibration` | Calibrate the flow sensor at zero and normal flow |
| `python3 -m software.calibration_tools.hot_water_temp_calibration` | Calibrate the hot-water temperature sensor |
| `python3 -m software.calibration_tools.cold_water_temp_calibration` | Calibrate the shared cold-water sensor (WH-station1 only) |
| `python3 -m software.station.equipment_metadata` | Refresh the public equipment records |

Calibration results go to `saved_data/calibration/WH-station<n>.json`. Before
power recalibration, the tool checks that the saved calibration belongs to the
current heater. See [saved_data/equipment/README.md](saved_data/equipment/README.md)
for equipment and calibration records, including how to set up a new Pi.

## Reading CTA command results

**Command status in the GUI.** The GUI shows "dispatching" while a command is
pending. When the controller reports an execution assessment, the GUI tells
Link rejections from Application rejections, shows the NAK reason when there
is one, and flags uncertain execution. An acknowledgment alone does not prove
the heater did anything; check the matching event ID in `cta_events.csv`.

- `bad_crc`: a checksum error happened during the wait. The damaged frame may
  not belong to the scheduled command.
- `serial_disconnected`: the controller lost the serial port while waiting for
  an acknowledgment or reply. Whether the command ran is unknown.

Older completion rows keep the earlier labels. Test decisions and workbook
outcomes still use the original result codes.

**Serial trace coverage.** Before you rely on `cta_serial_frames.csv`, search
the run's `cta_controller.log` for "Cannot start serial frame recording",
"Serial frame recording failed" or "Serial frame recording stopped", and check
that the trace covers the final exchanges you expect. A trace can end early
and still have consecutive sequence numbers. The live command status and the
report do not flag these recorder failures. If storage itself failed, logs may
also be incomplete.

---

Developers and coding agents: see [DEVELOPER.md](DEVELOPER.md).
