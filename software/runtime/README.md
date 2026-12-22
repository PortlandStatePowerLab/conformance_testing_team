# Runtime: the test runner and its helpers

This guide covers the conformance test runner
(`software/conformance_test_runner.py`) and the `software/runtime/` package.
The runner runs one scheduled test on a station. The package holds the
smaller pieces the runner uses to decide when water draws start, plus the
separate manual commissioning draw.

Not here: schedule rules (see [scheduling](../scheduling/README.md) and
[docs/schedules.md](../../docs/schedules.md)), the monitor processes (see
[monitoring](../monitoring/README.md)), and report and plot code.

## Modules

| Module | Role |
|---|---|
| `../conformance_test_runner.py` | The runner: CLI, process management, main loop, shutdown, final outputs, result publishing (about 2000 lines) |
| `draw_recovery.py` | `DrawRecovery`: OpState state machine that releases the next `TBD` draw or ends the test |
| `first_cut_out_release.py` | `FirstCutOutRelease`: releases an FHR Temp Drop draw at the first element or compressor cut-out |
| `power_csv_reader.py` | `PowerCsvReader`: reads rows appended to `power.csv` |
| `draw_stop_record.py` | Reads a draw's `WATER_DRAW_STOPPED` record and FHR cut-off temperature from its log |
| `controlled_water_draw_workflow.py` | `run_controlled_water_draw()`: one manual commissioning draw (used by `bin/wh-draw`) |
| `__init__.py` | Exports `run_controlled_water_draw` only |

**Planned split.** The runner is still one large file. A split into
`runtime/` modules (process helpers, progress and GUI status files, run
folder, result publishing, cut-in tracking, and a CTA event-log reader in
`cta/`) was made and then reverted, so that an open branch that edits the
runner can merge first. See `REFACTOR_HANDOFF.md`.

## Runner processes and files

The runner starts three kinds of child processes. Each child's stdout and
stderr go to a log file in the result folder.

```mermaid
flowchart TB
    runner["conformance_test_runner"]
    power["wh_power_monitor<br/>(launched by file path)"]
    cta["cta2045_controller"]
    draw["water_draw_monitor<br/>(python -m, one per draw)"]
    runner -->|"--output-csv power.csv"| power
    runner -->|"env CTA_*_LOG_PATH, stdin 'z'"| cta
    runner -->|"--draw-type, stop rule, --output-csv"| draw
    power -->|"appends"| pcsv[("power.csv")]
    cta -->|"appends"| ccsv[("cta_events.csv")]
    draw -->|"appends"| dcsv[("water_draw_N.csv")]
    draw -->|"stdout"| dlog[("water_draw_N.log")]
    pcsv -->|"PowerCsvReader"| runner
    ccsv -->|"CtaEventReader"| runner
    dlog -->|"read_draw_stop_record"| runner
    runner -->|"appends"| ocsv[("orchestrator_events.csv")]
    runner -->|"if CONFORMANCE_GUI_STAGE_PATH set"| stage[("runner_stage.json<br/>runner_progress.json")]
```

- **Power monitor.** Started first with `--heartbeat-seconds 60`. The runner
  waits (up to `--startup-timeout-seconds`, default 15 s) until `power.csv`
  exists and is not empty.
- **CTA controller.** Runs from its own directory with `--schedule` and
  `--outside-comm=auto|manual`. The runner first compiles the controller's
  `schedule.csv` for a test start `--prestart-seconds` (default 15 s) ahead,
  rounded up to a whole second. Environment variables set the log paths
  (`CTA_EVENT_LOG_PATH`, `CTA_COMMODITY_LOG_PATH`, `CTA_RAW_MESSAGE_LOG_PATH`,
  `CTA_DEVICE_INFO_LOG_PATH`, `CTA_PRIVATE_DEVICE_INFO_LOG_PATH`),
  `CTA_EQUIPMENT_ID` and `TZ=America/Los_Angeles`. At shutdown the runner
  writes `z` to its stdin (Run Normal) and waits up to the shutdown timeout
  plus 40 s, because an accepted Run Normal triggers two temperature reads
  after 30 s.
- **Water draws.** One `water_draw_monitor` process per draw, named by the
  event ID. The runner maps schedule draw types to `--draw-type volume |
  cut_in | temp_drop` and adds `--stop-rule peak` (FHR Temp Drop) or
  `--stop-rule cutoff --stop-temp-f` (FHR Final). `--enable-output` is passed
  only with `--enable-water-output`. A draw ends when its process exits,
  except Cut-in draws, which the runner stops when it sees the cut-in OpState.

