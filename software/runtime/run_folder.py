"""Create a run's results folder and write its run-level records.

Covers the run directory itself, the run_events.csv logger, and the public
equipment and calibration snapshots archived at the start of a run.
"""

from __future__ import annotations

import argparse
import csv
import json
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from software.common.pacific_time import pacific_filename_timestamp, pacific_timestamp
from software.common.paths import (
    DEFAULT_CALIBRATION_DIRECTORY,
    DEFAULT_EQUIPMENT_DIRECTORY,
)


def _archive_station_equipment(
    run_directory: Path,
    *,
    hostname: str | None = None,
    equipment_directory: Path = DEFAULT_EQUIPMENT_DIRECTORY,
) -> Path | None:
    """Save only the public equipment fields in a new run."""
    active_hostname = hostname or socket.gethostname()
    try:
        from software.station.station_identity import station_number

        number = station_number(active_hostname)
    except ValueError:
        return None
    source = equipment_directory / f"WH-station{number}.json"
    if not source.is_file():
        return None
    from software.station.equipment_metadata import generate_public_equipment

    public_directory = (
        equipment_directory.parent.parent / "equipment"
        if equipment_directory.parent.name == "private"
        else equipment_directory.parent / "public_equipment"
    )
    snapshot = generate_public_equipment(source, public_directory)
    destination = run_directory / "equipment.json"
    destination.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    return destination


def _archive_station_calibration(
    run_directory: Path,
    *,
    hostname: str | None = None,
    calibration_directory: Path = DEFAULT_CALIBRATION_DIRECTORY,
) -> Path | None:
    """Save public calibration values while keeping the local record private."""
    active_hostname = hostname or socket.gethostname()
    try:
        from software.station.station_identity import station_number

        number = station_number(active_hostname)
    except ValueError:
        return None
    source = calibration_directory / f"WH-station{number}.json"
    if not source.is_file():
        return None
    from software.station.calibration_metadata import public_calibration_snapshot

    calibration = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(calibration, dict):
        raise ValueError("station calibration JSON must contain an object")
    equipment_path = run_directory / "equipment.json"
    equipment = (
        json.loads(equipment_path.read_text(encoding="utf-8"))
        if equipment_path.is_file() else None
    )
    snapshot = public_calibration_snapshot(calibration, equipment)
    destination = run_directory / "station_calibration.json"
    destination.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    return destination


RUN_EVENT_COLUMNS = (
    "timestamp_pacific",
    "test_elapsed_seconds",
    "event_id",
    "event",
    "status",
    "details",
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def safe_identifier(value: str) -> str:
    sanitized = "".join(
        character if character.isalnum() or character in "-_" else "_"
        for character in value
    ).strip("_")
    if not sanitized:
        raise argparse.ArgumentTypeError("must contain a letter or number")
    return sanitized


class RunEventLogger:
    def __init__(self, path: Path, start_monotonic: float) -> None:
        self._start_monotonic = start_monotonic
        self._handle = path.open("x", encoding="utf-8", newline="")
        self._writer = csv.DictWriter(self._handle, fieldnames=RUN_EVENT_COLUMNS)
        self._writer.writeheader()
        self._handle.flush()

    def record(
        self,
        event: str,
        status: str,
        *,
        event_id: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        self._writer.writerow(
            {
                "timestamp_pacific": pacific_timestamp(),
                "test_elapsed_seconds": f"{time.monotonic() - self._start_monotonic:.3f}",
                "event_id": event_id,
                "event": event,
                "status": status,
                "details": json.dumps(details or {}, separators=(",", ":")),
            }
        )
        self._handle.flush()

    def close(self) -> None:
        self._handle.close()


def _create_run_directory(
    results_root: Path,
    requested_id: str | None,
    master_schedule: Path,
) -> Path:
    schedule_name = safe_identifier(master_schedule.stem)
    run_id = requested_id or f"{schedule_name}_{pacific_filename_timestamp()}"
    run_directory = (results_root / run_id).resolve()
    run_directory.mkdir(parents=True, exist_ok=False)
    return run_directory
