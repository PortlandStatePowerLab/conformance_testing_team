#!/usr/bin/env python3
"""Create a per-phase EnergyTake, power, and state-verification summary."""

from __future__ import annotations

import argparse
import csv
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
import sys

from matplotlib.figure import Figure

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root

from software.station.equipment_metadata import equipment_title_line

from software.plots.plot_common import finish_figure, new_figure
from software.plots.run_plot import RunPlotData, Sample, _without_startup_spikes, load_run_plot_data
from software.plots.state_verification_plot import ExpectedPhase, StateReport, load_verification_data


PLOT_FILENAME = "phase_summary.png"
FIGURE_SIZE = (16, 7)
DEFAULT_GRACE_SECONDS = 60
DEFAULT_ENERGIZED_THRESHOLD_W = 50
TABLE_COLUMNS = [
    "Phase", "Duration", "Start\n(kWh)", "End\n(kWh)", "Change\n(kWh)", "Min\n(kWh)",
    "Max\n(kWh)", "Avg Power\n(kW)", "Max Power\n(kW)", "Energized", "State",
]
STATE_RESULT_COLORS = {"Pass": "#a8d5a8", "Fail": "#efaaaa", "No data": "#dddddd"}


@dataclass(frozen=True)
class PhaseSummary:
    """Report-ready EnergyTake, power, and state metrics for one phase."""

    phase: str
    duration_seconds: float
    start_energy_kwh: float
    end_energy_kwh: float
    change_energy_kwh: float
    minimum_energy_kwh: float
    maximum_energy_kwh: float
    average_power_kw: float | None
    maximum_power_kw: float | None
    energized_percent: float | None
    state_result: str
    state_mismatch_count: int
    state_mismatch_seconds: float
    expected_state_percent: float | None


def _state_statistics(phase, end, reports, *, grace_seconds):
    """Estimate state durations by holding each report until the next poll."""
    start = phase.timestamp + timedelta(seconds=grace_seconds)
    relevant = [r for r in reports if phase.timestamp <= r.timestamp < end]
    mismatch_count = 0
    mismatch_seconds = 0.0
    covered_seconds = 0.0
    previous_mismatch = False
    for index, report in enumerate(relevant):
        next_time = relevant[index + 1].timestamp if index + 1 < len(relevant) else end
        interval_start = max(start, report.timestamp)
        interval_end = min(end, next_time)
        if interval_end <= interval_start:
            continue
        seconds = (interval_end - interval_start).total_seconds()
        mismatch = report.code not in phase.expected_states
        if mismatch:
            mismatch_seconds += seconds
            if not previous_mismatch:
                mismatch_count += 1
        previous_mismatch = mismatch
        covered_seconds += seconds
    percent = (
        100 * (covered_seconds - mismatch_seconds) / covered_seconds
        if covered_seconds else None
    )
    return mismatch_count, mismatch_seconds, percent


def _nearest(samples: tuple[Sample, ...], timestamp: datetime) -> Sample:
    """Return the sample closest in time to ``timestamp``."""
    return min(samples, key=lambda sample: abs((sample.timestamp - timestamp).total_seconds()))


def _power_statistics(
    samples: tuple[Sample, ...],
    start: datetime,
    end: datetime,
    *,
    energized_threshold_w: float,
) -> tuple[float | None, float | None, float | None]:
    """Return time-weighted average kW, maximum kW, and energized percent.

    Each sample holds until the next one; the sample active at ``start``
    covers the beginning of the interval. All three are None without coverage.
    """
    if not samples or end <= start:
        return None, None, None
    active_index = _active_index(samples, start)
    if samples[active_index].timestamp > end:
        return None, None, None

    weighted_power = 0.0
    energized_seconds = 0.0
    covered_seconds = 0.0
    maximum = 0.0
    for index in range(active_index, len(samples)):
        sample = samples[index]
        interval_start = max(start, sample.timestamp)
        next_timestamp = samples[index + 1].timestamp if index + 1 < len(samples) else end
        interval_end = min(end, next_timestamp)
        if interval_end > interval_start:
            seconds = (interval_end - interval_start).total_seconds()
            weighted_power += sample.value * seconds
            covered_seconds += seconds
            if sample.value >= energized_threshold_w:
                energized_seconds += seconds
            maximum = max(maximum, sample.value)
        if next_timestamp >= end:
            break
    if covered_seconds <= 0:
        return None, None, None
    return (
        weighted_power / covered_seconds / 1000.0,
        maximum / 1000.0,
        energized_seconds / covered_seconds * 100.0,
    )


