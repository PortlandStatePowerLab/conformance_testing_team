"""Plot measured outlet temperature and flow in one panel per water draw."""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import sys
from typing import Any

from matplotlib.figure import Figure

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root

from software.reporting.run_files import (
    CTA_EVENTS_CSV,
    ORCHESTRATOR_EVENTS_CSV,
    WATER_DRAW_GLOB,
    finite_float,
    iter_csv_rows,
    read_csv_rows,
)

OUTPUT_NAME = "water_draw_temperature.png"
SIDE_BY_SIDE_OUTPUT_NAME = "water_draw_temperature_side_by_side.png"
DRAW_LOG_PREFIXES = {"WATER_DRAW_READY", "WATER_DRAW_VALVE_OPEN", "WATER_DRAW_STOPPED"}
MINIMUM_FLOW_AXIS_MAX_GPM = 4.5
# State segments narrower than this fraction of the panel are left unlabeled.
STATE_LABEL_MIN_FRACTION = .035


# Kept as a public name for callers of the original helper.
finite = finite_float


@dataclass
class Draw:
    """One recorded water draw: (time, °F, GPM) samples plus stop details."""

    event_id: str
    start: datetime
    stop: datetime
    samples: list
    reason: str
    threshold: float | None
    kind: str


def _naive_timestamp(text: str) -> datetime:
    """Parse an ISO timestamp exactly as written, dropping any UTC offset."""
    return datetime.fromisoformat(text).replace(tzinfo=None)


def _draw_samples(rows: list[dict[str, str]]) -> tuple[list, datetime | None, str]:
    """Return (samples, valve-closed time, stop reason) from a draw CSV's rows."""
    samples = []
    stop = None
    reason = "not recorded"
    for row in rows:
        try:
            timestamp = _naive_timestamp(row.get("timestamp_pacific", ""))
        except ValueError:
            continue
        if row.get("stop_reason"):
            reason = row["stop_reason"]
        if row.get("valve_state") == "closed":
            stop = timestamp
            continue  # Closing rows repeat the last snapshot; they are not fresh samples.
        temp, flow = finite(row.get("hot_temp_f")), finite(row.get("flow_gpm"))
        if temp is not None or flow is not None:
            samples.append((timestamp, temp, flow))
    return samples, stop, reason


def _has_flow_and_temperature(samples: list) -> bool:
    return any(flow is not None and flow > 0 for _, _, flow in samples) and any(
        temp is not None for _, temp, _ in samples
    )


def _apply_draw_log(log: Path, details: dict[str, Any]) -> None:
    """Update threshold/kind/start/stop/reason from the draw's protocol log lines."""
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        prefix, _, payload = line.partition(" ")
        if prefix not in DRAW_LOG_PREFIXES:
            continue
        try:
            record = json.loads(payload)
            if prefix == "WATER_DRAW_READY":
                details["threshold"] = finite(record.get("stop_temp_f"))
                details["kind"] = str(record.get("draw_type", "")).replace("_", " ")
            elif prefix == "WATER_DRAW_VALVE_OPEN":
                details["start"] = _naive_timestamp(record["timestamp_pacific"])
            else:
                details["stop"] = _naive_timestamp(record["timestamp_pacific"])
                details["reason"] = record.get("stop_reason") or details["reason"]
                # Peak-based (DOE FHR) stops report their threshold only at the end.
                if details["threshold"] is None:
                    details["threshold"] = finite(record.get("stop_temp_f"))
        except (ValueError, KeyError, TypeError):
            continue


def _load_draw(path: Path) -> Draw | None:
    """Load one draw CSV (and its .log), or None without flow and temperature."""
    rows = read_csv_rows(path)
    samples, stop, reason = _draw_samples(rows)
    if not samples or not _has_flow_and_temperature(samples):
        return None
    samples.sort(key=lambda sample: sample[0])
    details: dict[str, Any] = {
        "start": samples[0][0], "stop": stop, "reason": reason, "threshold": None, "kind": "",
    }
    log = path.with_suffix(".log")
    if log.is_file():
        _apply_draw_log(log, details)
    event_id = next((row["event_id"] for row in rows if row.get("event_id")), path.stem)
    return Draw(event_id, details["start"], details["stop"] or samples[-1][0], samples,
                details["reason"], details["threshold"], details["kind"])


