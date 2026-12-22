#!/usr/bin/env python3
"""Fail-safe, CSV-logging water draw adapted from Blake's WHS script.

Runs one draw as its own process: opens the valve, samples the sensors, logs a
CSV row per sample and prints machine-parsed ``WATER_DRAW_*`` lines that the
conformance runner reads. Per-draw-type completion logic lives in
``draw_stop_rules``.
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
from typing import Any, Optional, TextIO

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root

from software.cold_water.client import DEFAULT_SOCKET_PATH
from software.cold_water.station_sensor_source import (
    build_station_sensor_session,
)
from software.common.exception_notes import add_exception_note
from software.common.pacific_time import pacific_filename_timestamp, pacific_timestamp
from software.monitoring.draw_stop_rules import (  # noqa: F401 - re-exported names
    FINAL_DRAW_MIN_SECONDS,
    MAX_INVALID_TEMP_SAMPLES,
    PEAK_START_SECONDS,
    STOP_RULE_CUTOFF,
    STOP_RULE_PEAK,
    STOP_RULE_SETPOINT,
    TEMP_ARM_MARGIN_F,
    TEMP_CONFIRMATION_SAMPLES,
    TEMPERATURE_COMPARISON_EPSILON_F,
    LowFlowTimer,
    StopRule,
    build_stop_rule,
    temperature_arm_threshold_f,
)
from software.station.station_hardware_map import VALVE_PIN
from software.sensors import SensorSnapshot
from software.valve import build_gpio_valve


DEFAULT_SAMPLE_INTERVAL_SECONDS = 0.5
DEFAULT_MAX_RUN_MINUTES = 10.0
DEFAULT_LOW_FLOW_GPM = 0.05
DEFAULT_LOW_FLOW_TIMEOUT_SECONDS = 20.0

EXIT_SUCCESS = 0
EXIT_MAX_RUNTIME = 2
EXIT_LOW_FLOW = 3
EXIT_SENSOR_ERROR = 4
EXIT_TERMINATED = 5

STOP_REASON_SENSOR_ERROR = "sensor_error"
STOP_REASON_SENSOR_UNAVAILABLE = "temperature_sensor_unavailable"
STOP_REASON_LOW_FLOW = "low_flow"
STOP_REASON_TERMINATED = "terminated"

CSV_COLUMNS: tuple[str, ...] = (
    "event_id",
    "timestamp_pacific",
    "draw_elapsed_seconds",
    "status",
    "stop_reason",
    "valve_state",
    "target_volume_gal",
    "accumulated_volume_gal",
    "flow_gpm",
    "hot_temp_c",
    "hot_temp_f",
    "cold_temp_c",
    "cold_temp_f",
    "ambient_temp_c",
    "ambient_temp_f",
    "hot_raw_counts",
    "cold_raw_counts",
    "flow_raw_counts",
    "ambient_raw_counts",
    "cold_source_station",
    "cold_source_timestamp_pacific",
)
# --help text; kept separate from the module docstring so the CLI is unchanged.
PARSER_DESCRIPTION = "Fail-safe, CSV-logging water draw adapted from Blake's WHS script."

# Columns copied from the sensor snapshot (everything after the draw bookkeeping).
SNAPSHOT_COLUMNS: tuple[str, ...] = CSV_COLUMNS[8:]

TEMPERATURE_COLUMNS: tuple[str, ...] = (
    "hot_temp_c",
    "hot_temp_f",
    "cold_temp_c",
    "cold_temp_f",
    "ambient_temp_c",
    "ambient_temp_f",
)


def positive_float(value: str) -> float:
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


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser for one draw subprocess."""
    repository_root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=PARSER_DESCRIPTION)
    _add_draw_arguments(parser)
    _add_sensor_arguments(parser)
    _add_safety_arguments(parser)
    parser.set_defaults(default_output_directory=repository_root / "saved_data")
    return parser