def _active_index(samples: tuple[Sample, ...], start: datetime) -> int:
    """Return the index of the last sample at or before ``start`` (else 0)."""
    active_index = 0
    for index, sample in enumerate(samples):
        if sample.timestamp <= start:
            active_index = index
        else:
            break
    return active_index


def _state_result(
    phase: ExpectedPhase,
    end: datetime,
    reports: tuple[StateReport, ...],
    *,
    grace_seconds: float,
    inclusive_end: bool = False,
) -> str:
    """Return "Fail" for any post-grace mismatch, "Pass" if any match, else "No data"."""
    relevant = tuple(
        report
        for report in reports
        if phase.timestamp <= report.timestamp
        and (report.timestamp <= end if inclusive_end else report.timestamp < end)
    )
    if not relevant:
        return "No data"
    grace_end = phase.timestamp + timedelta(seconds=grace_seconds)
    after_grace = tuple(report for report in relevant if report.timestamp > grace_end)
    if any(report.code not in phase.expected_states for report in after_grace):
        return "Fail"
    if any(report.code in phase.expected_states for report in relevant):
        return "Pass"
    return "No data"


def _summarize_phase(
    name: str,
    phase: ExpectedPhase,
    end: datetime,
    plot_data: RunPlotData,
    power: tuple[Sample, ...],
    reports: tuple[StateReport, ...],
    *,
    grace_seconds: float,
    energized_threshold_w: float,
    is_last: bool,
) -> PhaseSummary:
    """Calculate the metrics of one phase running from its start to ``end``."""
    start_sample = _nearest(plot_data.energy, phase.timestamp)
    end_sample = _nearest(plot_data.energy, end)
    within = tuple(sample for sample in plot_data.energy if phase.timestamp <= sample.timestamp <= end)
    energy_values = [sample.value for sample in within] or [start_sample.value, end_sample.value]
    average_kw, maximum_kw, energized_percent = _power_statistics(
        power,
        phase.timestamp,
        end,
        energized_threshold_w=energized_threshold_w,
    )
    mismatch_count, mismatch_seconds, expected_percent = _state_statistics(
        phase, end, reports, grace_seconds=grace_seconds,
    )
    return PhaseSummary(
        phase=name,
        duration_seconds=(end - phase.timestamp).total_seconds(),
        start_energy_kwh=start_sample.value / 1000.0,
        end_energy_kwh=end_sample.value / 1000.0,
        change_energy_kwh=(end_sample.value - start_sample.value) / 1000.0,
        minimum_energy_kwh=min(energy_values) / 1000.0,
        maximum_energy_kwh=max(energy_values) / 1000.0,
        average_power_kw=average_kw,
        maximum_power_kw=maximum_kw,
        energized_percent=energized_percent,
        state_result=_state_result(
            phase,
            end,
            reports,
            grace_seconds=grace_seconds,
            inclusive_end=is_last,
        ),
        state_mismatch_count=mismatch_count,
        state_mismatch_seconds=mismatch_seconds,
        expected_state_percent=expected_percent,
    )


