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

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root


from software.cta.cta_operational_states import CUT_IN_STATES_BY_ACTION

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
# Advanced Load Up encodes "max" duration as the unsigned 16-bit maximum.
ADVANCED_MAX_DURATION_MINUTES = 0xFFFF
MAX_ADVANCED_VALUE = 0xFFFE
MAX_ADVANCED_EFFICIENCY = 10
AUTOMATIC_OUTSIDE_COMMUNICATION_COLUMN = "automatic_outside_communication"
# A start time of TBD means "after the preceding draw/recovery", not a clock time.
TBD = "tbd"
# Planning margins added after the cut-in recovery timeout for TBD estimates.
TBD_DRAW_MARGIN_SECONDS = 30 * 60
TBD_END_MARGIN_SECONDS = 60 * 60


class ScheduleValidationError(ValueError):
    """Raised when a master schedule cannot be used safely."""

    def __init__(self, errors: Iterable[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("Invalid conformance test schedule:\n- " + "\n- ".join(self.errors))


@dataclass(frozen=True)
class EncodedDuration:
    """A Basic DR duration as written (``source``) and as the CTA byte encodes it.

    ``max`` is byte 0 with no finite seconds; finite minutes round up to the
    next representable ``2 * byte**2`` seconds.
    """

    source: str
    byte_value: int
    requested_seconds: int | None
    represented_seconds: int | None


@dataclass(frozen=True)
class ScheduleEvent:
    """One validated schedule row (CTA command, water draw, or test end).

    ``dependent_end`` is True when the row's start was TBD; ``offset_seconds``
    is then a planning estimate rather than a fixed time.
    """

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

    @property
    def expected_draw_seconds(self) -> float | None:
        """Worst-case (Max) or volume/flow draw duration; None for non-draws."""
        if self.event_type != "water_draw":
            return None
        if self.draw_type in {"cut-in", FHR_FINAL} or self.draw_type in TEMP_DROP_TYPES:
            return None if self.max_draw_minutes is None else self.max_draw_minutes * 60.0
        if self.target_volume_gal is None or self.expected_flow_gpm is None:
            return None
        return (self.target_volume_gal / self.expected_flow_gpm) * 60.0


@dataclass(frozen=True)
class GeneratedCtaEvent:
    """One row of the CTA controller schedule derived from a CTA event."""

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

    range_message = (
        "event_duration_minutes must be a whole number from 1 to "
        f"{MAX_EVENT_DURATION_MINUTES}, or '{MAX_DURATION}'"
    )
    try:
        requested_minutes = int(normalized, 10)
    except ValueError as exc:
        raise ValueError(range_message) from exc
    if not 1 <= requested_minutes <= MAX_EVENT_DURATION_MINUTES:
        raise ValueError(range_message)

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
    """Parse true/false, yes/no or 1/0 (case-insensitive)."""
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
    """Parse a ``|``-separated list of distinct CTA operational-state codes."""
    if not value.strip():
        return ()
    states = tuple(
        _parse_bounded_integer(part.strip(), "operational state", 0, 255)
        for part in value.split("|")
    )
    if len(set(states)) != len(states):
        raise ValueError("expected_operational_states cannot contain duplicates")
    return states


@dataclass(frozen=True)
class _RowText:
    """The stripped text of one schedule row's type-specific cells."""

    event_type: str
    action: str
    duration: str
    advanced_value: str
    advanced_units: str
    advanced_efficiency: str
    expected_states: str
    volume: str
    flow: str
    draw_type: str
    temp_drop: str
    max_draw: str

    @classmethod
    def from_row(cls, row: dict[str, str]) -> "_RowText":
        return cls(
            event_type=row["event_type"].strip().lower(),
            action=row["action"].strip().lower(),
            duration=row["event_duration_minutes"].strip(),
            advanced_value=row["advanced_value"].strip(),
            advanced_units=row["advanced_units"].strip().lower(),
            advanced_efficiency=(row.get("advanced_efficiency") or "").strip(),
            expected_states=row["expected_operational_states"].strip(),
            volume=row["target_volume_gal"].strip(),
            flow=row["expected_flow_gpm"].strip(),
            draw_type=(row.get("draw_type") or "").strip().lower(),
            temp_drop=(row.get("temp_drop_f") or "").strip(),
            max_draw=(row.get("max_draw_minutes") or "").strip(),
        )

    def has_cta_values(self) -> bool:
        """Return whether any CTA argument or expectation cell is filled."""
        return bool(
            self.duration or self.advanced_value or self.advanced_units
            or self.advanced_efficiency or self.expected_states
        )

    def has_draw_values(self) -> bool:
        """Return whether any water-draw cell is filled."""
        return bool(
            self.volume or self.flow or self.draw_type or self.temp_drop or self.max_draw
        )


@dataclass
class _TypedFields:
    """Event fields that only some event types use; unused ones stay None."""

    duration: EncodedDuration | None = None
    advanced_duration: int | None = None
    advanced_value: int | None = None
    advanced_units: int | None = None
    advanced_efficiency: int | None = None
    expected_states: tuple[int, ...] = ()
    volume: float | None = None
    flow: float | None = None
    draw_type: str | None = None
    temp_drop: float | None = None
    max_draw_minutes: float | None = None


def _parse_advanced_load_up(text: _RowText, fields: _TypedFields) -> None:
    """Fill the Advanced Load Up duration, value, units and efficiency."""
    if not text.duration or not text.advanced_value or not text.advanced_units:
        raise ValueError(
            "advanced_load_up requires event_duration_minutes, advanced_value, and advanced_units"
        )
    fields.advanced_duration = (
        ADVANCED_MAX_DURATION_MINUTES
        if text.duration.lower() == MAX_DURATION
        else _parse_bounded_integer(
            text.duration, "event_duration_minutes", 1, MAX_EVENT_DURATION_MINUTES
        )
    )
    fields.advanced_value = _parse_bounded_integer(
        text.advanced_value, "advanced_value", 1, MAX_ADVANCED_VALUE
    )
    if text.advanced_units not in ADVANCED_UNIT_CODES:
        raise ValueError("advanced_units must be one of " + ", ".join(ADVANCED_UNIT_CODES))
    fields.advanced_units = ADVANCED_UNIT_CODES[text.advanced_units]
    if text.advanced_efficiency:
        fields.advanced_efficiency = _parse_bounded_integer(
            text.advanced_efficiency, "advanced_efficiency", 0, MAX_ADVANCED_EFFICIENCY
        )


def _parse_cta_fields(text: _RowText) -> _TypedFields:
    """Validate a CTA row's cells for its action and return its typed fields."""
    if text.action not in CTA_ACTION_CODES:
        raise ValueError(f"unsupported CTA action '{text.action}'")
    fields = _TypedFields(expected_states=_parse_expected_states(text.expected_states))
    if text.action == "outside_communication":
        if text.has_cta_values():
            raise ValueError("Outside Communication cannot contain duration, advanced values, or expected states")
    elif text.action == "advanced_load_up":
        _parse_advanced_load_up(text, fields)
    else:
        if not text.duration:
            raise ValueError("Basic DR CTA events require event_duration_minutes")
        if text.advanced_value or text.advanced_units or text.advanced_efficiency:
            raise ValueError("Basic DR CTA events cannot contain advanced load-up values")
        fields.duration = encode_event_duration(text.duration)
    if text.has_draw_values():
        raise ValueError("CTA events cannot contain water-draw values")
    return fields


def _parse_water_draw_fields(text: _RowText) -> _TypedFields:
    """Validate a water-draw row's cells for its draw type and return its fields."""
    if text.action != "water_draw":
        raise ValueError("water_draw action must be 'water_draw'")
    if text.has_cta_values():
        raise ValueError("water draws cannot contain CTA argument or expectation values")
    draw_type = text.draw_type or "volume"
    if draw_type not in DRAW_TYPES:
        raise ValueError("draw_type must be Volume, Cut-in, Temp Drop, FHR Temp Drop, or FHR Final")
    fields = _TypedFields(draw_type=draw_type)
    if draw_type == "volume":
        if not text.volume or not text.flow:
            raise ValueError("Volume draws require target_volume_gal and expected_flow_gpm")
        if text.temp_drop or text.max_draw:
            raise ValueError("Volume draws cannot contain Temp Drop values")
        fields.volume = _parse_positive_float(text.volume, "target_volume_gal")
        fields.flow = _parse_positive_float(text.flow, "expected_flow_gpm")
    elif draw_type in TEMP_DROP_TYPES:
        label = "FHR Temp Drop" if draw_type == FHR_TEMP_DROP else "Temp Drop"
        if text.volume or text.flow:
            raise ValueError(f"{label} draws cannot contain Volume draw values")
        if not text.temp_drop or not text.max_draw:
            raise ValueError(f"{label} draws require temp_drop_f and max_draw_minutes")
        fields.temp_drop = _parse_positive_float(text.temp_drop, "temp_drop_f")
        fields.max_draw_minutes = _parse_positive_float(text.max_draw, "max_draw_minutes")
    else:
        label = "FHR Final" if draw_type == FHR_FINAL else "Cut-in"
        if text.volume or text.flow or text.temp_drop:
            raise ValueError(
                f"{label} draws cannot contain target volume, expected flow, or Temp Drop values"
            )
        if not text.max_draw:
            raise ValueError(f"{label} draws require max_draw_minutes")
        fields.max_draw_minutes = _parse_positive_float(text.max_draw, "max_draw_minutes")
    return fields


def _parse_test_end_fields(text: _RowText) -> _TypedFields:
    """Validate the test-end row, which carries no type-specific values."""
    if text.action != "end":
        raise ValueError("test action must be 'end'")
    if text.has_cta_values() or text.has_draw_values():
        raise ValueError("test end cannot contain CTA or water-draw values")
    return _TypedFields()


_FIELD_PARSERS = {
    "cta": _parse_cta_fields,
    "water_draw": _parse_water_draw_fields,
    "test": _parse_test_end_fields,
}


def _parse_row(row: dict[str, str], row_number: int) -> ScheduleEvent:
    """Parse and validate one CSV row; raise ValueError naming the problem."""
    text = _RowText.from_row(row)
    if text.event_type not in EVENT_TYPES:
        raise ValueError(f"event_type must be one of {sorted(EVENT_TYPES)}")
    fields = _FIELD_PARSERS[text.event_type](text)

    event_id = row["event_id"].strip()
    if not event_id:
        raise ValueError("event_id is required")

    dependent_start = row["time_after_start"].strip().lower() == TBD
    return ScheduleEvent(
        enabled=_parse_bool(row["enabled"]),
        event_id=event_id,
        offset_seconds=(-1 if dependent_start else parse_elapsed_time(row["time_after_start"])),
        dependent_end=dependent_start,
        phase=row["phase"].strip(),
        draw_type=fields.draw_type,
        event_type=text.event_type,
        action=text.action,
        event_duration=fields.duration,
        advanced_duration_minutes=fields.advanced_duration,
        advanced_value=fields.advanced_value,
        advanced_units=fields.advanced_units,
        advanced_efficiency=fields.advanced_efficiency,
        expected_operational_states=fields.expected_states,
        target_volume_gal=fields.volume,
        expected_flow_gpm=fields.flow,
        temp_drop_f=fields.temp_drop,
        max_draw_minutes=fields.max_draw_minutes,
        notes=row["notes"].strip(),
        source_row=row_number,
        automatic_outside_communication=_parse_bool(
            (row.get("automatic_outside_communication") or "TRUE").strip()
        ),
    )


def _accepted_column_layouts() -> tuple[tuple[str, ...], ...]:
    """Return every header layout the parser accepts."""
    layouts = (
        SCHEDULE_COLUMNS, EXTENDED_SCHEDULE_COLUMNS,
        DRAW_SCHEDULE_COLUMNS, DRAW_EXTENDED_SCHEDULE_COLUMNS,
    )
    return layouts + tuple(columns + (AUTOMATIC_OUTSIDE_COMMUNICATION_COLUMN,) for columns in layouts)


_KNOWN_COLUMNS = frozenset(
    DRAW_EXTENDED_SCHEDULE_COLUMNS + EXTENDED_SCHEDULE_COLUMNS
    + (AUTOMATIC_OUTSIDE_COMMUNICATION_COLUMN,)
)


def _check_columns(actual_columns: tuple[str, ...]) -> None:
    """Raise unless the header is an accepted layout (ignoring blank trailing columns)."""
    normalized_columns = list(actual_columns)
    while normalized_columns and not normalized_columns[-1].strip():
        normalized_columns.pop()
    if tuple(normalized_columns) not in _accepted_column_layouts():
        raise ScheduleValidationError(
            [
                "CSV columns must exactly match: "
                + ",".join(DRAW_SCHEDULE_COLUMNS)
                + " optionally followed by advanced_efficiency and/or automatic_outside_communication",
                "found: " + ",".join(actual_columns),
            ]
        )


def _unexpected_trailing_values(row: dict) -> list[str]:
    """Return non-blank values found in unnamed or blank-header columns."""
    unexpected_values: list[str] = []
    for column, value in row.items():
        if column in _KNOWN_COLUMNS:
            continue
        if isinstance(value, list):
            unexpected_values.extend(item for item in value if item is not None and item.strip())
        elif value is not None and value.strip():
            unexpected_values.append(value)
    return unexpected_values


def _read_events(schedule_path: Path, errors: list[str]) -> list[ScheduleEvent]:
    """Parse every row of the CSV, collecting per-row problems into ``errors``."""
    events: list[ScheduleEvent] = []
    with schedule_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        _check_columns(tuple(reader.fieldnames or ()))
        for row_number, row in enumerate(reader, start=2):
            unexpected_values = _unexpected_trailing_values(row)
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
    return events


def _duplicate_id_errors(events: list[ScheduleEvent]) -> list[str]:
    """Report every event_id reused after its first row."""
    errors = []
    seen_ids: dict[str, int] = {}
    for event in events:
        if event.event_id in seen_ids:
            errors.append(
                f"row {event.source_row}: duplicate event_id '{event.event_id}' "
                f"(first used on row {seen_ids[event.event_id]})"
            )
        else:
            seen_ids[event.event_id] = event.source_row
    return errors


def _outside_communication_errors(
    events: list[ScheduleEvent], enabled: list[ScheduleEvent]
) -> list[str]:
    """Check the schedule-wide automatic/manual outside-communication mode."""
    errors = []
    modes = {event.automatic_outside_communication for event in events}
    if len(modes) > 1:
        errors.append("automatic_outside_communication must be the same on every schedule row")
    if True in modes and any(event.action == "outside_communication" for event in enabled):
        errors.append("Manual Outside Communication events require automatic_outside_communication=FALSE")
    return errors


def _draw_end_seconds(draw: ScheduleEvent) -> int:
    """Estimated end of a draw: its start plus its worst-case duration, rounded up."""
    return draw.offset_seconds + int(math.ceil(draw.expected_draw_seconds or 0.0))


@dataclass
class _StartPlanner:
    """Walk enabled events in source order, estimating TBD start times.

    Dependent (TBD) starts cannot be known before the test runs; the planner
    replaces them with planning estimates and records ordering errors.
    """

    enabled: list[ScheduleEvent]
    errors: list[str]
    first_cta: ScheduleEvent | None = None
    previous_draw: ScheduleEvent | None = None
    first_fhr_draw: ScheduleEvent | None = None

    def plan(self, event: ScheduleEvent) -> ScheduleEvent:
        """Return ``event``, or a copy with an estimated start time."""
        if event.event_type == "water_draw":
            replacement = self._plan_draw(event)
            if replacement.draw_type == FHR_TEMP_DROP and self.first_fhr_draw is None:
                self.first_fhr_draw = replacement
            self.previous_draw = replacement
            return replacement
        if event.dependent_end:
            return self._plan_dependent_end(event)
        return event

    def _error(self, event: ScheduleEvent, message: str) -> None:
        self.errors.append(f"row {event.source_row}: {message}")

    def _plan_draw(self, event: ScheduleEvent) -> ScheduleEvent:
        previous_draw = self.previous_draw
        if event.draw_type == "cut-in":
            return self._plan_cut_in(event)
        if event.draw_type == FHR_FINAL:
            return self._plan_fhr_final(event)
        if event.draw_type == FHR_TEMP_DROP and previous_draw is None:
            if event.dependent_end:
                self._error(
                    event,
                    "the first FHR Temp Drop draw requires a fixed start time; "
                    "later FHR Temp Drop draws start at the first heater cut-out",
                )
        elif event.draw_type == FHR_TEMP_DROP and not event.dependent_end:
            self._error(event, "FHR Temp Drop draws after another draw must use TBD")
        elif event.dependent_end:
            return self._plan_dependent_draw(event)
        elif previous_draw is not None and (
            previous_draw.draw_type == "cut-in"
            or previous_draw.draw_type in TEMP_DROP_TYPES
            or event.draw_type in TEMP_DROP_TYPES
        ):
            self._error(event, "draws following Cut-in, Temp Drop, or FHR Temp Drop, and subsequent Temp Drop draws, must use TBD")
        return event

    def _plan_cut_in(self, event: ScheduleEvent) -> ScheduleEvent:
        first_cta = self.first_cta
        if not event.dependent_end:
            self._error(event, "Cut-in start time must be TBD")
        elif first_cta is None:
            self._error(event, "Cut-in requires an enabled CTA command")
        elif first_cta.action not in CUT_IN_STATES_BY_ACTION:
            self._error(event, f"CTA action '{first_cta.action}' does not define Cut-in states")
        else:
            previous_draw_end = (
                _draw_end_seconds(self.previous_draw)
                if self.previous_draw is not None
                else first_cta.offset_seconds
            )
            return replace(event, offset_seconds=max(first_cta.offset_seconds, previous_draw_end))
        return event

    def _plan_fhr_final(self, event: ScheduleEvent) -> ScheduleEvent:
        previous_draw = self.previous_draw
        if not event.dependent_end:
            self._error(event, "FHR Final start time must be TBD")
        elif previous_draw is None or previous_draw.draw_type != FHR_TEMP_DROP or self.first_fhr_draw is None:
            self._error(event, "FHR Final must follow an FHR Temp Drop draw")
        else:
            # Planning estimate: one hour after the first FHR draw starts, or
            # after the preceding draw's own (worst-case) estimate.
            return replace(
                event,
                offset_seconds=max(
                    self.first_fhr_draw.offset_seconds + FHR_ONE_HOUR_SECONDS,
                    _draw_end_seconds(previous_draw),
                ),
            )
        return event

    def _plan_dependent_draw(self, event: ScheduleEvent) -> ScheduleEvent:
        previous_draw = self.previous_draw
        if previous_draw is None or (
            previous_draw.draw_type != "cut-in"
            and previous_draw.draw_type not in TEMP_DROP_TYPES
            and event.draw_type not in TEMP_DROP_TYPES
        ):
            self._error(event, "TBD draws require a preceding draw; TBD Volume requires Cut-in, Temp Drop, or FHR Temp Drop")
            return event
        # Planning estimate only: the actual start depends on heater recovery.
        return replace(
            event,
            offset_seconds=_draw_end_seconds(previous_draw)
            + CUT_IN_RECOVERY_TIMEOUT_SECONDS + TBD_DRAW_MARGIN_SECONDS,
        )

    def _plan_dependent_end(self, event: ScheduleEvent) -> ScheduleEvent:
        previous_draw = self.previous_draw
        if event.event_type != "test" or event.action != "end":
            self._error(event, "unsupported TBD start time")
        elif previous_draw is None or (
            previous_draw.draw_type not in TEMP_DROP_TYPES | {FHR_FINAL}
            and not (previous_draw.draw_type == "volume" and previous_draw.dependent_end)
        ):
            self.errors.append("TBD test end requires a final Temp Drop, FHR Temp Drop, FHR Final, or TBD Volume draw")
        elif previous_draw.draw_type == FHR_FINAL:
            # The test ends as soon as the final draw, or the draw running at
            # one hour, ends; allow for the longest of their Max times.
            longest_fhr_draw = max(
                draw.expected_draw_seconds or 0.0
                for draw in self.enabled
                if draw.draw_type in {FHR_TEMP_DROP, FHR_FINAL}
            )
            return replace(
                event,
                offset_seconds=previous_draw.offset_seconds + int(math.ceil(longest_fhr_draw)),
            )
        else:
            return replace(
                event,
                offset_seconds=_draw_end_seconds(previous_draw)
                + CUT_IN_RECOVERY_TIMEOUT_SECONDS + TBD_END_MARGIN_SECONDS,
            )
        return event


def _plan_dependent_starts(
    events: list[ScheduleEvent], enabled: list[ScheduleEvent], errors: list[str]
) -> None:
    """Replace TBD starts in ``events`` and ``enabled`` with planning estimates."""
    planner = _StartPlanner(
        enabled=enabled,
        errors=errors,
        first_cta=next(
            (
                event for event in enabled
                if event.event_type == "cta" and event.action != "outside_communication"
            ),
            None,
        ),
    )
    for event in tuple(enabled):
        replacement = planner.plan(event)
        if replacement is not event:
            events[events.index(event)] = replacement
            enabled[enabled.index(event)] = replacement


def _draw_order_errors(draws_in_source_order: list[ScheduleEvent]) -> list[str]:
    """Check where Cut-in and FHR Final may appear among the water draws."""
    errors = []
    for index, draw in enumerate(draws_in_source_order):
        if draw.draw_type == "cut-in":
            if index != 0:
                errors.append(f"row {draw.source_row}: Cut-in is allowed only as the first water draw")
            if index + 1 == len(draws_in_source_order):
                errors.append(f"row {draw.source_row}: Cut-in requires a following TBD Volume or Temp Drop draw")
        if draw.draw_type == FHR_FINAL and index + 1 != len(draws_in_source_order):
            errors.append(f"row {draw.source_row}: FHR Final must be the last water draw")
    return errors


def _test_end_errors(
    enabled_events: list[ScheduleEvent], draws_in_source_order: list[ScheduleEvent]
) -> list[str]:
    """Require exactly one test end, after every other enabled event."""
    end_events = [
        event for event in enabled_events
        if event.event_type == "test" and event.action == "end"
    ]
    if len(end_events) != 1:
        return ["schedule must contain exactly one enabled test end event"]
    if any(draw.draw_type == FHR_FINAL for draw in draws_in_source_order) and not end_events[0].dependent_end:
        return ["a schedule with FHR Final requires a TBD test end (the test ends after the final draw)"]
    if any(event.offset_seconds > end_events[0].offset_seconds for event in enabled_events):
        return ["enabled events cannot occur after the test end event"]
    return []


def _overlap_errors(enabled_events: list[ScheduleEvent]) -> list[str]:
    """Report consecutive water draws that would overlap at their expected flow."""
    draws = [event for event in enabled_events if event.event_type == "water_draw"]
    errors = []
    for current, following in zip(draws, draws[1:]):
        expected_end = current.offset_seconds + (current.expected_draw_seconds or 0.0)
        if expected_end > following.offset_seconds:
            errors.append(
                f"water draws '{current.event_id}' and '{following.event_id}' overlap "
                "at their expected flow rates"
            )
    return errors


def load_schedule(path: Path | str) -> list[ScheduleEvent]:
    """Load and fully validate a master schedule CSV.

    Returns:
        The enabled events sorted by start time, with TBD starts replaced by
        planning estimates.

    Raises:
        ScheduleValidationError: listing every problem found.
    """
    errors: list[str] = []
    events = _read_events(Path(path), errors)
    errors.extend(_duplicate_id_errors(events))

    enabled_in_source_order = [event for event in events if event.enabled]
    errors.extend(_outside_communication_errors(events, enabled_in_source_order))
    _plan_dependent_starts(events, enabled_in_source_order, errors)

    draws_in_source_order = [
        event for event in enabled_in_source_order if event.event_type == "water_draw"
    ]
    errors.extend(_draw_order_errors(draws_in_source_order))
    enabled_events = sorted(enabled_in_source_order, key=lambda event: (event.offset_seconds, event.source_row))
    errors.extend(_test_end_errors(enabled_events, draws_in_source_order))
    errors.extend(_overlap_errors(enabled_events))

    if errors:
        raise ScheduleValidationError(errors)
    return enabled_events


def controller_outside_comm_mode(
    events: Iterable[ScheduleEvent], heartbeat_disabled: bool = False
) -> str:
    """Return the controller's outside-communication mode: "auto" or "manual"."""
    if heartbeat_disabled or not all(event.automatic_outside_communication for event in events):
        return "manual"
    return "auto"


def _duration_field(duration: EncodedDuration | None, name: str) -> int | None:
    """Return one attribute of an encoded Basic DR duration, or None if absent."""
    return getattr(duration, name) if duration else None


def _generated_cta_event(event: ScheduleEvent) -> GeneratedCtaEvent:
    """Build the controller row for one explicit CTA schedule event."""
    return GeneratedCtaEvent(
        event_id=event.event_id,
        offset_seconds=event.offset_seconds,
        action=event.action,
        command_code=CTA_ACTION_CODES[event.action],
        duration_byte=_duration_field(event.event_duration, "byte_value"),
        advanced_duration_minutes=event.advanced_duration_minutes,
        advanced_value=event.advanced_value,
        advanced_units=event.advanced_units,
        advanced_efficiency=event.advanced_efficiency,
        expected_operational_states=event.expected_operational_states,
        requested_duration_seconds=_duration_field(event.event_duration, "requested_seconds"),
        represented_duration_seconds=_duration_field(event.event_duration, "represented_seconds"),
        generated=False,
    )


def generate_cta_events(events: Iterable[ScheduleEvent]) -> list[GeneratedCtaEvent]:
    """Translate explicit CTA events into controller schedule rows, sorted by offset."""
    generated = [_generated_cta_event(event) for event in events if event.event_type == "cta"]
    return sorted(generated, key=lambda event: event.offset_seconds)


def main() -> int:
    """Validate a schedule from the command line and print a short summary."""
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
