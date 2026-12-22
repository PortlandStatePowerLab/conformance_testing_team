#!/usr/bin/env python3
"""Plot EnergyTake, real power, and attempted CTA phases for one test run."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
import sys
from typing import Iterable, Sequence

from matplotlib.figure import Figure

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root

from software.station.equipment_metadata import equipment_title_line
from software.plots.measurement_time_range import measurement_end_timestamp
from software.plots.plot_common import finish_figure, new_figure, phase_color
from software.plots.time_axis import apply_even_clock_ticks
from software.reporting.run_files import (
    CTA_COMMODITY_CSV,
    CTA_EVENTS_CSV,
    POWER_CSV,
    pacific_wall_clock,
    read_required_csv_rows,
)


PLOT_FILENAME = "energy_take_power.png"
FIGURE_SIZE = (12, 6.75)
HEATER_ON_THRESHOLD_W = 200.0
HEATER_OFF_THRESHOLD_W = 150.0
ELEMENT_ON_THRESHOLD_W = 3000.0
ELEMENT_OFF_THRESHOLD_W = 2500.0
COMBINED_ON_THRESHOLD_W = 4800.0
COMBINED_OFF_THRESHOLD_W = 4500.0
# A heater_on record arms startup-spike suppression for this long.
STARTUP_SPIKE_WINDOW_SECONDS = 120
# A phase acknowledged this soon after the plot start is drawn from the start.
OPENING_PHASE_SNAP_SECONDS = 60
ADVANCED_ENERGY_COLUMN = "advanced_present_energy_storage_Wh"
REGULAR_ENERGY_COLUMN = "present_energy_storage_Wh"
EVENT_PHASE_NAMES = {"Shed", "CP", "GE"}
PHASE_NAMES = {
    "advanced_load_up": "ALU",
    "load_up": "Load Up",
    "shed": "Shed",
    "critical_peak": "CP",
    "grid_emergency": "GE",
    "run_normal": "Normal",
}
SUCCESSFUL_COMPLETION_RESULTS = {"", "ok", "success"}


@dataclass(frozen=True)
class Sample:
    """One timestamped numeric reading."""

    timestamp: datetime
    value: float
    record_reason: str = ""


@dataclass(frozen=True)
class Phase:
    """A CTA command phase: an accepted implementation or a rejected attempt."""

    timestamp: datetime
    name: str
    command: str = ""
    accepted: bool = True
    result: str = ""


@dataclass(frozen=True)
class RunPlotData:
    """EnergyTake, power, and phase data for one run."""

    energy: tuple[Sample, ...]
    power: tuple[Sample, ...]
    phases: tuple[Phase, ...]
    energy_column: str


@dataclass(frozen=True)
class RunWindow:
    """The measured time range of a run and its duck-curve display offset."""

    actual_start: datetime
    actual_end: datetime
    display_start: datetime

    def shift(self, timestamp: datetime) -> datetime:
        """Map a recorded timestamp onto the duck-curve display clock."""
        return _shift(timestamp, self.actual_start, self.display_start)

    @property
    def display_end(self) -> datetime:
        return self.shift(self.actual_end)


def _read_csv(path: Path) -> list[dict[str, str]]:
    """Read a CSV that a plot cannot be drawn without."""
    return read_required_csv_rows(path, "plot")


# Pacific wall-clock parser; kept under this name for the plot modules.
_timestamp = pacific_wall_clock


def _samples(
    rows: Iterable[dict[str, str]], column: str, *, valid_status_only: bool = False
) -> tuple[Sample, ...]:
    """Return time-sorted samples of ``column``, skipping blank or invalid rows.

    Raises:
        ValueError: if no valid sample is found.
    """
    result: list[Sample] = []
    for row in rows:
        if valid_status_only and row.get("status", "").strip().lower() != "ok":
            continue
        raw_value = row.get(column, "").strip()
        raw_timestamp = row.get("timestamp_pacific", "").strip()
        if not raw_value or not raw_timestamp:
            continue
        try:
            result.append(
                Sample(
                    _timestamp(raw_timestamp),
                    float(raw_value),
                    row.get("record_reason", "").strip().lower(),
                )
            )
        except ValueError:
            continue
    if not result:
        raise ValueError(f"no valid {column} samples found")
    return tuple(sorted(result, key=lambda sample: sample.timestamp))


def _phase_name(command: str) -> str | None:
    """Return the short phase name of a CTA command, or None if not a phase."""
    return PHASE_NAMES.get(command.strip().lower())


def _is_acknowledged(event: str, result: str) -> bool:
    """Whether a lowercase event/result pair means the device accepted a command."""
    return (event == "application_ack" and result == "ack") or (
        event == "intermediate_response" and result == "success"
    )


def _command_phases(rows: Iterable[dict[str, str]]) -> tuple[Phase, ...]:
    """Return accepted implementations and terminally rejected command attempts.

    Consecutive phases with the same name, acceptance, and result collapse
    into the first one.
    """
    phases: list[Phase] = []
    for row in rows:
        event = row.get("event", "").strip().lower()
        result = row.get("result", "").strip().lower()
        command = row.get("command", "").strip().lower()
        name = _phase_name(command)
        acknowledged = _is_acknowledged(event, result)
        rejected = (
            event == "command_completed" and result not in SUCCESSFUL_COMPLETION_RESULTS
        )
        if name is None or not (acknowledged or rejected):
            continue
        phase = Phase(
            _timestamp(row["timestamp_pacific"]),
            name,
            command,
            acknowledged,
            "" if acknowledged else result,
        )
        if (
            phases
            and phases[-1].name == phase.name
            and phases[-1].accepted == phase.accepted
            and phases[-1].result == phase.result
        ):
            continue
        phases.append(phase)
    return tuple(sorted(phases, key=lambda phase: phase.timestamp))


def load_run_plot_data(run_directory: Path | str) -> RunPlotData:
    """Load and validate the three CSV sources used by the run plot.

    Runs that sent advanced_load_up plot advanced EnergyTake, falling back to
    regular EnergyTake when the device reported no advanced values.
    """
    directory = Path(run_directory).resolve()
    if not directory.is_dir():
        raise NotADirectoryError(f"run directory not found: {directory}")

    event_rows = _read_csv(directory / CTA_EVENTS_CSV)
    phases = _command_phases(event_rows)
    advanced = any(
        row.get("command", "").strip().lower() == "advanced_load_up"
        for row in event_rows
    )
    energy_column = ADVANCED_ENERGY_COLUMN if advanced else REGULAR_ENERGY_COLUMN
    commodity_rows = _read_csv(directory / CTA_COMMODITY_CSV)
    try:
        energy = _samples(commodity_rows, energy_column)
    except ValueError:
        if energy_column != ADVANCED_ENERGY_COLUMN:
            raise
        # Older CEA-2045 devices can accept the test command but expose only
        # regular EnergyTake commodity data.
        energy_column = REGULAR_ENERGY_COLUMN
        energy = _samples(commodity_rows, energy_column)
    power = _samples(
        _read_csv(directory / POWER_CSV), "real_power", valid_status_only=True
    )
    return RunPlotData(energy, power, phases, energy_column)


def _shift(timestamp: datetime, actual_start: datetime, display_start: datetime) -> datetime:
    """Move a timestamp by the offset between the actual and display starts."""
    return display_start + (timestamp - actual_start)


def _duck_curve_display_start(
    actual_start: datetime,
    phases: Sequence[Phase],
    *,
    scenario_start: time | None = None,
    event_end: time = time(21, 10),
    fallback_start: time = time(15, 30),
) -> datetime:
    """Align the end of the final Shed/CP/GE block to the evening peak."""
    if scenario_start is not None:
        return datetime.combine(actual_start.date(), scenario_start)
    boundary: datetime | None = None
    for index, phase in enumerate(phases[:-1]):
        if phase.name in EVENT_PHASE_NAMES and phases[index + 1].name not in EVENT_PHASE_NAMES:
            boundary = phases[index + 1].timestamp
    if boundary is None:
        return datetime.combine(actual_start.date(), fallback_start)
    desired_boundary = datetime.combine(actual_start.date(), event_end)
    return desired_boundary - (boundary - actual_start)


def run_window(
    directory: Path,
    data: RunPlotData,
    *,
    scenario_start: time | None = None,
    end_timestamp: datetime | None = None,
) -> RunWindow:
    """Return the measured range of a run and its duck-curve display start.

    ``end_timestamp`` can only extend the measured end, never shorten it.
    """
    actual_start = min(data.energy[0].timestamp, data.power[0].timestamp)
    actual_end = measurement_end_timestamp(
        directory, data.energy[-1].timestamp, data.power[-1].timestamp
    )
    if end_timestamp is not None:
        actual_end = max(actual_end, end_timestamp)
    display_start = _duck_curve_display_start(
        actual_start, data.phases, scenario_start=scenario_start
    )
    return RunWindow(actual_start, actual_end, display_start)


def _without_startup_spikes(samples: tuple[Sample, ...]) -> tuple[Sample, ...]:
    """Remove isolated, one-sample compressor inrush transients."""
    filtered: list[Sample] = []
    startup_armed_until: datetime | None = None
    for index, sample in enumerate(samples):
        reasons = set(sample.record_reason.split("|"))
        if "heater_off" in reasons:
            startup_armed_until = None
        if "heater_on" in reasons:
            startup_armed_until = sample.timestamp + timedelta(
                seconds=STARTUP_SPIKE_WINDOW_SECONDS
            )
        startup_armed = (
            startup_armed_until is not None
            and sample.timestamp <= startup_armed_until
        )
        if index + 1 >= len(samples):
            filtered.append(sample)
            continue
        following = samples[index + 1]
        delay = (following.timestamp - sample.timestamp).total_seconds()
        sharp_drop = sample.value > 0 and sample.value >= 3 * following.value
        is_startup_spike = (
            startup_armed
            and "power_change" in reasons
            and 0 < delay <= 2
            and sharp_drop
        )
        if is_startup_spike:
            startup_armed_until = None
            continue
        filtered.append(sample)
    return tuple(filtered)


def _heater_mode(power_w: float, previous: str = "off") -> str:
    """Classify heating mode from filtered real power with hysteresis."""
    if previous == "combined" and power_w > COMBINED_OFF_THRESHOLD_W:
        return "combined"
    if power_w >= COMBINED_ON_THRESHOLD_W:
        return "combined"
    if previous == "element" and power_w > ELEMENT_OFF_THRESHOLD_W:
        return "element"
    if power_w >= ELEMENT_ON_THRESHOLD_W:
        return "element"
    if previous == "heat pump" and power_w > HEATER_OFF_THRESHOLD_W:
        return "heat pump"
    if power_w >= HEATER_ON_THRESHOLD_W:
        return "heat pump"
    return "off"


def _heater_transitions(samples: tuple[Sample, ...]) -> tuple[tuple[datetime, str], ...]:
    """Return heat-pump, element, combined, and off mode transitions."""
    transitions: list[tuple[datetime, str]] = []
    mode = _heater_mode(samples[0].value) if samples else "off"
    for sample in samples[1:]:
        next_mode = _heater_mode(sample.value, mode)
        if next_mode != mode:
            transitions.append((sample.timestamp, next_mode))
            mode = next_mode
    return tuple(transitions)


def _displayed_phases(phases: Sequence[Phase], window: RunWindow) -> list[Phase]:
    """Return in-range phases on the display clock, snapping an opening phase to the start."""
    shifted = [
        Phase(
            window.shift(phase.timestamp),
            phase.name,
            phase.command,
            phase.accepted,
            phase.result,
        )
        for phase in phases
        if window.actual_start <= phase.timestamp <= window.actual_end
    ]
    # A startup command acknowledged within the first minute defines the opening phase.
    if shifted and (
        shifted[0].timestamp - window.display_start
    ).total_seconds() <= OPENING_PHASE_SNAP_SECONDS:
        first = shifted[0]
        shifted[0] = Phase(
            window.display_start, first.name, first.command, first.accepted, first.result
        )
    return shifted


def _draw_phase_bands(phase_axis, energy_axis, phases: list[Phase], plot_end: datetime) -> None:
    """Shade each phase in the header strip and main panel and label it."""
    for index, phase in enumerate(phases):
        phase_end = phases[index + 1].timestamp if index + 1 < len(phases) else plot_end
        if phase_end <= phase.timestamp:
            continue
        color = phase_color(phase.name, phase.accepted)
        energy_axis.axvspan(
            phase.timestamp, phase_end, color=color, alpha=0.22, zorder=0
        )
        energy_axis.axvline(phase.timestamp, color="#666666", linewidth=0.8, alpha=0.65)
        phase_axis.axvspan(
            phase.timestamp,
            phase_end,
            facecolor=color,
            alpha=1.0,
        )
        phase_axis.axvline(phase.timestamp, color="#777777", linewidth=0.8)
        midpoint = phase.timestamp + (phase_end - phase.timestamp) / 2
        phase_axis.text(
            midpoint, 0.5,
            phase.name if phase.accepted else f"{phase.name}\nRejected: {phase.result}",
            ha="center", va="center", fontsize=10 if phase.accepted else 8,
            fontweight="bold", linespacing=0.9, clip_on=True,
        )
    if phases:
        phase_axis.axvline(plot_end, color="#777777", linewidth=0.8)


def _style_run_axes(
    phase_axis, energy_axis, power_axis, window: RunWindow, energy_change_from_start: bool
) -> None:
    """Apply limits, labels, colors, and clock ticks to the run-plot axes."""
    plot_end = window.display_end
    energy_axis.set_xlim(window.display_start, plot_end)
    phase_axis.set_ylim(0, 1)
    phase_axis.set_yticks([])
    phase_axis.tick_params(axis="x", which="both", bottom=False, labelbottom=False)
    for spine in phase_axis.spines.values():
        spine.set_color("#777777")
        spine.set_linewidth(0.8)
    if energy_change_from_start:
        energy_axis.axhline(0, color="#555555", linewidth=1.0, alpha=0.8)
    else:
        energy_axis.set_ylim(bottom=0)
    power_axis.set_ylim(bottom=0)
    energy_axis.set_xlabel("Duck-Curve Time")
    energy_axis.set_ylabel(
        "EnergyTake Change (kWh)" if energy_change_from_start else "EnergyTake (kWh)",
        color="green",
    )
    power_axis.set_ylabel("Real Power (kW)", color="red")
    energy_axis.tick_params(axis="y", colors="green")
    power_axis.tick_params(axis="y", colors="red")
    apply_even_clock_ticks(energy_axis, window.display_start, plot_end, count=6)


def _annotate_heater_transitions(energy_axis, transitions, window: RunWindow) -> None:
    """Mark each heating-mode change with a dashed line and its clock time."""
    for index, (timestamp, _) in enumerate(transitions):
        shifted_timestamp = window.shift(timestamp)
        energy_axis.axvline(
            shifted_timestamp,
            color="#444444",
            linewidth=0.8,
            linestyle="--",
            alpha=0.8,
            zorder=6,
        )
        energy_axis.text(
            shifted_timestamp,
            0.98 if index % 2 == 0 else 0.86,
            shifted_timestamp.strftime("%I:%M:%S %p").lstrip("0"),
            transform=energy_axis.get_xaxis_transform(),
            rotation=90,
            ha="right",
            va="top",
            fontsize=10,
            fontweight="bold",
            color="#333333",
            clip_on=True,
            bbox={
                "facecolor": "white",
                "edgecolor": "none",
                "alpha": 0.72,
                "pad": 1.5,
            },
        )


def _plot_energy_and_power(energy_axis, power_axis, energy, power, window: RunWindow,
                           energy_change_from_start: bool):
    """Plot EnergyTake (kWh) and filled real power (kW); return both lines."""
    energy_times = [window.shift(sample.timestamp) for sample in energy]
    power_times = [window.shift(sample.timestamp) for sample in power]
    energy_baseline = energy[0].value if energy_change_from_start else 0.0
    energy_kwh = [(sample.value - energy_baseline) / 1000.0 for sample in energy]
    power_kw = [sample.value / 1000.0 for sample in power]
    energy_label = "EnergyTake Change" if energy_change_from_start else "EnergyTake"
    energy_line, = energy_axis.plot(
        energy_times, energy_kwh, color="green", linewidth=1.6, label=energy_label
    )
    power_line, = power_axis.plot(
        power_times, power_kw, color="red", linewidth=1.15, label="Real Power"
    )
    power_axis.fill_between(power_times, power_kw, color="red", alpha=0.18)
    return energy_line, power_line


def plot_run(
    run_directory: Path | str,
    *,
    scenario_start: time | None = None,
    output_path: Path | str | None = None,
    show: bool = False,
    suppress_startup_spikes: bool = True,
    energy_change_from_start: bool = False,
    annotate_heater_transitions: bool = False,
    end_timestamp: datetime | None = None,
    _standard_layout: bool = True,
) -> tuple[Figure, Path | None]:
    """Create a third-example-style run plot and optionally save/display it.

    Args:
        energy_change_from_start: plot EnergyTake relative to its first sample.
        annotate_heater_transitions: mark heating-mode changes with clock times.
        end_timestamp: extend the plotted range to at least this time.
        _standard_layout: apply the shared legend/scale/state-band layout.

    Returns:
        The figure and the saved path (None when ``output_path`` is None).
    """
    directory = Path(run_directory).resolve()
    data = load_run_plot_data(directory)
    window = run_window(
        directory, data, scenario_start=scenario_start, end_timestamp=end_timestamp
    )
    plotted_power = (
        _without_startup_spikes(data.power) if suppress_startup_spikes else data.power
    )
    figure = new_figure(FIGURE_SIZE, show=show)
    grid = figure.add_gridspec(2, 1, height_ratios=(0.065, 1), hspace=0)
    phase_axis = figure.add_subplot(grid[0])
    energy_axis = figure.add_subplot(grid[1], sharex=phase_axis)
    power_axis = energy_axis.twinx()
    energy_line, power_line = _plot_energy_and_power(
        energy_axis, power_axis, data.energy, plotted_power, window, energy_change_from_start
    )
    _draw_phase_bands(
        phase_axis, energy_axis, _displayed_phases(data.phases, window), window.display_end
    )
    _style_run_axes(phase_axis, energy_axis, power_axis, window, energy_change_from_start)
    if annotate_heater_transitions:
        _annotate_heater_transitions(energy_axis, _heater_transitions(plotted_power), window)
    energy_axis.grid(True, color="#b0b0b0", alpha=0.45)
    energy_axis.legend(handles=[energy_line, power_line], loc="upper left")
    equipment_line = equipment_title_line(directory)
    phase_axis.set_title(
        directory.name + (f"\n{equipment_line}" if equipment_line else ""), pad=8
    )
    figure.autofmt_xdate(rotation=45, ha="right")
    figure.tight_layout()

    if _standard_layout and not energy_change_from_start:
        from software.plots.run_plot_water import apply_run_layout

        apply_run_layout(
            figure, directory, window.actual_start, window.actual_end, window.display_start
        )
    return figure, finish_figure(figure, output_path, show=show)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--start",
        help="override automatic 9:10 PM event-end alignment with start time HH:MM",
    )
    parser.add_argument("--show", action="store_true")
    parser.add_argument(
        "--include-startup-spikes",
        action="store_true",
        help="plot raw compressor-start inrush samples",
    )
    args = parser.parse_args()
    try:
        start = time.fromisoformat(args.start) if args.start else None
        output = args.output or args.run_directory / PLOT_FILENAME
        _, destination = plot_run(
            args.run_directory,
            scenario_start=start,
            output_path=output,
            show=args.show,
            suppress_startup_spikes=not args.include_startup_spikes,
        )
    except (OSError, ValueError, csv.Error) as exc:
        parser.exit(1, f"RUN_PLOT_ERROR {type(exc).__name__}: {exc}\n")
    print(f"RUN_PLOT {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
