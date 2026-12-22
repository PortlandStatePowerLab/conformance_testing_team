#!/usr/bin/env python3
"""Plot EnergyTake, real power, water flow, and operational state for one run."""

from __future__ import annotations

import argparse
import csv
import statistics
from datetime import datetime, time, timedelta
from pathlib import Path
import sys
from typing import Callable, Sequence

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root

from software.plots.plot_common import STATUS_COLORS, finish_figure
from software.plots.run_plot import RunWindow, load_run_plot_data, plot_run, run_window
from software.plots.state_verification_plot import (
    StateReport,
    load_verification_data,
    verification_status,
)
from software.plots.time_axis import apply_clock_ticks
from software.reporting.run_files import read_timed_values, water_draw_csv_paths


PLOT_FILENAME = "energy_take_power_water.png"
WATER_COLOR = "#1677b8"
FIGURE_SIZE = (13.5, 6.75)
FLOW_STARTUP_SECONDS = 8.0
# Width of the window after startup whose median replaces the startup overshoot.
FLOW_SETTLING_WINDOW_SECONDS = 12.0
MINIMUM_POWER_AXIS_MAX_KW = 0.1
AXIS_HEADROOM_FRACTION = 0.18
STATE_BAND_HEIGHT = 0.085
STATE_BAND_GAP = 0.012
# State segments narrower than this fraction of the run are left unlabeled.
STATE_LABEL_MIN_FRACTION = 0.035
STATE_LABEL_LARGE_FRACTION = 0.06
SGD_ERROR_STATE = 5


def _settled_draw(draw: list[tuple[datetime, float]]) -> list[tuple[datetime, float]]:
    """Replace the valve-opening flow overshoot with the settled flow level."""
    started = draw[0][0]
    settled_values = [
        value
        for timestamp, value in draw
        if FLOW_STARTUP_SECONDS
        <= (timestamp - started).total_seconds()
        <= FLOW_STARTUP_SECONDS + FLOW_SETTLING_WINDOW_SECONDS
    ]
    if not settled_values:
        return draw
    settled_flow = statistics.median(settled_values)
    return [
        (timestamp, settled_flow)
        if (timestamp - started).total_seconds() < FLOW_STARTUP_SECONDS
        else (timestamp, value)
        for timestamp, value in draw
    ]


def load_water_flow(directory: Path) -> list[tuple[datetime, float]]:
    """Return flow samples with zero-flow boundaries around every draw."""
    samples = []
    for path in water_draw_csv_paths(directory):
        draw = read_timed_values(path, "flow_gpm")
        if not draw:
            continue
        draw = _settled_draw(sorted(draw))
        samples.append((draw[0][0] - timedelta(seconds=1), 0.0))
        samples.extend(draw)
        samples.append((draw[-1][0] + timedelta(seconds=1), 0.0))
    return sorted(samples)


def _is_wh4(directory: Path) -> bool:
    """Whether the run belongs to station WH-4 (whose brief SGD errors are kept)."""
    return directory.parent.name.upper().replace("_", "-") == "WH-4"


def drop_isolated_state5(reports: Sequence[StateReport]) -> list[StateReport]:
    """Remove single SGD-error reports sandwiched between two identical states."""
    filtered = []
    for index, report in enumerate(reports):
        previous = reports[index - 1] if index > 0 else None
        following = reports[index + 1] if index + 1 < len(reports) else None
        isolated_state_5 = (
            report.code == SGD_ERROR_STATE
            and previous is not None
            and following is not None
            and previous.code != SGD_ERROR_STATE
            and following.code != SGD_ERROR_STATE
            and (previous.code, previous.name) == (following.code, following.name)
        )
        if not isolated_state_5:
            filtered.append(report)
    return filtered


def status_segments(
    reports: Sequence[StateReport], phases, actual_start: datetime, actual_end: datetime
) -> list[list]:
    """Merge consecutive reports with equal (state name, status) into segments.

    Each segment is ``[start, end, (state name, status)]``; the last one ends
    at ``actual_end``.
    """
    segments: list[list] = []
    for report in reports:
        status = verification_status(report, phases)
        key = (report.name, status)
        if segments and segments[-1][2] == key:
            continue
        segments.append([max(report.timestamp, actual_start), actual_end, key])
        if len(segments) > 1:
            segments[-2][1] = report.timestamp
    return segments


