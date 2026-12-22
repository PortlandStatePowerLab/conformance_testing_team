#!/usr/bin/env python3
"""Calibrate one station flow channel at zero and its normal flow rate.

Captures a zero-flow baseline with the valve closed, then three flowing checks
against the SBN234 display, and saves a raw-count line to the ``flow_rate``
section of the station calibration file.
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
from software.sensors import SensorReader
from software.station.station_adc_builder import build_station_adc
from software.valve import build_gpio_valve


ZERO_SAMPLE_COUNT = 20
ZERO_SAMPLE_INTERVAL_SECONDS = 0.5
FLOW_SAMPLE_COUNT = 5
FLOW_SAMPLE_INTERVAL_SECONDS = 0.2
REFERENCE_CHECK_COUNT = 3
CALIBRATION_TIMEOUT_SECONDS = 240.0
REFERENCE_DEVICE = "McMaster-Carr SBN234"
# Flowing counts must exceed the zero baseline by more than this.
MINIMUM_FLOW_SPAN_COUNTS = 10.0
TIMEOUT_MESSAGE = "flow calibration exceeded 240 seconds"
PACIFIC = ZoneInfo("America/Los_Angeles")
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CALIBRATION_DIRECTORY = REPOSITORY_ROOT / "saved_data" / "calibration"


class CalibrationTimedOut(RuntimeError):
    """Indicate that the valve-open calibration deadline expired."""


ReferenceReader = Callable[[int, float], float]


@dataclass(frozen=True)
class FlowSample:
    """Average raw counts and nominal (uncalibrated) GPM of one sample group."""

    average_raw_counts: float
    average_uncalibrated_gpm: float


@dataclass(frozen=True)
class FlowCalibrationResult:
    """Zero and flowing evidence plus the derived scale/offset line."""

    zero_raw_count_readings: tuple[int, ...]
    zero_uncalibrated_gpm_readings: tuple[float, ...]
    reference_readings_gpm: tuple[float, ...]
    flowing_raw_count_averages: tuple[float, ...]
    uncalibrated_readings_gpm: tuple[float, ...]
    zero_raw_counts: float
    zero_raw_max_counts: int
    average_reference_gpm: float
    average_flowing_raw_counts: float
    average_uncalibrated_gpm: float
    scale_gpm_per_count: float
    offset_gpm: float


def _mean(values: Sequence[float | int]) -> float:
    """Arithmetic mean of a non-empty sequence."""
    return sum(values) / len(values)


def capture_flow_sample(
    sensor_reader,
    *,
    sample_count: int,
    sample_interval_seconds: float,
    deadline: float | None = None,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[FlowSample, tuple[int, ...], tuple[float, ...]]:
    """Average a short group of raw and nominal flow readings."""
    clock = monotonic or time.monotonic
    raw_counts: list[int] = []
    flow_values: list[float] = []
    for index in range(sample_count):
        if deadline is not None and clock() >= deadline:
            raise CalibrationTimedOut(TIMEOUT_MESSAGE)
        snapshot = sensor_reader.get_sensor_snapshot()
        raw_counts.append(int(snapshot.flow_raw_counts))
        flow_values.append(float(snapshot.flow_gpm))
        if index + 1 < sample_count:
            sleep(sample_interval_seconds)
    return (
        FlowSample(_mean(raw_counts), _mean(flow_values)),
        tuple(raw_counts),
        tuple(flow_values),
    )


def calculate_flow_calibration(
    zero_raw_counts: Sequence[int],
    zero_uncalibrated_gpm: Sequence[float],
    reference_readings_gpm: Sequence[float],
    flowing_samples: Sequence[FlowSample],
) -> FlowCalibrationResult:
    """Calculate a two-point raw-count line from zero and normal flow."""
    if not (
        len(reference_readings_gpm) == REFERENCE_CHECK_COUNT
        and len(flowing_samples) == REFERENCE_CHECK_COUNT
    ):
        raise ValueError("flow calibration requires three flowing checks")
    zero_average = _mean(zero_raw_counts)
    flowing_raw = tuple(sample.average_raw_counts for sample in flowing_samples)
    uncalibrated = tuple(
        sample.average_uncalibrated_gpm for sample in flowing_samples
    )
    flowing_average = _mean(flowing_raw)
    count_difference = flowing_average - zero_average
    reference_average = _mean(reference_readings_gpm)
    if count_difference <= MINIMUM_FLOW_SPAN_COUNTS:
        raise ValueError("flowing raw counts are too close to the zero-flow baseline")
    if reference_average <= 0.0:
        raise ValueError("reference flow must be greater than zero")
    scale = reference_average / count_difference
    return FlowCalibrationResult(
        zero_raw_count_readings=tuple(int(value) for value in zero_raw_counts),
        zero_uncalibrated_gpm_readings=tuple(
            float(value) for value in zero_uncalibrated_gpm
        ),
        reference_readings_gpm=tuple(float(value) for value in reference_readings_gpm),
        flowing_raw_count_averages=flowing_raw,
        uncalibrated_readings_gpm=uncalibrated,
        zero_raw_counts=zero_average,
        zero_raw_max_counts=max(zero_raw_counts),
        average_reference_gpm=reference_average,
        average_flowing_raw_counts=flowing_average,
        average_uncalibrated_gpm=_mean(uncalibrated),
        scale_gpm_per_count=scale,
        offset_gpm=-zero_average * scale,
    )


def calibration_section(
    result: FlowCalibrationResult,
    *,
    calibrated_at: datetime | None = None,
) -> dict[str, object]:
    """Build the persisted ``flow_rate`` section (rounded values plus evidence)."""
    timestamp = calibrated_at or datetime.now(PACIFIC)
    return {
        "method": "zero_and_three_reading_average_scale",
        "scale_gpm_per_count": round(result.scale_gpm_per_count, 9),
        "offset_gpm": round(result.offset_gpm, 6),
        "zero_raw_counts": round(result.zero_raw_counts, 3),
        "zero_raw_max_counts": result.zero_raw_max_counts,
        "average_reference_gpm": round(result.average_reference_gpm, 4),
        "average_flowing_raw_counts": round(
            result.average_flowing_raw_counts, 3
        ),
        "average_uncalibrated_gpm": round(
            result.average_uncalibrated_gpm, 4
        ),
        "zero_raw_count_readings": list(result.zero_raw_count_readings),
        "zero_uncalibrated_gpm_readings": [
            round(value, 6) for value in result.zero_uncalibrated_gpm_readings
        ],
        "reference_readings_gpm": [
            round(value, 4) for value in result.reference_readings_gpm
        ],
        "flowing_raw_count_averages": [
            round(value, 3) for value in result.flowing_raw_count_averages
        ],
        "uncalibrated_readings_gpm": [
            round(value, 6) for value in result.uncalibrated_readings_gpm
        ],
        "reference_device": REFERENCE_DEVICE,
        "last_cal_time": timestamp.isoformat(timespec="seconds"),
    }


def save_flow_calibration(
    calibration_path: Path,
    section: dict[str, object],
    *,
    saved_at: datetime | None = None,
) -> Path | None:
    """Back up and atomically update only ``flow_rate``."""
    return save_station_section(
        calibration_path,
        "flow_rate",
        section,
        timestamp=saved_at or datetime.now(PACIFIC),
    )


def console_reference_reader(check_number: int, deadline: float) -> float:
    """Read one SBN234 display value from stdin without exceeding the deadline."""
    return read_console_value(
        f"Check {check_number}/{REFERENCE_CHECK_COUNT}: "
        f"enter {REFERENCE_DEVICE} display reading in GPM: ",
        deadline,
        timeout_error=lambda: CalibrationTimedOut(TIMEOUT_MESSAGE),
        eof_message="standard input closed during flow calibration",
    )


def default_station_name() -> str:
    """Return this Pi's hostname when it is a WH-station1..4 name."""
    hostname = socket.gethostname()
    if not is_station_name(hostname):
        raise ValueError(
            "hostname must use WH-station1 through WH-station4, or --station must be supplied"
        )
    return hostname


