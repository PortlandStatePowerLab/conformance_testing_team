"""Read the WATER_DRAW_STOPPED record a water draw writes to its log."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any


def read_draw_stop_record(run_directory: Path, event_id: str) -> dict[str, Any] | None:
    """Return the last WATER_DRAW_STOPPED record in ``<event_id>.log``, if any."""
    log_path = Path(run_directory) / f"{event_id}.log"
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if line.startswith("WATER_DRAW_STOPPED "):
            try:
                record = json.loads(line.split(" ", 1)[1])
            except ValueError:
                return None
            return record if isinstance(record, dict) else None
    return None


def draw_cut_off_temperature_f(run_directory: Path, event_id: str) -> float | None:
    """Return the cut-off temperature (T*min) a Temp Drop draw stopped at, if known."""
    record = read_draw_stop_record(run_directory, event_id)
    value = None if record is None else record.get("stop_temp_f")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        return None
    return float(value)
