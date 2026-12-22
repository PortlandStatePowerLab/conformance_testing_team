"""Calibrate station hot-water temperature with three reference checks.

Pairs three Bomata thermometer readings with the hot-water sensor while the
valve runs, and saves the average offset to the ``hot_water_temp`` section.
"""

from __future__ import annotations

import argparse
import socket
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root

from software.calibration_tools.calibration_session import (
    is_station_name,
    read_console_value,
    release_resource,
    save_station_section,
)
from software.cold_water.station_sensor_source import build_station_sensor_session
from software.sensors import SensorSnapshot
from software.valve import build_gpio_valve


CHECK_COUNT = 3
CALIBRATION_TIMEOUT_SECONDS = 240.0
TIMEOUT_MESSAGE = "hot-water calibration exceeded 240 seconds"
PACIFIC = ZoneInfo("America/Los_Angeles")
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CALIBRATION_DIRECTORY = REPOSITORY_ROOT / "saved_data" / "calibration"


class CalibrationTimedOut(RuntimeError):
    """Indicate that the valve-open calibration deadline expired."""


class SnapshotReader(Protocol):
    """Anything that returns station sensor snapshots."""
    def get_sensor_snapshot(self) -> SensorSnapshot:
        """Return the current station sensor snapshot."""


ReferenceReader = Callable[[int, float], float]


@dataclass(frozen=True)
class HotWaterCalibrationResult:
    """Store the three-check hot-water offset calculation."""

    reference_readings_f: tuple[float, ...]
    uncalibrated_readings_f: tuple[float, ...]
    raw_count_readings: tuple[int, ...]
    average_reference_temp_f: float
    average_uncalibrated_temp_f: float
    average_raw_counts: float
    correction_offset_f: float


def _mean(values: Sequence[float | int]) -> float:
    """Arithmetic mean of a non-empty sequence."""
    return sum(values) / len(values)


def calculate_hot_water_calibration(
    sensor_reader: SnapshotReader,
    reference_reader: ReferenceReader,
    *,
    deadline: float,
    monotonic: Callable[[], float] | None = None,
) -> HotWaterCalibrationResult:
    """Capture three paired reference/sensor readings before ``deadline``."""
    clock = monotonic or time.monotonic
    references: list[float] = []
    sensor_temperatures: list[float] = []
    raw_counts: list[int] = []

    for check_number in range(1, CHECK_COUNT + 1):
        if clock() >= deadline:
            raise CalibrationTimedOut(TIMEOUT_MESSAGE)
        reference_temp_f = float(reference_reader(check_number, deadline))
        if clock() >= deadline:
            raise CalibrationTimedOut(TIMEOUT_MESSAGE)
        snapshot = sensor_reader.get_sensor_snapshot()
        references.append(reference_temp_f)
        sensor_temperatures.append(float(snapshot.hot_temp_f))
        raw_counts.append(int(snapshot.hot_raw_counts))

    average_reference = _mean(references)
    average_sensor = _mean(sensor_temperatures)
    return HotWaterCalibrationResult(
        reference_readings_f=tuple(references),
        uncalibrated_readings_f=tuple(sensor_temperatures),
        raw_count_readings=tuple(raw_counts),
        average_reference_temp_f=average_reference,
        average_uncalibrated_temp_f=average_sensor,
        average_raw_counts=_mean(raw_counts),
        correction_offset_f=average_reference - average_sensor,
    )


