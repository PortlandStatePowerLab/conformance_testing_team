"""Plot hot-water draws with independent temperature scales and reported CTA setpoints."""

from __future__ import annotations

import argparse
import csv
import json
import math
from datetime import datetime
from functools import partial
from pathlib import Path

from matplotlib.lines import Line2D

if __package__ in (None, ""):
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from software.plots import water_draw_temperature as base
from software.station.equipment_metadata import event_setpoint_f

OUTPUT_NAME = "water_draw_temperature_dynamic.png"
SETPOINT_COLOR = "#146442"


def _readings(directory, equipment):
    path = directory / "cta_events.csv"
    readings = []
    if path.is_file():
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                value = event_setpoint_f(row, equipment)
                if value is None:
                    continue
                try:
                    timestamp = datetime.fromisoformat(row["timestamp_pacific"]).replace(tzinfo=None)
                except (KeyError, TypeError, ValueError):
                    continue
                readings.append((timestamp, value))
    return sorted(readings, key=lambda item: item[0])


def _draw_points(draw, readings):
    """Carry in the latest observation and retain every in-draw query timestamp."""
    points = []
    for timestamp, value in readings:
        if timestamp > draw.stop:
            break
        if timestamp <= draw.start:
            points = [(draw.start, value, timestamp)]
        else:
            points.append((timestamp, value, timestamp))
    return points


def _plot_steps(axis, draw, points, phases):
    minutes = [(t - draw.start).total_seconds() / 60 for t, _, _ in points]
    values = [v for _, v, _ in points]
    end = (draw.stop - draw.start).total_seconds() / 60
    line, = axis.step(minutes + [end], values + [values[-1]], where="post",
                      color=SETPOINT_COLOR, linestyle="--", linewidth=1.6,
                      label="CTA Temp Setpoint")
    # A point at zero may be an earlier observation, not a sample at valve opening.
    actual = [i for i, (_, _, t) in enumerate(points) if t >= draw.start]
    line.set_marker("o")
    line.set_markersize(4)
    line.set_markevery(actual)
    changes = [0] + [i for i in actual if i and values[i] != values[i - 1]]
    for pos, i in enumerate(changes):
        right = minutes[changes[pos + 1]] if pos + 1 < len(changes) else end
        x = (minutes[i] + right) / 2
        label = f"{values[i]:.0f} °F"
        prior = i == 0 and any(points[0][2] < p.timestamp <= draw.start and p.accepted for p in phases)
        if prior:
            label += " (prior reading)"
        short = right - minutes[i] < end * (.2 if prior else .06)
        shift = 0
        if short:
            shift = 80 if prior else 45
            if x > end / 2:
                shift = -shift
        axis.annotate(label, (x, values[i]), xytext=(shift, 5), textcoords="offset points",
                      ha="center", fontsize=9, weight="bold", color=SETPOINT_COLOR,
                      bbox=dict(fc="white", alpha=.85, ec="none", pad=1),
                      arrowprops=dict(arrowstyle="-", color=SETPOINT_COLOR) if short else None)
    return line


def _panel(axis, draw, handles, phases, *, readings, baseline):
    points = _draw_points(draw, readings)
    normal = "N/A" if baseline is None else f"{baseline:g} °F"
    normal_key = Line2D([], [], linestyle="none", label=f"Normal Temp Setpoint ({normal})")
    cta_key = (_plot_steps(axis, draw, points, phases) if points else
               Line2D([], [], linestyle="none", label="CTA Temp Setpoint (N/A)"))
    keys = [handles[0], normal_key, cta_key, *handles[1:]]
    axis.legend(handles=keys, loc="upper center", ncol=3 if draw.threshold is not None else 4,
                columnspacing=.7, fontsize=10)

    values = [v for _, v, _ in draw.samples if v is not None]
    values.extend(v for _, v, _ in points)
    if draw.threshold is not None:
        values.append(draw.threshold)
    low = 10 * math.floor((min(values) - 5) / 10)
    peak = max(values)
    # Reserve space for a second legend row on temperature-limited draws.
    padding = max(15, (peak - low) * (.32 if draw.threshold is not None else .2))
    high = 10 * math.ceil((peak + padding) / 10)
    axis.set_ylim(low, high)
    if high - low <= 110:
        axis.set_yticks(range(low, high + 1, 10))


def build_figure(directory: Path):
    snapshot = directory / "equipment.json"
    equipment = json.loads(snapshot.read_text(encoding="utf-8-sig")) if snapshot.is_file() else {}
    panel = partial(_panel, readings=_readings(directory, equipment),
                    baseline=base.finite(equipment.get("temperature_setpoint_f")))
    return base.build_figure(directory, configure_panel=panel)


def generate(directory: Path, output_path: Path | None = None) -> Path:
    directory = Path(directory).resolve()
    destination = Path(output_path or directory / OUTPUT_NAME).resolve()
    figure = build_figure(directory)
    try:
        figure.savefig(destination, dpi=160, bbox_inches="tight")
    finally:
        figure.clear()
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    print(generate(args.run_directory, args.output))