The GUI status files are described in [gui](../gui/README.md#run-files).

## One test run

```mermaid
sequenceDiagram
    participant R as runner
    participant P as power monitor
    participant C as CTA controller
    participant D as water draw
    R->>R: validate schedule, create result folder, archive inputs
    R->>P: start
    P-->>R: power.csv created
    R->>R: compile CTA schedule (start = now + 15 s)
    R->>C: start --schedule
    loop every 0.2 s until Test End
        C-->>R: new cta_events.csv rows (commands, OpState)
        P-->>R: new power.csv rows
        R->>D: start draw (time reached or released)
        D-->>R: process exit, WATER_DRAW_STOPPED in log
    end
    R->>D: stop active draw (if any)
    R->>C: "z" (Run Normal), wait for exit
    R->>P: stop (last)
    R->>R: report + plots, then git publish (skipped if stopped)
```

The loop also stops the test (outcome `failed`) if the power monitor or CTA
controller exits, a draw fails, draws overlap, or a recovery times out.
Ctrl+C or the GUI's SIGINT gives outcome `interrupted`, which skips the
report, plots and publishing.

## Water-draw release

A draw with a fixed start begins when its time is reached. A `TBD` draw
waits for the previous draw's release logic:

```mermaid
stateDiagram-v2
    [*] --> waiting_for_heat: valve closed
    waiting_for_heat --> heating: running OpState (or element power, FHR)
    waiting_for_heat --> end_test: no heating within 30 min
    heating --> recovered: idle OpState
    heating --> released: first cut-out (FHR Temp Drop)
    heating --> timeout: still heating after 12 h
    recovered --> [*]: start next draw
    released --> [*]: start next FHR draw
    heating --> observing: idle OpState, last draw before TBD Test End
    observing --> end_test: 30 min after idle
```

- `DrawRecovery` handles Volume and Temp Drop draws. Only fresh (under
  120 s), valid OpState readings count. Power never substitutes for OpState.
- `FirstCutOutRelease` handles FHR Temp Drop draws. Element on is at least
  3000 W, element off is under 1500 W for 5 s, and power older than 150 s does
  not count. With `element_release=False` (equipment field
  `fhr_release_on_element_cut_out`) only compressor cut-out releases.
- **Cut-in** draws use `CutInStateTracker` in the runner: wait for the first
  CTA command's result, then a fresh cut-out OpState, open the valve, stop at
  cut-in, and wait up to 12 h for the recovery cut-out. Three consecutive
  OpState read failures, OpState 5 readings or unexpected states fail the
  test.
- The first FHR draw after a Cut-in starts 5 minutes after the recovery
  cut-out. With an FHR Final draw, a one-hour clock starts at the first FHR
  Temp Drop launch; at one hour the runner skips unstarted FHR draws and
  launches FHR Final with the previous draw's cut-off from its
  `WATER_DRAW_STOPPED` line.

All decisions are logged to `orchestrator_events.csv` (`draw_release`,
`water_draw_skipped`, `fhr_one_hour`, `draw_recovery_phase`, and so on).

## Reading `cta_events.csv`

`CtaEventReader` never polls the CTA device; it only reads the controller's
log. On first use it reads the file from the start. It keeps the header and
byte position in memory and resumes after the last complete CSV record; a
partial line or an unfinished quoted multiline field waits for the next
append. It writes no checkpoint file.

The log must stay append-only during a run. If the file identity (device and
inode) changes, the file shrinks below the saved position, or the last 128
bytes before that position change, the reader starts over. So replacing the
log with a copy can replay old events, and in-place edits earlier in the file
may go unnoticed.

## Final outputs and publishing

`generate_final_outputs()` runs each generator separately and prints one line
per artifact: `<LABEL> <path>`, `<LABEL>_SKIPPED no data` or
`<LABEL>_ERROR ...`. Labels: `CONFORMANCE_REPORT`, `ENERGY_TAKE_PLOT` (with
water when any draw recorded flow), `TEMPERATURE_POWER_WATER_PLOT`,
`WATER_DRAW_TEMPERATURE_PLOT`, `STATE_VERIFICATION_PLOT`, `PHASE_SUMMARY`,
`EVENT_TIMELINE`.

`publish_run_results()` commits only `WH-<n>/<run>` in the
`saved_data/conformance_runs/` repository, after checking that folder is the
repository root. It then runs `git pull --rebase --autostash` and `git push`
to `origin main`, retrying up to 5 times when stations push at once. Git runs
with `GIT_TERMINAL_PROMPT=0` and a 60 s timeout. On failure it prints
`GIT_PUBLISH_ERROR results remain saved locally: ...`; the local commit
stays for a later sync. Other lines: `GIT_PUBLISH_COMPLETE`,
`GIT_PUBLISH_SKIPPED`, `GIT_PUSH_RETRY`.

## Runner stdout

| Line | When |
|---|---|
| `SCHEDULE_VALID {json}` | Schedule parsed |
| `OUTSIDE_COMMUNICATION_HEARTBEAT auto ...` or `... manual ...` | Mode chosen |
| `CANONICAL_SCHEDULE <path>` | Workbook was imported |
| `CONFORMANCE_TEST_RESULTS <run folder>` | Hardware run finished |
| `CONFORMANCE_TEST_ERROR <type>: <message>` | Run failed (stderr; the GUI worker shows it) |
| `EQUIPMENT_SNAPSHOT_WARNING`, `GUI_STAGE_WARNING`, `GUI_PROGRESS_WARNING` | Non-fatal problems (stderr) |

Progress goes to the terminal once per second, or once per minute when stdout
is not a TTY.

## Manual commissioning draw

`run_controlled_water_draw()` runs one finite target-volume draw for
commissioning. It is not used by scheduled tests. It borrows an injected
`Valve` and sensor reader and never constructs hardware, parses CLI
arguments or imports GPIO. Defaults: 5 minute limit, stop below 0.05 GPM for
20 s, print every 0.5 s. It always tries to close the valve on exit; the
caller owns the valve and sensor session and does the final cleanup.
Operators run it through `bin/wh-draw`.

```python
from software.runtime import run_controlled_water_draw
```

Runtime limits, low-flow settings, reporting cadence and the internal
protocols are not part of the public API.