def calibration_section(
    result: HotWaterCalibrationResult,
    *,
    calibrated_at: datetime | None = None,
) -> dict[str, object]:
    """Build the persisted hot-water calibration section."""
    timestamp = calibrated_at or datetime.now(PACIFIC)
    return {
        "method": "three_reading_average_offset",
        "correction_offset_f": round(result.correction_offset_f, 3),
        "average_reference_temp_f": round(result.average_reference_temp_f, 3),
        "average_uncalibrated_temp_f": round(
            result.average_uncalibrated_temp_f, 3
        ),
        "average_raw_counts": round(result.average_raw_counts, 3),
        "reference_readings_f": [round(value, 3) for value in result.reference_readings_f],
        "uncalibrated_readings_f": [
            round(value, 3) for value in result.uncalibrated_readings_f
        ],
        "raw_count_readings": list(result.raw_count_readings),
        "thermometer_used": "Bomata T101A",
        "thermometer_accuracy_f": 1.8,
        "last_cal_time": timestamp.isoformat(timespec="seconds"),
    }


def save_hot_water_calibration(
    calibration_path: Path,
    section: dict[str, object],
    *,
    saved_at: datetime | None = None,
) -> Path | None:
    """Back up and atomically update only ``hot_water_temp`` in a station file."""
    return save_station_section(
        calibration_path,
        "hot_water_temp",
        section,
        timestamp=saved_at or datetime.now(PACIFIC),
    )


def console_reference_reader(check_number: int, deadline: float) -> float:
    """Read one thermometer value from stdin without exceeding the deadline."""
    return read_console_value(
        f"Check {check_number}/{CHECK_COUNT}: enter Bomata T101A temperature in °F: ",
        deadline,
        timeout_error=lambda: CalibrationTimedOut(TIMEOUT_MESSAGE),
        eof_message="standard input closed during hot-water calibration",
    )


def default_station_name() -> str:
    """Return this Pi's hostname when it is a WH-station1..4 name."""
    hostname = socket.gethostname()
    if not is_station_name(hostname):
        raise ValueError(
            "hostname must use the WH-station<number> format or --station must be supplied"
        )
    return hostname


def build_parser() -> argparse.ArgumentParser:
    """Return the tool's command-line parser."""
    parser = argparse.ArgumentParser(
        description="Calibrate the station hot-water temperature sensor."
    )
    parser.add_argument("--station", help="station name, for example WH-station3")
    parser.add_argument(
        "--calibration-dir",
        type=Path,
        default=DEFAULT_CALIBRATION_DIRECTORY,
    )
    return parser


def run(args: argparse.Namespace) -> int:
    """Run the interactive calibration; valve and sensors are always released.

    Returns:
        0 after saving. Errors (timeout, bad input, hardware) propagate.
    """
    station_name = args.station or default_station_name()
    if not is_station_name(station_name):
        raise ValueError("station must be WH-station1, WH-station2, WH-station3, or WH-station4")
    station_number = int(station_name[-1])
    calibration_path = args.calibration_dir / f"{station_name}.json"

    valve = None
    sensor_session = None
    active_error: BaseException | None = None
    try:
        valve = build_gpio_valve()
        sensor_session = build_station_sensor_session(
            active_station_number=station_number,
            apply_hot_water_calibration=False,
        )
        sensor_session.reader.get_sensor_snapshot()
        valve.open()
        deadline = time.monotonic() + CALIBRATION_TIMEOUT_SECONDS
        print("Valve open. Complete all three checks within four minutes.")
        result = calculate_hot_water_calibration(
            sensor_session.reader,
            console_reference_reader,
            deadline=deadline,
        )
        valve.close()
        section = calibration_section(result)
        backup = save_hot_water_calibration(calibration_path, section)
        print(f"Average reference: {result.average_reference_temp_f:.2f} °F")
        print(f"Average sensor: {result.average_uncalibrated_temp_f:.2f} °F")
        print(f"Correction offset: {result.correction_offset_f:+.2f} °F")
        if backup is not None:
            print(f"Previous calibration saved to {backup}")
        print(f"Calibration saved to {calibration_path}")
        return 0
    except BaseException as error:
        active_error = error
        raise
    finally:
        if valve is not None:
            release_resource(valve.cleanup, active_error, "Valve")
        if sensor_session is not None:
            release_resource(sensor_session.close, active_error, "Sensor")


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point."""
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