def _add_draw_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--event-id", required=True)
    parser.add_argument(
        "--draw-type", choices=("volume", "cut_in", "temp_drop"), default="volume"
    )
    parser.add_argument("--target-gal", type=positive_float)
    parser.add_argument("--temp-set-f", type=float)
    parser.add_argument("--temp-drop-f", type=positive_float)
    parser.add_argument(
        "--stop-rule",
        choices=(STOP_RULE_SETPOINT, STOP_RULE_PEAK, STOP_RULE_CUTOFF),
        default=STOP_RULE_SETPOINT,
        help=(
            "temp_drop only: stop at setpoint minus drop (default), at the "
            "draw's own peak outlet temperature (from 15 s) minus drop (DOE FHR), "
            "or, after 30 s, at the first reading at or below --stop-temp-f "
            "(DOE FHR final draw)"
        ),
    )
    parser.add_argument(
        "--stop-temp-f",
        type=float,
        help="cutoff rule only: the previous draw's cut-off temperature (T*min,n-1)",
    )
    parser.add_argument("--output-csv", type=Path)


def _add_sensor_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--sensor-configuration",
        "--sensor-calibration",
        dest="sensor_configuration",
        type=Path,
        help=(
            "optional water-sensor configuration JSON; "
            "nominal values are used when omitted"
        ),
    )
    parser.add_argument(
        "--station-calibration",
        type=Path,
        help="station calibration JSON containing the hot-water correction",
    )
    parser.add_argument("--station-number", type=int, choices=(1, 2, 3, 4))
    parser.add_argument(
        "--cold-water-socket",
        type=Path,
        default=DEFAULT_SOCKET_PATH,
    )
    parser.add_argument("--cold-water-host")
    parser.add_argument("--cold-water-user")
    parser.add_argument("--cold-water-identity-file", type=Path)


def _add_safety_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--sample-interval-seconds",
        type=positive_float,
        default=DEFAULT_SAMPLE_INTERVAL_SECONDS,
    )
    parser.add_argument(
        "--max-run-minutes",
        type=positive_float,
        default=DEFAULT_MAX_RUN_MINUTES,
    )
    parser.add_argument(
        "--low-flow-gpm",
        type=nonnegative_float,
        default=DEFAULT_LOW_FLOW_GPM,
    )
    parser.add_argument(
        "--low-flow-timeout-seconds",
        type=positive_float,
        default=DEFAULT_LOW_FLOW_TIMEOUT_SECONDS,
    )
    parser.add_argument(
        "--enable-output",
        action="store_true",
        help=f"actually actuate GPIO{VALVE_PIN}; dry-run by default",
    )


def validate_draw_arguments(args: argparse.Namespace) -> None:
    """Reject argument combinations the chosen draw type and stop rule cannot use.

    Raises:
        ValueError: with a message naming the missing or misplaced option.
    """
    if args.draw_type == "volume" and args.target_gal is None:
        raise ValueError("Volume draw requires --target-gal")
    if args.stop_rule == STOP_RULE_CUTOFF:
        if args.draw_type != "temp_drop":
            raise ValueError("--stop-rule cutoff applies only to Temp Drop draws")
        if args.stop_temp_f is None or not math.isfinite(args.stop_temp_f):
            raise ValueError("--stop-rule cutoff requires finite --stop-temp-f")
        return
    if args.stop_temp_f is not None:
        raise ValueError("--stop-temp-f applies only to --stop-rule cutoff")
    if args.draw_type == "temp_drop":
        if args.temp_set_f is None or not math.isfinite(args.temp_set_f):
            raise ValueError("Temp Drop draw requires finite --temp-set-f")
        if args.temp_drop_f is None:
            raise ValueError("Temp Drop draw requires --temp-drop-f")
    if args.stop_rule == STOP_RULE_PEAK and args.draw_type != "temp_drop":
        raise ValueError("--stop-rule peak applies only to Temp Drop draws")


def default_output_path(event_id: str, directory: Path) -> Path:
    """Return a timestamped CSV path in ``directory`` with a filename-safe event id."""
    safe_event_id = "".join(
        character if character.isalnum() or character in "-_" else "_"
        for character in event_id
    )
    timestamp = pacific_filename_timestamp()
    return directory / f"water_draw_{safe_event_id}_{timestamp}.csv"


def integrate_volume_gallons(flow_gpm: float, elapsed_seconds: float) -> float:
    """Return gallons drawn at ``flow_gpm`` over ``elapsed_seconds`` (negative flow counts as 0)."""
    return max(flow_gpm, 0.0) * elapsed_seconds / 60.0


