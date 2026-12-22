"""Paper overlays with the original run colors and filled power/flow series."""

import argparse
from pathlib import Path
from matplotlib.ticker import MaxNLocator

from software.plots.paper.paper_style import (
    compact_clock_labels,
    draw_phase_bands,
    draw_state_band,
    equipment_name,
    paper_figure,
    save_paper,
    style_axis,
    visible_state_reports,
)
from software.plots.run_plot import load_run_plot_data, _without_startup_spikes, run_window
from software.plots.run_plot_water import WATER_COLOR, load_water_flow, _is_wh4
from software.plots.state_verification_plot import load_verification_data
from software.plots.time_axis import apply_even_clock_ticks
from software.plots.generate_temperature_power_water_plot import load_hot_temperature

SERIES = ("power", "flow", "power_water", "temperature_power_water", "temperature_power", "flow_power")
TEMPERATURE_SERIES = {"temperature_power_water", "temperature_power"}
POWER_SECONDARY_SERIES = {"power", "power_water", "temperature_power_water", "temperature_power", "flow_power"}
EXTRA_FLOW_AXIS_SERIES = {"power_water", "temperature_power_water"}
OUTPUT_STEMS = {
    "power": "paper_energy_take_power",
    "flow": "paper_energy_take_flow",
    "power_water": "paper_energy_take_power_water_overlay",
    "temperature_power": "paper_temperature_power",
    "flow_power": "paper_flow_power",
    "temperature_power_water": "paper_temperature_power_water_overlay",
}
FLOW_LABEL = "Flow (gal/min)"
# Value axes extend this fraction above the largest plotted value.
VALUE_HEADROOM = 1.12


def _no_water_note(axis):
    axis.text(.5, .95, "No water-draw data", transform=axis.transAxes,
              ha="center", va="top", fontsize=8)


def _draw_primary(energy, series, directory, data, shift):
    """Plot the left-axis series; return (values, label, color, temperatures)."""
    temperature_values = []
    primary_label, primary_color = "EnergyTake (kWh)", "green"
    primary_values = [s.value / 1000 for s in data.energy]
    if series in TEMPERATURE_SERIES:
        temperatures = load_hot_temperature(directory)
        if not temperatures:
            raise ValueError("no valid hot-water temperature samples found")
        for samples in temperatures:
            energy.plot([shift(t) for t, _ in samples], [v for _, v in samples],
                        color="green", linewidth=.9, zorder=3)
            temperature_values.extend(v for _, v in samples)
        primary_label = "Hot Water Temp. (°F)"
    elif series == "flow_power":
        water = load_water_flow(directory)
        primary_values = [v for _, v in water]
        primary_label, primary_color = FLOW_LABEL, WATER_COLOR
        times = [shift(t) for t, _ in water]
        energy.plot(times, primary_values, color=primary_color, linewidth=.7, alpha=.8)
        energy.fill_between(times, primary_values, color=primary_color, alpha=.09)
        if not water:
            _no_water_note(energy)
    else:
        energy.plot([shift(s.timestamp) for s in data.energy], [s.value / 1000 for s in data.energy],
                    color="green", linewidth=.9, zorder=3)
    return primary_values, primary_label, primary_color, temperature_values


def _draw_secondary(other, series, directory, data, shift):
    """Plot the filled right-axis series (power or flow); return (values, label, color)."""
    if series in POWER_SECONDARY_SERIES:
        samples = _without_startup_spikes(data.power)
        times = [shift(s.timestamp) for s in samples]
        values = [s.value / 1000 for s in samples]
        color, label, alpha = "red", "Power (kW)", .18
    else:
        water = load_water_flow(directory)
        times = [shift(t) for t, _ in water]
        values = [v for _, v in water]
        color, label, alpha = WATER_COLOR, FLOW_LABEL, .09
        if not water:
            _no_water_note(other)
    other.plot(times, values, color=color, linewidth=.7, alpha=.8)
    other.fill_between(times, values, color=color, alpha=alpha)
    return values, label, color


def _style_value_axes(energy, other, primary, secondary, temperature_values):
    """Color, scale, and tick the two value axes."""
    primary_values, primary_label, primary_color = primary
    values, label, color = secondary
    for axis, text, tint in [(energy, primary_label, primary_color), (other, label, color)]:
        axis.set_ylabel(text, color=tint, fontsize=9)
        style_axis(axis)
        axis.yaxis.set_major_locator(MaxNLocator(nbins=4, min_n_ticks=4))
        axis.tick_params(axis="y", colors=tint)
    energy.set_ylim(0, max(.1, max(primary_values, default=0) * VALUE_HEADROOM))
    if temperature_values:
        margin = max(2, (max(temperature_values) - min(temperature_values)) * .12)
        energy.set_ylim(min(temperature_values) - margin, max(temperature_values) + margin)
    other.set_ylim(0, max(.1, max(values, default=0) * VALUE_HEADROOM))
    for axis in (energy, other):
        lower, upper = axis.get_ylim()
        axis.set_yticks([tick for tick in axis.get_yticks()
                         if lower < tick <= upper])
    other.grid(False)


