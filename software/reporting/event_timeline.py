#!/usr/bin/env python3
"""Create command-relative CTA, power, commodity, and water-draw timelines."""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
import sys

from matplotlib.figure import Figure

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root

from software.reporting.fhr_release_check import release_observation
from software.station.equipment_metadata import equipment_title_line
from software.plots.plot_common import finish_figure, new_figure
from software.plots.run_plot import RunPlotData, _read_csv, _timestamp, load_run_plot_data
from software.plots.state_verification_plot import VerificationData, load_verification_data
from software.reporting.run_files import ORCHESTRATOR_EVENTS_CSV, POWER_CSV


CSV_FILENAME = "event_timeline.csv"
PLOT_FILENAME = "event_timeline.png"
CSV_COLUMNS = [
    "phase", "timestamp_pacific", "time_after_command",
    "time_after_previous", "milestone", "observation", "source",
]
TABLE_COLUMNS = ["Phase", "After ACK", "After Previous", "Milestone", "Observation"]
TABLE_COLUMN_WIDTHS = [0.11, 0.09, 0.10, 0.27, 0.43]
# EnergyTake must move at least this much (Wh) to count as a change.
ENERGY_CHANGE_THRESHOLD_WH = 30
# Inferred modes lasting at most this long are treated as startup transients.
TRANSIENT_MODE_SECONDS = 2
WATER_EVENTS = {"water_draw_started", "water_draw_completed", "draw_release"}
# Figure height budget (inches): fixed title and footer space plus one row per event.
TITLE_HEIGHT_IN = 0.95
FOOTER_HEIGHT_IN = 0.45
ROW_HEIGHT_IN = 0.27
FIGURE_WIDTH_IN = 16


@dataclass(frozen=True)
class TimelineEvent:
    """One milestone, timed from its phase's command and from the previous milestone."""

    phase: str
    phase_start: datetime
    timestamp: datetime
    milestone: str
    observation: str
    source: str
    after_command_seconds: float = 0.0
    after_previous_seconds: float = 0.0


@dataclass(frozen=True)
class PowerPoint:
    """A power reading and the load mode inferred from its current."""

    timestamp: datetime
    current_a: float
    power_w: float
    mode: str


def _mode(current_a: float, previous: str = "standby") -> str:
    """Classify aggregate current with downward hysteresis."""
    if current_a > 19.0:
        return "combined"
    if previous == "combined" and current_a >= 18.5:
        return "combined"
    if current_a >= 16.0:
        return "element"
    if previous == "element" and current_a >= 15.5:
        return "element"
    if current_a >= 8.0:
        return "unexpected"
    if previous == "unexpected" and current_a >= 7.5:
        return "unexpected"
    if current_a >= 1.0:
        return "compressor"
    if previous == "compressor" and current_a >= 0.8:
        return "compressor"
    if current_a > 0.4:
        return "ramp"
    if previous == "ramp" and current_a >= 0.35:
        return "ramp"
    if current_a >= 0.2:
        return "fan"
    if previous == "fan" and current_a >= 0.15:
        return "fan"
    return "standby"


def _classified_points(rows: list[dict[str, str]]) -> list[PowerPoint]:
    """Classify each valid power row's mode with hysteresis from the previous one."""
    points: list[PowerPoint] = []
    previous = "standby"
    for row in rows:
        if row.get("status", "").strip().lower() != "ok":
            continue
        try:
            timestamp = _timestamp(row["timestamp_pacific"])
            current = float(row["current_rms"])
            power = float(row["real_power"])
        except (KeyError, ValueError):
            continue
        mode = _mode(current, previous)
        points.append(PowerPoint(timestamp, current, power, mode))
        previous = mode
    return points