def build_parser() -> argparse.ArgumentParser:
    """Return the tool's command-line parser."""
    parser = argparse.ArgumentParser(
        description="Calibrate a station flow sensor against its SBN234 display."
    )
    parser.add_argument("--station", help="station name, for example WH-station3")
    parser.add_argument(
        "--calibration-dir",
        type=Path,
        default=DEFAULT_CALIBRATION_DIRECTORY,
    )
    return parser


def _capture_zero_flow(sensor_reader) -> tuple[tuple[int, ...], tuple[float, ...]]:
    """Capture and report the valve-closed baseline; return raw and GPM readings."""
    print(
        f"Capturing {ZERO_SAMPLE_COUNT} zero-flow samples with the valve closed..."
    )
    zero_sample, zero_raw, zero_gpm = capture_flow_sample(
        sensor_reader,
        sample_count=ZERO_SAMPLE_COUNT,
        sample_interval_seconds=ZERO_SAMPLE_INTERVAL_SECONDS,
    )
    print(
        f"Zero raw average: {zero_sample.average_raw_counts:.3f} counts; "
        f"range {min(zero_raw)}-{max(zero_raw)}; "
        f"hex range 0x{min(zero_raw):03X}-0x{max(zero_raw):03X}"
    )
    print(
        f"Zero nominal flow average: "
        f"{zero_sample.average_uncalibrated_gpm:.4f} GPM"
    )
    return zero_raw, zero_gpm


