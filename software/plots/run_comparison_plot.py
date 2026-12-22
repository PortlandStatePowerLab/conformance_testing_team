#!/usr/bin/env python3
"""Compare baseline-relative EnergyTake and real power across compatible runs."""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
import sys

import matplotlib.dates as mdates
from matplotlib.figure import Figure

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root

from software.station.equipment_metadata import equipment_title_line
from software.plots.measurement_time_range import measurement_end_timestamp
from software.plots.phase_summary_plot import summarize_run_phases
from software.plots.plot_common import PHASE_COLORS, UNKNOWN_PHASE_COLOR, finish_figure, new_figure
from software.plots.run_plot import (
    ADVANCED_ENERGY_COLUMN,
    RunPlotData,
    _duck_curve_display_start,
    _shift,
    _without_startup_spikes,
    load_run_plot_data,
)
from software.plots.state_verification_plot import ExpectedPhase, load_verification_data


PLOT_FILENAME = "energy_take_comparison.png"
DEFAULT_COMPARISON_FILE = Path(__file__).resolve().parents[2] / "saved_data" / "comparisons.json"
COMPARISON_PLOT_DIRECTORY = "comparison_plots"
FIGURE_SIZE = (13, 8)
DEFAULT_TIMING_TOLERANCE_SECONDS = 120
DEFAULT_GRACE_SECONDS = 60
# Runs are drawn on a common dummy date so different run days share one axis.
ALIGNED_DATE = {"year": 2000, "month": 1, "day": 1}
RUN_COLORS = ["#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#17becf"]


@dataclass(frozen=True)
class ComparisonRun:
    """One run's plot data, phases, and legend label in a comparison."""

    directory: Path
    label: str
    plot_data: RunPlotData
    phases: tuple[ExpectedPhase, ...]
    state_failure: bool


def load_named_comparison(
    comparison_file: Path | str,
    name: str,
) -> tuple[Path, ...]:
    """Load one named folder collection, resolving paths relative to its JSON."""
    path = Path(comparison_file).resolve()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"comparison file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid comparison JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError("comparison JSON must be an object")
    comparisons = value.get("comparisons", value)
    if not isinstance(comparisons, dict):
        raise ValueError("comparisons must be a JSON object")
    if name not in comparisons:
        available = ", ".join(sorted(str(item) for item in comparisons))
        raise ValueError(f"comparison {name!r} not found; available: {available}")
    entries = comparisons[name]
    if not isinstance(entries, list) or len(entries) < 2 or not all(
        isinstance(entry, str) and entry.strip() for entry in entries
    ):
        raise ValueError(f"comparison {name!r} must contain at least two folder paths")
    raw_root = value.get("data_root", ".")
    if not isinstance(raw_root, str) or not raw_root.strip():
        raise ValueError("data_root must be a nonempty path string")
    root = (path.parent / raw_root).resolve()
    directories = tuple((root / entry).resolve() for entry in entries)
    missing = [str(directory) for directory in directories if not directory.is_dir()]
    if missing:
        raise ValueError("comparison folders not found: " + "; ".join(missing))
    return directories


def comparison_names(comparison_file: Path | str) -> tuple[str, ...]:
    """Return the sorted names of the comparisons configured in the JSON file."""
    path = Path(comparison_file).resolve()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read comparison file {path}: {exc}") from exc
    comparisons = value.get("comparisons", value) if isinstance(value, dict) else None
    if not isinstance(comparisons, dict):
        raise ValueError("comparisons must be a JSON object")
    return tuple(sorted(str(name) for name in comparisons))


def default_named_output(comparison_file: Path | str, name: str) -> Path:
    """Return the standard output path for a configured comparison."""
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_")
    if not safe_name:
        raise ValueError("comparison name cannot produce an empty output filename")
    return (
        Path(comparison_file).resolve().parent
        / COMPARISON_PLOT_DIRECTORY
        / f"{safe_name}_comparison.png"
    )


def _base_label(directory: Path) -> str:
    """Return "<heater> — <run date>" (or the folder name when it has no date)."""
    heater = equipment_title_line(directory) or directory.parent.name
    match = re.search(r"(\d{4})_(\d{2})_(\d{2})_(\d{6})", directory.name)
    if match:
        date = f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
        return f"{heater} — {date}"
    return f"{heater} — {directory.name}"


def _comparison_runs(run_directories: tuple[Path | str, ...], grace_seconds: float) -> tuple[ComparisonRun, ...]:
    """Load every run; labels shared by several runs gain the run's start time."""
    if len(run_directories) < 2:
        raise ValueError("at least two run directories are required")
    preliminary = []
    for value in run_directories:
        directory = Path(value).resolve()
        verification = load_verification_data(directory)
        summaries = summarize_run_phases(directory, grace_seconds=grace_seconds)
        preliminary.append(
            ComparisonRun(
                directory,
                _base_label(directory),
                load_run_plot_data(directory),
                verification.phases,
                any(summary.state_result == "Fail" for summary in summaries),
            )
        )
    counts = Counter(item.label for item in preliminary)
    result = []
    for item in preliminary:
        label = item.label
        if counts[label] > 1:
            match = re.search(r"_(\d{6})_(?:PDT|PST)$", item.directory.name)
            if match:
                raw = match.group(1)
                label += f" {raw[:2]}:{raw[2:4]}:{raw[4:]}"
        result.append(ComparisonRun(item.directory, label, item.plot_data, item.phases, item.state_failure))
    return tuple(result)


