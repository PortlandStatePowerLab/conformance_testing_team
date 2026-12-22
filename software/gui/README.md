# GUI

A small local web server (standard library `http.server`, no framework) for
editing schedules, running preflight, starting and stopping tests, and the
read-only Live and Data pages. It runs on the Pi at `127.0.0.1:5000` and is
reached through an SSH tunnel. Operator steps are in the
[main README](../../README.md#open-the-gui-on-a-station).

Not here: schedule validation rules (always delegated to
`scheduling.schedule_parser.load_schedule`, so the GUI and runner accept the
same schedules), test logic (the runner), and chart data parsing
(`reporting.run_data`).

## Modules

| Module | Role |
|---|---|
| `schedule_gui.py` | HTTP server and route table; `--preview`; idle timeout. Entry point (`make schedule-gui`) |
| `schedule_files.py` | Schedule names, row validation, saving and loading CSVs in `gui_schedules/` |
| `run_control.py` | Start, track, stop, dismiss and delete GUI runs; `LiveRunCache` for the Live page |
| `station_info.py` | Station identity from the hostname, equipment record and editor metadata |
| `gui_run_worker.py` | Detached process that runs one test and keeps its `status.json` current |
| `templates/` | `schedule_gui.html` (editor), `live.html`, `data.html` |
| `static/` | `run_pages.js`/`.css` shared by Live and Data, and vendored uPlot ([README](static/README.md)) |
| `gui_schedules/` | Shared schedule CSVs ([README](gui_schedules/README.md)) |

## Request flow

`ScheduleGuiHandler` matches each request against `GET_ROUTES` or
`POST_ROUTES` (a tuple of `Route(path, handler, ...)`) and calls the named
method.

```mermaid
flowchart LR
    browser([browser]) -->|"GET / POST"| handler["ScheduleGuiHandler<br/>route table"]
    handler -->|"/, /live, /data, /static/"| pages["templates/, static/"]
    handler -->|"/api/schedules, /api/validate, /api/save"| files["schedule_files"]
    handler -->|"/api/metadata"| info["station_info"]
    handler -->|"/api/preflight (NDJSON stream)"| preflight["station.hardware_preflight"]
    handler -->|"/api/wh-information"| whinfo["cta.wh_information"]
    handler -->|"/api/runs..."| control["run_control"]
    handler -->|"/api/live, /api/results..."| data["reporting.run_data,<br/>run_results"]
    control -->|"Popen, new session"| worker["gui_run_worker"]
```

| Route | Method | Purpose |
|---|---|---|
| `/`, `/live`, `/data` | GET | Pages |
| `/static/<file>` | GET | Static files |
| `/api/schedules`, `/api/schedules/<file>` | GET | List or load shared schedules |
| `/api/metadata` | GET | Station, equipment and editor choices |
| `/api/runs/current` | GET | Current GUI run status |
| `/api/live`, `/api/live/status` | GET | Live page data (`?cursor=` sends only new points) |
| `/api/results`, `/api/results/<run>/data`, `/api/results/<run>/files/<name>` | GET | Data page list, run data, downloads |
| `/api/validate`, `/api/save` | POST | Validate or save a schedule |
| `/api/preflight` | POST | Stream preflight checks as NDJSON lines |
| `/api/runs` | POST | Start a run (preflight must have passed in the last 5 minutes) |
| `/api/runs/current/stop`, `/dismiss`, `/delete-results` | POST | Stop, dismiss, or delete a stopped run's results |
| `/api/wh-information` | POST | Read CTA-2045 device information (Get WH Info) |

Locks keep preflight, Get WH Info and a running test from using the hardware
at the same time. `/api/live*` routes do not reset the 168-hour idle timer.
Saving a schedule clears its preflight pass.

## Run files

GUI runs live in `runtime_logs/gui_runs/` (git-ignored).

| File | Written by | Read by | Content |
|---|---|---|---|
| `current.json` | run_control | run_control | `{"run_id": ...}` of the current run |
| `<id>/schedule.csv` | run_control | worker, runner | Copy of the schedule, fixed for this run |
| `<id>/status.json` | run_control, then worker | GUI | State, times, messages, errors, result folder |
| `<id>/stop_requested.json` | run_control | worker | Present = stop; the worker sends SIGINT once |
| `<id>/runner_stage.json` | runner | worker | Stage, message and details, merged into `status.json` each second |
| `<id>/runner_progress.json` | runner | GUI | Schedule progress (every 5 s) |
| `<id>/runner.log`, `worker.log` | worker, run_control | people | Process output |

The runner finds `runner_stage.json` through the `CONFORMANCE_GUI_STAGE_PATH`
environment variable and writes `runner_progress.json` next to it. All JSON
files are replaced atomically.

```mermaid
stateDiagram-v2
    [*] --> launching: POST /api/runs
    launching --> initializing: worker started
    initializing --> running: runner started
    running --> finalizing: schedule done or stop
    finalizing --> generating_outputs
    generating_outputs --> publishing_results
    publishing_results --> completed
    finalizing --> stopped: after a stop request
    running --> stopping: Stop Test
    stopping --> finalizing
    running --> failed: runner error
```

`failed` can follow any active state. When the runner exits with an error,
the worker takes the message from the last `CONFORMANCE_TEST_ERROR` line in
`runner.log`.

## Preview mode

`--preview` (or `make schedule-gui-preview`) runs the GUI on any computer:

- POST `/api/preflight`, `/api/runs` and `/api/wh-information` return 403
  ("Disabled in preview mode").
- Schedules go to `runtime_logs/gui_preview/schedules/`, seeded once from
  `gui_schedules/`; run status goes to `runtime_logs/gui_preview/runs/`.
- The hostname defaults to `WH-station1` (`--hostname` changes it). The public
  equipment record is not refreshed.
- Every page gets a yellow "Preview mode" banner.
- The startup line is `SCHEDULE_GUI_PREVIEW hostname=...`, followed by the
  usual `SCHEDULE_GUI_READY http://host:port`.

The equipment panel shows "not configured" because the full record is in
`saved_data/private/equipment/`, which exists only on the Pis.

Other options: `--host`, `--port`, `--idle-timeout-hours`, `--run-directory`,
`--schedule-directory`.