def _power_points(rows: list[dict[str, str]]) -> tuple[PowerPoint, ...]:
    """Return classified power points with brief startup transients smoothed out.

    A mode lasting at most two seconds that returns to the prior mode takes the
    prior mode; a high-current inrush followed by a low-power mode takes the
    following point's mode and readings.
    """
    points = _classified_points(rows)
    # Suppress isolated startup/inrush classifications lasting two seconds or less.
    filtered = list(points)
    for index in range(1, len(points) - 1):
        prior, point, following = points[index - 1], points[index], points[index + 1]
        returns_to_prior = (
            point.mode != prior.mode
            and prior.mode == following.mode
            and (following.timestamp - point.timestamp).total_seconds() <= TRANSIENT_MODE_SECONDS
        )
        startup_inrush = (
            point.mode in {"unexpected", "element", "combined"}
            and following.mode in {"fan", "ramp", "compressor"}
            and 0 < (following.timestamp - point.timestamp).total_seconds() <= TRANSIENT_MODE_SECONDS
            and point.current_a >= 3 * max(following.current_a, 0.01)
        )
        if returns_to_prior:
            filtered[index] = replace(point, mode=prior.mode)
        elif startup_inrush:
            filtered[index] = replace(
                point,
                mode=following.mode,
                current_a=following.current_a,
                power_w=following.power_w,
            )
    return tuple(filtered)


def _power_milestone(previous: str, current: str) -> str:
    """Describe the change from one inferred load mode to another."""
    if current == "standby":
        return "Fan/load stopped"
    if current == "fan":
        return (
            "Compressor stopped; fan remains on"
            if previous in {"ramp", "compressor", "unexpected", "element", "combined"}
            else "Fan started"
        )
    if current == "ramp":
        return "Compressor ramping down" if previous == "compressor" else "Compressor ramp started"
    if current == "compressor":
        if previous in {"element", "combined"}:
            return "Resistance element stopped; compressor remains on"
        if previous == "unexpected":
            return "Unexpected load cleared; compressor remains on"
        return "Compressor started"
    return {
        "unexpected": "Unexpected intermediate load detected",
        "element": "Resistance element started",
        "combined": "Compressor and element operating",
    }[current]


def _phase_labels(phases) -> dict[datetime, str]:
    """Map each phase start to its label, numbering repeated phase names."""
    totals = Counter(phase.name for phase in phases)
    seen: dict[str, int] = defaultdict(int)
    labels: dict[datetime, str] = {}
    for phase in phases:
        seen[phase.name] += 1
        labels[phase.timestamp] = (
            f"{phase.name} {seen[phase.name]}" if totals[phase.name] > 1 else phase.name
        )
    return labels


def _active_phase(phases, timestamp: datetime):
    """Return the last phase starting at or before ``timestamp``, or None."""
    active = None
    for phase in phases:
        if phase.timestamp > timestamp:
            break
        active = phase
    return active


def _event(phase, label: str, timestamp: datetime, milestone: str, observation: str, source: str):
    """Create a milestone timed relative to its phase's command."""
    return TimelineEvent(
        label,
        phase.timestamp,
        timestamp,
        milestone,
        observation,
        source,
        (timestamp - phase.timestamp).total_seconds(),
    )


def _water_draw_start_observation(details: dict[str, object]) -> str:
    """Describe volume and temperature-drop draw targets without assuming either."""
    if details.get("draw_type") == "cut-in":
        maximum = details.get("max_draw_minutes")
        try:
            return f"Cut-in; max {float(maximum):g} min"
        except (TypeError, ValueError):
            return "Cut-in draw"
    if details.get("draw_type") == "fhr final":
        try:
            return f"FHR final draw; stop at {float(details.get('stop_temp_f')):.1f} °F"
        except (TypeError, ValueError):
            return "FHR final draw"
    if details.get("draw_type") == "fhr temp drop":
        try:
            return f"FHR temperature drop target {float(details.get('temp_drop_f')):g} °F"
        except (TypeError, ValueError):
            return "FHR Temp Drop draw"
    target = details.get("target_volume_gal")
    if target is not None:
        try:
            return f"Target {float(target):.2f} gal"
        except (TypeError, ValueError):
            pass
    temperature_drop = details.get("temp_drop_f")
    if temperature_drop is not None:
        try:
            return f"Temperature drop target {float(temperature_drop):g} °F"
        except (TypeError, ValueError):
            pass
    return "Draw target unavailable"


