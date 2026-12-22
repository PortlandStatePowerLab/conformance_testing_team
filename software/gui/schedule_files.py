"""Name, derive, validate, save, and load schedule-editor CSV files.

Validation always goes through schedule_parser.load_schedule so the editor and
the runner accept exactly the same schedules.
"""

from __future__ import annotations

import csv
import os
import re
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from software.gui.station_info import editor_actions
from software.scheduling.schedule_parser import (
    DRAW_EXTENDED_SCHEDULE_COLUMNS,
    load_schedule,
    MAX_DURATION,
    ScheduleEvent,
)


SAFE_SCHEDULE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")


def shared_schedule_filename(name: str) -> str:
    """Build a station-independent stored filename from a friendly name."""
    return normalize_schedule_name(name)


def friendly_schedule_name(filename: str) -> str:
    """Return the browser-visible name of a shared schedule."""
    return Path(normalize_schedule_name(filename)).stem


def shared_schedule_choices(directory: Path) -> list[dict[str, str]]:
    """List schedules shared by every water-heater station."""
    if not directory.is_dir():
        return []
    choices = []
    for path in directory.glob("*.csv"):
        choices.append(
            {
                "filename": path.name,
                "name": friendly_schedule_name(path.name),
            }
        )
    return sorted(choices, key=lambda item: item["name"].lower())


def normalize_schedule_name(value: str) -> str:
    """Return a safe CSV filename without allowing directory traversal."""
    name = value.strip()
    if name.lower().endswith(".csv"):
        name = name[:-4]
    if not SAFE_SCHEDULE_NAME.fullmatch(name):
        raise ValueError(
            "schedule name must be 1-80 letters, numbers, underscores, or hyphens"
        )
    return f"{name}.csv"


GUI_SCHEDULE_COLUMNS = DRAW_EXTENDED_SCHEDULE_COLUMNS + ("automatic_outside_communication",)


def _canonical_rows(value: Any) -> list[dict[str, str]]:
    """Check browser rows are objects with known fields; fill missing ones with ''."""
    if not isinstance(value, list) or not value:
        raise ValueError("schedule must contain at least one row")
    rows: list[dict[str, str]] = []
    for index, source in enumerate(value, start=1):
        if not isinstance(source, dict):
            raise ValueError(f"row {index} must be an object")
        unexpected = sorted(set(source).difference(GUI_SCHEDULE_COLUMNS))
        if unexpected:
            raise ValueError(f"row {index} contains unknown fields: {unexpected}")
        rows.append(
            {
                column: "" if source.get(column) is None else str(source.get(column, ""))
                for column in GUI_SCHEDULE_COLUMNS
            }
        )
    return rows


def derive_rows(value: Any) -> list[dict[str, str]]:
    """Derive technical canonical fields from each user-selected action."""
    rows = _canonical_rows(value)
    action_counts: Counter[str] = Counter()
    metadata = {item["action"]: item for item in editor_actions()}
    for row in rows:
        action = row["action"].strip().lower()
        details = metadata.get(action)
        if details is None:
            continue
        action_counts[action] += 1
        row["action"] = action
        row["event_type"] = details["event_type"]
        row["event_id"] = (
            "test_end" if action == "end" else f"{action}_{action_counts[action]}"
        )
        row["expected_operational_states"] = "|".join(
            str(state) for state in details["expected_operational_states"]
        )
        if row["event_duration_minutes"].strip().lower() == MAX_DURATION:
            row["event_duration_minutes"] = MAX_DURATION
    return rows


def _write_rows(path: Path, rows: list[dict[str, str]]) -> None:
    """Write rows as a GUI-format schedule CSV (LF line endings)."""
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=GUI_SCHEDULE_COLUMNS, lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(rows)


def _schedule_summary(events: list[ScheduleEvent]) -> dict[str, Any]:
    """Summarize validated events for the editor's status line."""
    test_end = next(event for event in events if event.event_type == "test")
    return {
        "automatic_outside_communication": all(event.automatic_outside_communication for event in events),
        "enabled_events": len(events),
        "cta_events": sum(event.event_type == "cta" for event in events),
        "water_draws": sum(event.event_type == "water_draw" for event in events),
        "duration_seconds": test_end.offset_seconds,
        "dependent_end": test_end.dependent_end,
        "duration_estimated": test_end.dependent_end,
    }


def validate_rows(value: Any) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """Validate browser rows through the existing authoritative CSV parser."""
    rows = derive_rows(value)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as handle:
            temporary_path = Path(handle.name)
        _write_rows(temporary_path, rows)
        events = load_schedule(temporary_path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return rows, _schedule_summary(events)


def save_schedule(
    directory: Path, name: str, value: Any
) -> tuple[Path, dict[str, Any]]:
    """Validate and atomically save one canonical GUI-authored schedule."""
    filename = normalize_schedule_name(name)
    rows, summary = validate_rows(value)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / filename
    if destination.is_file():
        existing_rows, _ = validate_rows(load_schedule_rows(destination))
        if existing_rows == rows:
            return destination, summary
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="",
            dir=directory,
            prefix=f".{filename}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
        _write_rows(temporary_path, rows)
        load_schedule(temporary_path)
        os.replace(temporary_path, destination)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return destination, summary


def load_schedule_rows(path: Path) -> list[dict[str, str]]:
    """Validate a saved schedule, then return its raw CSV rows for the editor."""
    load_schedule(path)
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def schedule_uses_water(path: Path) -> bool:
    """Return whether an already-saved schedule requires water preflight."""
    return any(event.event_type == "water_draw" for event in load_schedule(path))
