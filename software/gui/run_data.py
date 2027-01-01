"""Read a conformance run directory into chartable series and statistics.

Used by the GUI Live page (incrementally, while the runner is still writing)
and the Data page (whole finished runs). This module only reads files; it never
touches the CTA port, I2C bus, or valve.

Times are Unix epoch seconds. Commodity timestamps carry no UTC offset and are
interpreted as America/Los_Angeles wall-clock time, like every other station log.
"""

from __future__ import annotations

import csv
import json
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from software.cta.cta_operational_states import operational_state_name
from software.runtime.heating import heating_mode
from software.reporting.fhr_release_check import early_outlet_peak_f
from software.runtime.draw_stop_record import read_draw_stop_record
from software.runtime.first_cut_out_release import ELEMENT_ON_WATTS

PACIFIC = ZoneInfo("America/Los_Angeles")
# DOE first-hour rating records outlet temperature from 15 s after a draw starts.
DOE_SAMPLE_START_SECONDS = 15.0
COMPRESSOR_MIN_WATTS = 100.0
POWER_STALE_SECONDS = 150.0
STATE_STALE_SECONDS = 120.0

# Every chartable series. Water series contain None between draws so charts
# show gaps instead of joining one draw to the next.
SERIES = (
    "power_w",
    "operational_state",
    "energy_take_wh",
    "hot_temp_f",
    "cold_temp_f",
    "ambient_temp_f",
    "flow_gpm",
)
ORCHESTRATOR_MARKERS = {
    "test_started", "water_draw_started", "water_draw_completed", "draw_release",
    "element_on", "element_cut_out", "dependent_test_end", "run_finished", "run_interrupted",
}


def parse_timestamp(text: str | None) -> float | None:
    if not text or not text.strip():
        return None
    normalized = text.strip()
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=PACIFIC)
    return parsed.timestamp()


def _number(text: str | None) -> float | None:
    try:
        value = float((text or "").strip())
    except ValueError:
        return None
    return value if math.isfinite(value) else None