def insert_state_band_axis(figure, overlay_axes):
    """Shrink the main panel from below and add a state-band axis in the freed space.

    Expects the run-plot axis order (phase strip, EnergyTake, power); every axis
    in ``overlay_axes`` is resized together with the main panel.
    """
    energy_axis = figure.axes[1]
    power_axis = figure.axes[2]
    main_position = energy_axis.get_position()
    band_bottom = main_position.y0
    new_main_bottom = band_bottom + STATE_BAND_HEIGHT + STATE_BAND_GAP
    new_main_position = [
        main_position.x0,
        new_main_bottom,
        main_position.width,
        main_position.y1 - new_main_bottom,
    ]
    energy_axis.set_position(new_main_position)
    power_axis.set_position(new_main_position)
    for axis in overlay_axes:
        axis.set_position(new_main_position)
    state_axis = figure.add_axes(
        [main_position.x0, band_bottom, main_position.width, STATE_BAND_HEIGHT],
        sharex=energy_axis,
    )
    state_axis.set_zorder(5)
    return state_axis, new_main_position


def draw_status_segments(
    state_axis,
    segments: Sequence[list],
    window,
    label_for: Callable[[str, str, float], str],
) -> None:
    """Shade and label verification segments; ``label_for(name, status, fraction)``."""
    total_seconds = max((window.actual_end - window.actual_start).total_seconds(), 1.0)
    for start, end, (name, status) in segments:
        shifted_start = window.shift(start)
        shifted_end = window.shift(end)
        state_axis.axvspan(shifted_start, shifted_end, color=STATUS_COLORS[status])
        state_axis.axvline(shifted_start, color="#777777", linewidth=0.65)
        fraction = (end - start).total_seconds() / total_seconds
        if fraction >= STATE_LABEL_MIN_FRACTION:
            midpoint = shifted_start + (shifted_end - shifted_start) / 2
            state_axis.text(
                midpoint,
                0.5,
                label_for(name, status, fraction),
                ha="center",
                va="center",
                fontsize=7 if fraction < STATE_LABEL_LARGE_FRACTION else 7.5,
                fontweight="bold" if status in {"Pass", "Fail"} else "normal",
                linespacing=0.9,
                clip_on=True,
            )


def style_state_band(figure, state_axis, window, new_main_position, phase_position,
                     apply_ticks: Callable) -> None:
    """Finish the state band and move the time axis from the main panel to it."""
    energy_axis = figure.axes[1]
    phase_axis = figure.axes[0]
    plot_end = window.display_end
    state_axis.set_xlim(window.display_start, plot_end)
    state_axis.set_ylim(0, 1)
    state_axis.set_yticks([])
    state_axis.set_ylabel(
        "Operational\nState", rotation=0, ha="right", va="center", labelpad=10
    )
    apply_ticks(state_axis, window.display_start, plot_end)
    state_axis.tick_params(axis="x", rotation=45)
    state_axis.set_xlabel("Duck-Curve Time")
    for spine in state_axis.spines.values():
        spine.set_color("#777777")
        spine.set_linewidth(0.8)

    energy_axis.tick_params(axis="x", bottom=False, labelbottom=False)
    energy_axis.set_xlabel("")
    # Keep the phase strip exactly aligned with the resized main panel.
    phase_axis.set_position(
        [new_main_position[0], phase_position.y0, new_main_position[2], phase_position.height]
    )


def _state_name_label(name: str, status: str, fraction: float) -> str:
    """Stack a state name one word per line."""
    return "\n".join(name.split())


def add_operational_state_band(
    figure, directory: Path, actual_start, actual_end, display_start
):
    """Add a reported-state band colored by verification result."""
    window = RunWindow(actual_start, actual_end, display_start)
    verification = load_verification_data(directory)
    phase_position = figure.axes[0].get_position()
    state_axis, new_main_position = insert_state_band_axis(figure, figure.axes[3:])
    reports = [
        report
        for report in verification.reports
        if actual_start <= report.timestamp <= actual_end
        and (
            verification.verification_end is None
            or report.timestamp < verification.verification_end
        )
    ]
    if not _is_wh4(directory):
        reports = drop_isolated_state5(reports)
    segments = status_segments(reports, verification.phases, actual_start, actual_end)
    draw_status_segments(state_axis, segments, window, _state_name_label)
    style_state_band(
        figure, state_axis, window, new_main_position, phase_position, apply_clock_ticks
    )
    return state_axis


def _legend_entries(axis):
    """Read legend entries through the cross-version Axes API."""
    return axis.get_legend_handles_labels()


def _upper_with_headroom(values, *, minimum: float = 0.0) -> float:
    """Return a zero-based axis maximum with room for the horizontal legend."""
    maximum = max((float(value) for value in values), default=0.0)
    return max(minimum, maximum * (1.0 + AXIS_HEADROOM_FRACTION))


