#!/usr/bin/env python3
"""Generate experimental EnergyTake/power plots with water flow overlays."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import matplotlib.dates as mdates


# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))  # repo root

from software.plots.run_plot import (  # noqa: E402
    RunWindow,
    load_run_plot_data,
    plot_run,
    run_window,
)
from software.plots.run_plot_water import (  # noqa: E402
    FLOW_STARTUP_SECONDS,
    STATUS_COLORS,
    WATER_COLOR,
    add_water_axis,
    draw_status_segments,
    drop_isolated_state5,
    insert_state_band_axis,
    load_water_flow,
    status_segments,
    style_state_band,
)
from software.plots.state_verification_plot import load_verification_data  # noqa: E402


OUTPUT_NAME = "energy_take_power_water.png"
# Fraction of the run a segment must span before its status is shown too.
STATUS_LABEL_MIN_FRACTION = 0.06


def _hourly_clock_ticks(axis, start, end) -> None:
    axis.xaxis.set_major_locator(mdates.HourLocator())
    axis.xaxis.set_major_formatter(mdates.DateFormatter("%I:%M %p"))


def add_operational_state_band(
    figure, directory: Path, actual_start, actual_end, display_start
):
    """Add a reported-state band colored by verification result.

    Unlike the standard plot, this experimental band also prints non-Pass
    statuses, ignores the cleanup end, and uses hourly ticks.
    """
    window = RunWindow(actual_start, actual_end, display_start)
    verification = load_verification_data(directory)
    phase_position = figure.axes[0].get_position()
    state_axis, new_main_position = insert_state_band_axis(figure, [figure.axes[3]])
    reports = [
        report
        for report in verification.reports
        if actual_start <= report.timestamp <= actual_end
    ]
    is_wh4_comparison = directory.name.startswith("WH-4_")
    if not is_wh4_comparison:
        reports = drop_isolated_state5(reports)
    segments = status_segments(reports, verification.phases, actual_start, actual_end)

    def label_for(name, status, fraction):
        state_name = "\n".join(name.split())
        show_status = status != "Pass" or is_wh4_comparison
        if fraction >= STATUS_LABEL_MIN_FRACTION and show_status:
            return f"{state_name}\n{status}"
        return state_name

    draw_status_segments(state_axis, segments, window, label_for)
    style_state_band(
        figure, state_axis, window, new_main_position, phase_position, _hourly_clock_ticks
    )
    return state_axis


def generate(directory: Path) -> Path:
    """Write energy_take_power_water.png into the run directory and return its path.

    Raises:
        ValueError: if the run has no valid water-draw samples.
    """
    window = run_window(directory, load_run_plot_data(directory))
    water = load_water_flow(directory)
    if not water:
        raise ValueError(f"no valid water-draw samples found in {directory}")

    figure, _ = plot_run(directory)
    figure.set_size_inches(13.5, 6.75)
    energy_axis = figure.axes[1]
    water_axis, _ = add_water_axis(figure, water, window, empty_note=False)
    water_line = water_axis.lines[0]

    handles, labels = energy_axis.get_legend_handles_labels()
    energy_axis.legend(handles + [water_line], labels + ["Water Draw"], loc="upper left")

    # Preserve readable margins for the offset water-flow scale.
    figure.subplots_adjust(left=0.09, right=0.845, bottom=0.19, top=0.86)
    add_operational_state_band(
        figure, directory, window.actual_start, window.actual_end, window.display_start
    )
    output = directory / OUTPUT_NAME
    figure.savefig(output, dpi=160, bbox_inches="tight")
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directories", type=Path, nargs="+")
    directories = parser.parse_args().run_directories
    for directory in directories:
        output = generate(directory)
        print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
