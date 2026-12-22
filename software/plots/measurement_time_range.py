"""Shared time boundary for recorded commodity, power, and water measurements."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from software.reporting.run_files import (
    CTA_COMMODITY_CSV,
    POWER_CSV,
    WATER_DRAW_GLOB,
    iter_csv_rows,
)


def _measurement_timestamp(raw: str) -> datetime:
    """Parse a measurement timestamp as naive wall-clock time.

    Only an uppercase ``Z`` is treated as UTC here (unlike the run-plot parser).
    """
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None)


def measurement_end_timestamp(directory, *fallbacks):
    """Return the latest valid recorded timestamp across all measurement streams.

    Use raw records, including draw completion rows, rather than plotted/smoothed
    samples. Synthetic flow boundaries and command shutdown events do not extend
    the measured experiment. Missing streams and malformed timestamps are skipped.

    Raises:
        ValueError: if neither the files nor ``fallbacks`` give any timestamp.
    """
    directory = Path(directory)
    latest = max(fallbacks) if fallbacks else None
    paths = [directory / CTA_COMMODITY_CSV, directory / POWER_CSV]
    paths.extend(directory.glob(WATER_DRAW_GLOB))
    for path in paths:
        if not path.is_file():
            continue
        for row in iter_csv_rows(path):
            raw = (row.get("timestamp_pacific") or "").strip()
            try:
                timestamp = _measurement_timestamp(raw)
            except ValueError:
                continue
            if latest is None or timestamp > latest:
                latest = timestamp
    if latest is None:
        raise ValueError(f"no recorded measurement timestamps found in {directory}")
    return latest