def summarize_run_phases(
    run_directory: Path | str,
    *,
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
    energized_threshold_w: float = DEFAULT_ENERGIZED_THRESHOLD_W,
) -> tuple[PhaseSummary, ...]:
    """Calculate report-ready metrics for each acknowledged scheduled phase.

    Repeated phase names are numbered ("ALU 1", "ALU 2"); zero-length phases
    are skipped. The last phase ends at the final data point or cleanup.
    """
    if grace_seconds < 0:
        raise ValueError("grace_seconds cannot be negative")
    if energized_threshold_w < 0:
        raise ValueError("energized_threshold_w cannot be negative")
    plot_data = load_run_plot_data(run_directory)
    verification = load_verification_data(run_directory)
    power = _without_startup_spikes(plot_data.power)
    run_end = max(
        plot_data.energy[-1].timestamp,
        plot_data.power[-1].timestamp,
        verification.reports[-1].timestamp,
    )
    if verification.verification_end is not None:
        run_end = min(run_end, verification.verification_end)

    phases = verification.phases
    totals = Counter(phase.name for phase in phases)
    seen: dict[str, int] = defaultdict(int)
    result: list[PhaseSummary] = []
    for index, phase in enumerate(phases):
        end = phases[index + 1].timestamp if index + 1 < len(phases) else run_end
        if end <= phase.timestamp:
            continue
        seen[phase.name] += 1
        name = f"{phase.name} {seen[phase.name]}" if totals[phase.name] > 1 else phase.name
        result.append(_summarize_phase(
            name, phase, end, plot_data, power, verification.reports,
            grace_seconds=grace_seconds,
            energized_threshold_w=energized_threshold_w,
            is_last=index + 1 == len(phases),
        ))
    return tuple(result)


def _duration(seconds: float) -> str:
    """Format seconds as H:MM, rounded to the minute."""
    total_minutes = round(seconds / 60)
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours}:{minutes:02d}"


def _optional(value: float | None, suffix: str = "") -> str:
    return "—" if value is None else f"{value:.2f}{suffix}"


def _state_label(item: PhaseSummary) -> str:
    """Return the State cell text: result, mismatch count/duration, and percent."""
    if item.expected_state_percent is None:
        return item.state_result
    seconds = round(item.state_mismatch_seconds)
    minutes, seconds = divmod(seconds, 60)
    count = item.state_mismatch_count
    return (
        f"{item.state_result} — {count} mismatch{'es' if count != 1 else ''}\n"
        f"~{minutes} min {seconds:02d} sec total\n"
        f"{item.expected_state_percent:.1f}% in expected states"
    )


def _draw_change_bars(axis, summaries: tuple[PhaseSummary, ...]) -> None:
    """Draw one horizontal bar per phase showing its EnergyTake change."""
    changes = [summary.change_energy_kwh for summary in summaries]
    positions = list(range(len(summaries)))
    colors = ["#62ad62" if value >= 0 else "#df8a58" for value in changes]
    bars = axis.barh(positions, changes, color=colors, edgecolor="#555555", linewidth=0.7)
    axis.axvline(0, color="#333333", linewidth=1)
    # Two calls support both the Pi's older Matplotlib and current releases.
    axis.set_yticks(positions)
    axis.set_yticklabels([summary.phase for summary in summaries])
    axis.invert_yaxis()
    axis.set_xlabel("Reported Net EnergyTake Change (kWh)")
    axis.grid(axis="x", alpha=0.3)
    margin = max(max(abs(value) for value in changes) * 0.03, 0.03)
    axis.set_xlim(min(0, min(changes)) - 4 * margin,
                  max(0, max(changes)) + 4 * margin)
    for bar, value in zip(bars, changes):
        axis.text(
            value + (margin if value >= 0 else -margin),
            bar.get_y() + bar.get_height() / 2,
            f"{value:+.2f}",
            ha="left" if value >= 0 else "right",
            va="center",
            fontsize=9,
            fontweight="bold",
        )


def _table_row(item: PhaseSummary) -> list[str]:
    """Return the formatted metrics-table cells for one phase."""
    return [
        item.phase,
        _duration(item.duration_seconds),
        f"{item.start_energy_kwh:.2f}",
        f"{item.end_energy_kwh:.2f}",
        f"{item.change_energy_kwh:+.2f}",
        f"{item.minimum_energy_kwh:.2f}",
        f"{item.maximum_energy_kwh:.2f}",
        _optional(item.average_power_kw),
        _optional(item.maximum_power_kw),
        _optional(item.energized_percent, "%"),
        _state_label(item),
    ]


