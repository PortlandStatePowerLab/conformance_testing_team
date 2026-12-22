# Scheduling

Turns a test schedule into validated `ScheduleEvent` rows and into the CSV
the CTA controller runs. The operator-facing rules are in
[docs/schedules.md](../../docs/schedules.md).

Not here: running the schedule (the [runner](../runtime/README.md)) or the
GUI editor ([gui](../gui/README.md), which calls `load_schedule` for every
validation).

## Modules

| Module | Role |
|---|---|
| `schedule_parser.py` | Parse and validate a canonical CSV into `ScheduleEvent`s; draw-type constants (`FHR_TEMP_DROP`, `FHR_FINAL`, `TEMP_DROP_TYPES`); CTA action codes and duration encoding; `controller_outside_comm_mode()`; `generate_cta_events()`. CLI: validate one CSV |
| `schedule_compiler.py` | Write the controller schedule (`time,command,argument,event_id,value,units,efficiency`) and a human preview CSV for a given test start |
| `xlsx_schedule_importer.py` | Read the workbook's XML directly (no openpyxl), validate, and replace the canonical CSV. CLI: `<workbook> <output_csv> [--sheet-name]` |

```mermaid
flowchart LR
    xlsx["conformance_test_schedule_main.xlsx"] -->|"xlsx_schedule_importer"| csv["canonical CSV"]
    editor["GUI editor"] -->|"schedule_files.save_schedule"| csv
    csv -->|"load_schedule"| events["ScheduleEvent list"]
    events -->|"generate_cta_events"| compiler["schedule_compiler"]
    compiler -->|"controller schedule.csv"| cta["cta2045_controller"]
    compiler -->|"cta_schedule_preview.csv"| run[("result folder")]
    events -->|"draws, Test End"| runner["runner main loop"]
```

## Canonical CSV

Columns (draw-capable form): `enabled, event_id, time_after_start, phase,
draw_type, event_type, action, event_duration_minutes, advanced_value,
advanced_units, expected_operational_states, target_volume_gal,
expected_flow_gpm, temp_drop_f, max_draw_minutes, notes`, plus the optional
`advanced_efficiency` and `automatic_outside_communication`. An older form
without `draw_type`, `temp_drop_f` and `max_draw_minutes` is still accepted.

`event_type` is `cta`, `water_draw` or `test`. Draw types are `volume`,
`cut-in`, `temp drop`, `fhr temp drop` and `fhr final`. `TBD` start times
make a row `dependent_end`: it starts when the runner releases it.

## Notes

- Basic DR durations encode to a CTA duration byte; `represented_duration_seconds`
  in the preview shows the rounded-up value.
- `controller_outside_comm_mode(events, disable_heartbeat)` returns `auto` or
  `manual` for the controller's `--outside-comm` flag.
- The default workbook and canonical CSV are in `software/schedules/`. Shared
  GUI schedules are in `software/gui/gui_schedules/`.
- `schedule_parser.py` and `schedule_compiler.py` are long; their split was
  reverted until an open branch lands (see `REFACTOR_HANDOFF.md`).