@dataclass(frozen=True)
class _TimelineContext:
    """Run data shared by the milestone collectors."""

    directory: Path
    verification: VerificationData
    plot_data: RunPlotData
    labels: dict[datetime, str]
    run_end: datetime

    @property
    def phases(self):
        return self.verification.phases

    def event(self, phase, timestamp, milestone, observation, source) -> TimelineEvent:
        return _event(phase, self.labels[phase.timestamp], timestamp, milestone, observation, source)


def _expected_text(phase) -> str:
    return " or ".join(str(code) for code in sorted(phase.expected_states))


def _phase_events(context: _TimelineContext, phase, end: datetime,
                  first_expected_timestamps: set) -> list[TimelineEvent]:
    """Command outcome, first expected state, and first EnergyTake change of a phase.

    Timestamps of first-expected-state reports are added to
    ``first_expected_timestamps`` so state changes are not reported twice.
    """
    events = [context.event(
        phase,
        phase.timestamp,
        "Command accepted" if phase.accepted else "Command rejected",
        "Accepted" if phase.accepted else f"Rejected: {phase.result}",
        "CTA",
    )]
    if not phase.accepted:
        return events
    events.append(_expected_state_event(context, phase, end, first_expected_timestamps))
    energy_event = _energy_change_event(context, phase, end)
    if energy_event is not None:
        events.append(energy_event)
    return events


def _expected_state_event(context: _TimelineContext, phase, end: datetime,
                          first_expected_timestamps: set) -> TimelineEvent:
    """When an expected state was first polled during the phase (or that it never was)."""
    expected = next(
        (
            report
            for report in context.verification.reports
            if phase.timestamp <= report.timestamp < end
            and report.code in phase.expected_states
        ),
        None,
    )
    if expected is None:
        return context.event(
            phase,
            end,
            "Expected operational state not observed",
            f"Expected {_expected_text(phase)}",
            "CTA state poll",
        )
    first_expected_timestamps.add(expected.timestamp)
    return context.event(
        phase,
        expected.timestamp,
        "Expected operational state first observed",
        f"State {expected.code}: {expected.name} (expected {_expected_text(phase)})",
        "CTA state poll",
    )


def _energy_change_event(context: _TimelineContext, phase, end: datetime) -> TimelineEvent | None:
    """The first EnergyTake poll during the phase that moved from its first value."""
    energy = tuple(
        sample for sample in context.plot_data.energy
        if phase.timestamp <= sample.timestamp < end
    )
    if not energy:
        return None
    baseline = energy[0].value
    changed = next(
        (sample for sample in energy[1:]
         if abs(sample.value - baseline) >= ENERGY_CHANGE_THRESHOLD_WH),
        None,
    )
    if changed is None:
        return None
    return context.event(
        phase,
        changed.timestamp,
        "EnergyTake first changed",
        f"{baseline:.0f} to {changed.value:.0f} Wh",
        "Commodity poll",
    )


def _state_change_events(context: _TimelineContext, first_expected_timestamps: set) -> list[TimelineEvent]:
    """Every operational-state change not already reported as a first expected state."""
    events = []
    previous_code = None
    for report in context.verification.reports:
        changed = report.code != previous_code
        previous_code = report.code
        if not changed or report.timestamp in first_expected_timestamps:
            continue
        phase = _active_phase(context.phases, report.timestamp)
        if phase is None or report.timestamp >= context.run_end:
            continue
        expectation = (
            "expected"
            if report.code in phase.expected_states
            else f"not expected; expected {_expected_text(phase)}"
        )
        events.append(context.event(
            phase,
            report.timestamp,
            "Operational state changed",
            f"State {report.code}: {report.name} ({expectation})",
            "CTA state poll",
        ))
    return events


def _power_events(context: _TimelineContext) -> list[TimelineEvent]:
    """Inferred load-mode changes (fan, compressor, element) from the power log."""
    events = []
    points = _power_points(_read_csv(context.directory / POWER_CSV))
    previous_mode = points[0].mode if points else "standby"
    for point in points[1:]:
        if point.timestamp >= context.run_end:
            continue
        if point.mode == previous_mode:
            continue
        phase = _active_phase(context.phases, point.timestamp)
        if phase is not None:
            events.append(context.event(
                phase,
                point.timestamp,
                _power_milestone(previous_mode, point.mode),
                f"{point.current_a:.2f} A, {point.power_w:.0f} W (inferred)",
                "Power monitor",
            ))
        previous_mode = point.mode
    return events


