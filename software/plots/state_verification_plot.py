#!/usr/bin/env python3
"""Plot commanded, expected, and reported CTA operational states for one run."""

from __future__ import annotations

import argparse
import csv
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from pathlib import Path

from matplotlib.figure import Figure

from software.station.equipment_metadata import equipment_title_line
from software.plots.time_axis import apply_clock_ticks

from software.plots.run_plot import (
    _command_phases,
    _duck_curve_display_start,
    _phase_name,
    _read_csv,
    _shift,
    _timestamp,
)


PLOT_FILENAME = "operational_state_verification.png"


@dataclass(frozen=True)
class ExpectedPhase:
    timestamp: datetime
    name: str
    expected_states: frozenset[int]
    accepted: bool = True
    result: str = ""
    event_id: str = ""


@dataclass(frozen=True)
class StateReport:
    timestamp: datetime
    code: int
    name: str


@dataclass(frozen=True)
class VerificationData:
    phases: tuple[ExpectedPhase, ...]
    reports: tuple[StateReport, ...]
    verification_end: datetime | None = None


def _enabled(value: str) -> bool:
    return value.strip().lower() in {"true", "1", "yes", "y"}


def _expected_states(value: str) -> frozenset[int]:
    try:
        return frozenset(int(item.strip()) for item in value.split("|") if item.strip())
    except ValueError as exc:
        raise ValueError(f"invalid expected_operational_states: {value}") from exc


def _acknowledged(row: dict[str, str]) -> bool:
    event = row.get("event", "").strip().lower()
    result = row.get("result", "").strip().lower()
    return (event == "application_ack" and result == "ack") or (
        event == "intermediate_response" and result == "success"
    )


def load_verification_data(run_directory: Path | str) -> VerificationData:
    """Match scheduled outcomes to expectations, retaining older ACK-only logs."""
    directory = Path(run_directory).resolve()
    if not directory.is_dir():
        raise NotADirectoryError(f"run directory not found: {directory}")

    scheduled: dict[str, deque[frozenset[int]]] = defaultdict(deque)
    by_id: dict[str, tuple[str, frozenset[int]]] = {}
    for row in _read_csv(directory / "master_schedule.csv"):
        action = row.get("action", "").strip().lower()
        if not _enabled(row.get("enabled", "")) or _phase_name(action) is None:
            continue
        expected = _expected_states(row.get("expected_operational_states", ""))
        if not expected:
            raise ValueError(f"scheduled CTA action has no expected states: {action}")
        scheduled[action].append(expected)
        event_id = row.get("event_id", "").strip()
        if event_id:
            if event_id in by_id:
                raise ValueError(f"duplicate scheduled CTA event_id: {event_id}")
            by_id[event_id] = (action, expected)

    reports: list[StateReport] = []
    event_rows = _read_csv(directory / "cta_events.csv")
    for row in event_rows:
        if row.get("event", "").strip().lower() == "operational_state":
            raw_code = row.get("operational_state", "").strip()
            if raw_code:
                reports.append(
                    StateReport(
                        _timestamp(row["timestamp_pacific"]),
                        int(raw_code),
                        row.get("operational_state_name", "").strip() or f"State {raw_code}",
                    )
                )

    outcomes = [
        row for row in event_rows
        if row.get("event", "") in {"command_completed", "command_rejected", "command_exception"}
        and row.get("source", "").strip() in {"", "schedule"}
        and row.get("event_id", "").strip()
        and _phase_name(row.get("command", ""))
    ]
    indexed = bool(by_id and outcomes)
    if indexed:
        phases = _scheduled_phases(outcomes, by_id)
        verification_end = None
    else:
        phases, verification_end = _legacy_phases(event_rows, scheduled)

    if not phases:
        raise ValueError("no matching scheduled CTA phases found")
    if not reports:
        raise ValueError("no reported operational states found")
    phases.sort(key=lambda item: item.timestamp)
    if verification_end is None:
        # Older sessions may have only an ACK for the final cleanup command.
        cleanup_times = [
            _timestamp(row["timestamp_pacific"])
            for row in event_rows
            if row.get("command", "").strip().lower() == "run_normal"
            and ((not indexed and _acknowledged(row)) or (
                row.get("source") == "shutdown" and row.get("event") == "command_completed"
                and row.get("result") in {"ok", "success"}
            ))
            and _timestamp(row["timestamp_pacific"]) > phases[-1].timestamp
        ]
        if cleanup_times:
            verification_end = min(cleanup_times)
    return VerificationData(
        tuple(phases),
        tuple(sorted(reports, key=lambda item: item.timestamp)),
        verification_end,
    )


