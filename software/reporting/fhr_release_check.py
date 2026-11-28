"""Check the FHR Temp Drop temperature assumption after the fact.

DOE first-hour rating only allows a successive draw at element cut-out when
the water above the thermostat is within 125 +/- 5 °F. The station cannot
measure that directly, so the runner assumes it. After the run, the outlet
temperature early in the released draw (once the pipe has flushed) is the
closest available evidence of the top-of-tank temperature.
"""

from __future__ import annotations

import csv
from pathlib import Path

TOP_TEMPERATURE_RANGE_F = (120.0, 130.0)
EARLY_DRAW_WINDOW_SECONDS = 60.0


def early_outlet_peak_f(draw_csv: Path) -> float | None:
    """Return the highest outlet temperature in the first 60 s of a draw."""
    if not draw_csv.is_file():
        return None
    peak: float | None = None
    with draw_csv.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                elapsed = float(row.get("draw_elapsed_seconds") or "")
                temperature = float(row.get("hot_temp_f") or "")
            except ValueError:
                continue
            if elapsed > EARLY_DRAW_WINDOW_SECONDS:
                break
            peak = temperature if peak is None else max(peak, temperature)
    return peak


def release_observation(details: dict[str, object], draw_csv: Path) -> str:
    """Describe an FHR draw release and the after-the-fact temperature check."""
    trigger = details.get("trigger")
    if trigger == "element_cut_out":
        before = details.get("power_before_watts")
        after = details.get("power_after_watts")
        try:
            text = f"Element cut-out ({float(before):.0f} W -> {float(after):.0f} W)"
        except (TypeError, ValueError):
            text = "Element cut-out"
    elif trigger == "compressor_cut_out":
        text = "Compressor cut-out (OpState idle)"
    elif trigger == "cut_out_plus_5_min":
        text = "First FHR draw: 5 min after preconditioning cut-out"
    else:
        text = "Released"
    if trigger != "element_cut_out":
        return text
    peak = early_outlet_peak_f(draw_csv)
    if peak is None:
        return text + "; outlet temperature unavailable"
    low, high = TOP_TEMPERATURE_RANGE_F
    verdict = "in range" if low <= peak <= high else "OUT OF RANGE"
    return f"{text}; early outlet peak {peak:.1f} °F ({verdict} {low:g}-{high:g} °F)"