def apply_run_layout(figure, directory, actual_start, actual_end, display_start,
                     *, water_axis=None, flow=()):
    """Apply the same scale, legend, and state band to both standard plots."""
    figure.set_size_inches(*FIGURE_SIZE)
    energy_axis, power_axis = figure.axes[1:3]
    energy_values = [value for line in energy_axis.lines for value in line.get_ydata()]
    power_values = [value for line in power_axis.lines for value in line.get_ydata()]
    energy_axis.set_ylim(0, _upper_with_headroom(energy_values, minimum=0.1))
    power_axis.set_ylim(0, _upper_with_headroom(power_values, minimum=MINIMUM_POWER_AXIS_MAX_KW))
    handles, labels = _legend_entries(energy_axis)
    power_handles, power_labels = _legend_entries(power_axis)
    handles += power_handles
    labels += power_labels
    if water_axis is not None:
        water_axis.set_ylim(0, _upper_with_headroom(flow, minimum=1.0))
        water_handles, water_labels = _legend_entries(water_axis)
        handles += water_handles
        labels += water_labels
    energy_axis.legend(handles=handles, labels=labels,
                       loc="upper center", ncol=3 if water_axis is not None else 2)
    figure.subplots_adjust(left=0.09, right=0.845 if water_axis is not None else 0.91,
                           bottom=0.19, top=0.86)
    add_operational_state_band(figure, directory, actual_start, actual_end, display_start)


def add_water_axis(figure, water, window, *, empty_note: bool = True):
    """Overlay water flow on an offset right-hand axis of a run plot.

    Returns:
        The water axis and the plotted flow values.
    """
    energy_axis = figure.axes[1]
    water_axis = energy_axis.twinx()
    water_axis.spines["right"].set_position(("outward", 62))
    times = [window.shift(timestamp) for timestamp, _ in water]
    flow = [value for _, value in water]
    water_axis.plot(
        times,
        flow,
        color=WATER_COLOR,
        linewidth=1.1,
        alpha=0.62,
        label="Water Draw",
        zorder=4,
    )
    water_axis.fill_between(times, flow, color=WATER_COLOR, alpha=0.09, zorder=3)
    water_axis.set_ylim(bottom=0)
    water_axis.set_ylabel("Water Flow (GPM)", color=WATER_COLOR)
    water_axis.tick_params(axis="y", colors=WATER_COLOR)
    if empty_note and not water:
        water_axis.text(
            0.99,
            0.03,
            "No water-draw data",
            transform=water_axis.transAxes,
            ha="right",
            va="bottom",
            fontsize=8,
            color=WATER_COLOR,
        )
    return water_axis, flow


def plot_run_with_water(
    run_directory: Path | str,
    *,
    scenario_start: time | None = None,
    output_path: Path | str | None = None,
    show: bool = False,
    suppress_startup_spikes: bool = True,
):
    """Create and optionally save the water-overlay run plot.

    Returns:
        The figure and the saved path (None when ``output_path`` is None).
    """
    directory = Path(run_directory).resolve()
    window = run_window(directory, load_run_plot_data(directory), scenario_start=scenario_start)
    water = load_water_flow(directory)

    figure, _ = plot_run(
        directory,
        scenario_start=scenario_start,
        suppress_startup_spikes=suppress_startup_spikes,
        annotate_heater_transitions=False,
        end_timestamp=window.actual_end,
        _standard_layout=False,
    )
    figure.set_size_inches(*FIGURE_SIZE)
    water_axis, flow = add_water_axis(figure, water, window)
    apply_run_layout(figure, directory, window.actual_start, window.actual_end,
                     window.display_start, water_axis=water_axis, flow=flow)
    return figure, finish_figure(figure, output_path, show=show)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--start", help="override automatic start time with HH:MM")
    parser.add_argument("--show", action="store_true")
    parser.add_argument("--include-startup-spikes", action="store_true")
    args = parser.parse_args()
    try:
        _, destination = plot_run_with_water(
            args.run_directory,
            scenario_start=time.fromisoformat(args.start) if args.start else None,
            output_path=args.output or args.run_directory / PLOT_FILENAME,
            show=args.show,
            suppress_startup_spikes=not args.include_startup_spikes,
        )
    except (OSError, ValueError, csv.Error) as exc:
        parser.exit(1, f"ENERGY_TAKE_WATER_PLOT_ERROR {type(exc).__name__}: {exc}\n")
    print(f"ENERGY_TAKE_WATER_PLOT {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
