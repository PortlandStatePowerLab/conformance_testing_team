"""Incrementally read rows appended to a power-monitor ``power.csv`` file."""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PowerReading:
    """One power-monitor row.

    ``real_power_watts`` is ``None`` when the row is not a valid measurement
    (non-``ok`` status such as ``i2c_error``, or an unparsable value). Callers
    must treat that as "power unknown", never as zero power.
    """

    timestamp_pacific: str
    real_power_watts: float | None


class PowerCsvReader:
    """Return rows appended to ``power.csv`` since the previous call.

    Only complete lines are returned; a partially written final line is left
    for the next call. The file is read from the last byte offset so long runs
    do not re-read the whole file. ``real_power`` is in watts.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._offset = 0
        self._header: list[str] | None = None

    def read_new(self) -> list[PowerReading]:
        if not self.path.is_file():
            return []
        size = self.path.stat().st_size
        if size < self._offset:
            # The file was replaced or truncated; start again from the top.
            self._offset = 0
            self._header = None
        if size == self._offset:
            return []
        with self.path.open("rb") as handle:
            handle.seek(self._offset)
            data = handle.read(size - self._offset)
        final_newline = data.rfind(b"\n")
        if final_newline < 0:
            return []
        self._offset += final_newline + 1
        lines = data[: final_newline + 1].decode("utf-8-sig").splitlines()
        if self._header is None:
            if not lines:
                return []
            self._header = next(csv.reader([lines[0]]))
            lines = lines[1:]
        readings: list[PowerReading] = []
        for row in csv.DictReader(lines, fieldnames=self._header):
            readings.append(
                PowerReading(
                    timestamp_pacific=(row.get("timestamp_pacific") or "").strip(),
                    real_power_watts=_valid_watts(row),
                )
            )
        return readings


def _valid_watts(row: dict[str, str | None]) -> float | None:
    if (row.get("status") or "").strip().lower() != "ok":
        return None
    try:
        watts = float((row.get("real_power") or "").strip())
    except ValueError:
        return None
    return watts if math.isfinite(watts) else None