def _capture_flowing_checks(
    sensor_reader, deadline: float
) -> tuple[list[float], list[FlowSample]]:
    """Pair each operator display reading with a short sensor sample."""
    references: list[float] = []
    flowing_samples: list[FlowSample] = []
    for check_number in range(1, REFERENCE_CHECK_COUNT + 1):
        reference = console_reference_reader(check_number, deadline)
        if reference <= 0.0:
            raise ValueError("reference flow must be greater than zero")
        sample, _, _ = capture_flow_sample(
            sensor_reader,
            sample_count=FLOW_SAMPLE_COUNT,
            sample_interval_seconds=FLOW_SAMPLE_INTERVAL_SECONDS,
            deadline=deadline,
        )
        references.append(reference)
        flowing_samples.append(sample)
        print(
            f"  sensor={sample.average_uncalibrated_gpm:.4f} GPM, "
            f"raw={sample.average_raw_counts:.1f} counts "
            f"(0x{round(sample.average_raw_counts):03X})"
        )
    return references, flowing_samples


def _report_result(
    result: FlowCalibrationResult, backup: Path | None, calibration_path: Path
) -> None:
    print(f"Average meter flow: {result.average_reference_gpm:.3f} GPM")
    print(
        f"Average uncalibrated flow: "
        f"{result.average_uncalibrated_gpm:.3f} GPM"
    )
    print(f"Scale: {result.scale_gpm_per_count:.9f} GPM/count")
    print(f"Offset: {result.offset_gpm:+.6f} GPM")
    if backup is not None:
        print(f"Previous calibration saved to {backup}")
    print(f"Calibration saved to {calibration_path}")


def run(args: argparse.Namespace) -> int:
    """Run the interactive flow calibration; the valve is always cleaned up.

    Returns:
        0 after saving. Errors (timeout, bad input, hardware) propagate.
    """
    station_name = args.station or default_station_name()
    if not is_station_name(station_name):
        raise ValueError("station must be WH-station1 through WH-station4")
    calibration_path = args.calibration_dir / f"{station_name}.json"

    valve = None
    adc = None
    active_error: BaseException | None = None
    try:
        valve = build_gpio_valve()
        adc = build_station_adc()
        sensor_reader = SensorReader(
            adc,
            apply_hot_water_calibration=False,
            apply_cold_water_calibration=False,
            apply_flow_calibration=False,
        )
        sensor_reader.get_sensor_snapshot()
        zero_raw, zero_gpm = _capture_zero_flow(sensor_reader)
        input("Press Enter to open the valve and begin the flowing checks...")
        valve.open()
        deadline = time.monotonic() + CALIBRATION_TIMEOUT_SECONDS
        print("Valve open. Complete all three checks within four minutes.")
        references, flowing_samples = _capture_flowing_checks(sensor_reader, deadline)
        valve.close()

        result = calculate_flow_calibration(zero_raw, zero_gpm, references, flowing_samples)
        backup = save_flow_calibration(calibration_path, calibration_section(result))
        _report_result(result, backup, calibration_path)
        return 0
    except BaseException as error:
        active_error = error
        raise
    finally:
        if valve is not None:
            release_resource(valve.cleanup, active_error, "Valve")
        if adc is not None:
            release_resource(adc.close, active_error, "ADC")


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point."""
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