def _scheduled_phases(
    outcomes: list[dict[str, str]],
    by_id: dict[str, tuple[str, frozenset[int]]],
) -> list[ExpectedPhase]:
    # Device ACKs do not carry schedule IDs. Only the controller's terminal
    # outcome identifies the action, including consecutive identical commands.
    phases = []
    seen = set()
    for row in outcomes:
        event_id = row["event_id"].strip()
        command = row["command"].strip().lower()
        if event_id in seen or event_id not in by_id:
            continue
        action, expected = by_id[event_id]
        name = _phase_name(command)
        if action != command or name is None:
            continue
        result = row.get("result", "").strip().lower()
        accepted = row["event"] == "command_completed" and result in {"ok", "success"}
        phases.append(ExpectedPhase(
            _timestamp(row["timestamp_pacific"]), name, expected,
            accepted, "" if accepted else result or row["event"], event_id,
        ))
        seen.add(event_id)
    return phases


def _legacy_phases(
    event_rows: list[dict[str, str]],
    scheduled: dict[str, deque[frozenset[int]]],
) -> tuple[list[ExpectedPhase], datetime | None]:
    phases: list[ExpectedPhase] = []
    verification_end = None
    for phase in _command_phases(event_rows):
        if scheduled[phase.command]:
            phases.append(
                ExpectedPhase(
                    phase.timestamp,
                    phase.name,
                    scheduled[phase.command].popleft(),
                    phase.accepted,
                    phase.result,
                )
            )
        elif (
            phase.command == "run_normal"
            and phase.accepted
            and phases
            and verification_end is None
        ):
            # The runner sends an unscheduled run_normal during final cleanup.
            # Its acknowledgement ends verification of the last test phase.
            verification_end = phase.timestamp

    return phases, verification_end


def _phase_at(phases: tuple[ExpectedPhase, ...], timestamp: datetime) -> ExpectedPhase | None:
    active: ExpectedPhase | None = None
    for phase in phases:
        if phase.timestamp > timestamp:
            break
        active = phase
    return active


def verification_status(
    report: StateReport,
    phases: tuple[ExpectedPhase, ...],
    *,
    grace_seconds: float = 60,
) -> str:
    phase = _phase_at(phases, report.timestamp)
    if phase is None:
        return "No expectation"
    if report.code in phase.expected_states:
        return "Pass" if phase.accepted else "Fail"
    if not phase.accepted:
        return "Fail"
    if (report.timestamp - phase.timestamp).total_seconds() <= grace_seconds:
        return "Grace"
    return "Fail"


def _segments(items, key, end: datetime):
    """Yield consecutive equal-key segments as (start, end, item)."""
    if not items:
        return
    start = items[0].timestamp
    current = items[0]
    for item in items[1:]:
        if key(item) != key(current):
            yield start, item.timestamp, current
            start = item.timestamp
            current = item
    yield start, end, current


def _fit_segment_labels(figure, labels, total_seconds):
    """Fit labels to rendered segment width rather than an elapsed-time cutoff."""
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    for text, duration, fallback in labels:
        axis = text.axes
        available = axis.get_window_extent(renderer).width * duration / total_seconds - 6
        original = text.get_text()
        fits = False
        for candidate in dict.fromkeys((original, fallback)):
            text.set_text(candidate)
            for size in (9, 8, 7, 6.5):
                text.set_fontsize(size)
                bounds = text.get_window_extent(renderer)
                if bounds.width <= available and bounds.height <= axis.get_window_extent(renderer).height - 6:
                    fits = True
                    break
            if fits:
                break
        text.set_visible(fits)