def _validate_compatible(runs: tuple[ComparisonRun, ...], tolerance_seconds: float) -> None:
    """Require every run to share the first run's phase sequence and timing.

    Raises:
        ValueError: naming the first incompatible run.
    """
    reference = runs[0]
    reference_names = tuple(phase.name for phase in reference.phases)
    reference_start = reference.phases[0].timestamp
    reference_offsets = tuple((phase.timestamp - reference_start).total_seconds() for phase in reference.phases)
    for run in runs[1:]:
        names = tuple(phase.name for phase in run.phases)
        if names != reference_names:
            raise ValueError(
                f"incompatible phase sequence in {run.directory.name}: {names}; expected {reference_names}"
            )
        start = run.phases[0].timestamp
        offsets = tuple((phase.timestamp - start).total_seconds() for phase in run.phases)
        for index, (actual, expected) in enumerate(zip(offsets, reference_offsets)):
            if abs(actual - expected) > tolerance_seconds:
                raise ValueError(
                    f"incompatible phase timing in {run.directory.name} at {names[index]}: "
                    f"offset differs by {abs(actual - expected):.1f} seconds"
                )


def _run_label(run: ComparisonRun, mixed_energy_columns: bool) -> str:
    """Return a run's legend label, flagging state failures and energy kind."""
    label = run.label + (" (state failure)" if run.state_failure else "")
    if mixed_energy_columns:
        kind = (
            "advanced EnergyTake"
            if run.plot_data.energy_column == ADVANCED_ENERGY_COLUMN
            else "regular EnergyTake"
        )
        label += f" [{kind}]"
    return label


def _plot_run_series(energy_axis, power_axis, runs, display_start: datetime) -> None:
    """Plot each run's baseline-relative EnergyTake and power, aligned on its first phase."""
    mixed_energy_columns = len({run.plot_data.energy_column for run in runs}) > 1
    for index, run in enumerate(runs):
        color = RUN_COLORS[index % len(RUN_COLORS)]
        anchor = run.phases[0].timestamp
        energy_times = [_shift(sample.timestamp, anchor, display_start) for sample in run.plot_data.energy]
        baseline = run.plot_data.energy[0].value
        energy_values = [(sample.value - baseline) / 1000.0 for sample in run.plot_data.energy]
        power = _without_startup_spikes(run.plot_data.power)
        power_times = [_shift(sample.timestamp, anchor, display_start) for sample in power]
        power_values = [sample.value / 1000.0 for sample in power]
        label = _run_label(run, mixed_energy_columns)
        style = "--" if run.state_failure else "-"
        energy_axis.plot(energy_times, energy_values, color=color, linestyle=style, linewidth=1.7, label=label)
        power_axis.plot(power_times, power_values, color=color, linestyle=style, linewidth=1.2, label=label)


def _draw_reference_phases(phase_axis, reference: ComparisonRun, display_start: datetime,
                           display_end: datetime) -> None:
    """Shade and label the reference run's phases in the header strip."""
    reference_anchor = reference.phases[0].timestamp
    shifted_phases = tuple(
        ExpectedPhase(_shift(phase.timestamp, reference_anchor, display_start), phase.name, phase.expected_states)
        for phase in reference.phases
    )
    for index, phase in enumerate(shifted_phases):
        end = shifted_phases[index + 1].timestamp if index + 1 < len(shifted_phases) else display_end
        phase_axis.axvspan(phase.timestamp, end, color=PHASE_COLORS.get(phase.name, UNKNOWN_PHASE_COLOR))
        phase_axis.axvline(phase.timestamp, color="#666666", linewidth=0.8)
        midpoint = phase.timestamp + (end - phase.timestamp) / 2
        phase_axis.text(midpoint, 0.5, phase.name, ha="center", va="center", fontweight="bold", fontsize=9, clip_on=True)


