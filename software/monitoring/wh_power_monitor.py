#!/usr/bin/env python3
"""Change-driven ACS37800 power monitor for conformance tests.

Samples the power chip every interval and logs a CSV row only when a reading
changes meaningfully, the heater turns on/off, I2C fails or recovers, or the
heartbeat period passes. Register access lives in ``software.power``.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import signal
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, TextIO

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root

from software.common.pacific_time import (
    pacific_filename_timestamp,
    pacific_timestamp,
)


# --help text; kept separate from the module docstring so the CLI is unchanged.
PARSER_DESCRIPTION = "Change-driven ACS37800 power monitor for conformance tests."
MINIMUM_HEARTBEAT_SECONDS = 60.0
DEFAULT_SAMPLE_INTERVAL_SECONDS = 1.0
DEFAULT_HEARTBEAT_SECONDS = 60.0
DEFAULT_CURRENT_CHANGE_AMPS = 0.10
DEFAULT_POWER_CHANGE_WATTS = 40.0
DEFAULT_VOLTAGE_CHANGE_VOLTS = 5.0
DEFAULT_ON_CURRENT_AMPS = 0.1
CSV_COLUMNS = (
    "timestamp_pacific",
    "monitor_elapsed_seconds",
    "status",
    "record_reason",
    "voltage_rms",
    "current_rms",
    "real_power",
    "reactive_power",
    "apparent_power",
    "power_factor",
)
# Columns filled from the driver's measurement dictionary.
MEASUREMENT_COLUMNS = CSV_COLUMNS[4:]



def finite_positive(value: str) -> float:
    """argparse type: a finite number greater than zero."""
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be a finite number greater than zero")
    return parsed


def nonnegative_float(value: str) -> float:
    """argparse type: a finite number zero or greater."""
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError("must be a finite number zero or greater")
    return parsed


def heartbeat_interval(value: str) -> float:
    """argparse type: a positive heartbeat period of at least 60 seconds."""
    parsed = finite_positive(value)
    if parsed < MINIMUM_HEARTBEAT_SECONDS:
        raise argparse.ArgumentTypeError(
            f"must be at least {MINIMUM_HEARTBEAT_SECONDS:g} seconds"
        )
    return parsed


def _changed(current: Any, previous: Any, threshold: float) -> bool:
    """True when a value moved by ``threshold`` or appeared/disappeared."""
    if current is None or previous is None:
        return current != previous
    return abs(float(current) - float(previous)) >= threshold


def measurement_change_reasons(
    measurement: dict[str, Any],
    previous: dict[str, Any] | None,
    *,
    current_change_amps: float,
    power_change_watts: float,
    voltage_change_volts: float,
    on_current_amps: float,
) -> list[str]:
    """Return reasons why a sample should be persisted, compared to the last row.

    An empty list means the sample is not worth logging (heartbeat aside).
    """
    if previous is None:
        return ["initial_sample"]

    thresholds = (
        ("current_rms", current_change_amps, "current_change"),
        ("real_power", power_change_watts, "power_change"),
        ("voltage_rms", voltage_change_volts, "voltage_change"),
    )
    reasons = [
        reason
        for key, threshold, reason in thresholds
        if _changed(measurement.get(key), previous.get(key), threshold)
    ]

    current = measurement.get("current_rms")
    old_current = previous.get("current_rms")
    if current is not None and old_current is not None:
        is_on = float(current) >= on_current_amps
        was_on = float(old_current) >= on_current_amps
        if is_on != was_on:
            reasons.append("heater_on" if is_on else "heater_off")
    return reasons


def build_parser() -> argparse.ArgumentParser:
    """Return the power monitor's command-line parser."""
    repository_root = Path(__file__).resolve().parents[2]
    output_directory = repository_root / "saved_data"
    parser = argparse.ArgumentParser(description=PARSER_DESCRIPTION)
    parser.add_argument("--output-csv", type=Path)
    parser.add_argument(
        "--calibration-dir",
        type=Path,
        default=output_directory / "calibration",
    )
    parser.add_argument(
        "--duration-seconds",
        type=finite_positive,
        help="stop after this duration; otherwise run until signaled",
    )
    parser.add_argument(
        "--sample-interval-seconds",
        type=finite_positive,
        default=DEFAULT_SAMPLE_INTERVAL_SECONDS,
    )
    parser.add_argument(
        "--heartbeat-seconds",
        type=heartbeat_interval,
        default=DEFAULT_HEARTBEAT_SECONDS,
        help="maximum stable period between rows; minimum 60 seconds",
    )
    parser.add_argument(
        "--current-change-amps",
        type=nonnegative_float,
        default=DEFAULT_CURRENT_CHANGE_AMPS,
    )
    parser.add_argument(
        "--power-change-watts",
        type=nonnegative_float,
        default=DEFAULT_POWER_CHANGE_WATTS,
    )
    parser.add_argument(
        "--voltage-change-volts",
        type=nonnegative_float,
        default=DEFAULT_VOLTAGE_CHANGE_VOLTS,
    )
    parser.add_argument(
        "--on-current-amps",
        type=nonnegative_float,
        default=DEFAULT_ON_CURRENT_AMPS,
    )
    parser.add_argument(
        "--calibrate",
        action="store_true",
        help="run the existing interactive calibration before monitoring",
    )
    return parser


