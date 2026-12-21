"""Generate the report workbook and plots after a run's files are closed."""

from __future__ import annotations

import csv
import math
import sys
from pathlib import Path
from typing import IO

from software.reporting.conformance_report import generate_conformance_report


def _generate_energy_take_plot(run_directory: Path) -> Path | None:
    from software.plots.run_plot import plot_run

    return plot_run(
        run_directory,
        output_path=run_directory / "energy_take_power.png",
    )[1]


def _generate_energy_take_water_plot(run_directory: Path) -> Path | None:
    from software.plots.run_plot_water import plot_run_with_water

    return plot_run_with_water(
        run_directory,
        output_path=run_directory / "energy_take_power_water.png",
    )[1]


def _has_recorded_water_flow(run_directory: Path) -> bool:
    """Select the water plot only when raw draw data records positive flow."""
    for path in run_directory.glob("water_draw_*.csv"):
        with path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                try:
                    flow = float(row.get("flow_gpm", ""))
                except (TypeError, ValueError):
                    continue
                if math.isfinite(flow) and flow > 0:
                    return True
    return False


def _generate_selected_energy_take_plot(run_directory: Path) -> Path | None:
    if _has_recorded_water_flow(run_directory):
        return _generate_energy_take_water_plot(run_directory)
    return _generate_energy_take_plot(run_directory)


def _generate_state_verification_plot(run_directory: Path) -> Path | None:
    from software.plots.state_verification_plot import plot_state_verification

    return plot_state_verification(
        run_directory,
        output_path=run_directory / "operational_state_verification.png",
    )[1]


def _generate_temperature_power_water_plot(run_directory: Path) -> Path | None:
    if not _has_recorded_water_flow(run_directory):
        return None

    from software.plots.generate_temperature_power_water_plot import generate, load_hot_temperature

    if not load_hot_temperature(run_directory):
        return None
    return generate(run_directory, output_path=run_directory / "temperature_power_water.png")


def _generate_phase_summary(run_directory: Path) -> Path | None:
    from software.plots.phase_summary_plot import plot_phase_summary

    return plot_phase_summary(
        run_directory,
        output_path=run_directory / "phase_summary.png",
    )[1]


def _generate_water_draw_temperature_plot(run_directory: Path) -> Path | None:
    from software.plots.water_draw_temperature import generate, load_draws

    if not load_draws(run_directory):
        return None
    return generate(run_directory)


def _generate_event_timeline(run_directory: Path) -> Path | None:
    from software.reporting.event_timeline import plot_event_timeline

    return plot_event_timeline(
        run_directory,
        output_path=run_directory / "event_timeline.png",
        csv_output_path=run_directory / "event_timeline.csv",
    )[1]


def generate_final_outputs(
    run_directory: Path,
    *,
    output_stream: IO[str] | None = None,
    error_stream: IO[str] | None = None,
) -> None:
    """Generate independent report artifacts after all run files are closed."""
    output_stream = output_stream or sys.stdout
    error_stream = error_stream or sys.stderr
    tasks = (
        ("CONFORMANCE_REPORT", lambda: generate_conformance_report(run_directory)),
        (
            "ENERGY_TAKE_PLOT",
            lambda: _generate_selected_energy_take_plot(run_directory),
        ),
        (
            "TEMPERATURE_POWER_WATER_PLOT",
            lambda: _generate_temperature_power_water_plot(run_directory),
        ),
        (
            "WATER_DRAW_TEMPERATURE_PLOT",
            lambda: _generate_water_draw_temperature_plot(run_directory),
        ),
        (
            "STATE_VERIFICATION_PLOT",
            lambda: _generate_state_verification_plot(run_directory),
        ),
        (
            "PHASE_SUMMARY",
            lambda: _generate_phase_summary(run_directory),
        ),
        (
            "EVENT_TIMELINE",
            lambda: _generate_event_timeline(run_directory),
        ),
    )
    for label, generate in tasks:
        try:
            path = generate()
            print(f"{label} {path}" if path is not None else f"{label}_SKIPPED no data",
                  file=output_stream, flush=True)
        except Exception as artifact_error:
            print(
                f"{label}_ERROR {type(artifact_error).__name__}: {artifact_error}",
                file=error_stream,
                flush=True,
            )