def _draw_metrics_table(axis, summaries: tuple[PhaseSummary, ...]) -> None:
    """Draw the per-phase metrics table with a colored State column."""
    rows = [_table_row(item) for item in summaries]
    axis.axis("off")
    table = axis.table(
        cellText=rows, colLabels=TABLE_COLUMNS, cellLoc="center", loc="center",
        colWidths=[0.077] * 10 + [0.23],
    )
    table.auto_set_font_size(False)
    table.set_fontsize(8)
    table.scale(1, 1.65)
    for row_index in range(1, len(rows) + 1):
        for column in range(len(TABLE_COLUMNS)):
            table[(row_index, column)].set_height(0.25)
    for column in range(len(TABLE_COLUMNS)):
        table[(0, column)].set_facecolor("#d9e3f0")
        table[(0, column)].set_text_props(fontweight="bold")
    state_column = len(TABLE_COLUMNS) - 1
    for row_index, item in enumerate(summaries, start=1):
        table[(row_index, state_column)].set_facecolor(STATE_RESULT_COLORS[item.state_result])
        table[(row_index, state_column)].set_text_props(fontweight="bold")


def _add_title_and_notes(
    figure, directory: Path, *, grace_seconds: float, energized_threshold_w: float
) -> None:
    """Add the run/equipment title and the methodology footnote."""
    equipment_line = equipment_title_line(directory)
    title_lines = [directory.name]
    if equipment_line:
        title_lines.append(equipment_line)
    title_lines.append("Phase Summary")
    figure.suptitle("\n".join(title_lines), fontsize=14, y=0.98)
    figure.text(
        0.99,
        0.015,
        "EnergyTake is reported via CTA-2045; change = end − start (nearest samples).\n"
        "Positive = increased energy needed; negative = decreased energy needed.\n"
        f"Power is time-weighted; energized ≥ {energized_threshold_w:g} W. State durations are estimated between polls.\n"
        f"State percentages exclude the {grace_seconds:g} s grace period and uncovered time.",
        ha="right",
        va="bottom",
        fontsize=10,
        color="#555555",
    )


def plot_phase_summary(
    run_directory: Path | str,
    *,
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
    energized_threshold_w: float = DEFAULT_ENERGIZED_THRESHOLD_W,
    output_path: Path | str | None = None,
    show: bool = False,
) -> tuple[Figure, Path | None]:
    """Create and optionally save/display a phase-summary figure.

    Returns:
        The figure and the saved path (None when ``output_path`` is None).
    """
    directory = Path(run_directory).resolve()
    summaries = summarize_run_phases(
        directory,
        grace_seconds=grace_seconds,
        energized_threshold_w=energized_threshold_w,
    )
    if not summaries:
        raise ValueError("no phase summaries could be calculated")

    figure = new_figure(FIGURE_SIZE, show=show)
    grid = figure.add_gridspec(2, 1, height_ratios=(1.1, 1.5), hspace=0.28)
    bar_axis = figure.add_subplot(grid[0])
    table_axis = figure.add_subplot(grid[1])
    _draw_change_bars(bar_axis, summaries)
    _draw_metrics_table(table_axis, summaries)
    _add_title_and_notes(
        figure, directory, grace_seconds=grace_seconds, energized_threshold_w=energized_threshold_w
    )
    figure.subplots_adjust(left=0.1, right=0.97, bottom=0.18, top=0.86)
    return figure, finish_figure(figure, output_path, show=show)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--grace-seconds", type=float, default=DEFAULT_GRACE_SECONDS)
    parser.add_argument("--energized-threshold-w", type=float, default=DEFAULT_ENERGIZED_THRESHOLD_W)
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()
    try:
        output = args.output or args.run_directory / PLOT_FILENAME
        _, destination = plot_phase_summary(
            args.run_directory,
            grace_seconds=args.grace_seconds,
            energized_threshold_w=args.energized_threshold_w,
            output_path=output,
            show=args.show,
        )
    except (OSError, ValueError, csv.Error) as exc:
        parser.exit(1, f"PHASE_SUMMARY_ERROR {type(exc).__name__}: {exc}\n")
    print(f"PHASE_SUMMARY {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
