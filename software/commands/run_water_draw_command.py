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
from software.helpers.exception_notes import add_exception_note
from software.runtime import run_controlled_water_draw
from software.valve import build_gpio_valve


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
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


def main(argv: Sequence[str] | None = None) -> int:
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
        cleanup_error = workflow_error
        try:
            if valve is not None:
                valve.cleanup()
        except BaseException as valve_cleanup_error:
            if cleanup_error is None:
                cleanup_error = valve_cleanup_error
            else:
                add_exception_note(
                    cleanup_error,
                    f"Valve cleanup also failed: {valve_cleanup_error!r}"
                )

        try:
            sensor_session.close()
        except BaseException as sensor_close_error:
            if cleanup_error is None:
                cleanup_error = sensor_close_error
            else:
                add_exception_note(
                    cleanup_error,
                    f"Sensor session cleanup also failed: {sensor_close_error!r}"
                )

        if workflow_error is None and cleanup_error is not None:
            raise cleanup_error
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