class CsvTail:
    """Return complete CSV rows appended since the previous call."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._offset = 0
        self._header: list[str] | None = None

    def read_new(self) -> list[dict[str, str]]:
        if not self.path.is_file():
            return []
        size = self.path.stat().st_size
        if size < self._offset:
            self._offset, self._header = 0, None
        if size == self._offset:
            return []
        with self.path.open("rb") as handle:
            handle.seek(self._offset)
            data = handle.read(size - self._offset)
        end = data.rfind(b"\n")
        if end < 0:
            return []
        self._offset += end + 1
        lines = data[: end + 1].decode("utf-8-sig", errors="replace").splitlines()
        if self._header is None:
            if not lines:
                return []
            self._header = next(csv.reader([lines[0]]))
            lines = lines[1:]
        return [dict(row) for row in csv.DictReader(lines, fieldnames=self._header)]


class RunData:
    """Accumulate one run directory's series, events, and draw summaries."""

    def __init__(self, directory: Path | str) -> None:
        self.directory = Path(directory)
        self.series: dict[str, list[list[Any]]] = {name: [] for name in SERIES}
        self.events: list[dict[str, Any]] = []
        self.draws: dict[str, dict[str, Any]] = {}
        self.test_start: float | None = None
        self.run_finished: dict[str, Any] | None = None
        self.cta: dict[str, Any] = {"commands": 0, "link_naks": 0, "last_command": None,
                                    "last_outside_communication": None}
        self._energy_wh = 0.0
        self._current_mode = None
        self.fhr = {}
        self.run_warnings = []
        self.ge_performance = {}
        self.fhr_cta_result = {}
        self._last_power: tuple[float, float] | None = None
        self._tails = {
            name: CsvTail(self.directory / name)
            for name in ("power.csv", "cta_events.csv", "cta_commodity.csv", "orchestrator_events.csv")
        }
        self._draw_tails: dict[str, CsvTail] = {}

    # -- reading -----------------------------------------------------------

    def update(self) -> None:
        """Read everything appended since the previous update."""
        for row in self._tails["orchestrator_events.csv"].read_new():
            self._orchestrator(row)
        for row in self._tails["power.csv"].read_new():
            self._power(row)
        for row in self._tails["cta_events.csv"].read_new():
            self._cta(row)
        for row in self._tails["cta_commodity.csv"].read_new():
            self._commodity(row)
        # The runner writes each draw to "<event_id>.csv"; also accept the
        # conventional water_draw_*.csv names for draws not yet in the event log.
        paths = {self.directory / f"{event_id}.csv" for event_id in self.draws}
        paths.update(self.directory.glob("water_draw_*.csv"))
        # Charts need ascending times: read draws in start order, then natural
        # name order (water_draw_2 before water_draw_10) for draws not yet started.
        for path in sorted(paths, key=self._draw_file_order):
            if not path.is_file():
                continue
            tail = self._draw_tails.setdefault(path.stem, CsvTail(path))
            for row in tail.read_new():
                self._water((row.get("event_id") or "").strip() or path.stem, row)

    def _draw_file_order(self, path: Path) -> tuple[float, list[Any]]:
        start = (self.draws.get(path.stem) or {}).get("start")
        natural = [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", path.stem)]
        return (start if start is not None else math.inf, natural)

    def _orchestrator(self, row: dict[str, str]) -> None:
        kind = (row.get("event") or "").strip()
        t = parse_timestamp(row.get("timestamp_pacific"))
        if t is None:
            return
        try:
            details = json.loads(row.get("details") or "{}")
        except json.JSONDecodeError:
            details = {}
        event_id = (row.get("event_id") or "").strip()
        if kind == "fhr_final_draw" and row.get("status") == "opened_at_deadline":
            self._draw(event_id).update(draw_type="fhr final", credit_only=True,
                                        cut_off_f=details.get("stop_temp_f"),
                                        release={"t": t, "trigger": "fhr_one_hour"})
        if kind == "run_warning" and details.get("message"):
            self.run_warnings.append(details["message"])
        elif kind == "fhr_cta":
            self.fhr["command"] = details.get("action", event_id).replace("_", " ").title()
            self.fhr["command_status"] = row.get("status")
        elif kind == "fhr_cta_result":
            self.fhr_cta_result = details
            self.fhr["command_status"] = details.get("Command result")
        elif kind == "ge_performance":
            self.ge_performance = details
        if kind == "fhr_heating":
            self.fhr["mode"] = row.get("status")
        elif kind == "fhr_countdown":
            remaining = details.get("remaining")
            self.fhr["release_at"] = None if remaining is None else t + remaining
        elif kind == "draw_release" and self.fhr:
            self.fhr["release_at"] = None
        elif kind == "fhr_one_hour" and details.get("deadline_epoch"):
            self.fhr["deadline"] = details["deadline_epoch"]
        elif kind == "fhr_ge":
            self.fhr["ge"] = row.get("status")
        if kind == "test_started":
            self.test_start = t
        elif kind in {"run_finished", "run_interrupted"}:
            self.run_finished = {"t": t, "status": (row.get("status") or "").strip(), "event": kind}
        if event_id and kind in {"water_draw_started", "water_draw_completed", "draw_release"}:
            draw = self._draw(event_id)
            if kind == "water_draw_started":
                draw.update(start=t, draw_type=details.get("draw_type") or draw["draw_type"],
                            temp_drop_f=details.get("temp_drop_f"),
                            target_volume_gal=details.get("target_volume_gal"),
                            credit_only=details.get("credit_only", False), cut_off_f=details.get("stop_temp_f"))
            elif kind == "water_draw_completed":
                draw.update(end=t, result=(row.get("status") or "").strip())
            elif kind == "draw_release":
                draw["release"] = {"t": t, "trigger": details.get("trigger"),
                                   "temperature_condition": details.get("temperature_condition")}
        if kind in ORCHESTRATOR_MARKERS:
            label = kind.replace("_", " ")
            if kind == "draw_release" and details.get("trigger"):
                label = f"released ({details['trigger'].replace('_', ' ')})"
            self.events.append({"t": t, "source": "test", "kind": kind, "event_id": event_id, "label": label})

    def _draw(self, event_id: str) -> dict[str, Any]:
        return self.draws.setdefault(event_id, {
            "event_id": event_id, "draw_type": None, "start": None, "end": None, "result": None,
            "volume_gal": None, "peak_hot_f": None, "last_hot_f": None, "last_flow_gpm": None,
            "stop_reason": None, "release": None, "temp_drop_f": None, "target_volume_gal": None,
            "cut_off_f": None,
            "first_sample": None, "last_sample": None,
            # DOE per-draw values, from samples at or after 15 s into the draw.
            "t_max_f": None, "t_min_f": None, "_hot_sum": 0.0, "_hot_count": 0,
            "_inlet_sum": 0.0, "_inlet_count": 0,
        })

    def _power(self, row: dict[str, str]) -> None:
        t = parse_timestamp(row.get("timestamp_pacific"))
        if t is None:
            return
        watts = _number(row.get("real_power")) if (row.get("status") or "").strip().lower() == "ok" else None
        current = _number(row.get("current_rms"))
        if watts is not None:
            self._current_mode = heating_mode(current, self._current_mode) if current is not None else None
        self.series["power_w"].append([t, watts])
        if self._last_power is not None and self.test_start is not None:
            previous_t, previous_w = self._last_power
            start = max(previous_t, self.test_start)
            if t > start:
                self._energy_wh += previous_w * (t - start) / 3600.0
        self._last_power = (t, watts) if watts is not None else None

    def _cta(self, row: dict[str, str]) -> None:
        kind = (row.get("event") or "").strip()
        t = parse_timestamp(row.get("timestamp_pacific"))
        if t is None:
            return
        if kind == "operational_state":
            state = _number(row.get("operational_state"))
            if state is not None:
                self.series["operational_state"].append([t, int(state)])
        elif kind == "link_nak":
            self.cta["link_naks"] += 1
        elif kind in {"command_completed", "command_exception"}:
            command = (row.get("command") or "").strip()
            result = (row.get("result") or "").strip() or ("error" if kind == "command_exception" else "")
            self.cta["commands"] += 1
            if command.startswith("outside_communication"):
                self.cta["last_outside_communication"] = {"t": t, "result": result}
            else:
                self.cta["last_command"] = {"t": t, "command": command, "result": result,
                                            "event_id": (row.get("event_id") or "").strip()}
                self.events.append({"t": t, "source": "cta", "kind": "cta_command",
                                    "event_id": (row.get("event_id") or "").strip(),
                                    "label": f"{command.replace('_', ' ')}: {result}"})

    def _commodity(self, row: dict[str, str]) -> None:
        t = parse_timestamp(row.get("timestamp_pacific"))
        if t is None:
            return
        value = _number(row.get("advanced_present_energy_storage_Wh"))
        if value is None:
            value = _number(row.get("present_energy_storage_Wh"))
        if value is not None:
            self.series["energy_take_wh"].append([t, value])

    def _water(self, event_id: str, row: dict[str, str]) -> None:
        draw = self._draw(event_id)
        status = (row.get("status") or "").strip()
        t = parse_timestamp(row.get("timestamp_pacific"))
        if status != "drawing":
            # Closing row: repeats the last reading, so only take its summary values.
            draw["stop_reason"] = (row.get("stop_reason") or "").strip() or draw["stop_reason"]
            closing_volume = _number(row.get("accumulated_volume_gal"))
            if closing_volume is not None:
                draw["volume_gal"] = closing_volume
            if t is not None:
                for name in ("hot_temp_f", "cold_temp_f", "ambient_temp_f", "flow_gpm"):
                    self.series[name].append([t, None])
            return
        if t is None:
            return
        hot = _number(row.get("hot_temp_f"))
        flow = _number(row.get("flow_gpm"))
        for name, value in (("hot_temp_f", hot), ("cold_temp_f", _number(row.get("cold_temp_f"))),
                            ("ambient_temp_f", _number(row.get("ambient_temp_f"))), ("flow_gpm", flow)):
            self.series[name].append([t, value])
        draw["first_sample"] = draw["first_sample"] or t
        draw["last_sample"] = t
        draw["volume_gal"] = _number(row.get("accumulated_volume_gal"))
        draw["last_flow_gpm"] = flow
        if hot is not None:
            draw["last_hot_f"] = hot
            draw["peak_hot_f"] = hot if draw["peak_hot_f"] is None else max(draw["peak_hot_f"], hot)
        elapsed = _number(row.get("draw_elapsed_seconds"))
        if elapsed is not None and elapsed >= DOE_SAMPLE_START_SECONDS:
            if hot is not None:
                if elapsed >= draw.get("_next_peak", DOE_SAMPLE_START_SECONDS):
                    draw["_next_peak"] = 5 * (1 + int(elapsed // 5))
                    draw["t_max_f"] = hot if draw["t_max_f"] is None else max(draw["t_max_f"], hot)
                draw["t_min_f"] = hot  # the reading when the draw ends
                draw["_hot_sum"] += hot
                draw["_hot_count"] += 1
            inlet = _number(row.get("cold_temp_f"))
            if inlet is not None:
                draw["_inlet_sum"] += inlet
                draw["_inlet_count"] += 1

    # -- output ------------------------------------------------------------

    def points_since(self, cursor: dict[str, int] | None) -> tuple[dict[str, list], dict[str, int]]:
        """Return series points after ``cursor`` (points already sent) and the new cursor."""
        cursor = cursor or {}
        appended: dict[str, list] = {}
        new_cursor: dict[str, int] = {}
        for name in (*SERIES, "events"):
            items = self.events if name == "events" else self.series[name]
            start = max(0, min(int(cursor.get(name, 0)), len(items)))
            appended[name] = items[start:]
            new_cursor[name] = len(items)
        return appended, new_cursor

    def statistics(self, now: float | None = None) -> dict[str, Any]:
        """Summarize the run. ``now`` (epoch seconds) enables live freshness checks."""
        power = next((p for p in reversed(self.series["power_w"]) if p[1] is not None), None)
        state = self.series["operational_state"][-1] if self.series["operational_state"] else None
        energy = self.series["energy_take_wh"][-1] if self.series["energy_take_wh"] else None
        last_data = max((items[-1][0] for items in self.series.values() if items), default=None)
        draws = [self._draw_summary(draw) for draw in sorted(
            self.draws.values(), key=lambda d: d["start"] or d["first_sample"] or math.inf)]
        active = next((d for d in draws if d["start"] is not None and d["end"] is None), None)
        warnings = list(self.run_warnings)
        if now is not None and self.run_finished is None:
            if power is None or now - power[0] > POWER_STALE_SECONDS:
                warnings.append("No valid power reading in the last 150 s")
            if state is None or now - state[0] > STATE_STALE_SECONDS:
                warnings.append("No operational state in the last 120 s")
        # Elapsed runs to the finish time, else "now" (live), else the newest data.
        if self.run_finished is not None:
            elapsed_until = self.run_finished["t"]
        else:
            elapsed_until = now if now is not None else last_data
        elapsed = (
            elapsed_until - self.test_start
            if self.test_start is not None and elapsed_until is not None else None
        )
        return {
            "run_name": self.directory.name,
            "fhr": dict(self.fhr),
            "ge_performance": self.ge_performance,
            "fhr_cta_result": self.fhr_cta_result,
            "test_start": self.test_start,
            "last_data": last_data,
            "elapsed_seconds": elapsed,
            "finished": self.run_finished,
            "heater": {
                "operational_state": None if state is None else {
                    "t": state[0], "code": state[1], "name": operational_state_name(state[1])},
                "power": None if power is None else {
                    "t": power[0], "watts": power[1], "source": self.fhr.get("mode") or self._current_mode or _heat_source(power[1])},
                "energy_take_wh": None if energy is None else {"t": energy[0], "wh": energy[1]},
                "energy_used_kwh": round(self._energy_wh / 1000.0, 3),
            },
            "active_draw": active,
            "draws": draws,
            "cta": self.cta,
            "warnings": warnings,
        }

    def _draw_summary(self, draw: dict[str, Any]) -> dict[str, Any]:
        start = draw["start"] or draw["first_sample"]
        end = draw["end"] or draw["last_sample"]
        summary = {key: draw[key] for key in (
            "event_id", "draw_type", "start", "end", "result", "volume_gal", "peak_hot_f",
            "last_hot_f", "last_flow_gpm", "stop_reason", "release", "temp_drop_f", "target_volume_gal")}
        summary["duration_seconds"] = None if start is None or end is None else end - start
        summary["t_max_f"] = draw["t_max_f"]
        summary["credit_only"] = draw.get("credit_only", False)
        summary["peak_cutoff"] = (draw["t_max_f"] - draw["temp_drop_f"]
                                  if draw["t_max_f"] is not None and draw["temp_drop_f"] else None)
        summary["t_min_f"] = draw["t_min_f"]
        summary["t_del_f"] = draw["_hot_sum"] / draw["_hot_count"] if draw["_hot_count"] else None
        summary["inlet_avg_f"] = draw["_inlet_sum"] / draw["_inlet_count"] if draw["_inlet_count"] else None
        if draw["draw_type"] == "fhr final":
            # The previous draw's cutoff is used for credit. No credit
            # unless the outlet exceeded it within the first 30 s.
            summary["cut_off_f"] = draw["cut_off_f"]
            record = read_draw_stop_record(self.directory, draw["event_id"]) if draw["end"] is not None else None
            summary["final_credit"] = None if record is None else record.get("exceeded_cutoff_in_min_run")
        release = draw.get("release")
        if release and release.get("trigger") == "element_cut_out":
            summary["early_outlet_peak_f"] = early_outlet_peak_f(self.directory / f"{draw['event_id']}.csv")
        return summary


def _heat_source(watts: float) -> str:
    if watts >= ELEMENT_ON_WATTS:
        return "element"
    if watts >= COMPRESSOR_MIN_WATTS:
        return "compressor"
    return "idle"


def load_run(directory: Path | str) -> RunData:
    """Read a whole (normally finished) run directory."""
    data = RunData(directory)
    data.update()
    return data
