"""Low-level helpers for reading files in a conformance run directory.

Shared by the plot and report generators: standard file names, CSV row
reading, ISO timestamp parsing, and finite-number parsing. Semantics that
differ between callers (missing-file handling, time-zone treatment) stay
with the callers.
"""

from __future__ import annotations

import csv
import math
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

CTA_EVENTS_CSV = "cta_events.csv"
CTA_COMMODITY_CSV = "cta_commodity.csv"
POWER_CSV = "power.csv"
MASTER_SCHEDULE_CSV = "master_schedule.csv"
ORCHESTRATOR_EVENTS_CSV = "orchestrator_events.csv"
DEVICE_INFORMATION_CSV = "cta_device_information.csv"
WATER_DRAW_GLOB = "water_draw_*.csv"
CSV_ENCODING = "utf-8-sig"


def iter_csv_rows(path: Path) -> Iterator[dict[str, str]]:
    """Yield the rows of a CSV file as dictionaries keyed by header."""
    with Path(path).open("r", encoding=CSV_ENCODING, newline="") as handle:
        yield from csv.DictReader(handle)


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    """Return every row of a CSV file as a dictionary keyed by header."""
    return list(iter_csv_rows(path))


def read_required_csv_rows(path: Path, source_kind: str) -> list[dict[str, str]]:
    """Return a CSV file's rows, raising ``FileNotFoundError`` if it is missing.

    The message reads ``required <source_kind> source not found: <path>``.
    """
    if not path.is_file():
        raise FileNotFoundError(f"required {source_kind} source not found: {path}")
    return read_csv_rows(path)


def water_draw_csv_paths(directory) -> list[Path]:
    """Return the run's ``water_draw_*.csv`` files in name order."""
    return sorted(directory.glob(WATER_DRAW_GLOB))


def parse_iso_timestamp(text: str) -> datetime:
    """Parse an ISO-8601 timestamp, accepting a trailing ``Z``/``z`` for UTC.

    Raises:
        ValueError: if the text is not a valid timestamp.
    """
    normalized = text.strip()
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    return datetime.fromisoformat(normalized)


def pacific_wall_clock(text: str) -> datetime:
    """Parse a ``timestamp_pacific`` value as a naive Pacific wall-clock time.

    Commodity rows omit the UTC offset while power and event rows include it;
    dropping the offset keeps every stream comparable.
    """
    return parse_iso_timestamp(text).replace(tzinfo=None)


def finite_float(value: Any) -> float | None:
    """Return ``value`` as a finite float, or ``None`` if blank/invalid/NaN/inf."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def read_timed_values(path: Path, column: str) -> list[tuple[datetime, float]]:
    """Return ``(Pacific wall-clock time, float)`` pairs for one CSV column.

    Rows with a blank timestamp or value, or with one that does not parse,
    are skipped. The pairs keep file order.
    """
    values: list[tuple[datetime, float]] = []
    for row in iter_csv_rows(path):
        raw_time = row.get("timestamp_pacific", "").strip()
        raw_value = row.get(column, "").strip()
        if not raw_time or not raw_value:
            continue
        try:
            values.append((pacific_wall_clock(raw_time), float(raw_value)))
        except ValueError:
            continue
    return values
