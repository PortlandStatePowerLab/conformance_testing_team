# Pre-redesign cleanup: handoff

Status as of 2026-12-22. This file is for whoever (human or agent) continues
the cleanup. Delete it once the cleanup has landed on `main`.

## Goal

Clean up the project before the GUI scheduler is redesigned into a
Blockly-style block editor with a live interpreter. The redesign itself is
**not** part of this work. The original task list from Jeremy:

| # | Task | Status |
|---|---|---|
| 1 | Update the block diagram (claude.ai artifact "Station Software Map") | Done 2026-12-22 for the current state. Update again after the runner split |
| 2 | Split README into a user README and a developer README, plus per-part READMEs with a table of contents and diagrams | Done: `README.md` (operators), `DEVELOPER.md` (architecture + table of contents), `docs/schedules.md`, a README per package with Mermaid diagrams |
| 3 | Split long functions | Done everywhere except Jeff's files (listed below) |
| 4 | Coding best practices | Done everywhere except Jeff's files |
| 5 | Combine or split files and reorganize directories | Done. The runner split was reverted and waits for Jeff's branch |
| 6 | Dependency file | Done: `pyproject.toml` and `requirements.txt` |
| 7 | Docstrings for files and functions | Done everywhere except Jeff's files |
| 8 | Efficiency and readability refactors | Done everywhere except Jeff's files |
| 9 | View the GUI locally without SSH | Done: `make schedule-gui-preview` / `--preview` |
| 10 | Edit tests as needed | Done: 401 -> 503 tests, characterization tests on every refactored area |

What is left is the work blocked on Jeff's `update_orchestrator` branch, plus
the open questions below.

## Decisions Jeremy made (don't revisit without asking him)

- **Behavior-preserving only.** Keep the same processes, CLI flags, files
  written, CSV columns and stdout lines. Many stdout lines are protocols that
  another process or the operator relies on (for example `SCHEDULE_GUI_READY`
  and `GIT_PUBLISH_*`; `WATER_DRAW_TEMP_ARMED` and `POWER_MONITOR_READY` are
  not parsed by code, but keep them anyway). Architecture changes (removing
  gui_run_worker, running draws in-process, a single status file, a separate
  publish step, CTA live mode) are deferred until someone can test on a station.
- **Only changes that can be verified locally.** No Pi, I2C, GPIO or SSH is
  needed to check them. Every restructured function needs a local test using
  hardware fakes (stub `smbus2` / `RPi.GPIO`). Don't change subprocess launch
  commands: the runner launches the power monitor by file path and that
  stays. If something can't be tested locally, leave it alone and flag it.
- **The package stays `software/` at the repo root.** No rename and no src/
  layout. `python -m software...` works without installing.
- **File-path launches must keep working.** Every entry-point module has one
  standard shim (`if __package__ in (None, ""): sys.path.insert(...)`).
  `tests/test_entry_points.py` checks `--help` both via `-m` and by file path.
- **Keep `diagnostics/`** as a top-level folder of hardware scripts.
- **Delete legacy code** rather than archiving it. This is already done.
- **Paper figures** go in `software/plots/paper/`. This is already done.
- **Untrack clutter:** calibration `.json.save` backups,
  `conformance_test_schedule_MY_COPY.xlsx`, and stale .gitignore lines. Already
  done. Leave `diagnostics/diagnostics_results/` (ACS37800 register snapshots
  from July 2026) where it is.
- **Jeff's `update_orchestrator` branch is still active.** Jeremy chose "option
  3": land everything except the runner refactor now, and do the runner split
  after Jeff's branch lands. Until then, do not edit these files at all (not
  even docstrings, since those create line conflicts):
  - `software/conformance_test_runner.py`
  - `software/reporting/conformance_report.py`
  - `software/plots/state_verification_plot.py`
  - `software/scheduling/schedule_parser.py`
  - `software/scheduling/schedule_compiler.py`
  - `software/station/hardware_preflight.py`
  - their tests

  For `software/gui/templates/schedule_gui.html` and `Makefile`, only add
  lines.

## Branches (all local, nothing pushed)

| Branch | Contents | State |
|---|---|---|
| `cleanup/pre-redesign` | The integration branch, based on `main` (29484f6): merges of `fhr-one-hour-end` and `update_orchestrator` (as of 7bebeaa), the reorg, the revert of the runner split (25c3fcb), and `--no-ff` merges of `refactor/gui`, `refactor/docs`, `refactor/hardware` and `refactor/plots` | 503 tests pass |
| `refactor/gui`, `refactor/docs`, `refactor/hardware`, `refactor/plots` | Fully merged into `cleanup/pre-redesign`. Can be deleted | - |
| `refactor/runner` | **Parked**, based on 2a09549. Characterization tests for the runner loop and CLI (06a977d) plus WIP that starts a `runtime/run_state.py` (66e66ed) | Not verified. Resume after Jeff's branch lands |