def _mark_cut_in_draws(directory: Path, draws: list[Draw]) -> None:
    """Report draws the orchestrator ended on an observed cut-in as such."""
    events = directory / ORCHESTRATOR_EVENTS_CSV
    if not events.is_file():
        return
    for row in iter_csv_rows(events):
        if row.get("event") != "water_draw_completed":
            continue
        try:
            details = json.loads(row.get("details") or "{}")
        except ValueError:
            continue
        if details.get("reason") == "cut_in_observed":
            for draw in draws:
                if draw.event_id == row.get("event_id"):
                    draw.reason = "cut_in_observed"


def load_draws(directory: Path) -> list[Draw]:
    """Return the run's draws that recorded positive flow and a temperature, by start."""
    draws = [draw for draw in map(_load_draw, directory.glob(WATER_DRAW_GLOB)) if draw is not None]
    _mark_cut_in_draws(directory, draws)
    return sorted(draws, key=lambda draw: draw.start)


@dataclass(frozen=True)
class _PanelContext:
    """Data shared by every draw panel."""

    phases: tuple
    verification: Any
    temperature_limits: tuple[float, float]
    flow_limit: float
    side_by_side: bool


def _load_phases(directory: Path) -> tuple:
    from software.plots.run_plot import _command_phases

    event_file = directory / CTA_EVENTS_CSV
    return _command_phases(read_csv_rows(event_file)) if event_file.is_file() else ()


def _load_verification(directory: Path):
    from software.plots.state_verification_plot import load_verification_data

    try:
        return load_verification_data(directory)
    except (ValueError, FileNotFoundError):
        return None


def _shared_limits(draws: list[Draw]) -> tuple[tuple[float, float], float]:
    """Return the shared temperature y-limits and flow y-maximum of all panels."""
    temperatures = [temp for draw in draws for _, temp, _ in draw.samples if temp is not None]
    temperatures += [draw.threshold for draw in draws if draw.threshold is not None]
    minimum, maximum = min(temperatures), max(temperatures)
    margin = max(2, (maximum - minimum) * .08)
    max_flow = max(flow for draw in draws for _, _, flow in draw.samples if flow is not None)
    return (
        (minimum - margin, maximum + max(10, (maximum - minimum) * .20)),
        max(MINIMUM_FLOW_AXIS_MAX_GPM, max_flow * 1.2),
    )


def _outer_grid(figure, count: int, side_by_side: bool):
    if side_by_side:
        return figure.add_gridspec(1, count, left=.065, right=.95, top=.80,
                                   bottom=.15, wspace=.30)
    return figure.add_gridspec(count, 1, left=.10, right=.90, top=.90,
                               bottom=.07, hspace=.32)


def _draw_command_band(command_axis, axis, draw: Draw, phases, elapsed) -> None:
    """Shade the CTA commands active during the draw, clipped to its window."""
    from software.plots.plot_common import phase_color

    # Clip command segments to each window, carrying in the active command.
    for pos, phase in enumerate(phases):
        phase_end = phases[pos + 1].timestamp if pos + 1 < len(phases) else draw.stop
        start, end = max(draw.start, phase.timestamp), min(draw.stop, phase_end)
        if end <= start:
            continue
        color = phase_color(phase.name, phase.accepted)
        axis.axvspan(elapsed(start), elapsed(end), color=color, alpha=.22, zorder=0)
        command_axis.axvspan(elapsed(start), elapsed(end), color=color)
        command_axis.text((elapsed(start) + elapsed(end)) / 2, .5,
                          phase.name if phase.accepted else f"{phase.name} rejected",
                          ha="center", va="center", fontsize=10, fontweight="bold", clip_on=True)
    if not phases:
        command_axis.text(.5, .5, "No recorded CTA command", transform=command_axis.transAxes,
                          ha="center", va="center", fontsize=9)
    command_axis.set_ylim(0, 1)
    command_axis.set_yticks([])
    command_axis.tick_params(axis="x", bottom=False, labelbottom=False)


