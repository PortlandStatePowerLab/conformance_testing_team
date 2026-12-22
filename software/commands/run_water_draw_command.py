"""Command-line entrypoint for one manual commissioning water draw."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path
import sys

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root

from software.cold_water.station_sensor_source import (
    build_station_sensor_session,
)
from software.common.exception_notes import add_exception_note
from software.runtime import run_controlled_water_draw
from software.valve import build_gpio_valve


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse the draw volume and optional runtime limit."""
    parser = argparse.ArgumentParser(
        description="Run one manual commissioning water draw"
    )
    parser.add_argument("--target-gal", type=float, required=True)
    parser.add_argument(
        "--max-run-minutes",
        type=float,
        default=None,
        help="override the controlled water-draw runtime limit",
    )
    return parser.parse_args(argv)


def _close_hardware(valve, sensor_session, workflow_error: BaseException | None) -> None:
    """Clean up the valve, then the sensors, even if one fails.

    Later failures become notes on the first error. A cleanup error is raised
    only when the draw itself succeeded; otherwise the draw error propagates.
    """
    cleanup_error = workflow_error
    for description, close in (
        ("Valve", valve.cleanup if valve is not None else None),
        ("Sensor session", sensor_session.close),
    ):
        if close is None:
            continue
        try:
            close()
        except BaseException as error:
            if cleanup_error is None:
                cleanup_error = error
            else:
                add_exception_note(
                    cleanup_error, f"{description} cleanup also failed: {error!r}"
                )
    if workflow_error is None and cleanup_error is not None:
        raise cleanup_error


def main(argv: Sequence[str] | None = None) -> int:
    """Validate arguments and run one controlled draw; return 0 on success."""
    args = parse_args(argv)
    if args.target_gal <= 0.0:
        raise SystemExit("--target-gal must be greater than zero")
    if args.max_run_minutes is not None and args.max_run_minutes <= 0.0:
        raise SystemExit("--max-run-minutes must be greater than zero")

    sensor_session = build_station_sensor_session()
    valve = None
    workflow_error: BaseException | None = None
    try:
        valve = build_gpio_valve()
        sensor_session.reader.get_sensor_snapshot()
        run_controlled_water_draw(
            args.target_gal,
            sensor_reader=sensor_session.reader,
            valve=valve,
            max_run_minutes=args.max_run_minutes,
        )
    except BaseException as error:
        workflow_error = error
        raise
    finally:
        _close_hardware(valve, sensor_session, workflow_error)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
