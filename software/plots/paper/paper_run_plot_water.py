"""Single-column EnergyTake, power, water and Op State panels; PDF + PNG."""

import argparse
from datetime import time
from pathlib import Path
import sys

from matplotlib.ticker import MaxNLocator

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))  # repo root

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

PRIMARY_SERIES = {"energy", "temperature"}


def _draw_primary(energy_axis, primary, directory, data, shifted):
    """Plot EnergyTake (stepped) or per-draw temperature; return the temperatures."""
    temperature_values = []
    if primary == "temperature":
        temperatures = load_hot_temperature(directory)
        if not temperatures:
            raise ValueError("no valid hot-water temperature samples found")
        for samples in temperatures:
            energy_axis.plot([shifted(t) for t, _ in samples], [v for _, v in samples],
                             color="green", linewidth=.8)
            temperature_values.extend(v for _, v in samples)
    else:
        energy_axis.step([shifted(s.timestamp) for s in data.energy],
                         [s.value / 1000 for s in data.energy], where="post", color="green", linewidth=.8)
    return temperature_values


def _draw_power_and_water(power_axis, water_axis, directory, data, shifted):
    """Plot stepped, filled power and filled water flow in their own panels."""
    power = _without_startup_spikes(data.power)
    power_axis.step([shifted(s.timestamp) for s in power], [s.value / 1000 for s in power],
                    where="post", color="red", linewidth=.7)
    power_axis.fill_between([shifted(s.timestamp) for s in power],
                            [s.value / 1000 for s in power], step="post", color="red", alpha=.18)
    water = load_water_flow(directory)
    if water:
        water_axis.plot([shifted(t) for t, _ in water], [v for _, v in water],
                        color=WATER_COLOR, linewidth=.7)
        water_axis.fill_between([shifted(t) for t, _ in water], [v for _, v in water],
                                color=WATER_COLOR, alpha=.09)
    else:
        water_axis.text(.5, .5, "No water-draw data", transform=water_axis.transAxes,
                        ha="center", fontsize=8)


def _style_value_panels(energy_axis, power_axis, water_axis, temperature_values):
    """Label and color the value panels with three positive ticks above zero."""
    for axis, label in [(energy_axis, "EnergyTake\n(kWh)"),
                        (power_axis, "Power\n(kW)"), (water_axis, "Flow\n(gal/min)")]:
        axis.set_ylabel(label, fontsize=9)
        axis.set_ylim(bottom=0)
        style_axis(axis)
    for axis, color in [(energy_axis, "green"), (power_axis, "red"), (water_axis, WATER_COLOR)]:
        axis.yaxis.label.set_color(color)
        axis.tick_params(axis="y", colors=color)
        upper = axis.get_ylim()[1]
        # Choose three readable positive ticks, retaining zero as the baseline.
        ticks = MaxNLocator(nbins=3).tick_values(0, upper)
        positive = [tick for tick in ticks if tick > 0][:3]
        axis.set_ylim(0, max(upper, positive[-1]))
        axis.set_yticks(positive)
    if temperature_values:
        energy_axis.set_ylabel("Hot Water Temp.\n(°F)", fontsize=9)
        margin = max(2, (max(temperature_values) - min(temperature_values)) * .10)
        energy_axis.set_ylim(min(temperature_values) - margin, max(temperature_values) + margin)
        energy_axis.yaxis.set_major_locator(MaxNLocator(nbins=3))


def _finish_layout(figure, axes, display, display_end, directory):
    """Style the bands, apply the three-tick clock axis, and title the figure."""
    phase_axis, state_axis = axes[0], axes[-1]
    for axis, label in [(phase_axis, "Command"), (state_axis, "Op State")]:
        axis.set_ylim(0, 1)
        axis.set_yticks([])
        axis.set_ylabel(label, fontsize=8)
    state_axis.set_xlim(display, display_end)
    apply_even_clock_ticks(state_axis, display, display_end, count=3)
    compact_clock_labels(state_axis)
    for axis in axes:
        axis.tick_params(axis="x", labelsize=8, labelbottom=axis is state_axis)
        for spine in axis.spines.values():
            spine.set_linewidth(.5)
    figure.suptitle(equipment_name(directory), fontsize=10, y=.985)
    figure.subplots_adjust(left=.25, right=.97, top=.94, bottom=.07)


def plot_paper_run(run_directory, *, width=3.5, height=5.5, scenario_start=None,
                   include_isolated_state5=False, primary="energy"):
    """Build stacked command, EnergyTake/temperature, power, flow, and Op State panels."""
    if primary not in PRIMARY_SERIES:
        raise ValueError("primary must be energy or temperature")
    directory = Path(run_directory)
    data = load_run_plot_data(directory)
    verification = load_verification_data(directory)
    window = run_window(directory, data, scenario_start=scenario_start)
    start, end, shifted = window.actual_start, window.actual_end, window.shift
    figure = paper_figure(width, height)
    axes = figure.subplots(5, 1, sharex=True,
                           gridspec_kw={"height_ratios": [0.45, 1, 1, 1, 0.5], "hspace": 0.16})
    phase_axis, energy_axis, power_axis, water_axis, state_axis = axes
    draw_phase_bands(verification.phases, start, end, shifted, phase_axis,
                     (energy_axis, power_axis, water_axis))
    temperature_values = _draw_primary(energy_axis, primary, directory, data, shifted)
    _draw_power_and_water(power_axis, water_axis, directory, data, shifted)
    _style_value_panels(energy_axis, power_axis, water_axis, temperature_values)
    reports = visible_state_reports(
        verification, start, end,
        drop_isolated_state5=not include_isolated_state5 and not _is_wh4(directory))
    draw_state_band(state_axis, reports, verification, start, end, shifted)
    _finish_layout(figure, axes, window.display_start, shifted(end), directory)
    return figure


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--output-directory", type=Path)
    parser.add_argument("--width", type=float, default=3.5, help="final printed width in inches")
    parser.add_argument("--height", type=float, default=5.5)
    parser.add_argument("--start", type=time.fromisoformat)
    parser.add_argument("--include-isolated-state5", action="store_true",
                        help="retain brief errors; default matches the screen combined plot")
    args = parser.parse_args()
    figure = plot_paper_run(args.run_directory, width=args.width, height=args.height,
                            scenario_start=args.start, include_isolated_state5=args.include_isolated_state5)
    for path in save_paper(figure, args.run_directory, "paper_energy_take_power_water", args.output_directory):
        print(path)


if __name__ == "__main__":
    main()