def _draw_measurements(axis, flow_axis, draw: Draw, elapsed, duration: float,
                       context: _PanelContext) -> None:
    """Plot temperature, flow, the stop threshold, and start/stop markers."""
    from software.plots.generate_temperature_power_water_plot import TEMPERATURE_COLOR
    from software.plots.run_plot_water import WATER_COLOR

    minutes = [elapsed(timestamp) for timestamp, _, _ in draw.samples]
    flows = [value if value is not None else math.nan for _, _, value in draw.samples]
    temperature, = axis.plot(minutes, [temp if temp is not None else math.nan for _, temp, _ in draw.samples],
                             color=TEMPERATURE_COLOR, label="Hot Water Temperature", linewidth=1.35, zorder=5)
    flow, = flow_axis.plot(minutes, flows, color=WATER_COLOR, label="Water Draw", linewidth=1.1, alpha=.62)
    flow_axis.fill_between(minutes, flows, color=WATER_COLOR, alpha=.09)
    handles = [temperature, flow]
    if draw.threshold is not None:
        handles.append(axis.axhline(draw.threshold, color="#b64632", linestyle="--", linewidth=.9,
                                    label=f"Stop threshold: {draw.threshold:g} °F"))
    for x, label in ((0, "Draw start"), (duration, "Draw stop")):
        axis.axvline(x, color="#555555", linestyle="--", linewidth=.8)
        axis.text(x, .02, label, transform=axis.get_xaxis_transform(), rotation=90,
                  va="bottom", ha="right", fontsize=8, color="#444444")
    axis.set_ylabel("Hot Water Temperature (°F)", color=TEMPERATURE_COLOR)
    axis.tick_params(axis="y", colors=TEMPERATURE_COLOR)
    flow_axis.set_ylabel("Water Flow (GPM)", color=WATER_COLOR)
    flow_axis.tick_params(axis="y", colors=WATER_COLOR)
    axis.set_ylim(*context.temperature_limits)
    flow_axis.set_ylim(0, context.flow_limit)
    axis.set_xlim(0, max(duration, .01))
    axis.tick_params(axis="x", bottom=False, labelbottom=False)
    axis.grid(color="#b0b0b0", alpha=.45)
    axis.legend(handles=handles, loc="upper center", ncol=len(handles), fontsize=8)


def _window_status_segments(draw: Draw, verification) -> list[list]:
    """Return [start, end, (state, status)] segments clipped to the draw window."""
    from software.plots.state_verification_plot import verification_status

    reports = verification.reports if verification is not None else ()
    segments: list[list] = []
    for pos, report in enumerate(reports):
        end = reports[pos + 1].timestamp if pos + 1 < len(reports) else draw.stop
        start, end = max(draw.start, report.timestamp), min(draw.stop, end)
        if verification.verification_end is not None:
            end = min(end, verification.verification_end)
        if end <= start:
            continue
        status = verification_status(report, verification.phases)
        key = (report.name, status)
        if segments and segments[-1][2] == key:
            segments[-1][1] = end
        else:
            segments.append([start, end, key])
    return segments


