# Plots

Matplotlib figures for one run or a group of runs. The runner makes most of
them automatically at the end of a run; each also has a CLI that takes a run
folder.

Not here: the event timeline and workbook ([reporting](../reporting/README.md)),
and the conference-paper figures, which are in [paper/](paper/README.md).

## Modules

| Module | Output | Made at run end |
|---|---|---|
| `run_plot.py` | `energy_take_power.png`: EnergyTake, real power, CTA phases | yes, when no draw recorded flow |
| `run_plot_water.py` | `energy_take_power_water.png`: adds water flow and OpState | yes, when a draw recorded flow |
| `generate_temperature_power_water_plot.py` | `temperature_power_water.png` (experimental) | yes, with flow and hot temperature |
| `water_draw_temperature.py` | `water_draw_temperature.png`: one panel per draw | yes, when draw data exist |
| `state_verification_plot.py` | `operational_state_verification.png`: commanded, expected and reported OpState | yes (`make verify_plot`) |
| `phase_summary_plot.py` | `phase_summary.png`: per-phase EnergyTake, power and verification | yes |
| `energy_take_change_plot.py` | `energy_take_change_power.png`: first-sample-relative EnergyTake | no |
| `run_comparison_plot.py` | `energy_take_comparison.png`: several runs, baseline-relative | no |
| `measurement_time_range.py` | Shared end time of recorded measurements | helper |
| `time_axis.py` | Duration-aware clock ticks | helper |
| `plot_common.py` | Figure creation, saving and the CTA phase palette | helper |

`make all_plots FOLDER=<run>` runs the state verification, phase summary,
water/power plots and the event timeline.

## Comparisons

`run_comparison_plot.py` reads named groups of runs from
`saved_data/comparisons.json` (`--comparison <name>`, `--list-comparisons`).
Its `data_root` points at a local copy of the results. Saved comparison
figures are in `saved_data/comparison_plots/`.

## Notes

- Plot modules import `run_plot` and `state_verification_plot` for shared
  loading and colors, so changes there affect most figures.
- Power plots suppress compressor start-up spikes; water flow has its own
  start-up treatment. Source data are never changed.
- `state_verification_plot.py` must not be edited until an open branch lands
  (see `REFACTOR_HANDOFF.md`).