def _row(
    *,
    event_id: str,
    elapsed_seconds: float,
    status: str,
    stop_reason: str,
    valve_state: str,
    target_volume_gal: float | None,
    volume_gal: float,
    snapshot: SensorSnapshot | None,
) -> dict[str, Any]:
    """Build one CSV row; sensor columns stay blank without a snapshot."""
    row: dict[str, Any] = {column: "" for column in CSV_COLUMNS}
    row.update(
        {
            "event_id": event_id,
            "timestamp_pacific": pacific_timestamp(),
            "draw_elapsed_seconds": f"{elapsed_seconds:.3f}",
            "status": status,
            "stop_reason": stop_reason,
            "valve_state": valve_state,
            "target_volume_gal": target_volume_gal,
            "accumulated_volume_gal": f"{volume_gal:.6f}",
        }
    )
    if snapshot is not None:
        for field in SNAPSHOT_COLUMNS:
            row[field] = getattr(snapshot, field)
        row["flow_gpm"] = f"{snapshot.flow_gpm:.6f}"
        for field in TEMPERATURE_COLUMNS:
            row[field] = f"{getattr(snapshot, field):.2f}"
    return row


def _print_protocol_line(tag: str, payload: dict[str, Any]) -> None:
    """Print one machine-parsed ``TAG {json}`` line for the runner."""
    print(tag + " " + json.dumps(payload), flush=True)


class _DrawLog:
    """CSV writer for one draw; every row is flushed so a crash keeps the data."""

    def __init__(self, handle: TextIO, args: argparse.Namespace) -> None:
        self._handle = handle
        self._args = args
        self._writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        self._writer.writeheader()
        handle.flush()

    def write(
        self,
        *,
        elapsed_seconds: float,
        status: str,
        stop_reason: str,
        valve_state: str,
        volume_gal: float,
        snapshot: SensorSnapshot | None,
    ) -> None:
        """Write one row and flush it to disk."""
        self._writer.writerow(
            _row(
                event_id=self._args.event_id,
                elapsed_seconds=elapsed_seconds,
                status=status,
                stop_reason=stop_reason,
                valve_state=valve_state,
                target_volume_gal=self._args.target_gal,
                volume_gal=volume_gal,
                snapshot=snapshot,
            )
        )
        self._handle.flush()


@dataclass
class _DrawProgress:
    """Mutable state carried across samples of one draw."""

    start: float = 0.0
    volume_gal: float = 0.0
    last_snapshot: Optional[SensorSnapshot] = None
    stop_reason: str = STOP_REASON_SENSOR_ERROR
    exit_code: int = EXIT_SENSOR_ERROR

    def finish(self, stop_reason: str, exit_code: int) -> None:
        """Record why the draw ended and the process exit code."""
        self.stop_reason = stop_reason
        self.exit_code = exit_code


class _DrawHardware:
    """Valve and sensor session for one draw; ``close`` always releases both."""

    def __init__(self) -> None:
        self.valve: Any = None
        self.sensor_session: Any = None

    def open(self, args: argparse.Namespace) -> None:
        """Build the valve first, then the sensor session (as before the split)."""
        self.valve = build_gpio_valve()
        self.sensor_session = build_station_sensor_session(
            configuration_path=args.sensor_configuration,
            station_calibration=args.station_calibration,
            active_station_number=args.station_number,
            socket_path=args.cold_water_socket,
            remote_host=args.cold_water_host,
            remote_user=args.cold_water_user,
            identity_file=args.cold_water_identity_file,
        )

    def close(self) -> BaseException | None:
        """Close the valve, then the sensors; return the first cleanup error."""
        cleanup_error: BaseException | None = None
        if self.valve is not None:
            try:
                self.valve.cleanup()
            except BaseException as error:
                cleanup_error = error
        if self.sensor_session is not None:
            try:
                self.sensor_session.close()
            except BaseException as error:
                if cleanup_error is None:
                    cleanup_error = error
                else:
                    add_exception_note(
                        cleanup_error,
                        f"Sensor session cleanup also failed: {error!r}"
                    )
        return cleanup_error


