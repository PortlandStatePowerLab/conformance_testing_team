"""Helpers shared by the interactive station calibration tools.

Covers writing one section of ``<station>.json`` safely, reading a timed
reference value from the console, and releasing hardware after a run. The
per-sensor procedures and calculations stay in their own tool modules.
"""

from __future__ import annotations

import json
import os
import re
import selectors
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from software.calibration_tools.calibration_backup import replace_station_backup
from software.common.exception_notes import add_exception_note


STATION_NAME_PATTERN = re.compile(r"WH-station[1-4]")
BACKUP_TIMESTAMP_FORMAT = "%Y_%m_%d_%H%M%S_%z"


def is_station_name(name: str) -> bool:
    """True for ``WH-station1`` through ``WH-station4``."""
    return STATION_NAME_PATTERN.fullmatch(name) is not None


def station_backup_path(calibration_path: Path, timestamp: datetime) -> Path:
    """Return ``<stem>_<timestamp>.json.save`` next to the calibration file."""
    suffix = timestamp.strftime(BACKUP_TIMESTAMP_FORMAT)
    return calibration_path.with_name(f"{calibration_path.stem}_{suffix}.json.save")


def write_json_atomically(path: Path, document: Any) -> None:
    """Write ``document`` to a temporary file, verify it parses, then replace ``path``."""
    temporary_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            json.dump(document, handle, indent=2)
            handle.write("\n")
            handle.flush()
        json.loads(temporary_path.read_text(encoding="utf-8"))
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def save_station_section(
    calibration_path: Path,
    section_name: str,
    section: dict[str, object],
    *,
    timestamp: datetime,
) -> Optional[Path]:
    """Back up the station file, then atomically replace only ``section_name``.

    Returns:
        The backup path, or None when there was no previous file.

    Raises:
        ValueError: if the existing file is not a JSON object.
    """
    document: dict[str, object] = {}
    backup_path: Optional[Path] = None
    if calibration_path.exists():
        loaded = json.loads(calibration_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("station calibration JSON must contain an object")
        document = loaded
        backup_path = station_backup_path(calibration_path, timestamp)
        replace_station_backup(calibration_path, backup_path)

    from software.station.calibration_metadata import sanitize_station_calibration

    document = sanitize_station_calibration(document)
    document[section_name] = section
    calibration_path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomically(calibration_path, document)
    return backup_path


def read_console_value(
    prompt: str,
    deadline: float,
    *,
    timeout_error: Callable[[], BaseException],
    eof_message: str,
) -> float:
    """Prompt on stdout and read one number from stdin before ``deadline``.

    Raises:
        The exception built by ``timeout_error`` when the deadline passes,
        EOFError(eof_message) when stdin closes, ValueError for non-numbers.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0.0:
        raise timeout_error()
    print(prompt, end="", flush=True)
    selector = selectors.DefaultSelector()
    try:
        selector.register(sys.stdin, selectors.EVENT_READ)
        if not selector.select(remaining):
            print()
            raise timeout_error()
        text = sys.stdin.readline()
    finally:
        selector.close()
    if text == "":
        raise EOFError(eof_message)
    return float(text.strip())


def release_resource(
    close: Callable[[], object],
    active_error: Optional[BaseException],
    description: str,
) -> None:
    """Call ``close``; if it fails during another error, note it on that error.

    A cleanup failure with no active error propagates (and so skips any
    later cleanup), matching the tools' original behavior.
    """
    try:
        close()
    except BaseException as cleanup_error:
        if active_error is None:
            raise
        add_exception_note(active_error, f"{description} cleanup also failed: {cleanup_error!r}")
