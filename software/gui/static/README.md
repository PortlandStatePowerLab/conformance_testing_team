# Vendored browser files

Served by the schedule GUI at `/static/<file>` so the Live and Data pages work
without internet access through the station SSH tunnel.

| File | Source |
|---|---|
| `uplot-1.6.32.iife.min.js`, `uplot-1.6.32.min.css` | uPlot 1.6.32 (`dist/uPlot.iife.min.js`, `dist/uPlot.min.css`) from https://registry.npmjs.org/uplot/-/uplot-1.6.32.tgz |
| `UPLOT_LICENSE` | MIT licence from the same package |

Package integrity (npm `dist.integrity`):
`sha512-KIMVnG68zvu5XXUbC4LQEPnhwOxBuLyW1AHtpm6IKTXImkbLgkMy+jabjLgSLMasNuGGzQm/ep3tOkyTxpiQIw==`

To upgrade, download the new package, verify its integrity against the npm
registry, replace both files with the new version number in their names, and
update the references in the page templates.
