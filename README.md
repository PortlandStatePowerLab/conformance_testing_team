# Water-Heater Conformance Test Runner

This software implements an HTTP GUI to load a test, add a test, validate a test, start a test run, and get real time data from the test run

## Steps to Open the SSH/HTTP GUI
After cloning the repository to the Raspberry Pi, open an SSH connection to the Pi from your computer
* $ ssh -L <port number>:127.0.0.1:5000 pi@<Pi IP address> (Use the port number 5000 + Pi number. In the case of Pi 3, we would use 5003)
A password may need to be entered to access the Pi. Once you are in the Pi, start a Tmux session
* $  tmux new -s gui
* $ cd conformance_testing_team
* $ make schedule-gui
(Optional) On the terminal, press Ctrl + b, then d to change from the tmux terminal to the normal terminal.
To access the tmux session again:
* tmux attach -t gui

Your gui is now running. Go to a web browser and type in http://127.0.0.1:5003/ for station 3 for example. Just change the port number 5003 to any number you chose above if accessing a different water heater.
You should now see the conformance test schedule open and ready to use

### Important Notes on the tmux GUI session
* The tmux session is chosen in order to keep the gui running in the background in the event of an SSH connection error or disconnect.
* The alternative systemctl is not used because this would keep the GUI service active permanently. Starting the testing GUI intentionally is preferred over a constant running process 
* The specific SSH local-forwarding connection of ssh -L <port number>:127.0.0.1:5000 pi@<Pi IP address> provides access to the GUI without exposing the GUI’s port directly on the network
* The schedule-gui python script times out after 168 hours (7 days) of no post or get requests so that the service ends in case someone forgets about the tmux or python script running


## Completed with warnings

A completed run retains its results and returns success even when the GUI
shows **Completed with warnings**. The runner saves individual `run_warning`
messages and the `completed_with_warnings` outcome in `orchestrator_events.csv`.
Review these messages on the Data page or in the workbook. Failed and stopped
runs keep their original outcome. A missing cutoff required by an FHR final
draw fails the run. A measured final draw with zero credit is a valid result.

For automatic FHR with experimental GE enabled, the **Grid Emergency** sheet
and Data page compare the scheduled time, controller dispatch attempt and
command result with one-second current classifications through valve closure.
The last fresh pre-dispatch sample supplies RMS current and real power. The
reported delay to the first off observation includes sampling latency. A fan
or standby reading counts as off. An already-idle heater provides no evidence
that GE caused a shutdown.

Warnings flag missing or negative command results, heating still observed at
the end, heating restarting, or insufficient evidence (including measurement
gaps over three seconds). Check the observation duration, since a draw ending
near dispatch can leave very little time to observe a response. GE does not
disconnect power. The result describes the observed interval only.

## Serial recording warnings

If the controller reports a recording failure, the GUI shows **Serial
frame recording incomplete** with the reason through the end of the run.
The runner continues the schedule and preserves command outcomes and
pass/fail decisions. The workbook records the warning on **Communication
Health**. The runner uses `serial_recording_failed` events and checks
new controller log output as a fallback, including at shutdown.

Before relying on `cta_serial_frames.csv`, check the run's `cta_controller.log`
for "Cannot start serial frame recording", "Serial frame recording failed"
or "Serial frame recording stopped". Check that the trace covers the expected
final exchanges. A trace can end early with consecutive sequence numbers.
If storage itself fails, both warning sources and the GUI status file
may be unavailable. Workbook generation still requires its usual source
files. A missing warning alone cannot establish trace completeness.

## Scheduled CTA command status

The GUI shows dispatch while a command is pending. With controller events
that include an execution assessment, the GUI distinguishes Link and
Application rejections, displays available NAK reasons, and flags uncertain
execution. Acknowledgment alone does not verify physical heater operation.
Check the matching event ID in `cta_events.csv` for the recorded details.
The `bad_crc` status identifies a checksum error during the wait. The
damaged frame may have been unrelated to the scheduled command.
The `serial_disconnected` status means the controller detected port loss
while waiting for an acknowledgment or reply. Command execution is unknown.
Older completion rows retain the previous labels. Test decisions and
workbook outcomes continue to use the original result codes.