def _default_output_path() -> Path:
    """Return a timestamped ``saved_data/power_data_*.csv`` path."""
    repository_root = Path(__file__).resolve().parents[2]
    filename = f"power_data_{pacific_filename_timestamp()}.csv"
    return repository_root / "saved_data" / filename


def _measurement_row(
    measurement: dict[str, Any] | None,
    *,
    elapsed_seconds: float,
    status: str,
    reasons: list[str],
) -> dict[str, Any]:
    """Build one CSV row; measurement values are formatted to 3 decimals."""
    row = {column: "" for column in CSV_COLUMNS}
    row.update(
        {
            "timestamp_pacific": pacific_timestamp(),
            "monitor_elapsed_seconds": f"{elapsed_seconds:.3f}",
            "status": status,
            "record_reason": "|".join(reasons),
        }
    )
    if measurement is not None:
        for column in MEASUREMENT_COLUMNS:
            value = measurement.get(column)
            if value is None:
                row[column] = ""
            else:
                row[column] = f"{float(value):.3f}"
    return row

def _print_protocol_line(tag: str, payload: dict[str, Any]) -> None:
    """Print one machine-parsed ``TAG {json}`` line for the runner."""
    print(tag + " " + json.dumps(payload), flush=True)


@dataclass
class _RecordState:
    """What the last persisted row looked like, for change and heartbeat checks."""

    last_record_monotonic: float
    last_logged_measurement: Optional[dict[str, Any]] = None
    i2c_error_active: bool = False


def _record_reasons(
    measurement: dict[str, Any] | None,
    state: _RecordState,
    now_monotonic: float,
    args: argparse.Namespace,
) -> tuple[str, list[str]]:
    """Return ``(status, reasons)`` for one sample; no reasons means no row.

    Updates ``state.i2c_error_active`` as I2C fails and recovers.
    """
    heartbeat_due = now_monotonic - state.last_record_monotonic >= args.heartbeat_seconds
    reasons: list[str] = []
    if measurement is None:
        if not state.i2c_error_active:
            reasons.append("i2c_error")
            state.i2c_error_active = True
        elif heartbeat_due:
            reasons.append("heartbeat")
        return "i2c_error", reasons

    if state.i2c_error_active:
        reasons.append("i2c_recovered")
        state.i2c_error_active = False
    reasons.extend(
        measurement_change_reasons(
            measurement,
            state.last_logged_measurement,
            current_change_amps=args.current_change_amps,
            power_change_watts=args.power_change_watts,
            voltage_change_volts=args.voltage_change_volts,
            on_current_amps=args.on_current_amps,
        )
    )
    if not reasons and heartbeat_due:
        reasons.append("heartbeat")
    return "ok", reasons