def plot_state_verification(
    run_directory: Path | str,
    *,
    scenario_start: time | None = None,
    grace_seconds: float = 60,
    output_path: Path | str | None = None,
    show: bool = False,
) -> tuple[Figure, Path | None]:
    """Create and optionally save/display an operational-state verification plot."""
    if grace_seconds < 0:
        raise ValueError("grace_seconds cannot be negative")
    directory = Path(run_directory).resolve()
    data = load_verification_data(directory)
    actual_start = min(data.reports[0].timestamp, data.phases[0].timestamp)
    actual_end = max(data.reports[-1].timestamp, data.phases[-1].timestamp)
    if data.verification_end is not None:
        actual_end = min(actual_end, data.verification_end)
    display_start = _duck_curve_display_start(
        actual_start, data.phases, scenario_start=scenario_start
    )
    display_end = _shift(actual_end, actual_start, display_start)

    phases = tuple(
        replace(item, timestamp=_shift(item.timestamp, actual_start, display_start))
        for item in data.phases
    )
    reports = tuple(
        StateReport(
            _shift(item.timestamp, actual_start, display_start), item.code, item.name
        )
        for item in data.reports
        if item.timestamp < actual_end
    )
    # Only legacy plots align the first ACK to the start of the graph.
    # Moving a recorded completion would shorten its actual grace interval.
    if not phases[0].event_id and (phases[0].timestamp - display_start).total_seconds() <= grace_seconds:
        phases = (replace(phases[0], timestamp=display_start),) + phases[1:]

    if show:
        import matplotlib.pyplot as plt

        figure = plt.figure(figsize=(12, 5.5))
    else:
        from matplotlib.backends.backend_agg import FigureCanvasAgg

        figure = Figure(figsize=(12, 5.5))
        FigureCanvasAgg(figure)
    grid = figure.add_gridspec(3, 1, height_ratios=(0.9, 1.25, 0.55), hspace=0.04)
    command_axis = figure.add_subplot(grid[0])
    report_axis = figure.add_subplot(grid[1], sharex=command_axis)
    result_axis = figure.add_subplot(grid[2], sharex=command_axis)

    phase_colors = {"ALU": "#cfe8cf", "Load Up": "#cfe8cf", "Shed": "#f8d58a", "CP": "#f8d58a", "GE": "#efaaaa", "Normal": "#dbe6ef"}
    total_seconds = max((display_end - display_start).total_seconds(), 1)
    for start, end, phase in _segments(
        phases,
        lambda item: (item.event_id, item.name, item.expected_states, item.accepted, item.result),
        display_end,
    ):
        command_axis.axvspan(
            start,
            end,
            facecolor=phase_colors.get(phase.name, "#eeeeee") if phase.accepted else "white",
        )
        command_axis.axvline(start, color="#666666", linewidth=0.8)
        codes = sorted(phase.expected_states)
        segment_fraction = (end - start).total_seconds() / total_seconds
        if segment_fraction < 0.06:
            expected = f"Exp.\n{'|'.join(str(code) for code in codes)}"
            phase_fontsize = 8
            expected_fontsize = 6.5
        elif segment_fraction < 0.11:
            expected = f"Expected:\n{' or '.join(str(code) for code in codes)}"
            phase_fontsize = 9
            expected_fontsize = 7
        else:
            expected = f"Expected: {' or '.join(str(code) for code in codes)}"
            phase_fontsize = 11
            expected_fontsize = 8
        midpoint = start + (end - start) / 2
        command_axis.text(
            midpoint, 0.6,
            phase.name if phase.accepted else f"{phase.name}\nRejected: {phase.result}",
            ha="center", va="center",
            fontweight="bold", fontsize=phase_fontsize, clip_on=True
        )
        command_axis.text(
            midpoint, 0.23, expected, ha="center", va="center",
            fontsize=expected_fontsize, linespacing=0.9, clip_on=True
        )

    segment_labels = []
    state_colors = {0: "#dbe6ef", 1: "#cfe8cf", 2: "#f8d58a", 3: "#b7ddb7", 4: "#efc875", 5: "#dddddd", 6: "#9dcc9d"}
    for start, end, report in _segments(reports, lambda item: (item.code, item.name), display_end):
        report_axis.axvspan(start, end, color=state_colors.get(report.code, "#dddddd"))
        report_axis.axvline(start, color="#777777", linewidth=0.6)
        if end > start:
            midpoint = start + (end - start) / 2
            segment_fraction = (end - start).total_seconds() / total_seconds
            if segment_fraction < 0.06:
                state_label = f"{report.code}\n" + "\n".join(report.name.split())
                state_fontsize = 6.5
            elif segment_fraction < 0.11:
                state_label = f"{report.code}\n" + "\n".join(report.name.split())
                state_fontsize = 7.5
            else:
                state_label = f"{report.code}\n{report.name}"
                state_fontsize = 9
            label = report_axis.text(
                midpoint, 0.5, state_label, ha="center", va="center",
                fontsize=state_fontsize, linespacing=0.9, clip_on=True
            )
            segment_labels.append((label, (end - start).total_seconds(), str(report.code)))

    statuses = tuple(
        StateReport(
            report.timestamp,
            report.code,
            verification_status(report, phases, grace_seconds=grace_seconds),
        )
        for report in reports
    )
    status_colors = {"Pass": "#9fd39f", "Grace": "#ffe29a", "Fail": "#ee9999", "No expectation": "#dddddd"}
    for start, end, item in _segments(statuses, lambda value: value.name, display_end):
        result_axis.axvspan(start, end, color=status_colors[item.name])
        if end > start:
            midpoint = start + (end - start) / 2
            label = result_axis.text(midpoint, 0.5, item.name, ha="center", va="center", fontweight="bold", fontsize=9)
            segment_labels.append((label, (end - start).total_seconds(), item.name.replace(" ", "\n")))

    for axis, label in ((command_axis, "Command"), (report_axis, "Reported"), (result_axis, "Verification")):
        axis.set_ylim(0, 1)
        axis.set_yticks([])
        axis.set_ylabel(label, rotation=0, ha="right", va="center", labelpad=12)
        axis.set_xlim(display_start, display_end)
        for spine in axis.spines.values():
            spine.set_color("#666666")
            spine.set_linewidth(0.8)
    command_axis.tick_params(axis="x", bottom=False, labelbottom=False)
    report_axis.tick_params(axis="x", bottom=False, labelbottom=False)
    apply_clock_ticks(result_axis, display_start, display_end)
    result_axis.set_xlabel("Duck-Curve Time")
    result_axis.tick_params(axis="x", rotation=45)
    equipment_line = equipment_title_line(directory)
    title_lines = [directory.name]
    if equipment_line:
        title_lines.append(equipment_line)
    title_lines.append("Operational-State Verification")
    command_axis.set_title("\n".join(title_lines), pad=10)
    figure.subplots_adjust(left=0.12, right=0.98, bottom=0.18, top=0.82, hspace=0.04)

    _fit_segment_labels(figure, segment_labels, total_seconds)

    destination: Path | None = None
    if output_path is not None:
        destination = Path(output_path).resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        figure.savefig(destination, dpi=160, bbox_inches="tight")
    if show:
        plt.show()
    return figure, destination


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--start",
        help="override automatic 9:10 PM event-end alignment with start time HH:MM",
    )
    parser.add_argument("--grace-seconds", type=float, default=60)
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()
    try:
        output = args.output or args.run_directory / PLOT_FILENAME
        _, destination = plot_state_verification(
            args.run_directory,
            scenario_start=time.fromisoformat(args.start) if args.start else None,
            grace_seconds=args.grace_seconds,
            output_path=output,
            show=args.show,
        )
    except (OSError, ValueError, csv.Error) as exc:
        parser.exit(1, f"STATE_VERIFICATION_PLOT_ERROR {type(exc).__name__}: {exc}\n")
    print(f"STATE_VERIFICATION_PLOT {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
