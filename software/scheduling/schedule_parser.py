#!/usr/bin/env python3
"""Parse and validate a human-editable conformance test schedule.

This module is hardware-independent. It does not start processes, access GPIO
or I2C, or write a CTA-2045 controller schedule.
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


try:
    from software.cta.cta_operational_states import CUT_IN_STATES_BY_ACTION
except ImportError:
    from software.cta.cta_operational_states import CUT_IN_STATES_BY_ACTION

from software.runtime.draw_recovery import FINAL_OBSERVATION_SECONDS, OBSERVATION_SECONDS

CUT_IN_RECOVERY_TIMEOUT_SECONDS = 12 * 60 * 60
# FHR Temp Drop ends like Temp Drop but, after the first draw, starts at the
# first heater cut-out (resistive element or compressor) following the
# preceding draw, as required for DOE first-hour rating of HPWHs.
FHR_TEMP_DROP = "fhr temp drop"
TEMP_DROP_TYPES = frozenset({"temp drop", FHR_TEMP_DROP})
# FHR Final is the DOE first-hour rating's last draw: one hour after the first
# FHR Temp Drop draw starts, if no draw is running, it draws until the outlet
# reaches the previous draw's cut-off temperature (at least 30 s).
FHR_FINAL = "fhr final"
FHR_ONE_HOUR_SECONDS = 60 * 60
DRAW_TYPES = frozenset({"volume", "cut-in", FHR_FINAL}) | TEMP_DROP_TYPES


SCHEDULE_COLUMNS = (
    "enabled",
    "event_id",
    "time_after_start",
    "phase",
    "event_type",
    "action",
    "event_duration_minutes",
    "advanced_value",
    "advanced_units",
    "expected_operational_states",
    "target_volume_gal",
    "expected_flow_gpm",
    "notes",
)
EXTENDED_SCHEDULE_COLUMNS = SCHEDULE_COLUMNS + ("advanced_efficiency",)
DRAW_SCHEDULE_COLUMNS = (
    "enabled", "event_id", "time_after_start", "phase", "draw_type",
    "event_type", "action", "event_duration_minutes", "advanced_value",
    "advanced_units", "expected_operational_states", "target_volume_gal",
    "expected_flow_gpm", "temp_drop_f", "max_draw_minutes", "notes",
)
DRAW_EXTENDED_SCHEDULE_COLUMNS = DRAW_SCHEDULE_COLUMNS + ("advanced_efficiency",)

CTA_ACTION_CODES = {
    "outside_communication": "o",
    "advanced_load_up": "a",
    "load_up": "l",
    "run_normal": "e",
    "shed": "s",
    "critical_peak": "c",
    "grid_emergency": "g",
}
ADVANCED_UNIT_CODES = {
    "1_wh": 0x00,
    "10_wh": 0x01,
    "100_wh": 0x02,
    "1000_wh": 0x03,
}
EVENT_TYPES = {"cta", "water_draw", "test"}
TRUE_VALUES = {"true", "yes", "1"}
FALSE_VALUES = {"false", "no", "0"}
MAX_DURATION = "max"

MAX_FINITE_DURATION_BYTE = 0xFE
MAX_FINITE_DURATION_SECONDS = 2 * MAX_FINITE_DURATION_BYTE**2
MAX_EVENT_DURATION_MINUTES = 2150


class ScheduleValidationError(ValueError):
    """Raised when a master schedule cannot be used safely."""

    def __init__(self, errors: Iterable[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("Invalid conformance test schedule:\n- " + "\n- ".join(self.errors))


@dataclass(frozen=True)
class EncodedDuration:
    source: str
    byte_value: int
    requested_seconds: int | None
    represented_seconds: int | None


@dataclass(frozen=True)
class ScheduleEvent:
    enabled: bool
    event_id: str
    offset_seconds: int
    dependent_end: bool
    phase: str
    draw_type: str | None
    event_type: str
    action: str
    event_duration: EncodedDuration | None
    advanced_duration_minutes: int | None
    advanced_value: int | None
    advanced_units: int | None
    advanced_efficiency: int | None
    expected_operational_states: tuple[int, ...]
    target_volume_gal: float | None
    expected_flow_gpm: float | None
    temp_drop_f: float | None
    max_draw_minutes: float | None
    notes: str
    source_row: int
    automatic_outside_communication: bool = True
    fhr_enabled: bool = False
    fhr_grid_emergency: bool = False

    @property
    def expected_draw_seconds(self) -> float | None:
        if self.event_type != "water_draw":
            return None
        if self.draw_type in {"cut-in", FHR_FINAL} or self.draw_type in TEMP_DROP_TYPES:
            return None if self.max_draw_minutes is None else self.max_draw_minutes * 60.0
        if self.target_volume_gal is None or self.expected_flow_gpm is None:
            return None
        return (self.target_volume_gal / self.expected_flow_gpm) * 60.0


@dataclass(frozen=True)
class GeneratedCtaEvent:
    event_id: str
    offset_seconds: int
    action: str
    command_code: str
    duration_byte: int | None
    advanced_duration_minutes: int | None
    advanced_value: int | None
    advanced_units: int | None
    advanced_efficiency: int | None
    expected_operational_states: tuple[int, ...]
    requested_duration_seconds: int | None
    represented_duration_seconds: int | None
    generated: bool
    prerequisite_for: str | None = None


def parse_elapsed_time(value: str) -> int:
    """Convert HH:MM:SS elapsed time to seconds; hours may exceed 23."""
    parts = value.strip().split(":")
    if len(parts) != 3 or any(not part.isdigit() for part in parts):
        raise ValueError("must use HH:MM:SS with nonnegative whole numbers")
    hours, minutes, seconds = (int(part) for part in parts)
    if minutes >= 60 or seconds >= 60:
        raise ValueError("minutes and seconds must each be between 00 and 59")
    return hours * 3600 + minutes * 60 + seconds


def encode_event_duration(value: str) -> EncodedDuration:
    """Encode whole minutes or ``max`` into a CTA Basic DR duration byte."""
    normalized = value.strip().lower()
    if normalized == MAX_DURATION:
        return EncodedDuration(normalized, 0x00, None, None)

    try:
        requested_minutes = int(normalized, 10)
    except ValueError as exc:
        raise ValueError(
            "event_duration_minutes must be a whole number from 1 to "
            f"{MAX_EVENT_DURATION_MINUTES}, or '{MAX_DURATION}'"
        ) from exc
    if not 1 <= requested_minutes <= MAX_EVENT_DURATION_MINUTES:
        raise ValueError(
            "event_duration_minutes must be a whole number from 1 to "
            f"{MAX_EVENT_DURATION_MINUTES}, or '{MAX_DURATION}'"
        )

    requested_seconds = requested_minutes * 60
    byte_value = math.ceil(math.sqrt(requested_seconds / 2.0))
    if not 1 <= byte_value <= MAX_FINITE_DURATION_BYTE:
        raise ValueError("finite event duration cannot be represented")
    represented_seconds = 2 * byte_value**2
    return EncodedDuration(
        normalized,
        byte_value,
        requested_seconds,
        represented_seconds,
    )


def _parse_bool(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in TRUE_VALUES:
        return True
    if normalized in FALSE_VALUES:
        return False
    raise ValueError("must be true/false, yes/no, or 1/0")


def _parse_positive_float(value: str, field_name: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a number") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f"{field_name} must be a finite number greater than zero")
    return parsed


def _parse_bounded_integer(value: str, field_name: str, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value, 10)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a base-10 whole number") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{field_name} must be between {minimum} and {maximum}")
    return parsed


def _parse_expected_states(value: str) -> tuple[int, ...]:
    if not value.strip():
        return ()
    states = tuple(
        _parse_bounded_integer(part.strip(), "operational state", 0, 255)
        for part in value.split("|")
    )
    if len(set(states)) != len(states):
        raise ValueError("expected_operational_states cannot contain duplicates")
    return states


def _parse_row(row: dict[str, str], row_number: int) -> ScheduleEvent:
    event_type = row["event_type"].strip().lower()
    action = row["action"].strip().lower()
    duration_text = row["event_duration_minutes"].strip()
    advanced_value_text = row["advanced_value"].strip()
    advanced_units_text = row["advanced_units"].strip().lower()
    advanced_efficiency_text = (row.get("advanced_efficiency") or "").strip()
    expected_states_text = row["expected_operational_states"].strip()
    volume_text = row["target_volume_gal"].strip()
    flow_text = row["expected_flow_gpm"].strip()
    draw_type_text = (row.get("draw_type") or "").strip().lower()
    temp_drop_text = (row.get("temp_drop_f") or "").strip()
    max_draw_text = (row.get("max_draw_minutes") or "").strip()

    if event_type not in EVENT_TYPES:
        raise ValueError(f"event_type must be one of {sorted(EVENT_TYPES)}")

    duration = None
    advanced_duration = None
    advanced_value = None
    advanced_units = None
    advanced_efficiency = None
    expected_states: tuple[int, ...] = ()
    volume = None
    flow = None
    draw_type = None
    temp_drop = None
    max_draw_minutes = None

    if event_type == "cta":
        if action not in CTA_ACTION_CODES:
            raise ValueError(f"unsupported CTA action '{action}'")
        expected_states = _parse_expected_states(expected_states_text)
        if action == "outside_communication":
            if duration_text or advanced_value_text or advanced_units_text or advanced_efficiency_text or expected_states_text:
                raise ValueError("Outside Communication cannot contain duration, advanced values, or expected states")
        elif action == "advanced_load_up":
            if not duration_text or not advanced_value_text or not advanced_units_text:
                raise ValueError(
                    "advanced_load_up requires event_duration_minutes, advanced_value, and advanced_units"
                )
            advanced_duration = (
                0xFFFF
                if duration_text.lower() == MAX_DURATION
                else _parse_bounded_integer(
                    duration_text,
                    "event_duration_minutes",
                    1,
                    MAX_EVENT_DURATION_MINUTES,
                )
            )
            advanced_value = _parse_bounded_integer(
                advanced_value_text, "advanced_value", 1, 0xFFFE
            )
            if advanced_units_text not in ADVANCED_UNIT_CODES:
                raise ValueError(
                    "advanced_units must be one of " + ", ".join(ADVANCED_UNIT_CODES)
                )
            advanced_units = ADVANCED_UNIT_CODES[advanced_units_text]
            if advanced_efficiency_text:
                advanced_efficiency = _parse_bounded_integer(
                    advanced_efficiency_text, "advanced_efficiency", 0, 10
                )
        else:
            if not duration_text:
                raise ValueError(
                    "Basic DR CTA events require event_duration_minutes"
                )
            if advanced_value_text or advanced_units_text or advanced_efficiency_text:
                raise ValueError("Basic DR CTA events cannot contain advanced load-up values")
            duration = encode_event_duration(duration_text)
        if volume_text or flow_text or draw_type_text or temp_drop_text or max_draw_text:
            raise ValueError("CTA events cannot contain water-draw values")
    elif event_type == "water_draw":
        if action != "water_draw":
            raise ValueError("water_draw action must be 'water_draw'")
        if duration_text or advanced_value_text or advanced_units_text or advanced_efficiency_text or expected_states_text:
            raise ValueError("water draws cannot contain CTA argument or expectation values")
        draw_type = draw_type_text or "volume"
        if draw_type not in DRAW_TYPES:
            raise ValueError("draw_type must be Volume, Cut-in, Temp Drop, FHR Temp Drop, or FHR Final")
        if draw_type == "volume":
            if not volume_text or not flow_text:
                raise ValueError("Volume draws require target_volume_gal and expected_flow_gpm")
            if temp_drop_text or max_draw_text:
                raise ValueError("Volume draws cannot contain Temp Drop values")
            volume = _parse_positive_float(volume_text, "target_volume_gal")
            flow = _parse_positive_float(flow_text, "expected_flow_gpm")
        elif draw_type in TEMP_DROP_TYPES:
            label = "FHR Temp Drop" if draw_type == FHR_TEMP_DROP else "Temp Drop"
            if volume_text or flow_text:
                raise ValueError(f"{label} draws cannot contain Volume draw values")
            if not temp_drop_text or not max_draw_text:
                raise ValueError(f"{label} draws require temp_drop_f and max_draw_minutes")
            temp_drop = _parse_positive_float(temp_drop_text, "temp_drop_f")
            max_draw_minutes = _parse_positive_float(max_draw_text, "max_draw_minutes")
        else:
            label = "FHR Final" if draw_type == FHR_FINAL else "Cut-in"
            if volume_text or flow_text or temp_drop_text:
                raise ValueError(
                    f"{label} draws cannot contain target volume, expected flow, or Temp Drop values"
                )
            if not max_draw_text:
                raise ValueError(f"{label} draws require max_draw_minutes")
            max_draw_minutes = _parse_positive_float(max_draw_text, "max_draw_minutes")
    else:
        if action != "end":
            raise ValueError("test action must be 'end'")
        if duration_text or advanced_value_text or advanced_units_text or advanced_efficiency_text or expected_states_text or volume_text or flow_text or draw_type_text or temp_drop_text or max_draw_text:
            raise ValueError("test end cannot contain CTA or water-draw values")

    event_id = row["event_id"].strip()
    if not event_id:
        raise ValueError("event_id is required")
    # The controller reads one line per event and splits it on literal commas.
    if event_type == "cta" and any(char in row["event_id"] for char in ',"\r\n'):
        raise ValueError("CTA event_id cannot contain commas, double quotes, or line breaks")

    return ScheduleEvent(
        enabled=_parse_bool(row["enabled"]),
        event_id=event_id,
        offset_seconds=(-1 if row["time_after_start"].strip().lower() == "tbd" else parse_elapsed_time(row["time_after_start"])),
        dependent_end=row["time_after_start"].strip().lower() == "tbd",
        phase=row["phase"].strip(),
        draw_type=draw_type,
        event_type=event_type,
        action=action,
        event_duration=duration,
        advanced_duration_minutes=advanced_duration,
        advanced_value=advanced_value,
        advanced_units=advanced_units,
        advanced_efficiency=advanced_efficiency,
        expected_operational_states=expected_states,
        target_volume_gal=volume,
        expected_flow_gpm=flow,
        temp_drop_f=temp_drop,
        max_draw_minutes=max_draw_minutes,
        notes=row["notes"].strip(),
        source_row=row_number,
        fhr_enabled=_parse_bool(row.get("fhr_enabled") or "FALSE"),
        fhr_grid_emergency=_parse_bool(row.get("fhr_grid_emergency") or "FALSE"),
        automatic_outside_communication=_parse_bool(
            (row.get("automatic_outside_communication") or "TRUE").strip()
        ),
    )


class FhrStartConflict(ScheduleValidationError):
    """An otherwise valid schedule that can be reopened for correction."""


def load_schedule(path: Path | str) -> list[ScheduleEvent]:
    """Load and fully validate a master schedule CSV."""
    schedule_path = Path(path)
    errors: list[str] = []
    events: list[ScheduleEvent] = []

    with schedule_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        actual_columns = tuple(reader.fieldnames or ())
        normalized_columns = list(actual_columns)
        while normalized_columns and not normalized_columns[-1].strip():
            normalized_columns.pop()
        accepted_columns = (SCHEDULE_COLUMNS, EXTENDED_SCHEDULE_COLUMNS, DRAW_SCHEDULE_COLUMNS, DRAW_EXTENDED_SCHEDULE_COLUMNS)
        accepted_columns += tuple(columns + ("automatic_outside_communication",) for columns in accepted_columns)
        accepted_columns += tuple(columns + ("fhr_enabled", "fhr_grid_emergency") for columns in accepted_columns)
        if tuple(normalized_columns) not in accepted_columns:
            raise ScheduleValidationError(
                [
                    "CSV columns must exactly match: "
                    + ",".join(DRAW_SCHEDULE_COLUMNS)
                    + " optionally followed by advanced_efficiency and/or automatic_outside_communication",
                    "found: " + ",".join(actual_columns),
                ]
            )
        for row_number, row in enumerate(reader, start=2):
            unexpected_values: list[str] = []
            for column, value in row.items():
                if column in set(DRAW_EXTENDED_SCHEDULE_COLUMNS) | set(EXTENDED_SCHEDULE_COLUMNS) | {"automatic_outside_communication", "fhr_enabled", "fhr_grid_emergency"}:
                    continue
                if isinstance(value, list):
                    unexpected_values.extend(
                        item for item in value if item is not None and item.strip()
                    )
                elif value is not None and value.strip():
                    unexpected_values.append(value)
            if unexpected_values:
                errors.append(
                    f"row {row_number}: unexpected trailing column data: "
                    + ", ".join(unexpected_values)
                )
                continue
            try:
                events.append(_parse_row(row, row_number))
            except (TypeError, ValueError) as exc:
                errors.append(f"row {row_number}: {exc}")

    seen_ids: dict[str, int] = {}
    for event in events:
        if event.event_id in seen_ids:
            errors.append(
                f"row {event.source_row}: duplicate event_id '{event.event_id}' "
                f"(first used on row {seen_ids[event.event_id]})"
            )
        else:
            seen_ids[event.event_id] = event.source_row

    enabled_in_source_order = [event for event in events if event.enabled]
    if len({(e.fhr_enabled, e.fhr_grid_emergency) for e in events}) > 1:
        errors.append("FHR options must be identical on every row")
    modes = {event.automatic_outside_communication for event in events}
    if len(modes) > 1:
        errors.append("automatic_outside_communication must be the same on every schedule row")
    if True in modes and any(event.action == "outside_communication" for event in enabled_in_source_order):
        errors.append("Manual Outside Communication events require automatic_outside_communication=FALSE")
    deferred = [e for e in enabled_in_source_order if e.event_type == "cta" and e.dependent_end]
    if len(deferred) > 1:
        errors.append("Only one TBD CTA command is allowed")
    for command in deferred:
        if not command.fhr_enabled or command.action not in CUT_IN_STATES_BY_ACTION:
            errors.append(f"row {command.source_row}: TBD CTA requires FHR and a demand-response command")
    first_cta = next(
        (event for event in enabled_in_source_order if event.event_type == "cta"
         and not event.dependent_end and event.action != "outside_communication"),
        None,
    )
    previous_draw: ScheduleEvent | None = None
    first_fhr_draw: ScheduleEvent | None = None
    for event in tuple(enabled_in_source_order):
        replacement = event
        if event.event_type == "water_draw":
            if event.draw_type == "cut-in":
                if not event.dependent_end:
                    errors.append(f"row {event.source_row}: Cut-in start time must be TBD")
                elif first_cta is None:
                    errors.append(f"row {event.source_row}: Cut-in requires an enabled CTA command with a fixed start time")
                elif first_cta.action not in CUT_IN_STATES_BY_ACTION:
                    errors.append(
                        f"row {event.source_row}: CTA action '{first_cta.action}' does not define Cut-in states"
                    )
                else:
                    previous_draw_end = (
                        previous_draw.offset_seconds
                        + int(math.ceil(previous_draw.expected_draw_seconds or 0.0))
                        if previous_draw is not None
                        else first_cta.offset_seconds
                    )
                    replacement = replace(
                        event,
                        offset_seconds=max(first_cta.offset_seconds, previous_draw_end),
                    )
            elif event.draw_type == FHR_FINAL:
                if not event.dependent_end:
                    errors.append(f"row {event.source_row}: FHR Final start time must be TBD")
                elif previous_draw is None or previous_draw.draw_type != FHR_TEMP_DROP or first_fhr_draw is None:
                    errors.append(f"row {event.source_row}: FHR Final must follow an FHR Temp Drop draw")
                else:
                    # Planning estimate: one hour after the first FHR draw starts, or
                    # after the preceding draw's own (worst-case) estimate.
                    replacement = replace(
                        event,
                        offset_seconds=max(
                            first_fhr_draw.offset_seconds + FHR_ONE_HOUR_SECONDS,
                            previous_draw.offset_seconds + int(math.ceil(previous_draw.expected_draw_seconds or 0)),
                        ),
                    )
            elif event.draw_type == FHR_TEMP_DROP and previous_draw is None:
                if event.dependent_end:
                    errors.append(
                        f"row {event.source_row}: the first FHR Temp Drop draw requires a fixed start time; "
                        "later FHR Temp Drop draws start at the first heater cut-out"
                    )
            elif event.draw_type == FHR_TEMP_DROP and not event.dependent_end:
                errors.append(f"row {event.source_row}: FHR Temp Drop draws after another draw must use TBD")
            elif event.dependent_end:
                if previous_draw is None or (
                    previous_draw.draw_type != "cut-in"
                    and previous_draw.draw_type not in TEMP_DROP_TYPES
                    and event.draw_type not in TEMP_DROP_TYPES
                ):
                    errors.append(f"row {event.source_row}: TBD draws require a preceding draw; TBD Volume requires Cut-in, Temp Drop, or FHR Temp Drop")
                else:
                    # Planning estimate only: the actual start depends on heater recovery.
                    replacement = replace(
                        event,
                        offset_seconds=previous_draw.offset_seconds
                        + int(math.ceil(previous_draw.expected_draw_seconds or 0))
                        + CUT_IN_RECOVERY_TIMEOUT_SECONDS + OBSERVATION_SECONDS,
                    )
            elif previous_draw is not None and (
                previous_draw.draw_type == "cut-in"
                or previous_draw.draw_type in TEMP_DROP_TYPES
                or event.draw_type in TEMP_DROP_TYPES
            ):
                errors.append(f"row {event.source_row}: draws following Cut-in, Temp Drop, or FHR Temp Drop, and subsequent Temp Drop draws, must use TBD")
            if replacement.draw_type == FHR_TEMP_DROP and first_fhr_draw is None:
                first_fhr_draw = replacement
            previous_draw = replacement
        elif event.event_type == "cta" and event.dependent_end:
            # Keep the TBD marker. Only the runner knows the valve opening time.
            continue
        elif event.dependent_end:
            if event.event_type != "test" or event.action != "end":
                errors.append(f"row {event.source_row}: unsupported TBD start time")
            elif previous_draw is None or (
                previous_draw.draw_type not in TEMP_DROP_TYPES | {FHR_FINAL}
                and not (previous_draw.draw_type == "volume" and previous_draw.dependent_end)
            ):
                errors.append("TBD test end requires a final Temp Drop, FHR Temp Drop, FHR Final, or TBD Volume draw")
            elif event.fhr_enabled:
                replacement = replace(event, offset_seconds=previous_draw.offset_seconds
                                      + FHR_ONE_HOUR_SECONDS + math.ceil(previous_draw.expected_draw_seconds or 0))
            elif previous_draw.draw_type == FHR_FINAL:
                # The test ends as soon as the final draw, or the draw running at
                # one hour, ends; allow for the longest of their Max times.
                longest_fhr_draw = max(
                    draw.expected_draw_seconds or 0.0
                    for draw in enabled_in_source_order
                    if draw.draw_type in {FHR_TEMP_DROP, FHR_FINAL}
                )
                replacement = replace(
                    event,
                    offset_seconds=previous_draw.offset_seconds + int(math.ceil(longest_fhr_draw)),
                )
            else:
                replacement = replace(
                    event,
                    offset_seconds=previous_draw.offset_seconds
                    + int(math.ceil(previous_draw.expected_draw_seconds or 0))
                    + CUT_IN_RECOVERY_TIMEOUT_SECONDS + 2 * FINAL_OBSERVATION_SECONDS,
                )
        if replacement is not event:
            events[events.index(event)] = replacement
            enabled_in_source_order[enabled_in_source_order.index(event)] = replacement

    draws_in_source_order = [
        event for event in enabled_in_source_order if event.event_type == "water_draw"
    ]
    for index, draw in enumerate(draws_in_source_order):
        if draw.draw_type == "cut-in":
            if index != 0:
                errors.append(f"row {draw.source_row}: Cut-in is allowed only as the first water draw")
            if index + 1 == len(draws_in_source_order):
                errors.append(f"row {draw.source_row}: Cut-in requires a following TBD Volume or Temp Drop draw")
        if draw.draw_type == FHR_FINAL and index + 1 != len(draws_in_source_order):
            errors.append(f"row {draw.source_row}: FHR Final must be the last water draw")
    enabled_events = sorted(enabled_in_source_order, key=lambda event: (event.offset_seconds, event.source_row))
    end_events = [
        event
        for event in enabled_events
        if event.event_type == "test" and event.action == "end"
    ]
    if len(end_events) != 1:
        errors.append("schedule must contain exactly one enabled test end event")
    elif any(draw.draw_type == FHR_FINAL for draw in draws_in_source_order) and not end_events[0].dependent_end:
        errors.append("a schedule with FHR Final requires a TBD test end (the test ends after the final draw)")
    elif any(event.offset_seconds > end_events[0].offset_seconds for event in enabled_events):
        errors.append("enabled events cannot occur after the test end event")

    draws = [event for event in enabled_events if event.event_type == "water_draw"]
    if any(e.fhr_grid_emergency and not e.fhr_enabled for e in enabled_events):
        errors.append("FHR Grid Emergency requires FHR mode")
    if any(e.fhr_enabled for e in enabled_events):
        if ([d.draw_type for d in draws_in_source_order] != ["cut-in", "temp drop"]
                or not all(d.dependent_end for d in draws_in_source_order)
                or not all(e.dependent_end for e in end_events)):
            errors.append("FHR requires one TBD Cut-in, one TBD Temp Drop and a TBD Test End")
        if any(e.event_id.lower().startswith(("auto_fhr_", "water_draw_auto_fhr_")) for e in events):
            errors.append("The auto_fhr_ and water_draw_auto_fhr_ prefixes are reserved in FHR mode")
        if draws and (draws[-1].max_draw_minutes or 0) * 60 <= 30:
            errors.append("FHR Temp Drop Max time must exceed the 30 second final draw minimum")
        if any(e.fhr_grid_emergency for e in enabled_events):
            if any(e.action == "grid_emergency" and not e.dependent_end for e in enabled_events):
                errors.append("Remove manual Grid Emergency when automatic FHR GE is selected")
            if draws:
                try:
                    encode_event_duration(str(math.ceil(draws[-1].max_draw_minutes or 0)))
                except ValueError as exc:
                    errors.append(f"Invalid FHR GE duration: {exc}")
    for current, following in zip(draws, draws[1:]):
        expected_end = current.offset_seconds + (current.expected_draw_seconds or 0.0)
        if expected_end > following.offset_seconds:
            errors.append(
                f"water draws '{current.event_id}' and '{following.event_id}' overlap "
                "at their expected flow rates"
            )

    if errors:
        raise ScheduleValidationError(errors)
    startup = [
        e for e in enabled_events
        if e.fhr_enabled and e.event_type == "cta" and e.action in CUT_IN_STATES_BY_ACTION
        and not e.dependent_end and e.offset_seconds == 0
    ]
    if len(startup) > 1:
        names = ", ".join(e.action.replace("_", " ").title() for e in startup)
        raise FhrStartConflict([
            f"FHR schedule conflict at 00:00:00 ({names}). Keep only one startup command. "
            "Set the command for the first Temp Drop to TBD."
        ])
    return enabled_events


def controller_outside_comm_mode(
    events: Iterable[ScheduleEvent], heartbeat_disabled: bool = False
) -> str:
    if heartbeat_disabled or not all(event.automatic_outside_communication for event in events):
        return "manual"
    return "auto"


def generate_cta_events(events: Iterable[ScheduleEvent]) -> list[GeneratedCtaEvent]:
    """Translate explicit CTA events into controller schedule rows."""
    generated: list[GeneratedCtaEvent] = []
    for event in events:
        if event.event_type != "cta" or event.dependent_end:
            continue
        generated.append(
            GeneratedCtaEvent(
                event_id=event.event_id,
                offset_seconds=event.offset_seconds,
                action=event.action,
                command_code=CTA_ACTION_CODES[event.action],
                duration_byte=(
                    event.event_duration.byte_value if event.event_duration else None
                ),
                advanced_duration_minutes=event.advanced_duration_minutes,
                advanced_value=event.advanced_value,
                advanced_units=event.advanced_units,
                advanced_efficiency=event.advanced_efficiency,
                expected_operational_states=event.expected_operational_states,
                requested_duration_seconds=(
                    event.event_duration.requested_seconds
                    if event.event_duration
                    else None
                ),
                represented_duration_seconds=(
                    event.event_duration.represented_seconds
                    if event.event_duration
                    else None
                ),
                generated=False,
            )
        )

    return sorted(generated, key=lambda event: event.offset_seconds)


def main() -> int:
    default_schedule = Path(__file__).resolve().parents[1] / "schedules" / "conformance_test_schedule.csv"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("schedule", nargs="?", type=Path, default=default_schedule)
    args = parser.parse_args()

    try:
        events = load_schedule(args.schedule)
    except (OSError, ScheduleValidationError) as exc:
        parser.exit(1, f"{exc}\n")

    cta_events = generate_cta_events(events)
    print(f"Schedule valid: {args.schedule}")
    print(f"Enabled events: {len(events)}")
    print(f"Scheduled CTA events: {len(cta_events)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
