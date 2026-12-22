# Saved data

Station records and results. Some folders are tracked; others exist only on
the Pis.

| Path | Tracked | Content |
|---|---|---|
| `calibration/WH-station<n>.json` | yes | Public sensor and power calibration for each station (heater identity replaced by `equipment_id`). Written by [calibration_tools](../software/calibration_tools/README.md) |
| `calibration/*.json.save` | no | Previous calibration, one backup per station |
| `equipment/WH-station<n>.json` | yes | Generated public equipment records. See [equipment/README.md](equipment/README.md) |
| `private/equipment/` | no | Full equipment records, the source of truth (Pis only) |
| `private/cta_information/` | no | Full CTA device-information CSVs per run |
| `conformance_runs/` | no | Result folders `WH-<n>/<run>/`. A separate Git repository that the runner commits and pushes to |
| `comparisons.json` | yes | Named run groups for `plots/run_comparison_plot.py` |
| `comparison_plots/` | yes | Saved comparison figures (`old_plots/` holds earlier versions) |

Standalone monitor runs without an output path also write here, for example
`power_data_<time>.csv` from `wh_power_monitor.py`.

Never commit anything from `private/`. A fresh clone has no private records;
provision them from a trusted backup (see [equipment/README.md](equipment/README.md#updating-existing-pis)).