def run_draw(args: argparse.Namespace, stop_event: threading.Event) -> int:
    """Run one water draw and return its process exit code.

    Without ``--enable-output`` this only writes a dry-run CSV row. Otherwise
    the valve is guaranteed to be closed and a final row and
    ``WATER_DRAW_STOPPED`` line written however the draw ends.
    """
    validate_draw_arguments(args)
    output_path = args.output_csv or default_output_path(
        args.event_id, args.default_output_directory
    )
    output_path = output_path.resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with output_path.open("x", encoding="utf-8", newline="") as handle:
        log = _DrawLog(handle, args)
        if not args.enable_output:
            return _record_dry_run(args, log, output_path)
        return _run_enabled_draw(args, stop_event, log, output_path)


def _record_dry_run(args: argparse.Namespace, log: _DrawLog, output_path: Path) -> int:
    log.write(
        elapsed_seconds=0.0,
        status="dry_run",
        stop_reason="output_disabled",
        valve_state="not_configured",
        volume_gal=0.0,
        snapshot=None,
    )
    _print_protocol_line(
        "WATER_DRAW_DRY_RUN",
        {
            "event_id": args.event_id,
            "output_csv": str(output_path),
            "target_gal": args.target_gal,
        },
    )
    return EXIT_SUCCESS


def _build_stop_rule(args: argparse.Namespace) -> StopRule:
    def announce_armed(hot_temp_f: float, arm_temp_f: float) -> None:
        _print_protocol_line(
            "WATER_DRAW_TEMP_ARMED",
            {
                "event_id": args.event_id,
                "hot_temp_f": hot_temp_f,
                "arm_temp_f": round(arm_temp_f, 1),
            },
        )

    return build_stop_rule(
        draw_type=args.draw_type,
        stop_rule=args.stop_rule,
        target_gal=args.target_gal,
        temp_set_f=args.temp_set_f,
        temp_drop_f=args.temp_drop_f,
        stop_temp_f=args.stop_temp_f,
        on_armed=announce_armed,
    )


def _run_enabled_draw(
    args: argparse.Namespace,
    stop_event: threading.Event,
    log: _DrawLog,
    output_path: Path,
) -> int:
    hardware = _DrawHardware()
    rule = _build_stop_rule(args)
    progress = _DrawProgress()
    try:
        hardware.open(args)
        sensor_reader = hardware.sensor_session.reader
        # A fresh local/remote snapshot is required before valve actuation.
        sensor_reader.get_sensor_snapshot()
        _print_ready(args, rule, output_path)

        progress.start = time.monotonic()
        hardware.valve.open()
        _print_protocol_line(
            "WATER_DRAW_VALVE_OPEN",
            {"event_id": args.event_id, "timestamp_pacific": pacific_timestamp()},
        )
        _sample_until_stop(args, stop_event, sensor_reader, rule, progress, log)
    finally:
        cleanup_error = hardware.close()
        _record_stop(args, rule, progress, log, valve_configured=hardware.valve is not None)
        if cleanup_error is not None:
            raise cleanup_error
    return progress.exit_code


def _print_ready(args: argparse.Namespace, rule: StopRule, output_path: Path) -> None:
    _print_protocol_line(
        "WATER_DRAW_READY",
        {
            "event_id": args.event_id,
            "output_csv": str(output_path),
            "timestamp_pacific": pacific_timestamp(),
            "draw_type": args.draw_type,
            "temp_set_f": args.temp_set_f,
            "temp_drop_f": args.temp_drop_f,
            "stop_rule": args.stop_rule if args.draw_type == "temp_drop" else None,
            # With the peak rule the stop temperature is only known during the draw.
            "stop_temp_f": rule.ready_stop_temp_f(),
        },
    )


