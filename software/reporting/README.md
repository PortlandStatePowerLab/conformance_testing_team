# Reporting

Reads a finished or growing result folder and turns it into a workbook, an
event timeline, and the data behind the GUI's Live and Data pages. Reporting
code only reads run files; it never touches hardware.

Not here: the PNG run plots ([plots](../plots/README.md)).

## Modules

| Module | Role |
|---|---|
| `conformance_report.py` | Build `conformance_test_report.xlsx` (Event Timeline, Device Information, Master Schedule, Commodity Summary) by writing the XLSX XML directly. CLI: `make report RUN_DIRECTORY=...` |
| `event_timeline.py` | Command-relative CTA, power, commodity and water-draw timeline: `event_timeline.png` and `event_timeline.csv`. CLI: `python3 -m software.reporting.event_timeline <run>` |
| `fhr_release_check.py` | After-the-fact check of the FHR 125 ± 5 °F assumption: peak outlet temperature in the first 60 s of a draw, in range 120-130 °F |
| `run_data.py` | `RunData`: chartable series and statistics from one run, read incrementally (Live page) or whole (Data page) |
| `run_files.py` | Shared low-level run-folder readers: standard file names, CSV rows, ISO timestamps, finite numbers |
| `run_results.py` | List saved runs for the Data page and resolve downloadable files (`.png`, `.csv`, `.xlsx`) safely |

```mermaid
flowchart LR
    run[("result folder<br/>power.csv, cta_*.csv,<br/>water_draw_N.csv/.log,<br/>orchestrator_events.csv")]
    run -->|"at run end / make report"| report["conformance_report"]
    run -->|"at run end / make all_plots"| timeline["event_timeline"]
    run -->|"incremental"| rundata["run_data.RunData"]
    run -->|"list folders"| results["run_results"]
    report -->|"xlsx"| run
    timeline -->|"png + csv"| run
    rundata -->|"/api/live, /api/results/.../data"| gui["GUI pages"]
    results -->|"/api/results"| gui
```

## Notes

- A folder counts as a run if it has `orchestrator_events.csv`, `power.csv`
  or `cta_events.csv`.
- `run_data` treats commodity timestamps (no UTC offset) as Pacific wall-clock
  time. Water series contain gaps between draws so charts do not join them.
- The workbook's Device Information sheet applies the same field allowlist as
  the controller, also for older CSVs.
- `conformance_report.py` must not be edited until an open branch lands (see
  `REFACTOR_HANDOFF.md`).