The Python runner reads `cta_events.csv` from the beginning on first use.
It keeps the header and byte position in memory and resumes after the last
complete CSV record. A partial line or quoted multiline field waits for
the next append. No checkpoint file is added to the run directory.

Keep the event log append-only during a run. If the file identity changes,
the file shrinks below the saved position, or the last 128 bytes before
that position change, the reader starts over. Replacing a log with a copy
can replay old events. In-place edits earlier in the file can go undetected.

## Manually run a start a test schedule
The human-editable test definition is
`software/schedules/conformance_test_schedule_main.xlsx`. Running the test runner imports
it into the canonical `software/schedules/conformance_test_schedule.csv` before
validation. The importer uses only the Python standard library, so no Excel
package is required on the Raspberry Pi.

Select the action and enter the user-controlled schedule values in the main
worksheet. Python derives `event_id`, `event_type`, and expected operational
states from the action instead of relying on Excel to calculate formulas.
`phase` is optional descriptive information.

For hand-edited CSV schedules, use unique CTA event IDs such as `shed_1`.
The controller splits each line at commas. Validation rejects CTA IDs
containing commas, double quotes or line breaks before writing the controller
schedule or preview. The error identifies the schedule row to correct.

For Basic DR commands, `event_duration_minutes` accepts a whole number from
1 through 2150, or `max`. The compiler rounds a numeric duration up to the
next CTA-2045 duration-byte value so the encoded event does not expire early.
For Advanced Load Up, numeric durations are direct minutes and `max` compiles
to the unsigned 16-bit maximum of 65535 minutes. The GUI also offers an optional suggested efficiency:
blank omits the optional payload byte, while values 0 through 10 include it.
Zero means off, 1 is least efficient, 9 is most efficient, and 10 requests
vacation mode (which an SGD is not required to support). Existing XLSX and CSV
schedules without this optional column retain the original 7-byte request.
In the GUI, **Automatic Outside Communication** is checked by default.
Automatic mode launches the CTA controller with its four-minute heartbeat.
Python leaves CTA command times as entered and generates no Outside
Communication rows or per-command lead-ins.
Rebuild the CTA controller with support for `--outside-comm` before running
the orchestrator on the station.

Uncheck the option to schedule each Outside Communication command explicitly.
For a test that needs a 15-second lead-in, enter both the Outside Communication
row and the CTA command at the desired times. State and commodity polling
continue normally. Remove manual Outside Communication rows before switching
back to automatic mode.

The choice is saved in the CSV's optional `automatic_outside_communication`
column and copied into each run. Existing schedules default to automatic mode.
Normal shutdown still sends Run Normal and reports outside communication
disconnected after the experiment.

The shared schedule list includes `Manual-OutsideComm-LU-Repeat`,
`Manual-OutsideComm-Shed`, and `Manual-OutsideComm-Restore`. The first two send
Outside Communication at 0:00, Load Up at 0:15, then Load Up or Shed at 13:00,
ending at 30:00. Restore sends only Outside Communication at 31:15 and ends at
41:15. Load Up and Shed durations are requested as 60 minutes.