def _sample_until_stop(
    args: argparse.Namespace,
    stop_event: threading.Event,
    sensor_reader: Any,
    rule: StopRule,
    progress: _DrawProgress,
    log: _DrawLog,
) -> None:
    """Sample every interval until a stop rule fires; record why in ``progress``."""
    low_flow = LowFlowTimer(args.low_flow_gpm, args.low_flow_timeout_seconds)
    previous_sample_time = progress.start
    while True:
        sample_time = time.monotonic()
        elapsed = sample_time - progress.start
        sample_delta = sample_time - previous_sample_time
        previous_sample_time = sample_time

        if _stopped_before_sample(args, stop_event, rule, progress, elapsed):
            return
        try:
            snapshot = sensor_reader.get_sensor_snapshot()
        except Exception:
            if not rule.tolerates_sensor_errors:
                raise
            if rule.record_invalid_sample():
                progress.finish(STOP_REASON_SENSOR_UNAVAILABLE, EXIT_SENSOR_ERROR)
                return
            stop_event.wait(args.sample_interval_seconds)
            continue

        progress.last_snapshot = snapshot
        progress.volume_gal += integrate_volume_gallons(snapshot.flow_gpm, sample_delta)
        rule.observe(snapshot, elapsed)
        low_flow_timed_out = low_flow.update(snapshot.flow_gpm, sample_time)
        log.write(
            elapsed_seconds=elapsed,
            status="drawing",
            stop_reason="",
            valve_state="open",
            volume_gal=progress.volume_gal,
            snapshot=snapshot,
        )
        if _stopped_after_sample(rule, progress, low_flow_timed_out):
            return
        stop_event.wait(args.sample_interval_seconds)


def _stopped_before_sample(
    args: argparse.Namespace,
    stop_event: threading.Event,
    rule: StopRule,
    progress: _DrawProgress,
    elapsed: float,
) -> bool:
    """Apply the stop-request and max-runtime checks that precede each sample."""
    if stop_event.is_set():
        progress.finish(STOP_REASON_TERMINATED, EXIT_TERMINATED)
        return True
    if elapsed >= args.max_run_minutes * 60.0:
        progress.finish(
            rule.max_runtime_reason,
            EXIT_SUCCESS if rule.max_runtime_is_success else EXIT_MAX_RUNTIME,
        )
        return True
    return False


def _stopped_after_sample(
    rule: StopRule, progress: _DrawProgress, low_flow_timed_out: bool
) -> bool:
    """Apply the post-log checks in priority order: low flow, sensor, completion."""
    if low_flow_timed_out:
        progress.finish(STOP_REASON_LOW_FLOW, EXIT_LOW_FLOW)
        return True
    if rule.sensor_unavailable:
        progress.finish(STOP_REASON_SENSOR_UNAVAILABLE, EXIT_SENSOR_ERROR)
        return True
    completion_reason = rule.completion_reason(progress.volume_gal)
    if completion_reason is not None:
        progress.finish(completion_reason, EXIT_SUCCESS)
        return True
    return False


def _record_stop(
    args: argparse.Namespace,
    rule: StopRule,
    progress: _DrawProgress,
    log: _DrawLog,
    *,
    valve_configured: bool,
) -> None:
    """Write the final CSV row and the ``WATER_DRAW_STOPPED`` line."""
    last_snapshot = progress.last_snapshot
    log.write(
        elapsed_seconds=time.monotonic() - progress.start,
        status="completed" if progress.exit_code == EXIT_SUCCESS else "stopped",
        stop_reason=progress.stop_reason,
        valve_state="closed" if valve_configured else "not_configured",
        volume_gal=progress.volume_gal,
        snapshot=last_snapshot,
    )
    _print_protocol_line(
        "WATER_DRAW_STOPPED",
        {
            "event_id": args.event_id,
            "timestamp_pacific": pacific_timestamp(),
            "stop_reason": progress.stop_reason,
            "volume_gal": progress.volume_gal,
            "final_hot_temp_f": (
                last_snapshot.hot_temp_f if last_snapshot is not None else None
            ),
            **rule.stopped_fields(),
            "exit_code": progress.exit_code,
        },
    )


def main() -> int:
    """Parse arguments, turn SIGINT/SIGTERM into a stop request and run the draw."""
    args = build_parser().parse_args()
    stop_event = threading.Event()

    def request_stop(signum: int, frame: object) -> None:
        del signum, frame
        stop_event.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        return run_draw(args, stop_event)
    except Exception as exc:
        print(f"WATER_DRAW_ERROR {exc}", file=sys.stderr, flush=True)
        return EXIT_SENSOR_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