def _write_record(
    handle: TextIO,
    writer: csv.DictWriter,
    measurement: dict[str, Any] | None,
    *,
    elapsed_seconds: float,
    status: str,
    reasons: list[str],
) -> None:
    """Persist one row (flushed) and announce it with POWER_MONITOR_RECORD."""
    writer.writerow(
        _measurement_row(
            measurement,
            elapsed_seconds=elapsed_seconds,
            status=status,
            reasons=reasons,
        )
    )
    handle.flush()
    _print_protocol_line(
        "POWER_MONITOR_RECORD",
        {"timestamp_pacific": pacific_timestamp(), "status": status, "reasons": reasons},
    )


def _monitor_until_stopped(
    args: argparse.Namespace,
    stop_event: threading.Event,
    read_measurement: Callable[[], dict[str, Any] | None],
    handle: TextIO,
    writer: csv.DictWriter,
    start_monotonic: float,
) -> None:
    """Sample until signaled or ``--duration-seconds`` passes, logging changes."""
    state = _RecordState(last_record_monotonic=start_monotonic)
    while not stop_event.is_set():
        now_monotonic = time.monotonic()
        elapsed = now_monotonic - start_monotonic
        if args.duration_seconds is not None and elapsed >= args.duration_seconds:
            break

        measurement = read_measurement()
        status, reasons = _record_reasons(measurement, state, now_monotonic, args)
        if reasons:
            _write_record(
                handle, writer, measurement,
                elapsed_seconds=elapsed, status=status, reasons=reasons,
            )
            state.last_record_monotonic = now_monotonic
            if measurement is not None:
                state.last_logged_measurement = dict(measurement)
        stop_event.wait(args.sample_interval_seconds)


def run_monitor(args: argparse.Namespace, stop_event: threading.Event) -> int:
    """Run the power monitor until signaled; return the process exit code.

    With ``--calibrate`` the interactive calibration runs first, and declining
    to save it exits (code 0) without monitoring.
    """
    # Hardware imports are intentionally deferred so parsing and unit tests work on Windows.
    from smbus2 import SMBus

    from software.power.acs37800_calibration import (
        calibrate,
        get_calibration_from_JSON,
    )
    from software.power.acs37800_driver import read_measurement_values
    from software.station.station_hardware_map import ACS37800_I2C_BUS as I2C_BUS

    output_path = args.output_csv or _default_output_path()
    output_path = output_path.resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    calibration_directory = str(args.calibration_dir.resolve())
    output_directory = str(output_path.parent)
    calibration = get_calibration_from_JSON(calibration_directory, output_directory)
    start_monotonic = time.monotonic()

    with SMBus(I2C_BUS) as bus, output_path.open(
        "x", encoding="utf-8", newline=""
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        handle.flush()

        if args.calibrate:
            if not calibrate(bus, calibration, calibration_directory, output_directory):
                return 0
            calibration = get_calibration_from_JSON(calibration_directory, output_directory)

        _print_protocol_line(
            "POWER_MONITOR_READY",
            {"output_csv": str(output_path), "timestamp_pacific": pacific_timestamp()},
        )
        _monitor_until_stopped(
            args,
            stop_event,
            lambda: read_measurement_values(bus, calibration),
            handle,
            writer,
            start_monotonic,
        )

    _print_protocol_line(
        "POWER_MONITOR_STOPPED",
        {"output_csv": str(output_path), "timestamp_pacific": pacific_timestamp()},
    )
    return 0


def main() -> int:
    """Parse arguments, turn SIGINT/SIGTERM into a stop request and monitor."""
    parser = build_parser()
    args = parser.parse_args()
    stop_event = threading.Event()

    def request_stop(signum: int, frame: object) -> None:
        del signum, frame
        stop_event.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        return run_monitor(args, stop_event)
    except Exception as exc:
        print(f"POWER_MONITOR_ERROR {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