def _measured_volume(draw_path: Path) -> float | None:
    """Return the final accumulated volume recorded in a draw CSV, if any."""
    if not draw_path.is_file():
        return None
    draw_rows = _read_csv(draw_path)
    if draw_rows:
        try:
            return float(draw_rows[-1]["accumulated_volume_gal"])
        except (KeyError, ValueError):
            pass
    return None


def _water_milestone(directory: Path, kind: str, event_id: str, details: dict) -> tuple[str, str]:
    """Return (milestone, observation) for one orchestrator water event."""
    if kind == "draw_release":
        return f"{event_id} released", release_observation(details, directory / f"{event_id}.csv")
    if kind == "water_draw_started":
        return f"{event_id} started", _water_draw_start_observation(details)
    measured = _measured_volume(directory / f"{event_id}.csv")
    observation = (
        f"Measured {measured:.2f} gal" if measured is not None
        else f"Return code {details.get('return_code', 'unknown')}"
    )
    return f"{event_id} completed", observation


def _water_events(context: _TimelineContext) -> list[TimelineEvent]:
    """Draw releases, starts, and completions from the orchestrator log."""
    events = []
    orchestrator_path = context.directory / ORCHESTRATOR_EVENTS_CSV
    if not orchestrator_path.is_file():
        return events
    for row in _read_csv(orchestrator_path):
        kind = row.get("event", "").strip().lower()
        if kind not in WATER_EVENTS:
            continue
        try:
            timestamp = _timestamp(row["timestamp_pacific"])
            details = json.loads(row.get("details", "") or "{}")
        except (ValueError, json.JSONDecodeError):
            continue
        phase = _active_phase(context.phases, timestamp)
        if phase is None or timestamp >= context.run_end:
            continue
        event_id = row.get("event_id", "").strip() or "Water draw"
        milestone, observation = _water_milestone(context.directory, kind, event_id, details)
        events.append(context.event(phase, timestamp, milestone, observation, "Water draw"))
    return events


def _with_previous_offsets(events: list[TimelineEvent], run_end: datetime) -> tuple[TimelineEvent, ...]:
    """Sort milestones and fill in the time since each one's predecessor."""
    ordered = sorted(events, key=lambda item: (item.timestamp, item.source, item.milestone))
    previous_timestamp = ordered[0].timestamp if ordered else run_end
    result: list[TimelineEvent] = []
    for item in ordered:
        result.append(replace(
            item,
            after_previous_seconds=(item.timestamp - previous_timestamp).total_seconds(),
        ))
        previous_timestamp = item.timestamp
    return tuple(result)


def build_event_timeline(run_directory: Path | str) -> tuple[TimelineEvent, ...]:
    """Build a concise milestone sequence for one completed run.

    Milestones after the cleanup run_normal (or the last data point) are left out.
    """
    directory = Path(run_directory).resolve()
    verification = load_verification_data(directory)
    plot_data = load_run_plot_data(directory)
    phases = verification.phases
    run_end = max(
        verification.reports[-1].timestamp,
        plot_data.energy[-1].timestamp,
        plot_data.power[-1].timestamp,
    )
    if verification.verification_end is not None:
        run_end = min(run_end, verification.verification_end)
    context = _TimelineContext(directory, verification, plot_data, _phase_labels(phases), run_end)

    events: list[TimelineEvent] = []
    first_expected_timestamps: set[datetime] = set()
    for index, phase in enumerate(phases):
        end = phases[index + 1].timestamp if index + 1 < len(phases) else run_end
        events += _phase_events(context, phase, end, first_expected_timestamps)
    # Preserve the concise first-expected-state milestone above, then report every
    # subsequent state transition without repeating unchanged polling samples.
    events += _state_change_events(context, first_expected_timestamps)
    events += _power_events(context)
    events += _water_events(context)
    return _with_previous_offsets(events, run_end)