New schedules offer `Volume`, `Cut-in`, and `Temp Drop`. For automatic first-hour
testing see [Automatic FHR](#automatic-fhr). The following recovery rules
apply with FHR unchecked.

Water Draw `Time (min)` is represented by `max_draw_minutes` and appears in
the browser editor as **Max time (min)**. A `Cut-in` draw uses `TBD` for its
start and requires only Max time. It waits for the first CTA command's fresh
cut-out OpState, draws until the
corresponding cut-in OpState, closes the valve, and waits for the subsequent
cut-out. Its Max time applies only while the valve is open; after cut-in closes
the valve, a fixed 12-hour watchdog limits the wait for recovery cut-out. It must
be the first water draw and followed by a Volume, Temp Drop, or FHR Temp Drop
draw with a `TBD` start. A Volume or Temp Drop draw is released immediately by
the recovery cut-out; an FHR Temp Drop draw starts 5 minutes after it.
The orchestrator consumes the controller's existing 30-second
`cta_events.csv` OpState records and does not issue additional CTA reads.

After a Temp Drop, the next Volume or Temp Drop must use `TBD`. Subsequent
Temp Drop draws also use `TBD` after Volume draws. After an intermediate draw closes,
running OpState followed by idle releases the next draw immediately. If idle,
the system allows 30 minutes for heating to begin; if it never begins, the test
ends and remaining draws are logged as skipped. Heating already active at valve
closure counts. Recovery heating has a 12-hour timeout from its first observation.

Use `TBD` Test End after a final Temp Drop, FHR Temp Drop, or TBD Volume to
continue recording for 10 minutes after valve closure. After an `FHR Final`
draw, a `TBD` Test End ends the test when that draw ends (see below). If heating is active, or first
starts during that window, wait for CTA idle and then record another 10 minutes.
Only that first heating phase extends the timer; later cycles do not reset it.
A fixed Test End still stops the test at the scheduled time.

OpState controls recovery (running: 1/2/3/7/12/13; idle: 0/4/6/8/11/14).
Electrical power continues to be recorded in `power.csv` as supporting evidence;
it does not override OpState, except for FHR Temp Drop draws (below).
Invalid states, failed reads, and readings older
than two minutes cannot release a dependent draw or complete observation. If
fresh states remain unavailable, the wait fails after the observation deadline
plus 12 hours. Schedule duration previews include recovery allowances and are
estimates, not the actual start times of TBD draws.

Completed tests generate `water_draw_temperature_dynamic.png` for draws with
positive flow and recorded outlet temperatures. Each panel runs from valve
opening to closure, excluding repeated closing samples. Panels share a flow
scale. Each temperature axis fits the measured outlet temperatures, reported
CTA setpoints and any draw stop threshold. Command shading and the operational
state band use their own recorded timestamps.

### Automatic FHR

In the schedule editor select **First Hour Rating (FHR)** (off by default).
Choose a fixed-time CTA command for preconditioning (for example, Run Normal
at 00:00:00), one TBD Cut-in, one TBD Temp Drop, and a TBD Test End.
The first enabled fixed-time demand-response row supplies the Cut-in states.
The runner does not add a startup Run Normal command.
See `software/gui/gui_schedules/FHR-DOE-1hr.csv`. Set the drop and maximum
duration once. The runner generates additional draws with unique IDs.
The CSV flags `fhr_enabled` and `fhr_grid_emergency` apply to the whole schedule.
Older files without these columns default to both off.

Optionally set the start time of **one CTA command** to `TBD` to send it
when the first Temp Drop valve opens. For example, load
`software/gui/gui_schedules/FHR-Shed-at-first-draw.csv` to precondition with
Run Normal and request Shed for Max duration at the start of observation.
Outside Communication still requires a fixed time. The initial controller
CSV and preview contain only fixed-time commands. The master schedule retains
the TBD row. At valve opening the runner queues the command once, together
with any one-hour GE, using one locked update. The controller dispatches it
on its next available scan. The hour starts at valve opening regardless of
dispatch or acknowledgment latency.

The Data page and **FHR Start Command** worksheet show the controller
dispatch time relative to valve opening and the command result. Unconfirmed
or rejected commands leave the observation running and produce a warning.
Shutdown removes unclaimed dynamic rows. After an abnormal process exit,
check schedule.csv for outstanding commands before restarting the controller.

For all scheduled Temp Drop draws, raw sampling continues every 0.5 s.
The reference is the highest valid outlet reading sampled at 15 s, 20 s,
25 s and so on from valve opening. Each valid reading is compared with
that peak minus the configured drop. There is no setpoint arming delay.

* After the preconditioning command is acknowledged, the runner skips the
  Cut-in draw if both its heating OpState and fresh current confirm heating.
  If idle OpState and fan/standby current agree, the valve opens and closes
  at the matching heating OpState. Conflicting evidence waits for another
  state report. With or without a Cut-in draw, the
  runner uses one-second RMS current observations from the power monitor.
  It shares the event timeline's current bands and hysteresis. Only fan and
  standby qualify after heating has been seen. Invalid or missing samples
  (gap over 3 s) and renewed heating restart the five-minute wait.
* The first Temp Drop valve opening starts the hour. Further draws require
  both heat sources off, with five seconds of confirmation if the element
  was observed in that cycle. Without further heating the runner waits for
  the hour. Live and Data show measured volume, including any uncredited draw.
* At one hour finish an active draw. If idle, start a final draw for at least
  30 s using its own peak minus the configured drop. The previous cutoff is
  used only for credit eligibility during the first 30 s. This experimental
  stopping rule differs from DOE Appendix E. Max time and fault stops still apply.
* Optional experimental Grid Emergency (GE) defaults off. After first valve
  opening, the runner locks the controller directory and adds a dated GE to
  schedule.csv without replacing pending commands. Requested duration is Max
  time rounded up to whole minutes using normal CTA duration encoding. On
  shutdown it removes the unclaimed GE and requests Run Normal. If the runner
  crashes, check for a pending auto_fhr_ge row before restarting the controller.
  GE does not disconnect power. Compare command results in cta_events.csv
  with fhr_heating transitions in orchestrator_events.csv and power.csv.
  This is an experimental station protocol, not a verified DOE rating.

### Legacy FHR Temp Drop draws

Existing schedules with explicit FHR Temp Drop and FHR Final rows retain
their original release strategy when automatic FHR is disabled.

OpState cannot tell which heat source is running, so element cut-out is
detected from `power.csv`: after the previous valve closes, power at or above
3000 W marks the element on, and power below 1500 W for 5 seconds marks it off.
If the element never runs, a fresh idle OpState (compressor cut-out) releases
the draw instead. A compressor cut-out while the element is still on is not
detected. Power readings older than 150 seconds, or with a non-`ok` status,
cannot release a draw. The 30-minute heating window, 12-hour recovery limit,
and test-ending behavior match other TBD draws.

DOE only allows the element cut-out start when the water above the thermostat
is within 125 ± 5 °F; otherwise the next draw starts when the compressor cuts
out. The stations cannot measure that temperature before a draw, so:

* By default the condition is assumed. Each release is logged in
  `orchestrator_events.csv` as `draw_release` with its `trigger`
  (`element_cut_out` or `compressor_cut_out`) and `temperature_condition`
  (`assumed_not_measured` for element cut-out, `not_applicable` otherwise).
  The event timeline and Data page report the peak outlet temperature in the
  first 60 seconds of each draw released by element cut-out and whether it was
  in range, as after-the-fact evidence.
* For a heater known not to meet it, set
  `"fhr_release_on_element_cut_out": false` in its private equipment record
  (see `saved_data/equipment/README.md`). Element on/off is then still logged,
  but FHR draws start only at compressor cut-out (fresh idle OpState). HPWH-C
  is an example: on 2026-11-27 its element cut out with the top of the tank at
  about 113-115 °F.

### Legacy FHR Final draw and the one-hour end

DOE first-hour rating counts only the draws that fit in one hour from the
start of the first draw. Add an `FHR Final` draw (start `TBD`, Max time only)
after the FHR Temp Drop draws and before a `TBD` Test End to end the test that
way. Heaters that recover
faster need more FHR Temp Drop rows; any not started within the hour are skipped. FHR Final must follow an
FHR Temp Drop and be the last draw. Without an FHR Final draw there is no
one-hour limit: FHR Temp Drop draws continue until the schedule's Test End.

The hour is timed from the launch of the first FHR Temp Drop draw (logged as
`fhr_one_hour` `clock_started`, a few seconds before its valve opens). At one
hour:

* If a draw is running, it finishes by its own rule and the test ends
  (`fhr_one_hour` `draw_in_progress`); FHR Final is skipped.
* Otherwise any wait for the next cut-out is cancelled, FHR Temp Drop draws not
  yet started are skipped (`water_draw_skipped`, reason
  `fhr_one_hour_reached`), and FHR Final starts (`draw_release`, trigger
  `fhr_one_hour`). As Appendix E specifies, it runs at least 30 seconds and
  then stops at the first outlet reading at or below the cut-off temperature
  of the previous draw (T*min,n-1, that draw's peak minus its Temp Drop, from
  its `WATER_DRAW_STOPPED` line). Its own `WATER_DRAW_STOPPED` line records
  `exceeded_cutoff_in_min_run`; `false` means no outlet reading exceeded the
  cut-off within 30 seconds, so DOE gives it zero credit (V* = 0), which the
  Live and Data pages show. The test ends when the final draw ends.

If heating is not seen within 30 minutes after an FHR draw, no further FHR
Temp Drop starts, but FHR Final still runs at one hour. If the previous draw's
cut-off is unknown (for example in a run without water output), FHR Final is
skipped with reason `previous_cut_off_unknown`. On HPWH-C only one FHR Temp
Drop fits in the hour, so a run takes about 5 hours (preconditioning recovery,
the first draw, then the final draw at one hour).

Completed tests also generate `water_draw_temperature.png` when draw data
contains recorded water flow and outlet temperatures. The image has one panel
per draw, showing temperature and flow against minutes since valve opening,
with consistent vertical scales, the recorded stop reason, and the temperature
threshold from the draw log when available. Closing rows that repeat the last
sensor reading are excluded. Each close-up runs from valve opening to closure,
with command shading, a blue water-draw region,
and an operational-state band using the standard plot colors; power is omitted.
Regenerate it for an existing run with
`python3 -m software.plots.water_draw_temperature /path/to/run`.

**Normal Temp Setpoint** shows the configured baseline from the run's
`equipment.json`. **CTA Temp Setpoint** uses successful `get_setpoints` query
completions in `cta_events.csv`. Dots mark readings during the draw, including
both the 10- and 30-second checks when available. The dashed line holds the
latest value until the next reading. A step marks when the new value was
reported. The actual change may have happened earlier. A prior reading can
carry into the start of a draw. Without a prior value the line starts at the
first successful reading. Unsupported or missing readings show N/A when no
usable values are available.

The equipment snapshot's `setpoint_conversion` specifies `supported`, `unit`,
`divisor` and `offset`. The plot divides `setpoint1_raw` by the divisor, adds
the offset, then converts Celsius to Fahrenheit when needed. A mismatched
unit produces a warning and the reading is skipped. For unsupported heaters
use `{"supported": false}`. Raw logs are unchanged.

Generate a single plot manually from the repository directory with one of these commands.

```bash
python3 -m software.plots.water_draw_temperature_dynamic /path/to/run
python3 -m software.plots.water_draw_temperature /path/to/run
python3 -m software.plots.water_draw_cold_temperature /path/to/run
```

The second command retains the original shared temperature scale and writes
`water_draw_temperature.png`. The third generates the separate cold-water plot.

To launch the controller in manual mode from Make, disable its heartbeat:

```bash
make run-water HEARTBEAT=false
```

`make run` and `make run-water` without the variable use `HEARTBEAT=true`.

All Make commands continue to use the XLSX schedule by default. To validate,
preflight, or run an existing canonical CSV instead, pass the same optional
`SCHEDULE` variable:

```bash
make validate SCHEDULE=software/gui/gui_schedules/my_test.csv
make preflight-water SCHEDULE=software/gui/gui_schedules/my_test.csv
make run-water SCHEDULE=software/gui/gui_schedules/my_test.csv
```

For run targets, the selected CSV is passed to both preflight and the test
runner so the schedule checked is the schedule executed.

Start the local browser schedule editor with:

```bash
make schedule-gui
```

It listens on `127.0.0.1:5000` by default and saves validated canonical CSV
files under `software/gui/gui_schedules`. From another computer, use an SSH tunnel
to the test station and open `http://127.0.0.1:5000` locally. The editor does
not read or modify the XLSX workbook and does not launch hardware tests. After
validating and saving a schedule, the GUI can run the existing hardware
preflight checks. It automatically selects water preflight when the saved
schedule contains an enabled water draw.

The GUI exits after 168 hours (7 days) without a GET or POST request. Decimal-hour
overrides are supported for shorter sessions or testing; for example,
`python3 -m software.gui.schedule_gui --idle-timeout-hours 0.2` uses a 12-minute
idle timeout.

After a saved schedule passes hardware preflight, the GUI offers a Start Test
review dialog with a cancelable 10-second countdown. The schedule is copied to
a private immutable launch directory before a detached worker starts the test.
Refreshing or closing the browser does not stop that worker; reopening the GUI
restores the current run status. Only one active GUI-launched test is permitted
per station, and preflight approval expires after five minutes.

While a test is launching, initializing, or running, its status panel includes
a red **Stop Test** button with a confirmation dialog. A confirmed stop is
persisted for the detached worker, which interrupts the runner through its
normal cleanup path: active water is stopped, the CTA device is returned to
normal, and monitoring processes and logs are closed. Operator-stopped tests
skip final plot/report generation and automatic Git publishing. Once the GUI
shows `stopped`, a separately confirmed **Delete stopped results** action can
remove that run's local saved-result directory; the small GUI status record is
retained for audit purposes.

### Live and Data pages

The GUI has two read-only pages, linked from the navigation bar at the top
of every page. Both only read files the runner already writes; they never use
the CTA port, I2C bus, or valve.

* **Live** (`/live`) appears while a test is running. Every 5 seconds it shows
  schedule progress (percent, phase, next event, remaining time), current
  operational state and power (labelled element, compressor, or idle), energy
  used and EnergyTake, the open water draw, CTA command results and link NAK
  counts, and warnings when power or OpState data stop arriving. Charts show
  stepped real power over an operational-state band, outlet/inlet/ambient
  temperature and flow during draws, and EnergyTake, on one Pacific-time axis
  with event markers. Drag to zoom; double-click to reset. When the test ends,
  the page links to that run on the Data page.
* **Data** (`/data`) lists this station's saved runs
  (`saved_data/conformance_runs_2027/WH-<n>/`) newest first, with a name filter.
  The year selector defaults to 2027. Choose 2026 to browse the read-only
  archive in `saved_data/conformance_runs/`. Selecting a year affects only
  browsing and downloads. A missing archive leaves other years available.
  Opening a run (linkable as `/data?year=2027&run=<run name>`) shows the same charts and
  statistics, its water draws (including FHR release triggers and the outlet
  temperature check), its PNG plots, and downloads for its CSV files and
  `conformance_test_report.xlsx`.

Water temperature appears only during draws, because the outlet sensor is
read only while a draw is running. Power rows are written on changes of 40 W
or more and at least every 60 seconds.

Polling from these pages does not reset the GUI's 168-hour idle timeout, so a
forgotten browser tab does not keep the GUI running. Charts use uPlot 1.6.32,
vendored in `software/gui/static/` (see its README) so the pages work through
the SSH tunnel without internet access.

Validate the schedule without accessing hardware:

```bash
python3 software/conformance_test_runner.py
```

On the Raspberry Pi, check station prerequisites before launching processes:

```bash
make preflight
```

Before enabling scheduled valve output, run the water preflight. It verifies
that the schedule contains a water draw and initializes GPIO17 LOW before
releasing the pin:

```bash
make preflight-water
```

WH-station1 owns the shared cold-water sensor. Its socket-activated service
supports simultaneous tests on all four stations without allowing multiple
processes to own the Pi 1 MAX1238. See
`software/cold_water/README.md` for Pi 1 systemd and restricted-SSH setup.

The repository Makefile provides shorter equivalents:

```bash
make help
make test
make validate
make run
make run-water
```

Use `make run` for hardware tests without water draws. `make run-water`
explicitly enables scheduled valve output.

To import the workbook without invoking the runner:

```bash
python3 software/scheduling/xlsx_schedule_importer.py \
  software/schedules/conformance_test_schedule_main.xlsx \
  software/schedules/conformance_test_schedule.csv
```

On the Raspberry Pi, run an integration test while leaving valve output disabled:

```bash
python3 software/conformance_test_runner.py --run-hardware
```

After station safety checks are complete, explicitly enable scheduled valve output:

```bash
python3 software/conformance_test_runner.py \
  --run-hardware \
  --enable-water-output
```

Each hardware run detects `WH-station1` through `WH-station4` from the Pi
hostname and creates a unique directory under
`saved_data/conformance_runs_2027/WH-n/`, where `n` is the station number. It
contains the archived master and generated
CTA schedules, controller event and commodity CSVs, power data, water-draw CSVs,
orchestrator events, process logs, and a human-readable
`conformance_test_report.xlsx` workbook. The workbook is generated when the run
closes and contains Event Timeline, Device Information, Master Schedule, and
Commodity Summary sheets. The detailed source CSV files remain unchanged.
The last Event Timeline column carries the event ID when available. Use it
to match scheduled actions and delayed Advanced Load Up checks to the Master
Schedule. The Communication Health sheet shows interrupted dispatches as
`dispatch_unconfirmed` because execution is uncertain. It lists the delayed
GET separately from the SET, including successful replies, errors and missing
outcomes after a recorded GET attempt. A successful GET confirms a reply
and does not establish a physical heating response. These entries do not
change the test verdict or trigger another command.
The timeline retains the existing approximately 30-second operational-state
readings; commodity records remain on their one-minute cadence.

The operational-state verification plot matches scheduled command outcomes
to the enabled master schedule by event ID and action. Each completion starts
its own phase, even for consecutive identical commands. The grace period
starts at completion. A delayed Advanced Load Up check cannot replace the
original SET outcome. Older recordings without identified outcomes use
acknowledgements and action order, which can merge consecutive commands.

Each Pi needs an independent clone of
`PortlandStatePowerLab/jeff_conformance_test_saved_data_2027` in
`saved_data/conformance_runs_2027/`. The software repository ignores these
nested clones. Before starting hardware and again before publishing, the
runner checks the repository root, current branch (`main`), and both fetch
and push URLs for `origin` (standard GitHub SSH or HTTPS). These local checks
do not test network connectivity or credentials. A custom `--results-root`
is used for both saving and publishing and must pass the same checks.

After generating final reports and plots, a hardware run commits only its
`WH-n/<run-directory>` inside that repository and publishes it to that
repository's `origin/main`. The publisher verifies the nested repository root,
pulls with rebase before each push, and retries concurrent station pushes up to
five times. Git authentication is noninteractive; if a pull, rebase,
authentication, or push fails, the test result remains saved and committed
locally for a later synchronization. The GUI reports publishing failures
as warnings. Pass `--no-publish-results` to skip Git checks and keep a run local.

For an annual rollover, clone the new year's repository on each Pi, add its
folder to `RESULTS_REPOSITORIES` in `software/results_config.py`, and update
`ACTIVE_RESULTS_YEAR`. Restart the GUI between tests. Existing archives are
read locally and receive no automatic pulls or pushes.

Regenerate the workbook for an existing run with:

```bash
make report RUN_DIRECTORY=saved_data/conformance_runs_2027/WH-1/SCHEDULE_NAME_YYYY_MM_DD_HHMMSS_PDT
```
If the hostname does not identify a configured station, the run falls back to
`saved_data/conformance_runs_2027/`.
Automatic run-directory names and all human-readable recorded timestamps use
Pacific civil time. ISO-8601 fields include `-07:00` during PDT or `-08:00`
during PST; directory and automatic file names include the `PDT` or `PST`
designation.

During a hardware run, the terminal shows a live one-line progress display with
percentage complete, elapsed and remaining time, current phase, next scheduled
event, and final outcome. When standard output is redirected, progress is
written once per minute instead of once per second.

Calculated power-monitor values are written with three digits after the decimal
point. Raw register values are reserved for the diagnostic power-monitor tools
and are not included in conformance-run `power.csv` files. This keeps shared
results concise and within spreadsheet precision limits.
The `timestamp_pacific` field uses the `America/Los_Angeles` timezone and
includes `-07:00` during PDT or `-08:00` during PST; it does not use a trailing
UTC `Z`.

The runner monitors child processes and stops the test if a required process
exits unexpectedly or a water draw fails. During shutdown it closes any active
water draw, sends `z` to return the water heater to normal operation, and stops
the power monitor last.