def _style_comparison_axes(figure, axes, display_start: datetime, display_end: datetime,
                           comparison_name: str | None) -> None:
    """Apply labels, limits, hourly ticks, and the title to the comparison axes."""
    phase_axis, energy_axis, power_axis = axes
    phase_axis.set_ylim(0, 1)
    phase_axis.set_yticks([])
    phase_axis.tick_params(axis="x", bottom=False, labelbottom=False)
    energy_axis.axhline(0, color="#444444", linewidth=0.9)
    energy_axis.set_ylabel("EnergyTake Change (kWh)")
    energy_axis.grid(True, alpha=0.3)
    energy_axis.legend(loc="best", fontsize=8)
    energy_axis.tick_params(axis="x", bottom=False, labelbottom=False)
    power_axis.set_ylim(bottom=0)
    power_axis.set_ylabel("Real Power (kW)")
    power_axis.set_xlabel("Duck-Curve Time (first acknowledged command aligned)")
    power_axis.grid(True, alpha=0.3)
    power_axis.xaxis.set_major_locator(mdates.HourLocator())
    power_axis.xaxis.set_major_formatter(mdates.DateFormatter("%I:%M %p"))
    power_axis.tick_params(axis="x", rotation=45)
    for axis in axes:
        axis.set_xlim(display_start, display_end)
    title = "EnergyTake and Real Power Comparison"
    if comparison_name:
        title = f"{comparison_name}\n{title}"
    figure.suptitle(title, fontsize=15, y=0.97)
    figure.subplots_adjust(left=0.09, right=0.98, bottom=0.12, top=0.9)


def plot_run_comparison(
    run_directories: tuple[Path | str, ...] | list[Path | str],
    *,
    scenario_start: time | None = None,
    timing_tolerance_seconds: float = DEFAULT_TIMING_TOLERANCE_SECONDS,
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
    output_path: Path | str | None = None,
    show: bool = False,
    comparison_name: str | None = None,
) -> tuple[Figure, Path | None]:
    """Plot compatible runs on acknowledged-command-aligned shared axes.

    Returns:
        The figure and the saved path (None when ``output_path`` is None).
    """
    if timing_tolerance_seconds < 0:
        raise ValueError("timing_tolerance_seconds cannot be negative")
    runs = _comparison_runs(tuple(run_directories), grace_seconds)
    _validate_compatible(runs, timing_tolerance_seconds)
    reference = runs[0]
    display_start = _duck_curve_display_start(
        reference.phases[0].timestamp, reference.phases, scenario_start=scenario_start
    ).replace(**ALIGNED_DATE)
    display_end = max(
        _shift(
            measurement_end_timestamp(run.directory, run.plot_data.energy[-1].timestamp, run.plot_data.power[-1].timestamp),
            run.phases[0].timestamp,
            display_start,
        )
        for run in runs
    )

    figure = new_figure(FIGURE_SIZE, show=show)
    grid = figure.add_gridspec(3, 1, height_ratios=(0.09, 1, 0.75), hspace=0.04)
    phase_axis = figure.add_subplot(grid[0])
    energy_axis = figure.add_subplot(grid[1], sharex=phase_axis)
    power_axis = figure.add_subplot(grid[2], sharex=phase_axis)
    _plot_run_series(energy_axis, power_axis, runs, display_start)
    _draw_reference_phases(phase_axis, reference, display_start, display_end)
    _style_comparison_axes(
        figure, (phase_axis, energy_axis, power_axis), display_start, display_end, comparison_name
    )
    return figure, finish_figure(figure, output_path, show=show)


def _resolve_runs_and_output(args) -> tuple:
    """Return (run directories, output path) from positional folders or --comparison."""
    if args.comparison and args.run_directories:
        raise ValueError("use either --comparison or positional run folders, not both")
    if args.comparison:
        run_directories = load_named_comparison(args.comparison_file, args.comparison)
        output = args.output or default_named_output(args.comparison_file, args.comparison)
        return run_directories, output
    if len(args.run_directories) < 2:
        raise ValueError("provide at least two run folders or use --comparison NAME")
    return args.run_directories, args.output or Path(PLOT_FILENAME)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directories", nargs="*", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--comparison", help="named group from the comparison JSON")
    parser.add_argument(
        "--comparison-file",
        type=Path,
        default=DEFAULT_COMPARISON_FILE,
        help=f"comparison JSON (default: {DEFAULT_COMPARISON_FILE})",
    )
    parser.add_argument("--list-comparisons", action="store_true")
    parser.add_argument(
        "--start",
        help="override automatic 9:10 PM event-end alignment with start time HH:MM",
    )
    parser.add_argument("--timing-tolerance-seconds", type=float, default=DEFAULT_TIMING_TOLERANCE_SECONDS)
    parser.add_argument("--grace-seconds", type=float, default=DEFAULT_GRACE_SECONDS)
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()
    try:
        if args.list_comparisons:
            for name in comparison_names(args.comparison_file):
                print(name)
            return 0
        run_directories, output = _resolve_runs_and_output(args)
        _, destination = plot_run_comparison(
            run_directories,
            scenario_start=time.fromisoformat(args.start) if args.start else None,
            timing_tolerance_seconds=args.timing_tolerance_seconds,
            grace_seconds=args.grace_seconds,
            output_path=output,
            show=args.show,
            comparison_name=args.comparison,
        )
    except (OSError, ValueError, csv.Error) as exc:
        parser.exit(1, f"RUN_COMPARISON_ERROR {type(exc).__name__}: {exc}\n")
    print(f"RUN_COMPARISON {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