def _add_flow_axis(energy, directory, shift):
    """Add a third, offset axis with filled water flow."""
    flow_axis = energy.twinx()
    flow_axis.spines["right"].set_position(("outward", 38))
    water = load_water_flow(directory)
    flow_times = [shift(t) for t, _ in water]
    flow_values = [v for _, v in water]
    flow_axis.plot(flow_times, flow_values, color=WATER_COLOR, linewidth=.7, alpha=.8)
    flow_axis.fill_between(flow_times, flow_values, color=WATER_COLOR, alpha=.09)
    flow_axis.set_ylabel(FLOW_LABEL, fontsize=9, color=WATER_COLOR)
    style_axis(flow_axis)
    flow_axis.yaxis.set_major_locator(MaxNLocator(nbins=4, min_n_ticks=4))
    flow_axis.set_ylim(0, max(.1, max(flow_values, default=0) * VALUE_HEADROOM))
    upper = flow_axis.get_ylim()[1]
    flow_axis.set_yticks([t for t in flow_axis.get_yticks() if 0 < t <= upper])
    flow_axis.tick_params(axis="y", colors=WATER_COLOR)
    flow_axis.grid(False)
    if not water:
        _no_water_note(flow_axis)


def _finish_layout(figure, axes, display, display_end, directory):
    """Style the bands, apply the three-tick clock axis, and title the figure."""
    command, energy, state = axes
    for axis in [command, state]:
        axis.set_yticks([])
        axis.set_ylim(0, 1)
        for spine in axis.spines.values():
            spine.set_linewidth(.5)
    state.set_ylabel("Op\nState", fontsize=8, rotation=0, va="center", ha="right")
    state.yaxis.set_label_coords(-.06, .5)
    state.set_xlim(display, display_end)
    apply_even_clock_ticks(state, display, display_end, count=3)
    compact_clock_labels(state)
    for axis in [command, energy, state]:
        axis.tick_params(axis="x", labelsize=8, labelbottom=axis is state, bottom=axis is state)
    figure.suptitle(equipment_name(directory), fontsize=10, y=.98)
    figure.subplots_adjust(left=.20, right=.80, top=.89, bottom=.10)


def plot_paper_overlay(run_directory, *, series="power", width=3.5, height=2.8):
    """Build a command band, overlaid value panel, and Op State band.

    ``series`` picks the overlaid data; see ``SERIES``.
    """
    if series not in SERIES:
        raise ValueError("unknown overlay series")
    directory = Path(run_directory)
    data = load_run_plot_data(directory)
    verification = load_verification_data(directory)
    window = run_window(directory, data)
    start, end, shift = window.actual_start, window.actual_end, window.shift
    figure = paper_figure(width, height)
    command, energy, state = figure.subplots(
        3, 1, sharex=True, gridspec_kw={"height_ratios": [.12, 1, .12], "hspace": .05})
    other = energy.twinx()
    draw_phase_bands(verification.phases, start, end, shift, command, [energy],
                     header_fill="facecolor", rejected_suffix=" (rejected)", clip_labels=True)
    primary_values, primary_label, primary_color, temperature_values = _draw_primary(
        energy, series, directory, data, shift)
    secondary = _draw_secondary(other, series, directory, data, shift)
    _style_value_axes(energy, other, (primary_values, primary_label, primary_color),
                      secondary, temperature_values)
    if series in EXTRA_FLOW_AXIS_SERIES:
        _add_flow_axis(energy, directory, shift)
    reports = visible_state_reports(verification, start, end,
                                    drop_isolated_state5=not _is_wh4(directory))
    draw_state_band(state, reports, verification, start, end, shift, dividers=True)
    _finish_layout(figure, (command, energy, state), window.display_start, shift(end), directory)
    return figure


def plot_paper_energy_take_power_water(run_directory, *, width=3.5, height=2.8):
    """Preview all three series overlaid, retaining fills and command colors."""
    return plot_paper_overlay(run_directory, series="power_water", width=width, height=height)


def main(series):
    """Command-line entry point shared by the single-series wrapper scripts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--output-directory", type=Path)
    parser.add_argument("--width", type=float, default=3.5)
    parser.add_argument("--height", type=float, default=2.8)
    args = parser.parse_args()
    figure = plot_paper_overlay(args.run_directory, series=series, width=args.width, height=args.height)
    stem = OUTPUT_STEMS[series]
    for path in save_paper(figure, args.run_directory, stem, args.output_directory):
        print(path)