Verification done on `cleanup/pre-redesign` after the merges: the full suite,
and a golden-output harness that runs every plot, report, paper figure, final
output and CLI on synthetic runs and compares 365 files (PNG by decoded pixels,
XLSX by zip part, others by bytes). The output of 8570cd9 (before the plots
merge) and the merged branch is identical; the plots agent also showed the
plots branch identical to 2a09549. The harness lives in the session scratchpad
(`plots-golden/`), which may be gone; if needed again, rebuild it from the
description above. Reuse the same idea for the runner split.

## Open questions for Jeremy

1. Should `--preview` fall back to the tracked
   `saved_data/equipment/WH-stationN.json` (which omits private fields) when
   `saved_data/private/equipment/` doesn't exist? Today it shows "equipment
   information not configured".
2. Station hostname parsing exists in four variants (`station_identity`
   ignores case, `calibration_session` needs an exact match, preflight checks
   `\d+$`, plus `get_pi_number`). Merging them changes which hostnames are
   accepted. Recommendation: leave until the redesign.
3. Behavior quirks found but kept: calibration tools stop releasing hardware
   after the first cleanup failure (e.g. `adc.close` is skipped if
   `valve.cleanup` raises); `set_calibration` writes power keys in set order,
   so key order varies between runs. Fixing either changes behavior.

## Next steps, in order

1. **After Jeff's `update_orchestrator` lands on main:** merge main into
   `cleanup/pre-redesign`. Jeff's later commits (ff2414f, d203e17 and anything
   newer) touch the runner, conformance_report, state_verification_plot,
   schedule_parser, `README.md` and schedule_gui.html. Expected conflicts:
   - runner imports: his side still has try/except import fallbacks; keep
     absolute imports.
   - a power-reading loop next to his `recording.check_log()` call: keep both.
   - `CTA_COMMAND_EVENTS` / `ORCHESTRATOR_WATER_EVENTS` in conformance_report:
     union of both sides; check with tests.
   - `README.md`: it was rewritten. Port his README edits into the new
     locations; the docs agent's section map is below.
2. Redo the runner split (the module map is in reverted commit 8345bd3) and
   resume `refactor/runner`. Redo the schedule_parser and schedule_compiler
   splits (originally 656aa63 and 60395ae). Then let the frozen files use the
   shared helpers: `state_verification_plot` -> `plots/plot_common.py` and
   `run_plot._is_acknowledged`; `conformance_report` -> `reporting/run_files.py`.
   Update `software/runtime/README.md`, `DEVELOPER.md` and the artifact after.
3. Land on `main`. This needs Jeremy's go-ahead, and he should coordinate the
   timing with Jeff.

### README section map (old heading -> new location)

| Old heading | New location |
|---|---|
| Intro | `README.md` title paragraph |
| Steps to Open the SSH/HTTP GUI (+ tmux notes) | `README.md` "Open the GUI on a station" |
| Check serial trace coverage | `README.md` "Reading CTA command results" |
| Scheduled CTA command status | `README.md` "Reading CTA command results"; event-log details in `software/runtime/README.md` "Reading `cta_events.csv`" |
| Manually run a start a test schedule | Schedule rules: `docs/schedules.md`. Make/CLI/shutdown: `README.md` "Run a test from the command line". GUI: `README.md` "Run a test from the GUI". Results/publishing: `README.md` "Results" (internals in `software/runtime/README.md`) |
| FHR Temp Drop draws / FHR Final draw and the one-hour end | `docs/schedules.md` sections of the same names |
| Live and Data pages | `README.md` "Live and Data pages"; uPlot note in `software/gui/README.md` |

## How to test on Jeremy's laptop (NixOS)

pip-installed numpy can't load `libstdc++` here, so use nix:

    nix-shell -p 'python3.withPackages (ps: [ ps.matplotlib ps.smbus2 ])' \
      --run 'python3 -m unittest discover -s tests'

Without matplotlib and smbus2, about 60 tests fail on import. That's
expected: they are now declared dependencies. Also run
`python3 -m compileall -q software diagnostics tests`.

To find the longest functions:

    python3 - <<'EOF'
    import ast, subprocess
    out = []
    for f in subprocess.check_output(['git', 'ls-files', '*.py']).decode().split():
        tree = ast.parse(open(f, encoding='utf-8-sig').read())
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append((n.end_lineno - n.lineno + 1, f, n.lineno, n.name))
    for row in sorted(out, reverse=True)[:25]:
        print(*row)
    EOF

## Conventions for refactor commits

- Write characterization tests against the current code first and see them
  pass, then refactor and see them still pass.
- Keep it Python 3.9 compatible (the Pis run 3.9): use
  `from __future__ import annotations`, no `match`, and no runtime `X | Y`.
- Docstrings: a short module docstring saying what the module is responsible
  for. Google-style docstrings on public functions.
- Aim for functions under about 50 lines. Keep the public names that other
  areas import; grep before renaming anything.
- One logical change per commit. End each message with:
  `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`
- Commit locally only. Never push without Jeremy's go-ahead.