def _draw_state_band(state_axis, segments, elapsed, width: float, side_by_side: bool) -> None:
    """Shade the verification status of each reported state during the draw."""
    from software.plots.plot_common import STATUS_COLORS

    state_axis.set_facecolor("white" if side_by_side else "#eeeeee")
    for start, end, (name, status) in segments:
        x1, x2 = elapsed(start), elapsed(end)
        state_axis.axvspan(x1, x2, color=STATUS_COLORS[status])
        state_axis.axvline(x1, color="#777777", linewidth=.65)
        if (x2 - x1) / width >= STATE_LABEL_MIN_FRACTION:
            state_axis.text((x1 + x2) / 2, .5, "\n".join(name.split()), ha="center", va="center",
                            fontsize=7.5, linespacing=.9, clip_on=True)
    if not segments:
        state_axis.text(.5, .5, "No reported operational state", transform=state_axis.transAxes,
                        ha="center", va="center", fontsize=8)
    state_axis.set_ylim(0, 1)
    state_axis.set_yticks([])
    state_axis.set_ylabel("Operational\nState", rotation=0, ha="right", va="center", labelpad=10)
    state_axis.set_xlabel("Minutes since valve opened")


def _draw_panel(figure, cell, draw: Draw, context: _PanelContext) -> None:
    """Draw one draw's command strip, temperature/flow panel, and state band."""
    grid = cell.subgridspec(3, 1, height_ratios=(.08, 1, .18), hspace=.025)
    command_axis = figure.add_subplot(grid[0])
    axis = figure.add_subplot(grid[1], sharex=command_axis)
    flow_axis = axis.twinx()
    state_axis = figure.add_subplot(grid[2], sharex=axis)

    def elapsed(timestamp):
        return (timestamp - draw.start).total_seconds() / 60

    duration = max(0, elapsed(draw.stop))
    _draw_command_band(command_axis, axis, draw, context.phases, elapsed)
    command_axis.set_title(f"{draw.event_id}" + (f" ({draw.kind})" if draw.kind else "")
                           + ("\n" if context.side_by_side else " | ")
                           + f"Stop at {duration:.2f} min: {draw.reason.replace('_', ' ')}",
                           fontsize=10, loc="left", pad=8)
    _draw_measurements(axis, flow_axis, draw, elapsed, duration, context)
    _draw_state_band(state_axis, _window_status_segments(draw, context.verification), elapsed,
                     max(duration, .01), context.side_by_side)
    for band in (command_axis, state_axis):
        for spine in band.spines.values():
            spine.set_color("#777777")
            spine.set_linewidth(.8)


def build_figure(directory: Path, *, side_by_side: bool = False) -> Figure:
    """Build stacked (or side-by-side) panels, one per draw, with shared y-scales.

    Raises:
        ValueError: if no draw recorded both flow and temperature.
    """
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from software.station.equipment_metadata import equipment_title_line

    draws = load_draws(directory)
    if not draws:
        raise ValueError("no water draws with recorded flow and temperature")
    phases = _load_phases(directory)
    verification = _load_verification(directory)
    temperature_limits, flow_limit = _shared_limits(draws)
    context = _PanelContext(phases, verification, temperature_limits, flow_limit, side_by_side)
    figure = Figure(figsize=(9 * len(draws), 6.75) if side_by_side else (13.5, 5 * len(draws) + .8))
    FigureCanvasAgg(figure)
    equipment = equipment_title_line(directory)
    figure.suptitle(directory.name + (f"\n{equipment}" if equipment else ""), fontsize=13, y=.985)
    outer = _outer_grid(figure, len(draws), side_by_side)
    for index, draw in enumerate(draws):
        _draw_panel(figure, outer[index], draw, context)
    return figure


def generate(directory: Path, output_path: Path | None = None, *, side_by_side: bool = False) -> Path:
    """Save the draw panels (default name depends on the layout) and return the path."""
    directory = Path(directory).resolve()
    figure = build_figure(directory, side_by_side=side_by_side)
    name = SIDE_BY_SIDE_OUTPUT_NAME if side_by_side else OUTPUT_NAME
    destination = Path(output_path or directory / name).resolve()
    try:
        figure.savefig(destination, dpi=160, bbox_inches="tight")
    finally:
        figure.clear()
    return destination


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--side-by-side", action="store_true", help="Use horizontal panels ending at each draw's stop time")
    args = parser.parse_args()
    print(generate(args.run_directory, args.output, side_by_side=args.side_by_side))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