def _duration(seconds: float) -> str:
    """Format signed seconds as M:SS, or H:MM:SS from one hour."""
    sign = "-" if seconds < 0 else ""
    total = round(abs(seconds))
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{sign}{hours}:{minutes:02d}:{secs:02d}" if hours else f"{sign}{minutes}:{secs:02d}"


def write_event_timeline_csv(events: tuple[TimelineEvent, ...], path: Path | str) -> Path:
    """Write the milestones as CSV and return the resolved path."""
    destination = Path(path).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(CSV_COLUMNS)
        for item in events:
            writer.writerow([
                item.phase,
                item.timestamp.isoformat(sep=" "),
                _duration(item.after_command_seconds),
                _duration(item.after_previous_seconds),
                item.milestone,
                item.observation,
                item.source,
            ])
    return destination


def _draw_timeline_table(axis, events: tuple[TimelineEvent, ...]) -> None:
    """Fill the axis with the milestone table; rejected commands are shaded red."""
    axis.axis("off")
    rows = [[
        item.phase,
        _duration(item.after_command_seconds),
        _duration(item.after_previous_seconds),
        item.milestone,
        item.observation,
    ] for item in events]
    table = axis.table(
        cellText=rows,
        colLabels=TABLE_COLUMNS,
        cellLoc="left",
        colLoc="center",
        colWidths=TABLE_COLUMN_WIDTHS,
        bbox=[0, 0, 1, 1],
    )
    table.auto_set_font_size(False)
    table.set_fontsize(9.5)
    for (row, column), cell in table.get_celld().items():
        cell.set_edgecolor("#777777")
        cell.set_linewidth(0.6)
        if row == 0:
            cell.set_facecolor("#dbe6ef")
            cell.set_text_props(weight="bold")
        elif rows[row - 1][3] == "Command rejected":
            cell.set_facecolor("#f4cccc")
        elif row % 2 == 0:
            cell.set_facecolor("#f5f5f5")


def plot_event_timeline(
    run_directory: Path | str,
    *,
    output_path: Path | str | None = None,
    csv_output_path: Path | str | None = None,
    show: bool = False,
) -> tuple[Figure, Path | None, Path | None]:
    """Write the timeline CSV and draw it as a table figure.

    Returns:
        The figure, the saved image path (None without ``output_path``), and
        the CSV path (``event_timeline.csv`` in the run folder by default).
    """
    directory = Path(run_directory).resolve()
    events = build_event_timeline(directory)
    if not events:
        raise ValueError("no timeline milestones found")
    csv_destination = write_event_timeline_csv(
        events, csv_output_path or directory / CSV_FILENAME
    )
    # Reserve fixed physical space for the title and footnote, so short and
    # long timelines both start directly below the title.
    height = TITLE_HEIGHT_IN + FOOTER_HEIGHT_IN + (len(events) + 1) * ROW_HEIGHT_IN
    figure = new_figure((FIGURE_WIDTH_IN, height), show=show)
    _draw_timeline_table(figure.add_subplot(111), events)
    equipment = equipment_title_line(directory)
    title = [directory.name]
    if equipment:
        title.append(equipment)
    title.append("Command-Relative Event Timeline")
    figure.suptitle("\n".join(title), fontsize=14, y=0.985)
    figure.text(
        0.5, 0.012,
        "Operational state and commodity milestones are first observed at polling time. Component operation is inferred from aggregate current and power.",
        ha="center", fontsize=8, color="#555555",
    )
    figure.subplots_adjust(
        left=0.02, right=0.98,
        top=1 - TITLE_HEIGHT_IN / height, bottom=FOOTER_HEIGHT_IN / height,
    )
    return figure, finish_figure(figure, output_path, show=show), csv_destination


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--csv-output", type=Path)
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()
    try:
        _, image_path, csv_path = plot_event_timeline(
            args.run_directory,
            output_path=args.output or args.run_directory / PLOT_FILENAME,
            csv_output_path=args.csv_output,
            show=args.show,
        )
    except (OSError, ValueError, csv.Error) as exc:
        parser.exit(1, f"EVENT_TIMELINE_ERROR {type(exc).__name__}: {exc}\n")
    print(f"EVENT_TIMELINE {image_path}")
    print(f"EVENT_TIMELINE_CSV {csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
