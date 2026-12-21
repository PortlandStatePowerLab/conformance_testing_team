# Pre-redesign cleanup: handoff

Status as of 2026-12-20. This file is for whoever (human or agent) continues
the cleanup. Delete it once the cleanup has landed on `main`.

## Goal

Clean up the project before the GUI scheduler is redesigned into a
Blockly-style block editor with a live interpreter. The redesign itself is
**not** part of this work. The original task list from Jeremy:

| # | Task | Status |
|---|---|---|
| 1 | Update the block diagram (claude.ai artifact "Station Software Map") | Not started. Wait until the code structure is final |
| 2 | Split README into a user README and a developer README, plus per-part READMEs with a table of contents and diagrams (Mermaid renders on GitHub) | Not started. Wait until the code structure is final |
| 3 | Split long functions | Partly done on the refactor branches (see below) |
| 4 | Coding best practices | Partly done (imports, packaging, the branches below) |
| 5 | Combine or split files and reorganize directories | Done on `cleanup/pre-redesign`. The runner split was reverted (see below) |
| 6 | Dependency file | Done: `pyproject.toml` and `requirements.txt` |
| 7 | Docstrings for files and functions | Partly done on the refactor branches |
| 8 | Efficiency and readability refactors | Partly done on the refactor branches |
| 9 | View the GUI locally without SSH | Done on `refactor/gui`, not merged yet |
| 10 | Edit tests as needed | Ongoing. Characterization tests were added on each branch |

## Decisions Jeremy made (don't revisit without asking him)

- **Behavior-preserving only.** Keep the same processes, CLI flags, files
  written, CSV columns and stdout lines. Many stdout lines are protocols that
  another process parses (for example `WATER_DRAW_TEMP_ARMED {json}`,
  `SCHEDULE_GUI_READY`, `GIT_PUBLISH_*`). Architecture changes (removing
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

| Branch | Based on | Contents | State |
|---|---|---|---|
| `cleanup/pre-redesign` | `main` (29484f6) | The integration branch: merges of `fhr-one-hour-end` and `update_orchestrator` (as of 7bebeaa), the reorg commits, and the revert of the runner split (25c3fcb) | 401 tests pass |
| `refactor/hardware` | 2a09549 | Water-draw monitor `run_draw` split into session, sampling and stop rules; power monitor loop split; ACS37800 calibration split and driver dedupe; characterization tests. The last commit is **WIP** (calibration_tools refactor plus a new `calibration_tools/calibration_session.py`) | 438 tests pass, including the WIP |
| `refactor/plots` | 2a09549 | **Only a WIP commit**: new `plots/plot_common.py` and `reporting/run_files.py`; edits to `phase_summary_plot.py`, `run_plot.py` and `run_plot_water.py` | 401 tests pass. **Pixel-identical output NOT yet verified** |
| `refactor/gui` | 2a09549 | Request route table in `schedule_gui.py`; `--preview` / `--hostname` flags and `make schedule-gui-preview`; station_info and xlsx-importer splits. Its parser and compiler changes were reverted (8a9540c) | 443 tests pass. Preview smoke-tested |
| `refactor/runner` | 2a09549 | **Parked.** Characterization tests for the runner loop and CLI (06a977d) plus WIP that starts a `runtime/run_state.py` | Not verified. Resume after Jeff's branch lands |

The refactor branches are based on 2a09549, which still contains the runner
split. `cleanup/pre-redesign` has since reverted that split (25c3fcb). When
merging, check that no branch modifies files that the revert removed:
`runtime/processes.py`, `runtime/progress.py`, `runtime/run_folder.py`,
`runtime/result_publishing.py`, `runtime/cut_in_tracker.py`,
`cta/cta_event_log.py` and `reporting/final_outputs.py`. Only
`refactor/runner` should touch them.

Worktrees for these branches were created under a temporary scratchpad
directory, which may be gone. If so, run `git worktree prune` and re-create
them with `git worktree add <dir> refactor/<name>`. Do **not** rely on
automatic worktree creation for subagents: it branches from `main`, not from
the current branch.

## Next steps, in order

1. **Finish `refactor/plots`.** Build a golden-output check first: run every
   plot and report generator on the test fixtures using `cleanup/pre-redesign`,
   then compare PNGs by decoded pixels (`matplotlib.image.imread` +
   `numpy.array_equal`, not bytes) and XLSX by their unzipped XML. Then finish
   or redo the WIP. Remaining long functions: `event_timeline.build_event_timeline`,
   `run_plot.plot_run`, `phase_summary_plot.plot_phase_summary`,
   `run_comparison_plot.plot_run_comparison`, `water_draw_temperature.build_figure`,
   and the paper overlay plots. Shared CSV and timestamp helpers may only
   replace readers whose semantics are identical.
2. **Finish `refactor/hardware`.** Verify the WIP calibration_tools commit:
   the interactive prompts must have the same text and order, and the tests
   must cover each `run()` flow. Squash or reword the WIP commit.
3. **`refactor/gui` follow-ups.** The preview shows "equipment information not
   configured" because full equipment records live in the git-ignored
   `saved_data/private/equipment/` on the Pis (Jeff's 5e0820f). Consider having
   `--preview` fall back to the tracked `saved_data/equipment/WH-stationN.json`.
   Ask Jeremy first, because those files deliberately omit private fields.
4. **Merge** `refactor/hardware`, `refactor/plots` and `refactor/gui` into
   `cleanup/pre-redesign` with `--no-ff`, run the full suite, and run
   `make validate`, `make report` and `make all_plots` on a fixture.
5. **Docs (tasks 2 and 1).** Rewrite `README.md` to be user-facing only
   (running tests, make targets, the GUI, preview mode). Add a developer README,
   e.g. `docs/DEVELOPER.md` or `README.dev.md` (ask Jeremy which name), with an
   architecture overview, a Mermaid version of the block diagram, and a table
   of contents linking to per-package READMEs. Existing package READMEs: adc,
   cold_water, commands, runtime, sensors, station, valve, gui/gui_schedules,
   gui/static, plots/paper, saved_data/equipment, tests. Then update the
   artifact "Station Software Map" (claude.ai, owned by Jeremy) to match. Its
   "601 lines" label is stale, and draw recovery and FHR logic now live in the
   runner loop.
6. **After Jeff's `update_orchestrator` lands on main:** merge main into
   `cleanup/pre-redesign`. The expected small conflicts are runner imports
   (his side still has try/except import fallbacks; keep absolute imports), a
   power-reading loop next to his `recording.check_log()` call (keep both), and
   `CTA_COMMAND_EVENTS` / `ORCHESTRATOR_WATER_EVENTS` in conformance_report
   (union of both sides; check with tests). Then redo the runner split (the
   module map is in reverted commit 8345bd3) and resume `refactor/runner`, and
   redo the schedule_parser and schedule_compiler splits (originally 656aa63
   and 60395ae on `refactor/gui`).
7. Land on `main`. This needs Jeremy's go-ahead, and he should coordinate the
   timing with Jeff.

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
